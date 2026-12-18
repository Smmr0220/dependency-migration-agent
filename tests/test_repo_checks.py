"""An unregistered local repository exercises the public CLI and the zero-argument Agent tool."""

import argparse
import json
import os
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pydantic
import pytest

from corecoder.llm import LLMResponse, ToolCall
from corecoder.migration.agent import DirectMigration
from corecoder.migration.checks import check_candidate
from corecoder.migration.cli import add_check_repo_parser, read_submission
from corecoder.migration.context import RequestBudget
from corecoder.migration.journal import NeedsReview
from corecoder.migration.repository import apply_candidate
from corecoder.migration.run import open_migration_run
from corecoder.migration.runner import run_migration
from corecoder.tools.apply_source_edits import ApplySourceEditsTool
from corecoder.tools.read_check_log import CheckLogs
from corecoder.tools.run_public_checks import RepositoryChecks, _run_command
from corecoder.tools.scoped_source import SourceEditTool, SourceReadTool


def git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=CoreCoder Test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        cwd=repo, capture_output=True, check=True,
    ).stdout


@pytest.fixture
def orders(tmp_path):
    repo = tmp_path / "orders repository"
    src = repo / "src"
    src.mkdir(parents=True)
    model = src / "orders.py"
    model.write_text(
        "from typing import Optional\nfrom pydantic import BaseModel\n\n"
        "class Order(BaseModel):\n    note: Optional[str]\n", encoding="utf-8",
    )
    (repo / "test_orders.py").write_text(
        "from pathlib import Path\nimport unittest\nimport orders\n\n"
        "class OrderTest(unittest.TestCase):\n"
        "    def test_note_can_be_omitted(self):\n"
        "        self.assertEqual(Path(orders.__file__).resolve(), Path.cwd() / 'src' / 'orders.py')\n"
        "        Path('created-by-test').touch(exist_ok=False)\n"
        "        self.assertIsNone(orders.Order().note)\n", encoding="utf-8",
    )
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Order service before upgrading")
    git(repo, "tag", "submitted")
    model.write_text(model.read_text().replace("Optional[str]", "Optional[str] = None"))
    patch = git(repo, "diff", "--", "src/orders.py")
    git(repo, "commit", "-qam", "A later change")
    model.write_text("raise RuntimeError('uncommitted user work')\n")
    return repo, patch


def task_args(repo, old, target, *options, check=("-m", "unittest", "-v", "test_orders")):
    return [
        "check-repo", str(repo), "--ref", "submitted", "--editable", "src", "--goal", "Order notes may be omitted.",
        "--old-python", str(old), "--target-python", str(target), *options, "--check", "python", *check,
    ]


def make_task(args):
    parser = argparse.ArgumentParser()
    add_check_repo_parser(parser.add_subparsers(dest="command"))
    return read_submission(parser.parse_args(args)).repository_task()


def test_json_task_from_outside_its_directory_matches_inline_and_http(orders, tmp_path, monkeypatch):
    from corecoder import cli
    from corecoder.migration import runner
    from corecoder.migration.submission import TaskSubmission

    repo, _ = orders
    monkeypatch.chdir(tmp_path)
    fields = {"repository": repo.name, "editable": "src", "ref": "submitted", "old_python": sys.executable,
              "target_python": sys.executable, "goal": "Order notes may be omitted.", "check": ["python", "-m", "unittest"],
              "max_calls": 7, "repeatable_check": True}
    spec = tmp_path / "task files" / "orders.json"
    spec.parent.mkdir()
    spec.write_text(json.dumps(fields))
    expected = TaskSubmission(**fields).prepare()  # Same preparation as a newly registered HTTP task.
    inline = make_task(task_args(repo, sys.executable, sys.executable, check=("-m", "unittest")))
    assert expected == inline == make_task(["check-repo", "--task", str(spec)])
    seen = []

    def capture(task, output, max_calls, llm, *, context_window, repeatable_check):
        seen.append((task, output, max_calls, repeatable_check))
        return {"stop_reason": "checks_passed"}

    output = tmp_path / "new migration"
    monkeypatch.setattr(runner, "configured_model", lambda *a, **kw: object())
    monkeypatch.setattr(runner, "run_migration", capture)
    monkeypatch.setattr(sys, "argv", ["corecoder", "migrate-repo", "--task", str(spec), "--output", str(output)])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 0
    assert seen == [(expected, output, 7, True)]


