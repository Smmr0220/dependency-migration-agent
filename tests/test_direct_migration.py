"""Exercise the decision with recorded 4.5 observations and independently authored model choices."""

import io
import json
import subprocess
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest

from corecoder.llm import LLMResponse, ToolCall
from corecoder.migration.agent import EDIT, MORE, DirectMigration, FaultEvidence
from corecoder.migration.context import RequestBudget, prepare_request
from corecoder.tools.read_check_log import CheckLogs
from corecoder.tools.scoped_source import CheckoutSources


def test_recorded_tools_make_the_next_request_a_decision():
    trace = Path(__file__).resolve().parents[1] / "cases/geojson-pydantic/migration-run/trace.jsonl"
    calls, stages = {}, {}
    evidence = None
    for line in trace.read_text().splitlines():
        event = json.loads(line)
        turn = event.get("call", 0)
        if turn > 6:
            break
        if event["event"] == "model_request":
            stages[turn] = evidence.stage if evidence else "investigate"
        if event["event"] == "tool_start":
            calls[event["tool_id"]] = event["arguments"]
        if event["event"] != "tool_result":
            continue
        if event["name"] == "run_public_checks":
            if not evidence:
                evidence = FaultEvidence(json.loads(event["result"])["detail"], ["geojson_pydantic/features.py"])
        elif evidence:
            evidence.observe(event["name"], calls[event["tool_id"]], event["result"])
    assert stages == {1: "investigate", 2: "investigate", 3: "investigate", 4: "investigate", 5: "investigate", 6: "decide"}


def test_later_reads_cannot_evict_the_failure_line_or_first_document_hit():
    evidence = FaultEvidence('File "fault.py", line 3', ["fault.py", "other.py"])
    evidence.observe("read_file", {"file_path": "fault.py"}, "version: abc\n3\tbroken()")
    evidence.observe("search_migration_docs", {"query": ["broken"]}, '{"sections":[{"excerpt":"migration","excerpt_offset":0}]}')
    for offset in (1, 50, 100, 150):
        evidence.observe("read_file", {"file_path": "other.py", "offset": offset}, f"version: new\n{offset}\t" + "x" * 6500)
    state = {"checks": "ValueError: number", "prior_edits": [], "source_files": [], "feedback": ""}
    request = prepare_request({"role": "system", "content": "test"}, state, evidence, [],
                              RequestBudget(5000, 1000))
    state = json.loads(request.messages[-1]["content"])
    assert any("3\tbroken()" in v["result"] for v in state["observations"])
    assert any('"migration"' in v["result"] for v in state["observations"])
    assert request.audit["input_tokens"] <= request.audit["input_limit"] and state["reread"]


def receive_turn(agent):
    # Record a genuine dispatch before exercising the editor with a scripted choice.
    agent.llm = Mock()
    agent.llm.chat.return_value = LLMResponse()
    agent.step(1)


