"""Run or replay one guided, evidence-based repair on the GeoJSON development case."""

import argparse
import json
import re
import sys
from hashlib import sha256
from pathlib import Path

from baseline_worker import ENDPOINT, MODEL, CallLimit, Journal, MeasuredLLM, OrderedEditsAgent
from public_checks import PUBLIC_CASE, RunPublicChecks
from run_baseline import collect_run
from verify import CASES, REGISTRY

from corecoder.migration.docs import GUIDE_SHA256
from corecoder.tools.scoped_source import CheckoutSources, SourceEditTool, SourceGrepTool, SourceReadTool
from corecoder.tools.search_migration_docs import SearchMigrationDocs

ARCHIVE = CASES / PUBLIC_CASE / "phase4-doc-repair"
PLAN = (
    "请在这个 GeoJSON 工作副本运行公开检查，针对第一个错误查目标版本的官方迁移手册，再阅读相关源码。"
    "先用三句以内的中文写下修复计划，写明实际错误在哪里、哪一段官方原文（片段编号）支持怎样的具体改动、"
    "以及重跑检查时预期看到什么。现在只调查并给出计划，接下来会让你执行。"
)
APPLY = (
    "现在在同一副本执行你刚才针对第一处错误的计划。可用 edit_file 修改已授权的业务源码。"
    "针对同一个错误可以改几处。每次写入同一文件后，下一次编辑前要重新读取它的版本。"
    "完成相关改动后，单独请求重新运行原来的公开检查。读完结果，用两句话说明原错是否仍在、"
    "两项检查各自运行了吗、下一步该查什么。这轮到此结束。"
)


class RepairAgent(OrderedEditsAgent):
    """Keep edits between the recorded plan and the first check on the edited copy."""

    def __init__(self, llm, journal, editor, **kwargs):
        super().__init__(llm, journal, **kwargs)
        self.editor = editor
        self.edits_open = False

    def _permit(self, tc):
        if tc.name == self.editor.name and not self.edits_open:
            reason = "Edit unavailable: edits are allowed only after the plan and before the retest."
            self.journal.emit("edit_refused", call=self.llm.calls, tool_id=tc.id, reason=reason)
            return reason
        return super()._permit(tc)

    def _post_hooks(self, tc, result):
        super()._post_hooks(tc, result)
        if tc.name == RunPublicChecks.name and self.editor.edits_applied:
            self.edits_open = False

def worker(trace, started):
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    case = registry["cases"][PUBLIC_CASE]
    budget = registry["comparison"]["model_groups"]
    version = registry["environments"]["v2"]["pydantic"]
    journal = Journal(trace, started)
    try:
        sources = CheckoutSources(Path.cwd(), case["editable"])
        editor = SourceEditTool(sources)
        tools = [
            RunPublicChecks(Path.cwd(), PUBLIC_CASE, registry),
            SearchMigrationDocs(version),
            SourceGrepTool(sources),
            SourceReadTool(sources, include_version=True),
            editor,
        ]
        llm = MeasuredLLM(budget, journal)
        agent = RepairAgent(llm, journal, editor, tools=tools, max_rounds=llm.limit, max_context_tokens=budget["context_tokens"])
        journal.emit(
            "session",
            case=PUBLIC_CASE,
            base=case["commit"],
            target_version=version,
            guide_sha256=GUIDE_SHA256,
            endpoint=ENDPOINT,
            model=MODEL,
            budget=budget,
            question=PLAN,
            system=agent._full_messages()[0]["content"],
            tools=agent._tool_schemas(),
        )
        served = next((item for item in llm.client.models.list(timeout=10).data if item.id == MODEL), None)
        if served is None or getattr(served, "max_model_len", None) != budget["context_tokens"]:
            raise ValueError("Local model ID or context window differs from the registered configuration")
        journal.emit("model_available", model=served.id, context_tokens=served.max_model_len)
        plan = agent.chat(PLAN)
        last = agent.messages[-1]
        if last["role"] != "assistant" or last.get("tool_calls") or not plan.strip():
            journal.emit("worker_stop", reason="no_plan")
            return 1
        journal.emit("repair_plan", call=llm.calls, text=plan)
        journal.emit("user_message", content=APPLY)
        agent.edits_open = True
        answer = agent.chat(APPLY)
        last = agent.messages[-1]
        final = last["role"] == "assistant" and not last.get("tool_calls") and answer.strip()
        journal.emit("worker_stop", reason="model_final" if final else "no_final", call=llm.calls)
    except CallLimit:
        journal.emit("worker_stop", reason="call_limit")
    except Exception as exc:  # noqa: BLE001 -- keep incomplete runs and the actual reason.
        journal.emit("worker_stop", reason="worker_error", error=f"{type(exc).__name__}: {exc}")
        return 2
    finally:
        journal.file.close()
    return 0


