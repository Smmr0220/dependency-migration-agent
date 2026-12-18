"""Offline checks of the registered continuation rules. These make no model requests."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest

from corecoder.llm import LLMResponse, ToolCall
from corecoder.tools.base import Tool


@pytest.fixture
def history(monkeypatch):
    cases = Path(__file__).resolve().parents[1] / "cases"
    monkeypatch.syspath_prepend(str(cases))
    from tests.replay.loop import MigrationLoop
    from tests.replay.repair import ARCHIVE, check_outcome

    events = [json.loads(line) for line in (ARCHIVE / "trace.jsonl").read_text().splitlines()]
    before, after = [json.loads(e["result"]) for e in events if e["event"] == "tool_result" and e["name"] == "run_public_checks"]
    return MigrationLoop(tuple(before["tests"]), check_outcome), before, after


def test_compare_only_completed_retests_and_the_actual_patch(history):
    loop, before, after = history
    assert loop.observe(before, "base") == "inspect"
    loop.begin("First step")
    assert loop.observe(after, "first-diff") == "replan"
    assert loop.observe(after, "first-diff") == "inspect"
    loop.begin("Another attempt")
    assert loop.observe(after, "second-diff") == "replan"
    loop.begin("Recheck the same candidate")
    assert loop.observe(after, "second-diff") == "stalled"
    assert loop.attempt == 3


def test_pass_requires_every_registered_check_to_run(history):
    loop, before, _ = history
    assert loop.observe({**before, "status": "passed"}, "base") == "check_error"


def test_same_conversation_gets_new_failure_and_controller_checks_early_text(history, tmp_path, monkeypatch):
    from tests.replay import loop as runner

    loop, before, after = history
    passed = {
        "status": "passed",
        "stage": "tests",
        "tests_run": len(loop.tests),
        "tests": {name: {"status": "passed"} for name in loop.tests},
    }
    observations = iter([before, after, passed])
    requests = []
    events = []
    responses = iter(
        [
            LLMResponse(tool_calls=[ToolCall("c1", "run_public_checks", {})]),
            LLMResponse(content="First plan."),
            LLMResponse(content="Ready to report."),
            LLMResponse(content="Second plan based on the current error."),
            LLMResponse(tool_calls=[ToolCall("c2", "run_public_checks", {})]),
        ]
    )

    class Checks(Tool):
        name = "run_public_checks"
        description = "Replay a registered observation."
        checkout = tmp_path
        parameters: ClassVar[dict] = {"type": "object", "properties": {}}

        def execute(self):
            return json.dumps(next(observations))

    class Model:
        limit = 20
        calls = 0

        def chat(self, messages, **kwargs):
            self.calls += 1
            requests.append(messages.copy())
            return next(responses)

    checks = Checks()
    journal = SimpleNamespace(emit=lambda event, **fields: events.append({"event": event, **fields}))
    monkeypatch.setattr(runner, "candidate_patch", lambda checkout: b"test-patch")
    agent = runner.MigrationAgent(Model(), journal, checks=checks, loop=loop, tools=[checks])
    assert agent.migrate("same user task") == "public_passed"
    assert [e["decision"] for e in events if e["event"] == "check_decision"] == ["inspect", "replan", "public_passed"]
    assert [e["attempt"] for e in events if e["event"] == "repair_plan"] == [1, 2]
    assert [e["event"] for e in events].count("controller_check") == 1
    assert any("ErrorWrapper" in m.get("content", "") for m in requests[3] if m["role"] == "user")
    assert requests[-1][1]["content"] == "same user task"