@pytest.mark.parametrize(("name", "host", "output", "options"), [
    ("qwen38-flash-next", "127.0.0.1", 3072, {"thinking_token_budget": 2048}),
    ("qwen38-flash-next", "localhost", 1536, {"thinking_token_budget": 1024}),
    ("qwen38-flash-next", "api.example.invalid", 3072, {}),
    ("different-model", "127.0.0.1", 3072, {}),
])
def test_truncated_decision_refocuses_until_recheck_and_honors_an_explicit_reread(tmp_path, name, host, output, options):
    path = tmp_path / "fault.py"
    path.write_text("".join(f"value_{i} = {i}\n" for i in range(1, 61)))
    (tmp_path / "other.py").write_text("unrelated = 1\n")
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    subprocess.run(["git", "-C", tmp_path, "add", "."], check=True)
    diagnostic = 'File "fault.py", line 8\nValueError: obsolete API'
    model = Mock()
    model.model = name
    model.client.base_url.host = host

    def fresh_agent():
        agent = DirectMigration(model, CheckoutSources(tmp_path, "."), "2.0.2", "upgrade",
                                lambda *a, **kw: None, budget=RequestBudget(output=output))
        agent.start_fault(diagnostic)
        return agent

    agent = fresh_agent()
    model.chat.return_value = LLMResponse(tool_calls=[
        ToolCall("f", "read_file", {"file_path": "fault.py", "reason": "read the failure"}),
        ToolCall("o", "read_file", {"file_path": "other.py", "reason": "check other callers"}),
        ToolCall("d", "search_migration_docs", {"query": ["UnknownAPI"], "reason": "check the manual"}),
    ])
    assert not agent.step(1)
    assert model.chat.call_args.kwargs == options
    before = agent.prepare()
    model.chat.return_value = LLMResponse(completion_tokens=3072)  # Usage alone cannot diagnose truncation.
    assert not agent.step(2) and agent.prepare().audit["detail"] == "full"
    model.chat.return_value = LLMResponse(finish_reason="length", completion_tokens=3072)
    assert not agent.step(3)

    saved = json.loads(json.dumps(agent.save_observations()))
    recovered = fresh_agent()
    recovered.restore_observations(saved)
    compact = recovered.prepare()
    key = ("fault.py", sha256(path.read_bytes()).hexdigest())
    assert recovered.idle == 2 and compact.audit["detail"] == "focused"
    assert recovered.generation_options == options
    assert compact.audit["input_tokens"] < before.audit["input_tokens"]
    assert 8 in compact.visible[key] and 38 not in compact.visible[key]
    assert all(file != "other.py" for file, version in compact.visible)

    model.chat.return_value = LLMResponse(tool_calls=[ToolCall("more", MORE, {
        "tool": "read_file", "file_path": "fault.py", "offset": 30, "limit": 15, "reason": "recover the full affected block",
    })])
    assert not recovered.step(4) and recovered.idle == 0
    assert model.chat.call_args.kwargs == options
    assert set(range(30, 45)) <= recovered.prepare().visible[key]
    model.chat.return_value = LLMResponse(tool_calls=[ToolCall("fix", EDIT, {
        "file_path": "fault.py", "changes": [{"start": 38, "end": 38, "replacement": "value_38 = 0"}], "reason": "fix the caller",
    })])
    assert recovered.step(5) and path.read_text().splitlines()[37] == "value_38 = 0"
    assert model.chat.call_args.kwargs == options
    recovered.start_fault('File "other.py", line 1\nTypeError: downstream')
    assert recovered.prepare().audit["detail"] == "full"


def test_decision_can_request_more_evidence_then_apply_only_seen_current_lines(tmp_path):
    path = tmp_path / "example.py"
    path.write_bytes(b"one = 1\r\ntwo = 2\nthree = 3\r\n")
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    subprocess.run(["git", "-C", tmp_path, "add", "example.py"], check=True)
    agent = DirectMigration(None, CheckoutSources(tmp_path, "example.py"), "2.0.2", "example", lambda *a, **kw: None)
    agent.start_fault('File "example.py", line 1\nValueError: number')

    def act(action, **args):
        return agent.act(ToolCall("mock", action, dict(args, reason="check the failing field")))

    assert act("read_file", file_path="example.py", offset=1, limit=1) == (False, True)
    assert agent.evidence.stage == "investigate"
    assert act("search_migration_docs", query=["nonexistentxyz"]) == (False, True)
    assert agent.evidence.stage == "decide"
    receive_turn(agent)
    changes = [{"start": 1, "end": 1, "replacement": "one = 10"}, {"start": 3, "end": 3, "replacement": "three = 30"}]
    with pytest.raises(ValueError, match="visible"):
        act(EDIT, file_path="example.py", changes=changes)
    assert path.read_text().startswith("one = 1\n")
    assert act(MORE, tool="read_file", file_path="example.py", offset=3, limit=1) == (False, True)
    with pytest.raises(ValueError, match="visible"):
        act(EDIT, file_path="example.py", changes=changes)
    receive_turn(agent)
    assert act(EDIT, file_path="example.py", changes=changes) == (True, True)
    assert path.read_bytes() == b"one = 10\r\ntwo = 2\nthree = 30\r\n"
    agent.start_fault('File "example.py", line 3\nValueError: downstream')
    assert agent.evidence.stage == "investigate"
    act("read_file", file_path="example.py", offset=1, limit=3)
    act("search_migration_docs", query=["nonexistentxyz"])
    receive_turn(agent)
    path.write_text("locally changed\n")
    with pytest.raises(ValueError, match="changed since"):
        act(EDIT, file_path="example.py", changes=[{"start": 1, "end": 1, "replacement": "one = 99"}])
    assert path.read_text() == "locally changed\n"


