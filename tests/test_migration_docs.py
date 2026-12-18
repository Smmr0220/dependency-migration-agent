"""Regressions for versioned document retrieval and its development evaluations."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest

from corecoder.migration import docs


@pytest.fixture
def exercise(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "cases"))
    import retrieve_rule

    return retrieve_rule


def test_real_replay_cites_the_original_rule(exercise):
    report = exercise.replay()
    assert report["query_terms"] == ["pydantic.generics", "GenericModel"]
    assert report["target_version"] == "2.0.2"
    assert report["expected_rank"] == 1 and len(report["results"]) == 1
    hit = report["results"][0]
    assert hit["chunk_id"] == "pydantic/2.0.2/migration:L111"
    assert (hit["first_line"], hit["last_line"]) == (111, 126)
    lines = docs.GUIDE_PATH.read_text(encoding="utf-8").splitlines()
    assert lines[110].endswith(hit["title"])
    assert hit["text"] == "\n".join(lines[111:126]).strip("\n")
    assert hit["source_url"] == f"{docs.GUIDE_URL}#L111-L126"


def test_search_terms_come_from_the_first_public_result(exercise, tmp_path):
    def tool_result(symbol):
        error = f"ImportError: cannot import name '{symbol}' from 'example.models' (models.py)"
        payload = {"status": "failed", "stage": "import", "detail": error}
        return json.dumps({"event": "tool_result", "name": "run_public_checks", "result": json.dumps(payload)})

    trace = tmp_path / "trace.jsonl"
    trace.write_text('{"event":"session"}\n' + tool_result("FirstName") + "\n" + tool_result("LaterName"), encoding="utf-8")
    line, _, terms = exercise.first_import_error(trace)
    assert line == 2 and terms == ["example.models", "FirstName"]


def test_markdown_headings_inside_code_are_kept_with_their_section():
    lines = ["## Parent", "### Example", "```python", "# example comment", "```", "", "### Next", "Text"]
    assert list(docs.markdown_sections("\n".join(lines))) == [
        ("Example", "```python\n# example comment\n```", 2, 5),
        ("Next", "Text", 7, 8),
    ]


def test_index_rejects_changed_source(tmp_path, monkeypatch):
    changed = tmp_path / "migration.md"
    changed.write_bytes(docs.GUIDE_PATH.read_bytes() + b"\n")
    monkeypatch.setattr(docs, "GUIDE_PATH", changed)
    with closing(sqlite3.connect(":memory:")) as db, pytest.raises(ValueError, match="does not match the pinned"):
        docs.index_guide(db)


def test_ranking_limits_and_version_filter_when_multiple_sections_match():
    # The real query has just one match. Give the ranker several controlled candidates.
    with closing(sqlite3.connect(":memory:")) as db:
        docs.index_guide(db)
        rows = [
            ("probe", "other " * 20, 1001, 1001, docs.GUIDE_VERSION),
            ("probe", "more " * 20, 1002, 1002, docs.GUIDE_VERSION),
            ("probe", "text " * 20, 1003, 1003, docs.GUIDE_VERSION),
            ("probe", "probe " * 20, 1004, 1004, docs.GUIDE_VERSION),
            ("probe", "probe " * 20, 1005, 1005, "different"),
        ]
        db.executemany("INSERT INTO sections(title, body, first_line, last_line, version) VALUES (?, ?, ?, ?, ?)", rows)
        hits = docs.search_sections(db, docs.GUIDE_VERSION, ["probe"])
    assert [hit["first_line"] for hit in hits] == [1004, 1001, 1002]


def test_evaluation_counts_new_hits_separately_from_boundaries_and_replays(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "cases"))
    from evaluate_retrieval import grade, summarize

    def hit(rank, chunk):
        return {"rank": rank, "chunk_id": chunk, "title": chunk, "source_url": f"#{chunk}"}

    distractor = hit(1, "other")
    ranked = [distractor, hit(2, "another"), hit(3, "gold")]
    observed = [
        ("answerable", ["gold"], ranked),  # correct chapter is third
        ("answerable", ["gold"], [distractor]),  # nonempty but misses the answer
        ("partial", ["gold"], ranked),
        ("no_rule", [], [distractor]),
        ("missing_version", [], [distractor]),  # simulate a version leak
        ("regression", ["gold"], ranked),
    ]
    rows = [grade({"kind": kind, "expected_chunks": expected}, hits) for kind, expected, hits in observed]
    assert [row["expected_rank"] for row in rows] == [3, None, 3, None, None, 3]
    assert [row["outcome"] for row in rows] == ["hit", "miss", "partial_hit", "unrelated_candidates", "wrong_version", "hit"]
    assert summarize(rows) == {
        "new_answerable_hit_at_3": {"count": 1, "total": 2},
        "partial_evidence_found": {"count": 1, "total": 1},
        "no_rule_with_unrelated_candidates": {"count": 1, "total": 1},
        "missing_version_with_leaked_candidates": {"count": 1, "total": 1},
        "old_regression_hit_at_3": {"count": 1, "total": 1},
    }


def test_eval_passes_only_registered_terms_and_version_and_keeps_empty_results(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "cases"))
    import evaluate_retrieval

    calls = []

    def return_empty(db, version, terms):
        calls.append((version, terms))
        return []

    monkeypatch.setattr(docs, "search_sections", return_empty)
    report = evaluate_retrieval.evaluate()
    questions = json.loads(evaluate_retrieval.QUERY_SET.read_text(encoding="utf-8"))["queries"]
    assert calls == [(q["version"], q["terms"]) for q in questions]
    assert [row["id"] for row in report["queries"]] == [q["id"] for q in questions]
    assert [row["outcome"] for row in report["queries"]] == ["miss", "miss", "miss", "partial_miss", "empty", "empty", "miss"]
    assert report["summary"]["new_answerable_hit_at_3"] == {"count": 0, "total": 3}


def test_model_can_search_only_the_bound_version_and_parallel_calls_are_independent():
    from corecoder.agent import Agent
    from corecoder.llm import ToolCall
    from corecoder.permissions import Permission
    from corecoder.tools.search_migration_docs import SearchMigrationDocs

    tool = SearchMigrationDocs("2.0.2")
    agent = Agent(None, tools=[tool], permission=Permission())
    agent.plan_mode = True
    params = tool.schema()["function"]["parameters"]
    assert set(params["properties"]) == {"query"} and params["additionalProperties"] is False
    search = ToolCall("found", tool.name, {"query": ["pydantic.generics", "GenericModel"]})
    miss = ToolCall("empty", tool.name, {"query": ["WKT"]})
    found, empty = map(json.loads, agent._exec_tools_parallel([search, miss], on_tool=None))
    assert found["target_version"] == "2.0.2"
    assert found["sections"][0]["source_url"] == f"{docs.GUIDE_URL}#L111-L126"
    assert "BaseModel, Generic[T]" in found["sections"][0]["text"]
    assert empty == {"target_version": "2.0.2", "sections": []}
    assert json.loads(SearchMigrationDocs("2.1.0").execute(["GenericModel"])) == {"target_version": "2.1.0", "sections": []}
    override = ToolCall("override", tool.name, {"query": ["GenericModel"], "target_version": "2.1.0"})
    assert "bad arguments" in agent._exec_tool(override)
    for invalid in ("GenericModel", [], [" "], ["GenericModel", None]):
        assert "non-empty list" in agent._exec_tool(ToolCall("bad", tool.name, {"query": invalid}))


def test_lookup_replay_requires_the_model_to_receive_each_full_result_and_the_run_to_finish(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "cases"))
    from trace_doc_lookup import review

    def request(turn, **seen):
        hashes = {name: sha256(content.encode()).hexdigest() for name, content in seen.items()}
        return {"event": "model_request", "call": turn, "purpose": "agent", "tool_inputs": hashes}

    def asks(turn, name, identifier, args):
        call = {"id": identifier, "function": {"name": name, "arguments": json.dumps(args)}}
        return {"event": "model_response", "call": turn, "message": {"role": "assistant", "tool_calls": [call]}}

    failure = json.dumps({"status": "failed", "stage": "import", "tests_run": 0, "detail": "ImportError: missing API"})
    empty = json.dumps({"target_version": "2.0.2", "sections": []})
    events = [
        {"event": "session", "target_version": "2.0.2"},
        request(1),
        asks(1, "run_public_checks", "check", {}),
        {"event": "tool_result", "call": 1, "tool_id": "check", "name": "run_public_checks", "result": failure},
        request(2, check=failure),
        asks(2, "search_migration_docs", "lookup", {"query": ["unknown"]}),
        {"event": "tool_result", "call": 2, "tool_id": "lookup", "name": "search_migration_docs", "result": empty},
        request(3, check=failure, lookup=empty),
        {"event": "model_response", "call": 3, "message": {"role": "assistant", "content": "还缺迁移依据。"}},
        {"event": "worker_stop", "reason": "model_final"},
        {"event": "supervisor_stop", "reason": "exited", "worker_exit": 0, "git_status": "", "partial_log_bytes": 0},
    ]
    assert review(events)  # Even an empty result can be delivered correctly.
    assert not review([*events[:4], request(2), *events[5:]])  # Query without seeing the failure.
    assert not review([*events[:7], request(3, lookup="abbreviated"), *events[8:]])  # A changed response.
    assert not review([*events[:5], asks(2, "grep", "different", {}), *events[6:]])  # No matching model call.
    assert not review(events[:-1])  # Worker ended but the supervisor never confirmed the final checkout.


def test_lookup_cli_replays_the_teaching_view_and_preserves_the_trace(tmp_path):
    cases = Path(__file__).resolve().parents[1] / "cases"
    command = [sys.executable, str(cases / "trace_doc_lookup.py")]
    archive = (cases / "geojson-pydantic/phase4-doc-lookup.jsonl").read_bytes()
    trace = tmp_path / "lookup.jsonl"

    trace.write_bytes(archive)
    replay = subprocess.run([*command, "--replay", str(trace)], capture_output=True, check=True)
    output = replay.stdout.decode("utf-8")
    assert output.startswith("Qwen → run_public_checks {}\n")
    assert "文档工具 → 2.0.2，返回 1 段" in output
    events = [json.loads(line) for line in archive.splitlines()]
    final = next(e["message"] for e in reversed(events) if e["event"] == "model_response")
    assert final["content"] in output and output.rstrip().endswith("已核对")
    assert replay.stderr == b"" and trace.read_bytes() == archive
    review = subprocess.run([*command, "--review", str(trace)], capture_output=True, check=True)
    assert review.stdout == replay.stdout

    # A readable replay still reports an incomplete run through its exit code.
    trace.write_bytes(b"".join(archive.splitlines(keepends=True)[:-1]))
    incomplete = subprocess.run([*command, "--replay", str(trace)], capture_output=True, check=False)
    assert incomplete.returncode == 1