@pytest.mark.parametrize(("contents", "extra", "error"), [
    ("{", [], "Expecting"), ("[]", [], "one JSON object"), ('{"typo": 1}', [], "typo"),
    ("{}", ["--editable", "."], "inline fields"), ("{}", ["--max-calls", "60"], "inline fields"),
    ("{}", ["--repeatable-check"], "inline fields"), ("{}", ["--check", "python", "-V"], "inline fields"),
])
def test_invalid_task_file_never_starts_a_run(tmp_path, monkeypatch, capsys, contents, extra, error):
    from corecoder import cli

    task = tmp_path / "task.json"
    task.write_text(contents)
    output = tmp_path / "new migration"
    monkeypatch.setattr(sys, "argv", ["corecoder", "migrate-repo", "--task", str(task), "--output", str(output), *extra])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 2 and error in capsys.readouterr().err
    assert not output.exists()


def test_direct_migration_of_unregistered_repo_retests_fresh_candidate(orders, tmp_path):
    repo, _ = orders
    cache = Path(__file__).resolve().parents[1] / ".tmp/geojson-pydantic"
    old = Path(os.environ.get("CORECODER_TEST_V1_PYTHON", cache / "v1/bin/python"))
    target = Path(os.environ.get("CORECODER_TEST_V2_PYTHON", cache / "v2/bin/python"))
    if not old.is_file() or not target.is_file():
        pytest.skip("The external-repository integration check needs both Pydantic environments")

    class ScriptedModel:
        model, extra = "scripted", {}
        total_prompt_tokens = total_completion_tokens = 0

        def chat(self, messages, tools):
            state = json.loads(messages[-1]["content"])
            if state["stage"] == "investigate":
                return LLMResponse(tool_calls=[
                    ToolCall("read", "read_file", {"file_path": "src/orders.py", "reason": "inspect the order definition"}),
                    ToolCall("docs", "search_migration_docs", {"query": ["optional"], "reason": "verify default semantics"}),
                ])
            return LLMResponse(tool_calls=[ToolCall("edit", "apply_source_edits", {
                "file_path": "src/orders.py", "reason": "preserve an omitted note", "changes": [
                    {"start": 5, "end": 5, "replacement": "    note: Optional[str] = None"},
                ],
            })])

    output = tmp_path / "results"
    task = make_task(task_args(repo, old, target))
    report = run_migration(task, output, 2, ScriptedModel())
    assert report["stop_reason"] == "checks_passed"
    assert report["rounds"] == 2 and report["accepted_edits"] == 1
    assert report["baseline"]["status"] == report["target"]["status"] == "passed"
    assert (output / "candidate.patch").stat().st_size == report["patch_bytes"] > 0
    with open_migration_run(output) as reopened:
        saved = reopened.snapshot()
        assert saved["id"] == report["task_id"]
        assert saved["step"] == "checks_passed" and saved["rounds"] == 2
        assert saved["settings"]["max_calls"] == 2 and saved["settings"]["model"] == "scripted"
        assert saved["task"]["commit"] == task.commit and saved["task"]["command"] == list(task.command)
        assert saved["task"]["old_python"] == str(old) and saved["task"]["target_python"] == str(target)
        assert git(reopened.workspace, "diff", "--binary", "HEAD", "--") == (output / "candidate.patch").read_bytes()
        assert not (reopened.workspace / "created-by-test").exists()
    records = [json.loads(line) for line in (output / "trace.jsonl").read_text().splitlines()]
    checks = [e["report"]["check_log"] for e in records if e["event"] in {"baseline", "check"}]
    assert [(r["check_id"], r["environment"]) for r in checks] == [
        ("check-0001", "baseline"), ("check-0002", "target"), ("check-0003", "target"),
    ]
    assert [r["patch_sha256"] for r in checks] == [sha256(b"").hexdigest()] * 2 + [report["patch_sha256"]]
    for event in (e for e in records if e["event"] == "model_request"):
        assert [tool["function"]["name"] for tool in event["tool_schemas"]] == event["tools"]
        assert event["input_budget"]["input_tokens"] <= event["input_budget"]["input_limit"]
        assert json.loads(event["messages"][-1]["content"])["editable"] == "src"
    assert b"Field required" in (output / "check-logs/check-0002.log").read_bytes()
    assert b"\nOK\n" in (output / "check-logs/check-0003.log").read_bytes()
    assert (repo / "src/orders.py").read_text() == "raise RuntimeError('uncommitted user work')\n"
    assert not (repo / "created-by-test").exists()
    with pytest.raises(FileExistsError):
        run_migration(task, output, 2, ScriptedModel())

    blocked = tmp_path / "too-small"
    limited = run_migration(task, blocked, 2, ScriptedModel(), budget=RequestBudget(4608, 3072))
    assert limited["stop_reason"] == "input_budget_exceeded" and limited["rounds"] == limited["accepted_edits"] == 0
    records = [json.loads(line) for line in (blocked / "trace.jsonl").read_text().splitlines()]
    assert not any(e["event"] == "model_request" for e in records)
    refusal, = [e for e in records if e["event"] == "input_budget_exceeded"]
    assert refusal["check_id"] == "check-0002" and refusal["input_budget"]["input_limit"] == 512
    assert (blocked / "candidate.patch").read_bytes() == b""