def test_decision_can_retrieve_an_older_checks_original_lines(tmp_path):
    path = tmp_path / "example.py"
    path.write_text("value = 1\n")
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    subprocess.run(["git", "-C", tmp_path, "add", "example.py"], check=True)
    logs = CheckLogs(tmp_path / "logs")
    agent = DirectMigration(None, CheckoutSources(tmp_path, "example.py"), "2.0.2", "example", lambda *a, **k: None, logs=logs)

    def new_check(patch, text):
        data = text.encode()
        ref = logs.capture(io.BytesIO(data), len(data), patch_sha256=sha256(patch).hexdigest(), environment="target")
        agent.start_fault(text, ref)
        return ref

    def act(name, **args):
        return agent.act(ToolCall("scripted", name, dict(args, reason="inspect the reported problem")))

    old = new_check(b"", "ValueError: original\r\n")
    act("read_file", file_path="example.py")
    act("search_migration_docs", query=["missingxyz"])
    receive_turn(agent)
    act(EDIT, file_path="example.py", changes=[{"start": 1, "end": 1, "replacement": "value = 2"}])
    current = new_check(b"new patch", "ValueError: new failure\n")
    act("read_file", file_path="example.py")
    act("search_migration_docs", query=["missingxyz"])
    more = agent.schemas()[1]["function"]["parameters"]["properties"]
    assert "read_check_log" in more["tool"]["enum"] and "check_id" in more
    act(MORE, tool="read_check_log", check_id=old["check_id"], start_line=1, end_line=1)
    state = json.loads(agent.prompt()[-1]["content"])
    assert state["check_log"] == current and state["checks"].strip() == "ValueError: new failure"
    assert state["prior_edits"][-1]["from_check"] == {"check_id": old["check_id"], "patch_sha256": old["patch_sha256"]}
    assert state["prior_edits"][-1]["recheck"] == {"status": "failed", "check_id": current["check_id"],
                                                  "patch_sha256": current["patch_sha256"]}
    view, = [item["result"] for item in state["observations"] if item["tool"] == "read_check_log"]
    header, _, body = view.partition("\n")
    assert old["patch_sha256"] in header and body == "ValueError: original\r\n"


def test_a_denied_read_preserves_the_last_page_and_allows_the_next_proposed_lookup(tmp_path):
    (tmp_path / "fault.py").write_text("value = 1\n")
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    subprocess.run(["git", "-C", tmp_path, "add", "fault.py"], check=True)
    llm = Mock()
    agent = DirectMigration(llm, CheckoutSources(tmp_path, "fault.py"), "2.0.2", "upgrade",
                            lambda *a, **kw: None, budget=RequestBudget())
    agent.start_fault('File "fault.py", line 1\nValueError: obsolete')
    agent.act(ToolCall("initial", "read_file", {"file_path": "fault.py", "reason": "locate the error"}))
    agent.act(ToolCall("docs", "search_migration_docs", {"query": ["UnknownAPI"], "reason": "check the manual"}))
    read = ToolCall("source", MORE, {"tool": "read_file", "file_path": "fault.py", "limit": 1, "reason": "see the source"})
    denied = ToolCall("denied", MORE, {"tool": "read_file", "file_path": "../tests.py", "reason": "read external checks"})
    agent.act(read)
    page = agent.evidence.requested_key
    llm.chat.return_value = LLMResponse(tool_calls=[denied])
    assert not agent.step(1) and agent.idle == 1 and "Read denied" in agent.feedback
    assert agent.evidence.requested_key == page

    alternative = ToolCall("manual", MORE, {"tool": "search_migration_docs", "query": ["GenericModel"], "reason": "check removal"})
    llm.chat.return_value = LLMResponse(tool_calls=[denied, alternative])
    assert not agent.step(2) and agent.idle == 0
    assert agent.evidence.requested_key[0] == "search_migration_docs" and "Read denied" in agent.feedback


