"""Trace the tools CoreCoder uses to inspect and edit the GeoJSON development case."""

import argparse
import json
import os
import re
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from edit_exercise import EDIT_QUESTION, verify_edit_trace
from public_checks import PUBLIC_CASE, RunPublicChecks
from verify import CACHE, CASES, REGISTRY, git, prepare_checkout

from corecoder.agent import Agent
from corecoder.llm import LLM
from corecoder.tools.read import ReadFileTool
from corecoder.tools.scoped_source import CheckoutSources, SourceEditTool, SourceGrepTool, SourceReadTool

SOURCE = Path("geojson_pydantic/features.py")
QUESTION = (
    f"升级到 Pydantic V2 后，{SOURCE} 在导入 GenericModel 时出错。"
    "请用 read_file 查看该文件前 12 行，然后回答触发错误的导入语句在哪一行，并写出该行原文。"
)
SEARCH_QUESTION = (
    "GeoJSON 升级到 Pydantic V2 后，出现 ImportError: cannot import name 'GenericModel' from 'pydantic.generics'。"
    "请搜索业务源码定位这次导入，再读取命中文件以核对上下文。"
    "只报告仓库相对路径、出错的导入行和它上方最近的一条非空源码行，给出这两行的行号和原文。"
)
CHECK_QUESTION = (
    "请在当前工作副本运行登记的公开检查，报告第一处失败和实际执行的测试数。"
    "只回答一个 JSON 对象，原样填写工具结果中的 status、stage、tests_run。"
    "再写一个 exception 字段，原样复制异常回溯的最后一行（包括括号中的内容），没有异常则填 null。"
)
IMPORT_LINE = "from pydantic.generics import GenericModel"
PREVIOUS_LINE = "from pydantic import BaseModel, Field, StrictInt, StrictStr, validator"


class ReadImportFile(ReadFileTool):
    def execute(self, file_path: str, offset: int = 1, limit: int = 12) -> str:
        if Path(file_path).resolve() != Path.cwd() / SOURCE:
            return f"Only {SOURCE} may be read in this exercise."
        return super().execute(str(SOURCE), offset, limit)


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
        call["id"] == result["tool_call_id"] and call["function"] == {"name": RunPublicChecks.name, "arguments": "{}"}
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


