"""Validate the order and content of search, reading, editing and check results in recorded turns."""

import json
from pathlib import Path

from corecoder.tools.scoped_source import version_digest

SOURCE = Path("geojson_pydantic/features.py")
IMPORT_LINE = "from pydantic.generics import GenericModel"
PREVIOUS_LINE = "from pydantic import BaseModel, Field, StrictInt, StrictStr, validator"


def searched_then_read(messages: list[dict], checkout: Path) -> bool:
    """Check that the matching search result was available when the read was requested."""
    target = checkout / SOURCE
    expected_lines = {f"5\t{PREVIOUS_LINE}", f"6\t{IMPORT_LINE}"}
    calls = {}
    found = False
    for msg in messages:
        if msg["role"] == "assistant":
            for call in msg.get("tool_calls", []):
                calls[call["id"]] = (call["function"], found)
        elif msg["role"] == "tool":
            function, known_at_request = calls[msg["tool_call_id"]]
            lines = msg["content"].splitlines()
            if function["name"] == "grep" and any(line.startswith(f"{target}:") for line in lines):
                found = True
            elif function["name"] == "read_file" and known_at_request and expected_lines.issubset(lines):
                args = json.loads(function["arguments"])
                if checkout / args["file_path"] == target:
                    return True
    return False


def reported_public_failure(messages: list[dict]) -> bool:
    """Require a matching tool call, an observed import failure and a faithful final answer."""
    if len(messages) < 3:
        return False
    result, final = messages[-2:]
    if result["role"] != "tool" or final["role"] != "assistant" or not final.get("content"):
        return False
    called = any(
        call["id"] == result["tool_call_id"] and call["function"] == {"name": "run_public_checks", "arguments": "{}"}
        for msg in messages[:-2]
        if msg["role"] == "assistant"
        for call in msg.get("tool_calls", [])
    )
    try:
        report = json.loads(result["content"])
        reply = json.loads(final["content"].strip().removeprefix("```json").removeprefix("```").removesuffix("```"))
    except (TypeError, ValueError):
        return False
    expected = {"status": "failed", "stage": "import", "tests_run": 0}
    if not called or not isinstance(report, dict) or any(report.get(k) != v for k, v in expected.items()):
        return False
    detail = report.get("detail", "").splitlines()
    if not detail or not detail[-1].startswith("ImportError: cannot import name 'GenericModel'"):
        return False
    return reply == {**expected, "exception": detail[-1]}


def verify_edit_trace(messages: list[dict], checkout: Path, changed_files: list[str]) -> None:
    """Verify observations were available before the dependent actions were requested."""
    calls = {}
    checks = []
    reads = []
    edits = []
    turn = 0
    for message in messages:
        if message["role"] == "assistant":
            turn += 1
            for call in message.get("tool_calls", []):
                calls[call["id"]] = (turn, call["function"])
        elif message["role"] == "tool":
            requested, function = calls[message["tool_call_id"]]
            args = json.loads(function["arguments"])
            content = message["content"]
            if function["name"] == "run_public_checks" and args == {}:
                checks.append((requested, json.loads(content)))
            elif function["name"] == "read_file" and content.startswith("version: "):
                version = version_digest(content.splitlines()[0])
                reads.append((requested, checkout / args["file_path"], version))
            elif function["name"] == "edit_file" and content.startswith("Edited "):
                edits.append((requested, checkout / args["file_path"], version_digest(args["expected_version"])))

    if len(edits) != 1 or len(changed_files) != 1 or not checks:
        raise ValueError("Expected one applied edit, one changed file and public check reports.")
    edited_at, path, version = edits[0]
    before_at, before = checks[0]
    after_at, after = checks[-1]
    if path != checkout / changed_files[0] or not any(
        before_at < read_at < edited_at < after_at and source == path and seen == version for read_at, source, seen in reads
    ):
        raise ValueError("Expected separate check, versioned read, matching edit and recheck turns on the changed source.")
    if (before["status"], before["stage"], before["tests_run"]) != ("failed", "import", 0) or (
        "ImportError: cannot import name 'GenericModel'" not in before.get("detail", "")
    ):
        raise ValueError("The initial observation differs from the registered unmodified GeoJSON failure.")
    if after["status"] not in {"passed", "failed"} or after["tests_run"] is None:
        raise ValueError("The post-edit check did not return a behavior verdict.")

    final = messages[-1]
    if final["role"] != "assistant" or not final.get("content"):
        raise ValueError("Missing model answer after the post-edit check.")
    answer = json.loads(final["content"].strip().removeprefix("```json").removeprefix("```").removesuffix("```"))
    if not isinstance(answer, dict) or any(answer.get(key) != after[key] for key in ("status", "stage", "tests_run")):
        raise ValueError("The model's final status, stage or executed test count differs from the post-edit report.")