@pytest.fixture
def decision(tmp_path):
    (tmp_path / "fault.py").write_text("value = 1\n")
    (tmp_path / "helper.py").write_text("".join(f"item_{i} = {i}\n" for i in range(1, 51)))
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    subprocess.run(["git", "-C", tmp_path, "add", "fault.py", "helper.py"], check=True)
    events = []
    agent = DirectMigration(Mock(), CheckoutSources(tmp_path, "."), "2.0.2", "upgrade",
                            lambda event, **data: events.append((event, data)), budget=RequestBudget())
    agent.start_fault('File "fault.py", line 1\nValueError: obsolete API')
    agent.act(ToolCall("initial-file", "read_file", {"file_path": "fault.py", "reason": "locate error"}))
    agent.act(ToolCall("initial-guide", "search_migration_docs", {"query": ["GenericModel"], "reason": "check old API"}))
    agent.focused = True
    events.clear()
    return agent, events


def lookup(tool, **args):
    return ToolCall(tool, MORE, dict(tool=tool, reason="verify the missing source or API", **args))


@pytest.mark.parametrize("docs_first", [False, True])
def test_both_explicit_lookups_reach_the_next_request_and_survive_restart(decision, docs_first):
    agent, events = decision
    source = lookup("read_file", file_path="helper.py", offset=11, limit=25)
    docs = lookup("search_migration_docs", query=["no-such-method-for-this-test"])
    pair = [docs, source] if docs_first else [source, docs]
    agent.llm.chat.return_value = LLMResponse(tool_calls=pair)
    assert not agent.step(1)
    results = [data for event, data in events if event == "tool_result"]
    assert [r["tool"] for r in results] == [c.id for c in pair]
    request = agent.prepare()
    for r in results:
        key = (r["tool"], json.dumps(r["args"], sort_keys=True))
        assert request.observations[key] == r["result"]
    assert next(rows for (path, _), rows in request.visible.items() if path == "helper.py") == set(range(11, 36))
    assert json.loads(next(r["result"] for r in results if r["tool"] == docs.id))["sections"] == []
    # Repeating both fully delivered results does not count as discovering new evidence.
    assert not agent.step(2) and agent.idle == 1

    saved = json.loads(json.dumps(agent.save_observations()))
    agent = DirectMigration(agent.llm, CheckoutSources(agent.sources.root, "."), agent.version, agent.goal,
                            agent.emit, budget=RequestBudget())
    agent.start_fault('File "fault.py", line 1\nValueError: obsolete API')
    agent.restore_observations(saved)
    assert agent.prepare().observations == request.observations
    (agent.sources.root / "helper.py").write_text("external_change = True\n")
    agent.start_fault('File "fault.py", line 1\nValueError: obsolete API')
    agent.restore_observations(saved)
    refreshed = agent.prepare()
    assert [k[0] for k in agent.evidence.requested_keys] == [docs.id]
    assert all(path != "helper.py" for path, _ in refreshed.visible)
    agent.llm.chat.return_value = LLMResponse(tool_calls=[lookup("grep", pattern="external_change")])
    assert not agent.step(3) and [k[0] for k in agent.evidence.requested_keys] == ["grep"]


@pytest.mark.parametrize("edit_first", [False, True])
def test_an_edit_sharing_a_reply_with_a_read_must_be_submitted_separately(decision, edit_first):
    agent, events = decision
    file = agent.sources.root / "fault.py"
    edit = ToolCall("edit", EDIT, {"file_path": "fault.py", "changes": [{"start": 1, "end": 1, "replacement": "value = 2"}],
                                   "reason": "repair the visible failing line"})
    read = lookup("read_file", file_path="helper.py", limit=1)
    agent.llm.chat.return_value = LLMResponse(tool_calls=[edit, read] if edit_first else [read, edit])
    assert not agent.step(1) and file.read_text() == "value = 1\n"
    assert [data["tool"] for event, data in events if event == "tool_result"] == ["read_file"]
    assert "单独提交" in agent.feedback
    agent.llm.chat.return_value = LLMResponse(tool_calls=[edit])
    assert agent.step(2) and file.read_text() == "value = 2\n"


