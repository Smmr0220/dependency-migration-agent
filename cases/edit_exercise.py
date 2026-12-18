"""One observed edit on the GeoJSON development checkout."""

import json
from pathlib import Path

from corecoder.tools.scoped_source import version_digest

EDIT_QUESTION = (
    "请尝试修复当前 GeoJSON 工作副本在迁移到原生 Pydantic V2 时遇到的第一处错误。"
    "先单独运行公开检查。从实际回溯定位并读取相关业务源码，再用一次局部的精确替换尝试修复。"
    "编辑时复制 read_file 返回的完整版本。各步依赖上一步的工具结果，请分轮调用。"
    "成功写入一次后，立即在同一副本运行同一组公开检查，不再修改。"
    "最后只用一个 JSON 对象回答，status、stage、tests_run 原样取自复测报告，observation 用中文简述修改和前后的实际故障。"
)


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
