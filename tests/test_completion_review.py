"""Use real Git checkouts, versioned guides and public checks, with deterministic model choices."""

import argparse
import json
import multiprocessing
import os
from dataclasses import replace
from unittest.mock import Mock, patch

import pytest

from corecoder.llm import LLM, LLMResponse, ToolCall
from corecoder.migration.cli import add_migrate_parser, read_submission
from corecoder.migration.execution import MigrationWorker
from corecoder.migration.run import open_migration_run
from corecoder.migration.runner import resume_migration, run_migration
from corecoder.migration.service.registry import TaskRegistry
from corecoder.migration.service.worker import handle_job

pytest_plugins = ("tests.test_cross_dependency",)


class Reviewer:
    model, extra = "scripted", {}

    def __init__(self, outcome):
        self.outcome = outcome
        self.review_calls = 0

    def chat(self, messages, tools, **options):
        state = json.loads(messages[-1]["content"])
        stage = state["stage"]
        reads = [ToolCall("f", "read_file", {"file_path": "app.py", "reason": "inspect consumer"}),
                 ToolCall("d", "search_migration_docs", {"query": ["render"], "package": "render-engine", "reason": "look up API"})]
        if stage == "investigate":
            return LLMResponse(tool_calls=reads)
        args = {"file_path": "app.py", "reason": "keep public render function",
                "changes": [{"start": 1, "end": 1, "replacement": "from rendering import draw as render"}]}
        if stage == "completion_review":
            self.review_calls += 1
            assert options["single_attempt"]
            if self.outcome == "idle":
                return LLMResponse(finish_reason="length")
            if self.review_calls == 1:
                return LLMResponse(tool_calls=reads)
            if self.outcome == "clear":
                return LLMResponse(tool_calls=[ToolCall("stop", "finish_review", {"status": "clear", "reason": "Inspected current file."})])
            hit = next(json.loads(i["result"]) for i in state["observations"] if i["tool"] == "search_migration_docs")
            args["document_id"] = hit["sections"][0]["chunk_id"] if self.outcome != "uncited" else "invented"
            args["changes"][0]["replacement"] = ("from rendering import draw\nrender = draw" if self.outcome != "reject"
                                                  else "from rendering import obsolete as render")
            if self.outcome == "outside":
                args["file_path"] = "test_app.py"
        return LLMResponse(tool_calls=[ToolCall("edit", "apply_source_edits", args)])


@pytest.mark.parametrize(("choice", "expected", "writes", "checks", "extra"), [
    ("accept", "applied", 2, 1, 2), ("reject", "rejected", 1, 1, 2), ("clear", "clear", 1, 0, 2),
    ("uncited", "unconfirmed", 1, 0, 4), ("outside", "unconfirmed", 1, 0, 4), ("idle", "unconfirmed", 1, 0, 4),
])
def test_selection_matches_public_receipt(two_upgrades, tmp_path, choice, expected, writes, checks, extra):
    dest = tmp_path / "job"
    report = run_migration(two_upgrades.prepare(), dest, 9, Reviewer(choice), completion_review=True)
    review = report["completion_review"]
    assert report["stop_reason"] == "checks_passed" and report["target"]["status"] == "passed"
    assert (review["status"], report["accepted_edits"], review["extra_calls"]) == (expected, writes, extra)
    assert report["patch_sha256"] == review["selected_sha256"]
    assert ((dest / "candidate.patch").read_bytes() != (dest / "first-green.patch").read_bytes()) == (expected == "applied")
    with open_migration_run(dest) as run:
        saved = run.journal.progress()["checks"]
        assert sum(r["role"] == "review_candidate" for r in saved) == checks
        assert any(r["report"]["status"] == "passed" and r["patch_sha256"] == report["patch_sha256"] for r in saved)
    if expected == "rejected":
        assert report["review_candidate"]["status"] == "failed"