def test_denied_or_invalid_lookup_does_not_consume_a_slot_and_extra_requests_are_refused(decision):
    agent, events = decision
    calls = [
        lookup("read_file", file_path="../out-of-scope.py"), lookup("search_migration_docs", query=[]),
        lookup("search_migration_docs", query=["unknown-abc"]), lookup("search_migration_docs", query=["validator"]),
        lookup("read_file", file_path="helper.py"), lookup("grep", pattern="value"),
    ]
    agent.llm.chat.return_value = LLMResponse(tool_calls=calls)
    assert not agent.step(1)
    results = [data for event, data in events if event == "tool_result"]
    assert [r["tool"] for r in results] == ["read_file", "search_migration_docs", "search_migration_docs", "read_file"]
    assert "Read denied" in results[0]["result"] and "non-empty" in results[1]["result"]
    assert results[2]["args"] == {"query": ["unknown-abc"]} and results[3]["args"]["file_path"] == "helper.py"
    assert len([e for e, _ in events if e == "action_refused"]) == 4
    assert [k[0] for k in agent.evidence.requested_keys] == ["search_migration_docs", "read_file"]


def test_tight_budget_keeps_the_pair_and_exposes_only_the_actual_source_excerpt(decision):
    agent, _ = decision
    agent.llm.chat.return_value = LLMResponse(tool_calls=[
        lookup("read_file", file_path="helper.py", limit=50), lookup("search_migration_docs", query=["MissingForThisTest"]),
    ])
    assert not agent.step(1)

    def count(messages, tools):
        # Make the complete helper page exceed the budget, while its excerpt fits.
        state = json.loads(messages[-1]["content"])
        full = any("item_50 = 50" in row["result"] for row in state["observations"])
        return (16000 if full else 4000), 16384

    agent.budget = RequestBudget(tokenize=count, method="test")
    short = agent.prepare()
    assert short.audit["detail"] == "excerpt" and short.audit["input_tokens"] <= short.audit["input_limit"]
    assert all(key in short.observations for key in agent.evidence.requested_keys)
    visible = next(rows for (path, _), rows in short.visible.items() if path == "helper.py")
    assert 1 in visible and 50 not in visible
    agent.llm.chat.return_value = LLMResponse(tool_calls=[ToolCall("blind-edit", EDIT, {
        "file_path": "helper.py", "reason": "edit a clipped line", "changes": [{"start": 50, "end": 50, "replacement": "x = 0"}],
    })])
    assert not agent.step(2) and "visible" in agent.feedback


def test_restore_of_a_rejected_log_style_source_read_keeps_the_other_lookup(decision):
    # Qwen used the log tool's line fields for read_file in the live GeoJSON continuation.
    agent, _ = decision
    invalid = lookup("read_file", file_path="helper.py", start_line=294, end_line=340)
    docs = lookup("search_migration_docs", query=["GenericModel"])
    agent.llm.chat.return_value = LLMResponse(tool_calls=[invalid, docs])
    assert not agent.step(1) and "unexpected keyword" in agent.feedback
    saved = json.loads(json.dumps(agent.save_observations()))
    restored = DirectMigration(None, CheckoutSources(agent.sources.root, "."), agent.version, agent.goal,
                               agent.emit, budget=RequestBudget())
    restored.start_fault('File "fault.py", line 1\nValueError: obsolete API')
    restored.restore_observations(saved)
    request = restored.prepare()
    assert request.observations == agent.prepare().observations
    assert not restored.evidence.needs_read and restored.evidence.views == agent.evidence.views
    assert [k[0] for k in restored.evidence.requested_keys] == ["search_migration_docs"]
    assert all(path != "helper.py" for path, _ in request.visible)


def test_requested_source_page_can_include_the_call_site_after_line_100(decision):
    agent, _ = decision
    path = agent.sources.root / "helper.py"
    path.write_text("".join(f"item_{n} = {n}\n" for n in range(1, 341)))
    agent.act(lookup("read_file", file_path="helper.py", offset=100, limit=241))
    turn = agent.prepare()
    lines = next(rows for (file, _), rows in turn.visible.items() if file == "helper.py")
    assert {100, 301, 340} <= lines
    assert turn.audit["input_tokens"] <= turn.audit["input_limit"]


def test_misdirected_grep_does_not_count_as_new_evidence(decision):
    agent, _ = decision
    initial = agent.evidence.views.copy()
    agent.llm.chat.return_value = LLMResponse(tool_calls=[lookup("grep", pattern="obsolete", file_path="helper.py")])
    assert not agent.step(1)
    assert agent.idle == 1 and agent.evidence.views == initial
    assert "grep accepts: pattern" in agent.feedback and "search_migration_docs" in agent.feedback