@pytest.mark.parametrize(("finish_reason", "calls"), [
    ("length", []), (None, []), ("length", [ToolCall("partial", "read_file", {})]),
])
def test_no_progress_reports_why_the_last_model_turn_ended(orders, tmp_path, monkeypatch, capsys, finish_reason, calls):
    from corecoder import cli
    from corecoder.migration import execution, runner

    class NoActionModel:
        model, extra = "scripted", {"max_tokens": 128}

        def chat(self, messages, tools):
            return LLMResponse(tool_calls=calls, completion_tokens=128, finish_reason=finish_reason)

    def check_candidate(task, patch, baseline, **kwargs):
        report = {"status": "passed" if baseline else "failed", "environment": {"pydantic": "2.0.2"}}
        return report, 'File "src/orders.py", line 5\nValueError: order note'

    monkeypatch.setattr(execution, "check_candidate", check_candidate)
    monkeypatch.setattr(runner, "configured_model", lambda *a, **kw: NoActionModel())
    directory = tmp_path / "idle"
    args = task_args(orders[0], sys.executable, sys.executable)
    monkeypatch.setattr(sys, "argv", ["corecoder", "migrate-repo", "--output", str(directory), *args[1:]])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 1
    report = json.loads((directory / "summary.json").read_bytes())
    assert (report["stop_reason"], report["rounds"], report["accepted_edits"]) == ("no_new_evidence", 3, 0)
    assert "连续 3 轮" in report["detail"] and report["detail"] in capsys.readouterr().out
    assert ("128 token" in report["detail"]) == (finish_reason == "length")
    assert ("没有返回工具调用" in report["detail"]) == (not calls)
    if calls:
        assert "Supply a specific reason" in report["detail"]
    records = [json.loads(line) for line in (directory / "trace.jsonl").read_text().splitlines()]
    assert [e["finish_reason"] for e in records if e["event"] == "model_response"] == [finish_reason] * 3


def test_reopen_same_migration_in_a_new_process(orders, tmp_path):
    repo, patch = orders
    task = make_task(task_args(repo, sys.executable, sys.executable))
    directory = tmp_path / "run #1"
    probe = """\
import json, os, sys
from corecoder.migration.run import open_migration_run
try:
    with open_migration_run(sys.argv[1]) as run:
        print(json.dumps(run.snapshot()), flush=True)
        os._exit(0)  # Simulate a worker exiting without running its cleanup.
except ValueError as exc:
    print(str(exc))
    sys.exit(1)
"""

    def try_in_another_process():
        return subprocess.run([sys.executable, "-c", probe, str(directory)],
                              capture_output=True, text=True, timeout=20, check=False)

    with open_migration_run(directory, task=task, settings={"max_calls": 2}) as run:
        sources = run.create_workspace(task)
        apply_candidate(sources, patch)
        run.mark("target_check", 1)
        saved = run.snapshot()
        competitor = try_in_another_process()
        assert competitor.returncode == 1 and "already running" in competitor.stdout

    successor = try_in_another_process()
    assert successor.returncode == 0, successor.stderr
    assert json.loads(successor.stdout) == saved
    with open_migration_run(directory) as reopened:
        assert reopened.snapshot() == saved
        assert git(reopened.workspace, "diff", "--binary", "HEAD", "--") == patch
        assert saved["task"]["editable"] == "src" and saved["task"]["repository"] == str(repo)
        git(reopened.workspace, "commit", "-qm", "Change the working copy's base")
    with pytest.raises(ValueError, match="recorded base"), open_migration_run(directory):
        pytest.fail("Unexpected base accepted")
    assert (repo / "src/orders.py").read_text() == "raise RuntimeError('uncommitted user work')\n"