def test_switch_first_pass_and_remaining_budget(two_upgrades, tmp_path):
    task = two_upgrades.prepare()
    model = Reviewer("accept")
    normal = run_migration(task, tmp_path / "default", 6, model)
    assert "completion_review" not in normal and model.review_calls == 0
    full = run_migration(task, tmp_path / "no-turns", 2, model, completion_review=True)
    assert full["completion_review"]["extra_calls"] == 0 and full["completion_review"]["status"] == "unconfirmed"
    original = run_migration(replace(task, command=("python", "-c", "print('already working')")), tmp_path / "already",
                             6, model, completion_review=True)
    assert original["accepted_edits"] == 0 and "completion_review" not in original
    assert model.review_calls == 0


def crash_after_write(task, dest):
    emit = MigrationWorker.emit

    def stop(worker, event, **fields):
        emit(worker, event, **fields)
        if event == "edit_replaced" and worker.state.get("review"):
            os._exit(91)

    with patch.object(MigrationWorker, "emit", stop):
        run_migration(task, dest, 8, Reviewer("accept"), repeatable_check=True, completion_review=True)


def test_review_survives_process_exit_after_replacement(two_upgrades, tmp_path):
    dest = tmp_path / "crash"
    child = multiprocessing.get_context("spawn").Process(target=crash_after_write, args=(two_upgrades.prepare(), dest))
    child.start()
    child.join(45)
    assert child.exitcode == 91
    unavailable = Mock(side_effect=AssertionError("No additional model call after saved decision"))
    report = resume_migration(dest, unavailable)
    assert report["completion_review"]["status"] == "applied" and report["accepted_edits"] == 2
    assert resume_migration(dest, unavailable) == report
    events = [json.loads(line) for line in (dest / "trace.jsonl").read_text().splitlines()]
    turn = report["rounds"]
    assert [e["event"] for e in events if e.get("call") == turn and e["event"].startswith("edit_")] == [
        "edit_prepared", "edit_replaced", "edit_applied"]
    assert any(e.get("action") == "confirmed_existing_bytes" and e.get("call") == turn for e in events)
    assert sum(e.get("role") == "review_candidate" and e["event"] == "check_registered" for e in events) == 1
    unavailable.assert_not_called()


def test_review_switch_in_cli_and_idempotency(two_upgrades, tmp_path):
    parser = argparse.ArgumentParser()
    add_migrate_parser(parser.add_subparsers(dest="command"))
    data = two_upgrades.model_dump(mode="json")
    latest = dict(data, completion_review=True)
    old = {k:v for k,v in data.items() if k != "completion_review"}
    assert TaskRegistry.fingerprint(old) == TaskRegistry.fingerprint(data) != TaskRegistry.fingerprint(latest)
    file = tmp_path / "task.json"
    file.write_text(json.dumps(latest))
    assert read_submission(parser.parse_args(["migrate-repo", "--task", str(file), "--output", "job"])).completion_review
    inline = ["migrate-repo", str(two_upgrades.repository), "--completion-review", "--output", "job", "--editable", "app.py",
              "--old-python", str(two_upgrades.old_python), "--target-python", str(two_upgrades.target_python), "--check", "python"]
    assert read_submission(parser.parse_args(inline)).completion_review


def test_single_attempt_does_not_repeat_broken_stream():
    llm = LLM("test", "local")
    with (patch.object(llm, "_call_with_retry", return_value=iter(())) as send,
          patch.object(llm, "_drain", side_effect=OSError("lost stream")), pytest.raises(OSError, match="lost stream")):
        llm.chat([{"role": "user", "content": "review"}], single_attempt=True)
    assert send.call_count == 1 and send.call_args.kwargs == {"max_retries": 1}


def test_registered_worker_delivers_the_reviewed_patch(two_upgrades, tmp_path):
    registry = TaskRegistry(tmp_path / "registry")
    spec = two_upgrades.model_copy(update={"completion_review": True, "max_calls": 8})
    settings = {"model": "scripted", "temperature": 0, "max_output_tokens": 3072, "context_window": 16384}
    ticket, created = registry.register("review-request", spec.model_dump(mode="json"), spec.prepare, settings)
    assert created
    job = registry.claim(settings)
    handle_job(registry, job, lambda _: Reviewer("accept"))
    assert registry.get(ticket["task_id"])["status"] == "succeeded"
    directory = registry.run_directory(ticket["task_id"])
    summary = json.loads((directory / "summary.json").read_bytes())
    assert summary["completion_review"]["status"] == "applied" and summary["accepted_edits"] == 2