def show_requested_tool(name: str, _arguments: dict) -> None:
    print(f"Qwen 请求 {name}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    exercise = parser.add_mutually_exclusive_group()
    exercise.add_argument(
        "--search", dest="mode", action="store_const", const="search", help="Locate an error by searching source"
    )
    exercise.add_argument(
        "--public-checks", dest="mode", action="store_const", const="public", help="Obtain the failure from tests"
    )
    exercise.add_argument("--edit-once", dest="mode", action="store_const", const="edit", help="Try one scoped edit and recheck")
    parser.set_defaults(mode="read")
    mode = parser.parse_args().mode
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    case = registry["cases"][PUBLIC_CASE]
    budget = registry["comparison"]["model_groups"]
    llm = LLM(
        model="qwen38-flash-next",
        api_key="local",
        base_url="http://127.0.0.1:8000/v1",
        temperature=budget["temperature"],
        max_tokens=budget["max_output_tokens_per_call"],
        timeout=30,
    )
    prefix = {"public": "phase3-public-", "search": "phase3-search-", "read": "corecoder-import-", "edit": "phase3-edit-"}[mode]
    interruption = None
    with TemporaryDirectory(prefix=prefix) as scratch:
        checkout = (Path(scratch) / "checkout").resolve()
        prepare_checkout(CASES / PUBLIC_CASE, case, checkout)
        previous = Path.cwd()
        try:
            os.chdir(checkout)
            if mode == "edit":
                sources = CheckoutSources(checkout, case["editable"])
                tools = [
                    RunPublicChecks(checkout, PUBLIC_CASE, registry),
                    SourceGrepTool(sources),
                    SourceReadTool(sources, include_version=True),
                    SourceEditTool(sources, max_edits=1),
                ]
                question = EDIT_QUESTION
                max_rounds = 10
            elif mode == "public":
                tools = [RunPublicChecks(checkout, PUBLIC_CASE, registry)]
                question = CHECK_QUESTION
                max_rounds = 2
            elif mode == "search":
                sources = CheckoutSources(checkout, case["editable"])
                tools = [SourceGrepTool(sources), SourceReadTool(sources)]
                question = SEARCH_QUESTION
                max_rounds = 5
            else:
                tools = [ReadImportFile()]
                question = QUESTION
                max_rounds = 2
            agent = Agent(llm, tools=tools, max_context_tokens=budget["context_tokens"], max_rounds=max_rounds)
            try:
                answer = agent.chat(question, on_tool=show_requested_tool if mode == "edit" else None)
            except (Exception, KeyboardInterrupt) as exc:
                if mode != "edit":
                    raise
                # Keep even a partially completed edit when the model connection or user interrupts.
                interruption = f"{type(exc).__name__}: {exc}"
            if mode == "edit":
                patch = git(checkout, "diff", "--no-ext-diff", "--binary", "HEAD", "--")
                names = git(checkout, "diff", "--name-only", "-z", "HEAD", "--")
                changed_files = [os.fsdecode(name) for name in names.split(b"\0") if name]
        finally:
            os.chdir(previous)

    keys = ("role", "content", "tool_calls", "tool_call_id")
    messages = [{key: msg[key] for key in keys if key in msg} for msg in agent.messages]
    trace = {"model": llm.model, "base": case["commit"], "messages": messages}
    if mode in {"public", "edit"}:
        trace["target_environment"] = registry["environments"]["v2"]
        trace["model_settings"] = {
            "temperature": budget["temperature"],
            "context_tokens": budget["context_tokens"],
            "max_output_tokens_per_call": budget["max_output_tokens_per_call"],
            "max_rounds": max_rounds,
        }
    trace_path = CACHE / ("phase3-import-trace.json" if mode == "read" else f"{checkout.parent.name}-trace.json")
    if mode == "edit":
        trace["changed_files"] = changed_files
        trace["patch_sha256"] = sha256(patch).hexdigest()
        trace["max_edits"] = 1
        if interruption:
            trace["interruption"] = interruption
        trace_path.with_suffix(".patch").write_bytes(patch)
    trace_path.write_text(json.dumps(trace, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for message in messages:
        if message.get("tool_calls"):
            for call in message["tool_calls"]:
                function = call["function"]
                print(f"assistant → {function['name']} {function['arguments']}")
        else:
            print(f"{message['role']} → {message['content']}")
    print(f"Trace: {trace_path}")

    if mode == "edit":
        print(f"Patch: {trace_path.with_suffix('.patch')}")
        if interruption:
            raise SystemExit(f"Edit exercise interrupted: {interruption}")
        try:
            verify_edit_trace(messages, checkout, changed_files)
        except (KeyError, ValueError) as exc:
            raise SystemExit(f"Edit exercise failed: {exc}") from exc
        print("练习通过。已核对首次检查、读取版本、实际文件改动与编辑后的复测。")
        return
    if mode == "public":
        if not reported_public_failure(messages):
            raise SystemExit("Expected a public check call, its import failure and a final answer matching the tool result.")
        print("练习通过。模型收到工具结果后，准确报告了失败阶段、异常和实际执行的测试数。")
        return
    if mode == "search":
        if not searched_then_read(messages, checkout):
            raise SystemExit("Expected a search hit followed in a later model turn by a read of the matching source lines.")
        if not (SOURCE.as_posix() in answer and PREVIOUS_LINE in answer and re.search(r"(?<!\d)5(?!\d)", answer)):
            raise SystemExit("The final answer is missing the source path or the preceding source line and its number.")
    observed = any(m["role"] == "tool" and f"6\t{IMPORT_LINE}" in m["content"].splitlines() for m in messages)
    if not (observed and IMPORT_LINE in answer and re.search(r"(?<!\d)6(?!\d)", answer)):
        raise SystemExit("The tool observation and final answer did not both identify the source line.")


if __name__ == "__main__":
    main()