def test_legacy_migration_directory_is_preserved(tmp_path):
    trace = tmp_path / "trace.jsonl"
    trace.write_text("old evidence\n")
    with pytest.raises(ValueError, match="no initialized migration state"), open_migration_run(tmp_path):
        pytest.fail("Legacy trace treated as a reopenable working copy")
    assert list(tmp_path.iterdir()) == [trace] and trace.read_text() == "old evidence\n"


def test_journal_only_accepts_visible_current_changes_and_deduplicates(orders, tmp_path):
    task = make_task(task_args(orders[0], sys.executable, sys.executable))
    with open_migration_run(tmp_path / "run", task=task) as run:
        sources = run.create_workspace(task)
        name = "src/orders.py"
        path = sources.root / name
        before = path.read_bytes()
        version = sha256(before).hexdigest()
        editor = ApplySourceEditsTool(sources, {(name, version): {5}})
        events = []

        def install(*args):
            run.journal.install(3, *args, emit=lambda event, **data: events.append(event))

        editor.install = install
        edit = [{"start": 5, "end": 5, "replacement": "    note: Optional[str] = None"}]
        with pytest.raises(ValueError, match="Read the authorized"):
            editor.execute("test_orders.py", edit, "scope")
        SourceReadTool(sources, include_version=True).execute(name)
        for invalid in ([{"start": 4, "end": 4, "replacement": "x"}],
                        [{"start": 5, "end": 5, "replacement": "    note: Optional[str]"}]):
            assert not editor.execute(name, invalid, "check").startswith("Edited")
        path.write_bytes(before + b"# another version\n")
        assert not editor.execute(name, edit, "stale").startswith("Edited")
        assert run.journal.edits() == [] and events == []
        path.write_bytes(before)
        SourceReadTool(sources, include_version=True).execute(name)
        assert editor.execute(name, edit, "omit").startswith("Edited")
        after = path.read_bytes()
        args = {"file": name, "reason": "omit", "changes": edit}
        install(args, sources, path, before, after, path.stat().st_mode & 0o7777)
        with pytest.raises(NeedsReview, match="Conflicting arguments"):
            install(dict(args, reason="changed"), sources, path, before, after, path.stat().st_mode & 0o7777)
        assert len(run.journal.edits()) == 1 and events == ["edit_prepared", "edit_replaced", "edit_applied"]


def test_agent_tool_observes_only_current_checkout_and_applies_scoped_patch(orders, tmp_path):
    repo, patch = orders
    python = Path(sys.executable)
    command = ("-c", "from pathlib import Path; print(Path('src/orders.py').read_text())")
    task = make_task(task_args(repo, python, python, check=command))
    checkout = tmp_path / "checkout"
    sources = task.checkout(checkout)
    assert git(checkout, "rev-parse", "HEAD") == git(repo, "rev-parse", "submitted")
    assert git(checkout, "rev-parse", "HEAD") != git(repo, "rev-parse", "HEAD")
    tool = RepositoryChecks(task, checkout, baseline=pydantic.__version__.startswith("1."))
    assert tool.schema()["function"]["parameters"]["properties"] == {}
    assert " = None" not in json.loads(tool.execute())["output"]
    assert apply_candidate(sources, patch) == ["src/orders.py"]
    assert "Optional[str] = None" in json.loads(tool.execute())["output"]
    version = SourceReadTool(sources, include_version=True).execute("src/orders.py").splitlines()[0]
    edit = SourceEditTool(sources).execute("src/orders.py", " = None", ' = "new"', version)
    assert edit.startswith("Edited")
    assert ' = "new"' in json.loads(tool.execute())["output"]
    assert (repo / "src/orders.py").read_text() == "raise RuntimeError('uncommitted user work')\n"


