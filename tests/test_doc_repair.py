"""Regressions for the guided repair boundary and its archived evidence."""

import json
import subprocess
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest

from corecoder.llm import ToolCall
from corecoder.tools.base import Tool
from corecoder.tools.scoped_source import CheckoutSources, SourceEditTool, SourceReadTool


@pytest.fixture
def exercise(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "cases"))
    import trace_doc_repair

    return trace_doc_repair


def test_check_and_writes_in_one_model_reply_obey_the_single_repair_window(exercise, tmp_path):
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    source = tmp_path / "point.py"
    source.write_text("x = 1\n")
    subprocess.run(["git", "-C", tmp_path, "add", "point.py"], check=True)
    sources = CheckoutSources(tmp_path, ".")
    read = SourceReadTool(sources, include_version=True)
    editor = SourceEditTool(sources)
    read.execute("point.py")

    class Checks(Tool):
        name = "run_public_checks"
        description = "Observe the source at the instant this check runs."
        parameters: ClassVar[dict] = {"type": "object", "properties": {}}

        def execute(self):
            return source.read_text()

    journal = SimpleNamespace(emit=lambda *args, **kwargs: None)
    agent = exercise.RepairAgent(SimpleNamespace(calls=1), journal, editor, tools=[read, editor, Checks()])
    edit = ToolCall(
        "e1",
        editor.name,
        {
            "file_path": "point.py",
            "old_string": "x = 1",
            "new_string": "x = 2",
            "expected_version": sha256(source.read_bytes()).hexdigest(),
        },
    )
    assert "Edit unavailable" in agent._permit(edit)
    agent.edits_open = True
    result = agent._exec_tools_parallel([edit, ToolCall("check", "run_public_checks", {}), edit])
    assert result[0].startswith("Edited point.py") and result[1] == "x = 2\n" and "Edit unavailable" in result[2]
    assert source.read_text() == "x = 2\n" and editor.edits_applied == 1


def test_same_failed_import_count_does_not_prove_same_failure(exercise):
    public = {
        "status": "failed",
        "stage": "import",
        "tests_run": 0,
        "tests": {"point": {"status": "not_run"}},
        "detail": '  File "geojson_pydantic/a.py", line 6\nImportError: missing Alpha (<v2>/lib/a.py)',
    }
    independent = {
        **public,
        "detail": (
            '  File "<checkout>/geojson_pydantic/a.py", line 6\n'
            "ImportError: missing Alpha (<project>/.tmp/geojson-pydantic/v2/lib/a.py)"
        ),
    }
    assert exercise.check_outcome(public) == exercise.check_outcome(independent)
    for different in ("a.py", "line 6", "Alpha"):
        changed = {**independent, "detail": independent["detail"].replace(different, "other")}
        assert exercise.check_outcome(public) != exercise.check_outcome(changed)


def test_replay_requires_delivered_evidence_and_an_independently_verified_patch(exercise):
    directory = exercise.ARCHIVE
    events = [json.loads(line) for line in (directory / "trace.jsonl").read_text().splitlines()]
    summary = json.loads((directory / "summary.json").read_text())
    verdict = json.loads((directory / "verdict.json").read_text())
    patch = (directory / "candidate.patch").read_bytes()
    assert all(exercise.evidence(events, summary, verdict, patch).values())
    assert not all(exercise.evidence(events, summary, verdict, patch + b"\n").values())
    plan_call = next(e["call"] for e in events if e["event"] == "repair_plan")
    plan_request = next(e for e in events if e["event"] == "model_request" and e["call"] == plan_call)
    plan_request["tool_inputs"] = {}
    assert not all(exercise.evidence(events, summary, verdict, patch).values())
