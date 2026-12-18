import json
import os
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest

from corecoder.llm import LLMResponse, ToolCall
from corecoder.migration.agent import EDIT, MORE, DirectMigration
from corecoder.migration.context import InputBudgetExceeded, RequestBudget
from corecoder.tools.scoped_source import CheckoutSources

FAULT = "pkg/feature.py"
NEIGHBOR = "pkg/nested/feature.py"
ORIGINAL = b"first = 1\nmiddle = 2\nthird = 3\nlast = 4\n"


@pytest.fixture
def agent(tmp_path):
    (tmp_path / NEIGHBOR).parent.mkdir(parents=True)
    (tmp_path / FAULT).write_bytes(ORIGINAL)
    (tmp_path / NEIGHBOR).write_text("neighbor = 10\n")
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    subprocess.run(["git", "-C", tmp_path, "add", "pkg"], check=True)
    migration = DirectMigration(None, CheckoutSources(tmp_path, "pkg"), "2.0.2", "升级依赖", lambda *a, **k: None)
    migration.start_fault(f'File "{FAULT}", line 1\nValueError: failure')
    return migration


def fetch(agent, name, **args):
    if agent.evidence.stage == "decide":
        args["tool"] = name
        name = MORE
    return agent.act(ToolCall("inspect", name, dict(args, reason="核对原文")))


def current_state(agent):
    return json.loads(agent.prepare().messages[-1]["content"])