def failure_location(detail):
    """Read the originating project line and exception even when Pydantic appends a help URL."""
    detail = detail.replace(f"<project>/.tmp/{PUBLIC_CASE}/v2/", "<v2>/").replace("<checkout>/", "")
    frames = re.findall(r'^\s*File "(geojson_pydantic/[^"]+)", line (\d+)', detail, re.MULTILINE)
    errors = re.findall(r"^[\w.]+(?:Error|Exception):[^\n]*", detail, re.MULTILINE)
    return (":".join(frames[-1]) if frames else "", errors[-1] if errors else "")


def check_outcome(report):
    return (
        report["status"],
        report["stage"],
        report["tests_run"],
        failure_location(report.get("detail", "")),
        {test: (outcome["status"], failure_location(outcome.get("detail", ""))) for test, outcome in report["tests"].items()},
    )


def show_check(label, report):
    print(f"{label}  {report['status']} / {report['stage']}，实际运行 {report['tests_run']} 条")
    location, error = failure_location(report.get("detail", ""))
    if location or error:
        print(f"  {location}  {error}".rstrip())
    for test, outcome in report.get("tests", {}).items():
        print(f"  {test.rsplit('.', 1)[-1]}  {outcome['status']}")


def evidence(events, summary, verdict, patch):
    plan = next((e for e in events if e["event"] == "repair_plan"), {})
    plan_call = plan.get("call", 0)
    session = next((e for e in events if e["event"] == "session"), {})
    stop = next((e for e in reversed(events) if e["event"] == "worker_stop"), {})
    requests = {e["call"]: e["tool_inputs"] for e in events if e["event"] == "model_request" and e["purpose"] == "agent"}
    replies = {e["call"]: e["message"] for e in events if e["event"] == "model_response"}
    calls = {
        (turn, tc["id"], tc["function"]["name"]): json.loads(tc["function"]["arguments"])
        for turn, msg in replies.items()
        for tc in msg.get("tool_calls", [])
    }
    results = [e for e in events if e["event"] == "tool_result" and (e["call"], e["tool_id"], e["name"]) in calls]

    def received(event, turn):
        digest = sha256(event["result"].encode()).hexdigest()
        return turn > event["call"] and requests.get(turn, {}).get(event["tool_id"]) == digest

    checks = [e for e in results if e["name"] == RunPublicChecks.name and e["result"].startswith("{")]
    failures = [e for e in checks if e["call"] < plan_call and json.loads(e["result"])["status"] == "failed"]
    plan_citations = set(re.findall(r"pydantic/[\w.+-]+/migration:L[0-9]+", plan.get("text", "")))
    cited = set()
    source_paths = []
    for event in results:
        if not received(event, plan_call):
            continue
        if event["name"] == SourceReadTool.name and event["result"].startswith("version:"):
            args = calls[event["call"], event["tool_id"], event["name"]]
            source_paths.append(Path(args["file_path"]))
        if event["name"] == SearchMigrationDocs.name and event["result"].startswith("{"):
            guide = json.loads(event["result"])
            if guide["target_version"] == session.get("target_version") and any(received(f, event["call"]) for f in failures):
                cited.update(s["chunk_id"] for s in guide["sections"] if s["chunk_id"] in plan_citations)
    changed = verdict.get("changed_files", [])
    plan_seen = bool(plan and plan["text"] == replies.get(plan_call, {}).get("content"))
    edits = [e for e in results if e["name"] == SourceEditTool.name and e["result"].startswith("Edited ")]
    after = checks[-1] if checks else None
    retested = bool(after and edits and plan_call < edits[0]["call"] and received(edits[-1], after["call"]))
    complete = (
        stop.get("reason") == summary["stop_reason"] == "model_final"
        and summary["worker_exit"] == 0
        and not summary["partial_log_bytes"]
        and bool(replies.get(stop.get("call"), {}).get("content"))
    )
    digest = sha256(patch).hexdigest()
    return {
        "计划引用了报错后查到的官方片段，Qwen 动手前读过实际修改的源码": bool(
            plan_seen and cited and changed and all(any(p.match(name) for p in source_paths) for name in changed)
        ),
        "有实际补丁，Qwen 在收到编辑结果后请求复测，读到结果后结束": bool(
            plan_seen and patch and complete and retested and received(after, stop["call"])
        ),
        "归档补丁在干净副本重跑，报错位置、异常及逐项检查结果一致": bool(
            after
            and patch
            and digest == summary["patch_sha256"] == verdict.get("patch_sha256")
            and verdict["status"] in {"passed", "failed"}
            and check_outcome(json.loads(after["result"])) == check_outcome(verdict)
        ),
    }