def test_out_of_scope_candidate_never_reaches_working_tree(orders, tmp_path):
    repo, _ = orders
    test_file = repo / "test_orders.py"
    original = test_file.read_bytes()
    test_file.write_bytes(original + b"# outside scope\n")
    bad_patch = git(repo, "diff", "--", "test_orders.py")
    task = make_task(task_args(repo, sys.executable, sys.executable))
    tree = task.checkout(tmp_path / "isolated")
    with pytest.raises(ValueError, match="inside --editable"):
        apply_candidate(tree, bad_patch)
    assert (tree.root / "test_orders.py").read_bytes() == original
    assert not git(tree.root, "diff", "--cached")


def test_foreign_git_environment_cannot_redirect_checkout(orders, tmp_path, monkeypatch):
    repo, _ = orders
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    task = make_task(task_args(repo, sys.executable, sys.executable))
    sources = task.checkout(tmp_path / "copy")
    assert sources.allows(sources.root / "src/orders.py")
    assert not (other / "src").exists()


def test_timeout_preserves_the_commands_output(tmp_path):
    command = [sys.executable, "-c", "import time; print('check started', flush=True); time.sleep(30)"]
    result = _run_command(command, tmp_path, os.environ.copy(), timeout=1)
    assert result["status"] == "timeout"
    assert result["output"].strip() == "check started"


def test_late_failure_still_reaches_model_when_archive_only_retained_progress(orders, tmp_path):
    command = ("-c", "print('ready', flush=True); raise ValueError('late error')")
    task = make_task(task_args(orders[0], sys.executable, sys.executable, check=command))
    logs = CheckLogs(tmp_path / "logs", per_check_bytes=6)
    report, diagnostic = check_candidate(task, b"", baseline=pydantic.__version__.startswith("1."), logs=logs)
    ref = report["check_log"]
    assert ref["readable_lines"] == [1, 1] and ref["omitted_bytes"] > 0
    assert ref["diagnostic_lines"] == [] and ref["diagnostic_source"] == "report_tail"
    agent = DirectMigration(None, task.checkout(tmp_path / "work"), "2.0.2", task.goal, lambda *a, **k: None, logs=logs)
    agent.start_fault(diagnostic, ref)
    state = json.loads(agent.prompt()[-1]["content"])
    assert state["checks"].strip() == "ValueError: late error"
    assert logs.execute(ref["check_id"], 1, 1).partition("\n")[2] == "ready\n"


def test_cli_on_unregistered_repository(orders, tmp_path):
    cache = Path(__file__).resolve().parents[1] / ".tmp" / "geojson-pydantic"
    old = Path(os.environ.get("CORECODER_TEST_V1_PYTHON", cache / "v1/bin/python"))
    target = Path(os.environ.get("CORECODER_TEST_V2_PYTHON", cache / "v2/bin/python"))
    if not old.is_file() or not target.is_file():
        pytest.skip("Set CORECODER_TEST_V1_PYTHON and CORECODER_TEST_V2_PYTHON for the real two-environment check")
    repo, patch = orders
    status_before = git(repo, "status", "--porcelain")
    patch_file = tmp_path / "candidate.patch"
    patch_file.write_bytes(patch)

    def run(*options, check=("-m", "unittest", "-v", "test_orders")):
        proc = subprocess.run(
            [sys.executable, "-m", "corecoder", *task_args(repo, old, target, *options, check=check)],
            capture_output=True, text=True, check=False,
        )
        return proc.returncode, json.loads(proc.stdout)

    code, original = run()
    assert (code, original["status"]) == (1, "target_failed")
    assert original["base"] == git(repo, "rev-parse", "submitted").decode().strip()
    assert original["baseline"]["status"] == "passed"
    assert "test_note_can_be_omitted" in original["target"]["output"]
    assert "Field required" in original["target"]["output"]
    code, fixed = run("--patch", str(patch_file))
    assert (code, fixed["status"], fixed["changed_files"]) == (0, "checks_passed", ["src/orders.py"])
    code, stopped = run(check=("-m", "unittest", "discover", "-p", "absent_test_*.py"))
    assert (code, stopped["baseline"]["status"], stopped["target"]["status"]) == (2, "no_tests", "not_run")
    code, missing = run("--target-version", "2.9999")
    assert (code, missing["target"]["stage"], missing["target"]["status"]) == (2, "environment", "error")
    assert git(repo, "status", "--porcelain") == status_before
    assert not (repo / "created-by-test").exists()
