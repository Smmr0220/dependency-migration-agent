"""Regressions specific to selecting, counting and authorizing the final migration request."""

import io
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

from corecoder.migration.agent import FaultEvidence
from corecoder.migration.context import RequestBudget, numbered_rows, prepare_request, short_log
from corecoder.tools.read_check_log import CheckLogs


def build(evidence, budget, tools=(), *, focused=False):
    state = {"checks": "ImportError: 'RetiredAPI'", "source_files": ["fault.py"], "prior_edits": [], "feedback": ""}
    return prepare_request({"role": "system", "content": "Keep validation."}, state, evidence, list(tools), budget, focused=focused)


def test_overlapping_reads_are_deduplicated_per_revision_and_grep_cannot_authorize_a_line():
    evidence = FaultEvidence('File "fault.py", line 2', ["fault.py"])
    evidence.observe("read_file", {"file_path": "fault.py", "offset": 1}, "version: abc\n1\tfirst\n2\tbroken\n3\tthird")
    evidence.observe("read_file", {"file_path": "fault.py", "offset": 2}, "version: abc\n2\tbroken\n3\tthird\n4\tfourth")
    evidence.observe("read_file", {"file_path": "other.py"}, "version: abc\n1\tfirst")
    evidence.observe("search_migration_docs", {"query": ["unknown"]}, '{"target_version":"2.0.2","sections":[]}')
    evidence.observe("grep", {"pattern": "unknown"}, "version: abc\n77\tfrom grep only")
    request = build(evidence, RequestBudget())
    items = json.loads(request.messages[-1]["content"])["observations"]
    seen = [n for item in items if item["tool"] == "read_file" and item["arguments"]["file_path"] == "fault.py"
            for n in numbered_rows(item["result"])]
    assert Counter(seen) == Counter([1, 2, 3, 4])
    assert request.visible == {("fault.py", "abc"): {1, 2, 3, 4}, ("other.py", "abc"): {1}}
    doc, = [item for item in items if item["tool"] == "search_migration_docs"]
    assert doc["arguments"]["query"] == ["unknown"] and json.loads(doc["result"])["sections"] == []


def test_a_requested_page_in_a_focused_retry_still_has_to_fit_the_input_budget():
    evidence = FaultEvidence('File "fault.py", line 20', ["fault.py"])
    rows = "\n".join(f"{i}\t" + "x" * 350 for i in range(1, 81))
    evidence.observe("read_file", {"file_path": "fault.py", "offset": 1, "limit": 80},
                     "version: abc\n" + rows, requested=True)
    request = build(evidence, RequestBudget(3500, 1000), focused=True)
    assert request.audit["detail"] == "excerpt"
    assert request.audit["input_tokens"] <= request.audit["input_limit"]
    visible = request.visible[("fault.py", "abc")]
    assert 20 in visible and 65 not in visible
    assert json.loads(request.messages[-1]["content"])["reread"]


def test_omitted_denied_read_is_not_advertised_as_a_retrievable_page():
    evidence = FaultEvidence('File "fault.py", line 8', ["fault.py"])
    evidence.observe("read_file", {"file_path": "outside/test.py"}, "Read denied: outside scope.")
    evidence.observe("read_file", {"file_path": "fault.py"}, "version: abc\n8\tbroken()\n50\tlater()")
    request = build(evidence, RequestBudget(), focused=True)
    reread = json.loads(request.messages[-1]["content"])["reread"]
    assert reread == [{"tool": "read_file", "file_path": "fault.py", "version": "abc", "lines": [[50, 50]]}]


def test_large_fault_window_keeps_complete_relevant_lines_and_citable_document_excerpt():
    evidence = FaultEvidence('File "fault.py", line 60', ["fault.py"])
    rows = {i: f'v_{i} = "' + "a" * 160 + '"' for i in range(1, 91)}
    rows[60], rows[85] = "from upstream import RetiredAPI", "class Model(RetiredAPI):"
    observed = "version: abc\n" + "\n".join(f"{i}\t{line}" for i, line in rows.items())
    evidence.observe("read_file", {"file_path": "fault.py", "offset": 1, "limit": 90}, observed)
    body = "Intro. " * 180 + "RetiredAPI is removed. Use NewAPI."
    evidence.observe("search_migration_docs", {"query": ["RetiredAPI"]}, json.dumps({"target_version": "2",
                     "sections": [{"chunk_id": "rule", "source_url": "source#rule", "excerpt": body, "excerpt_offset": 0}]}))
    request = build(evidence, RequestBudget(3900, 1000))
    assert request.audit["detail"] == "excerpt" and request.audit["input_tokens"] <= request.audit["input_limit"]
    state = json.loads(request.messages[-1]["content"])
    source, doc = state["observations"]
    visible = numbered_rows(source["result"])
    assert {60, 85} <= visible.keys() and all(value == rows[n] for n, value in visible.items())
    assert 70 not in visible and any(a <= 70 <= b for a, b in state["reread"][0]["lines"])
    section, = json.loads(doc["result"])["sections"]
    start, excerpt = section["excerpt_offset"], section["excerpt"]
    assert start > 0 and body[start:start + len(excerpt)] == excerpt and "Use NewAPI" in excerpt
    assert section["source_url"] == "source#rule" and section["chunk_id"] == "rule"