def test_unseen_change_expires_all_windows_and_search_even_with_same_size_and_mtime(agent):
    file = agent.sources.root / FAULT
    fetch(agent, "read_file", file_path=FAULT, limit=1)
    fetch(agent, "read_file", file_path=NEIGHBOR, limit=1)
    fetch(agent, "search_migration_docs", query=["GenericModel"])
    fetch(agent, "grep", pattern="last = 4")
    fetch(agent, "read_file", file_path=FAULT, offset=2, limit=1)
    assert current_state(agent)["stage"] == "decide"
    stat = file.stat()
    file.write_bytes(ORIGINAL.replace(b"last = 4", b"last = 9"))
    os.utime(file, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    agent.sources.current_version = Mock(wraps=agent.sources.current_version)
    state = current_state(agent)
    assert sorted(c.args[0] for c in agent.sources.current_version.call_args_list) == sorted([FAULT, NEIGHBOR])
    assert state["stage"] == "investigate" and list(state["source_refresh"]) == [FAULT]
    assert state["fault_source"] is None and state["last_check_source"] == [FAULT, 1]
    observations = state["observations"]
    assert [v["arguments"]["file_path"] for v in observations if v["tool"] == "read_file"] == [NEIGHBOR]
    assert not any(v["tool"] == "grep" for v in observations)
    assert not state.get("reread") and agent.evidence.requested_key is None and file not in agent.sources.read_versions
    # An empty read or reading a same-named file in another directory cannot unlock the edit.
    fetch(agent, "read_file", file_path=FAULT, offset=99, limit=1)
    fetch(agent, "read_file", file_path=NEIGHBOR)
    assert current_state(agent)["stage"] == "investigate"
    fetch(agent, "read_file", file_path=FAULT, offset=3, limit=1)
    request = agent.prepare()
    assert "source_refresh" not in json.loads(request.messages[-1]["content"])
    assert request.tools[0]["function"]["name"] == EDIT
    assert request.visible[(FAULT, sha256(file.read_bytes()).hexdigest())] == {3}


@pytest.mark.parametrize("mode", ["removed", "symlink", "unreadable"])
def test_unavailable_file_shows_reason_and_requires_a_real_reread(agent, tmp_path, monkeypatch, mode):
    file = tmp_path / FAULT
    fetch(agent, "read_file", file_path=FAULT)
    fetch(agent, "search_migration_docs", query=["GenericModel"])
    with monkeypatch.context() as change:
        if mode == "unreadable":
            original_open = Path.open

            def guarded_open(path, *args, **kwargs):
                if path == file:
                    raise PermissionError("test file is unreadable")
                return original_open(path, *args, **kwargs)

            change.setattr(Path, "open", guarded_open)
        else:
            file.unlink()
            if mode == "symlink":
                file.symlink_to(tmp_path / NEIGHBOR)
        state = current_state(agent)
        assert "无法" in state["source_refresh"][FAULT] and file not in agent.sources.read_versions
        assert not any(v["tool"] == "read_file" for v in state["observations"])
    if mode != "unreadable":
        file.unlink(missing_ok=True)
        file.write_bytes(ORIGINAL)
    assert current_state(agent)["stage"] == "investigate" and file not in agent.sources.read_versions
    fetch(agent, "read_file", file_path=FAULT)
    assert current_state(agent)["stage"] == "decide"


def test_two_reads_of_different_revisions_before_next_request_cannot_mix(agent, tmp_path):
    fetch(agent, "read_file", file_path=FAULT, limit=1)
    (tmp_path / FAULT).write_bytes(b"header = 0\n" + ORIGINAL)
    fetch(agent, "read_file", file_path=FAULT, offset=2, limit=1)
    fetch(agent, "search_migration_docs", query=["GenericModel"])
    request = agent.prepare()
    assert list(request.visible.values()) == [{2}]
    assert request.tools[0]["function"]["name"] == EDIT


def test_a_search_without_versioned_read_is_only_a_location_hint(agent, tmp_path):
    fetch(agent, "grep", pattern="last = 4")
    (tmp_path / FAULT).write_bytes(b"completely_different = True\n")
    request = agent.prepare()
    hit, = json.loads(request.messages[-1]["content"])["observations"]
    assert "last = 4" in hit["result"] and "搜索当时" in hit["usage"]
    assert not request.visible and EDIT not in [s["function"]["name"] for s in request.tools]


def test_refresh_notice_is_budgeted_before_any_chat(agent, tmp_path):
    fetch(agent, "read_file", file_path=FAULT)
    (tmp_path / FAULT).write_bytes(b"changed = True\n")
    agent.budget = RequestBudget(90, 10, reserve=0, tokenize=lambda messages, tools: (
        90 if json.loads(messages[-1]["content"]).get("source_refresh") else 10, 90))
    agent.llm = Mock()
    with pytest.raises(InputBudgetExceeded) as exc:
        agent.step(1)
    assert exc.value.audit["input_tokens"] == 90 and exc.value.audit["input_limit"] == 80
    agent.llm.chat.assert_not_called()


def test_late_change_gets_a_reread_turn_at_the_idle_limit(agent, tmp_path):
    fetch(agent, "read_file", file_path=FAULT)
    fetch(agent, "search_migration_docs", query=["GenericModel"])
    agent.idle = 2

    def changed_while_waiting(*args):
        (tmp_path / FAULT).write_bytes(b"external_change = True\n")
        return LLMResponse(tool_calls=[ToolCall("old", EDIT, {
            "file_path": FAULT, "reason": "核对首行", "changes": [{"start": 1, "end": 1, "replacement": "first = 2"}],
        })])

    agent.llm = Mock()
    agent.llm.chat.side_effect = changed_while_waiting
    assert not agent.step(3) and agent.idle == 0
    assert FAULT in current_state(agent)["source_refresh"]
    assert (tmp_path / FAULT).read_bytes() == b"external_change = True\n"


def test_recorded_geojson_revisions_through_real_request_and_edit_tools(tmp_path):
    script = Path(__file__).resolve().parents[1] / "tests/replay/context/verify_source_refresh.py"
    output = tmp_path / "run"
    subprocess.run([sys.executable, str(script), "--output", str(output)], check=True)
    result = json.loads((output / "results.json").read_text())
    assert result["between_requests"]["notice_turn"] == 3 and result["during_reply"]["notice_turn"] == 4