def replay(directory):
    events = [json.loads(line) for line in (directory / "trace.jsonl").read_text(encoding="utf-8").splitlines()]
    summary = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
    verdict = json.loads((directory / "verdict.json").read_text(encoding="utf-8"))
    patch = (directory / "candidate.patch").read_bytes()
    plan_call = next((e["call"] for e in events if e["event"] == "repair_plan"), None)
    edits = []
    checks = []
    read_paths = {}
    for event in events:
        kind = event["event"]
        if kind == "repair_plan":
            print("动手前，Qwen 写下的计划")
            print(event["text"])
        elif kind == "tool_start" and event["name"] == SearchMigrationDocs.name:
            print(f"Qwen 查手册  {event['arguments'].get('query')}")
        elif kind == "tool_start" and event["name"] == SourceReadTool.name:
            read_paths[event["call"], event["tool_id"]] = event["arguments"].get("file_path", "")
        elif kind == "edit_refused":
            print(event["reason"])
        elif kind == "tool_result":
            name, raw = event["name"], event["result"]
            if name == SourceEditTool.name:
                print(raw.splitlines()[0])
                if raw.startswith("Edited "):
                    edits.append(event)
            elif name == RunPublicChecks.name and raw.startswith("{"):
                report = json.loads(raw)
                checks.append((event, report))
                show_check("改后公开检查" if edits else "改前公开检查", report)
            elif name == SearchMigrationDocs.name and raw.startswith("{"):
                sections = json.loads(raw)["sections"]
                print("手册返回  " + (", ".join(section["chunk_id"] for section in sections) or "0 段"))
            elif name == SourceReadTool.name and raw.startswith("version:"):
                print(f"Qwen 读到 GeoJSON 副本的源码  {read_paths.get((event['call'], event['tool_id']), '')}")
        elif kind == "model_response" and plan_call is not None and event["call"] > plan_call:
            message = event["message"]
            if message.get("content") and not message.get("tool_calls"):
                print("复测后 Qwen 的回答" if edits and checks and checks[-1][0]["call"] > edits[-1]["call"] else "Qwen 的回答")
                print(message["content"])
    print("Git 实际改动")
    print(patch.decode() if patch else "空补丁")
    show_check("干净副本独立验收", verdict)
    print(f"会话结束  {summary['stop_reason']}")
    if summary.get("worker_error"):
        print(summary["worker_error"])
    checked = evidence(events, summary, verdict, patch)
    for label, present in checked.items():
        print(f"{'已核对' if present else '证据不足'}  {label}")
    return all(checked.values())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--replay", nargs="?", type=Path, const=ARCHIVE, help="Read a saved evidence directory offline")
    modes.add_argument("--output", type=Path, help="New evidence directory for a live run (default: unique .tmp directory)")
    modes.add_argument("--worker", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        sys.exit(worker(Path(args.worker[0]), float(args.worker[1])))
    directory = args.replay
    if directory is None:
        directory, _ = collect_run(args.output, [str(Path(__file__).resolve()), "--worker"], "corecoder-guided-repair")
    sys.exit(0 if replay(directory) else 1)