def test_a_narrower_reread_keeps_already_observed_uses_of_the_fault_symbol():
    evidence = FaultEvidence('File "fault.py", line 2', ["fault.py"])
    wide = "version: abc\n1\tintro\n2\tfrom upstream import RetiredAPI\n3\tclass Used(RetiredAPI):"
    evidence.observe("read_file", {"file_path": "fault.py", "limit": 3}, wide)
    evidence.observe("read_file", {"file_path": "fault.py", "offset": 2, "limit": 1}, "version: abc\n2\tfrom upstream import RetiredAPI")
    evidence.observe("grep", {"pattern": "noise"}, "z" * 8000)
    request = build(evidence, RequestBudget(2800, 1000))
    assert request.audit["optional_kept"] == 0 and {2, 3} <= request.visible[("fault.py", "abc")]


def test_explicitly_rereading_an_identical_omitted_result_counts_as_progress_once():
    evidence = FaultEvidence("", [])
    args = {"file_path": "previous.py", "offset": 8, "limit": 2}
    view = "version: abc\n8\tfirst\n9\tsecond"
    assert evidence.observe("read_file", args, view)
    assert evidence.observe("read_file", args, view, requested=True, presented={})
    delivered = build(evidence, RequestBudget()).observations
    assert not evidence.observe("read_file", args, view, requested=True, presented=delivered)


def test_a_shortened_log_page_can_continue_at_the_correct_character_even_for_utf8(tmp_path):
    logs = CheckLogs(tmp_path / "logs")
    original = ("已核对 é🙂" * 1600 + "\n").encode()
    ref = logs.capture(io.BytesIO(original), len(original), patch_sha256="patch", environment="target")
    args = {"check_id": ref["check_id"], "start_line": 1, "end_line": 1, "char_offset": 37}
    first = short_log(logs.execute(**args), args, 120)
    header, _, body = first.partition("\n")
    assert "next_char_offset=157" in header and header.count("next_char_offset=") == 1
    more = logs.execute(**dict(args, char_offset=157)).partition("\n")[2]
    assert body + more == original.decode()[37:157 + logs.page_chars]


def test_rendered_messages_and_complete_tools_are_counted_against_the_smaller_window():
    calls = []
    tools = [{"type": "function", "function": {"name": "read", "parameters": {"description": "完整工具定义" * 20}}}]

    def count(messages, schemas):
        calls.append((messages, schemas))
        return 160 + len(json.dumps(schemas, ensure_ascii=False)), 16384

    budget = RequestBudget(128000, 3072, tokenize=count)
    request = build(FaultEvidence("", []), budget, tools)
    assert calls[-1] == (request.messages, tools)
    assert request.audit["method"] == "vllm/tokenize" and request.audit["input_limit"] == 12288
    assert request.audit["input_tokens"] == 160 + len(json.dumps(tools, ensure_ascii=False))
    small = RequestBudget(7000, 3072, tokenize=count).measure(request.messages, tools)
    assert small["window"] == 7000


def test_unavailable_counter_is_reported_as_an_estimate():
    budget = RequestBudget(tokenize=lambda messages, schemas: (None, None))
    request = build(FaultEvidence("", []), budget)
    assert request.audit["method"] == "estimate" and request.audit["counter_error"] == "ValueError"
    assert request.audit["input_tokens"] == request.audit["estimated_tokens"]


def test_fixed_public_inputs_reach_the_recipient_and_editor_offline(tmp_path):
    root = Path(__file__).resolve().parents[1]
    output = tmp_path / "result"
    subprocess.run([sys.executable, str(root / "tests/replay/context/verify_request_budget.py"), "--output", str(output)], check=True)
    result = json.loads((output / "results.json").read_text())
    assert result["cases"]["normal"]["fault_lines"] == [6, 16, 36] and result["cases"]["log"]["log_bytes"] == 404
    assert result["edit"]["before_sha256"] == result["edit"]["after_refusal_sha256"] != result["edit"]["after_edit_sha256"]
    assert result["minimum_request"]["generation_calls"] == 0 and result["calibration"] == {}
