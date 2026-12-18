"""Run the registered GeoJSON migration once or compare its saved evidence with the generic baseline."""

import argparse
import json
import sys
from hashlib import sha256
from pathlib import Path

from baseline_worker import ENDPOINT, MODEL, CallLimit, Journal, MeasuredLLM, OrderedEditsAgent, user_task
from migration_loop import MigrationLoop
from public_checks import PUBLIC_CASE, RunPublicChecks
from run_baseline import candidate_patch, collect_run, measurements
from trace_doc_repair import check_outcome, failure_location, show_check
from verify import CASES, REGISTRY

from corecoder.migration.docs import GUIDE_SHA256
from corecoder.tools.scoped_source import CheckoutSources, SourceEditTool, SourceGrepTool, SourceReadTool
from corecoder.tools.search_migration_docs import SearchMigrationDocs

REFERENCE = CASES / PUBLIC_CASE / "generic-baseline"
ARCHIVE = CASES / PUBLIC_CASE / "migration-run"
PLAN_POLICY = (
    "当前是迁移的调查和规划步骤。先运行公开检查。依据最新真实错误选择关键词，查询目标版本官方迁移手册，"
    "读取与当前故障相关的源码。每次聚焦一处错误。证据足够时用两句中文提交当前故障、依据（适用片段编号，"
    "或已有证据的不足）、准备做的具体修改和验证方法。程序收到计划后自动开放编辑。如果手册只说明旧接口移除，"
    "从项目的实际用法判断改法。已经收到当前检查结果时可直接用它。"
)
EDIT_POLICY = (
    "当前进入执行步骤。落实刚才的计划，在授权源码内用 edit_file 精确修改。每次写后，下次编辑同一文件前"
    "重新读取当前版本。改完这处错误就单独运行公开检查。复测结果会决定是否进入下一轮规划。"
)


class ChecksFinished(Exception):
    """The controller has enough evidence to hand this checkout to the independent verifier."""


class MigrationAgent(OrderedEditsAgent):
    def __init__(self, llm, journal, *, checks, loop, **kwargs):
        super().__init__(llm, journal, **kwargs)
        self.checks = checks
        self.loop = loop
        self.latest_change = ""

    def _full_messages(self):
        messages = super()._full_messages()
        policy = PLAN_POLICY if self.loop.plan is None else f"{EDIT_POLICY}\n已登记的计划\n{self.loop.plan}"
        messages[0]["content"] += f"\n\n{policy}\n{self.latest_change}"
        return messages

    def _permit(self, tc):
        if tc.name == SourceEditTool.name and self.loop.plan is None:
            reason = "请先依据公开检查、手册和源码给出本轮计划，随后可以编辑。"
            self.journal.emit("edit_refused", call=self.llm.calls, tool_id=tc.id, reason=reason)
            return reason
        return super()._permit(tc)

    def observe_check(self, raw, tool_id=None):
        report = json.loads(raw)
        patch = candidate_patch(self.checks.checkout)
        digest = sha256(patch).hexdigest()
        retest = self.loop.plan is not None
        decision = self.loop.observe(report, digest)
        self.journal.emit(
            "check_decision",
            call=self.llm.calls,
            tool_id=tool_id,
            attempt=self.loop.attempt,
            retest=retest,
            decision=decision,
            patch_bytes=len(patch),
            patch_sha256=digest,
        )
        location, error = failure_location(report.get("detail", ""))
        self.latest_change = (
            f"最近检查 {report['status']} / {report['stage']}。{location} {error}。当前副本保留累计 {len(patch)} 字节改动。"
        )
        if self.loop.stop_reason:
            raise ChecksFinished

    def _post_hooks(self, tc, result):
        super()._post_hooks(tc, result)
        if tc.name == RunPublicChecks.name and result.startswith("{"):
            self.observe_check(result, tc.id)

    def migrate(self, question):
        instruction = question
        try:
            while self.llm.calls < self.llm.limit:
                text = self.chat(instruction)
                last = self.messages[-1]
                if self.llm.calls >= self.llm.limit or last["role"] != "assistant" or last.get("tool_calls"):
                    return "call_limit"
                if not text.strip():
                    return "empty_model_reply"
                if self.loop.report is not None and self.loop.plan is None:
                    self.loop.begin(text)
                    self.journal.emit("repair_plan", attempt=self.loop.attempt, call=self.llm.calls, text=text)
                    instruction = "请在当前副本执行已登记的计划，然后复测。"
                else:
                    # A text reply can end Agent.chat before a requested check. Observe the disk before deciding.
                    raw = self.checks.execute()
                    self.journal.emit("controller_check", call=self.llm.calls, result=raw)
                    self.observe_check(raw)
                    instruction = f"控制器在当前副本上运行了公开检查。请根据这份实际结果继续规划。\n{raw}"
                self.journal.emit("controller_message", content=instruction)
        except ChecksFinished:
            return self.loop.stop_reason
        except CallLimit:
            pass
        return "call_limit"


def worker(trace, started):
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    case = registry["cases"][PUBLIC_CASE]
    budget = registry["comparison"]["model_groups"]
    version = registry["environments"]["v2"]["pydantic"]
    journal = Journal(trace, started)
    try:
        llm = MeasuredLLM(budget, journal)
        served = next((m for m in llm.client.models.list(timeout=10).data if m.id == MODEL), None)
        if served is None or getattr(served, "max_model_len", None) != budget["context_tokens"]:
            raise ValueError("Local model ID or context window differs from the registered configuration")
        checks = RunPublicChecks(Path.cwd(), PUBLIC_CASE, registry)
        sources = CheckoutSources(Path.cwd(), case["editable"])
        tools = [
            checks,
            SourceGrepTool(sources),
            SourceReadTool(sources, include_version=True),
            SourceEditTool(sources),
            SearchMigrationDocs(version),
        ]
        agent = MigrationAgent(
            llm,
            journal,
            checks=checks,
            loop=MigrationLoop(case["tests"], check_outcome),
            tools=tools,
            max_rounds=llm.limit,
            max_context_tokens=budget["context_tokens"],
        )
        question = user_task(case, version)
        journal.emit(
            "session",
            model=served.id,
            context_tokens=served.max_model_len,
            case=PUBLIC_CASE,
            base=case["commit"],
            target_version=version,
            guide_sha256=GUIDE_SHA256,
            budget=budget,
            endpoint=ENDPOINT,
            question=question,
            system=agent._full_messages()[0]["content"],
            edit_policy=EDIT_POLICY,
            tools=agent._tool_schemas(),
        )
        reason = agent.migrate(question)
        journal.emit("worker_stop", reason=reason, call=llm.calls)
        return 2 if reason == "check_error" else 0
    except Exception as exc:  # noqa: BLE001 -- retain service or tool failures as separate outcomes.
        journal.emit("worker_stop", reason="worker_error", error=f"{type(exc).__name__}: {exc}")
        return 2
    finally:
        journal.file.close()


def check_reference():
    registry_bytes = REGISTRY.read_bytes()
    registry = json.loads(registry_bytes)
    case = registry["cases"][PUBLIC_CASE]
    summary = json.loads((REFERENCE / "summary.json").read_text())
    verdict = json.loads((REFERENCE / "verdict.json").read_text())
    with (REFERENCE / "trace.jsonl").open(encoding="utf-8") as stream:
        session = json.loads(next(stream))
    version = registry["environments"]["v2"]["pydantic"]
    if not (
        session["question"] == user_task(case, version)
        and summary["model"] == session["model"] == MODEL
        and summary["endpoint"] == ENDPOINT
        and summary["budget"] == registry["comparison"]["model_groups"]
        and summary["registry_sha256"] == sha256(registry_bytes).hexdigest()
        and summary["base"] == verdict["base"] == case["commit"]
        and verdict["environment"] == registry["environments"]["v2"]
        and verdict["suite_sha256"] == case["suite_sha256"]
        and summary["patch_sha256"] == verdict["patch_sha256"] == sha256((REFERENCE / "candidate.patch").read_bytes()).hexdigest()
    ):
        raise ValueError("The historical baseline and this registered task do not have matching conditions")


def read_archive(directory):
    events = [json.loads(line) for line in (directory / "trace.jsonl").read_text(encoding="utf-8").splitlines()]
    summary = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
    verdict = json.loads((directory / "verdict.json").read_text(encoding="utf-8"))
    patch = (directory / "candidate.patch").read_bytes()
    counts = measurements(events)
    if not (
        events
        and events[0]["event"] == "session"
        and sha256(patch).hexdigest() == summary["patch_sha256"] == verdict["patch_sha256"]
        and all(summary[key] == value for key, value in counts.items())
        and all(verdict.get(key) == value for key, value in summary["verdict"].items())
    ):
        raise ValueError(f"Saved trace, patch, totals or verdict disagree in {directory}")
    return events, summary, verdict, len(patch)


def show_shortened_reads(events):
    """Reconstruct the upstream truncation and match it against the actual next request."""
    from corecoder.context import ContextManager

    paths = {
        e["tool_id"]: e["arguments"].get("file_path") for e in events if e["event"] == "tool_start" and e["name"] == "read_file"
    }
    pending = []
    for event in events:
        if event["event"] == "tool_result" and event["name"] == "read_file":
            pending.append(event)
        if event["event"] != "model_request" or event["purpose"] != "agent":
            continue
        for read in pending:
            message = {"role": "tool", "content": read["result"]}
            if ContextManager._snip_tool_outputs([message]):
                digest = sha256(message["content"].encode()).hexdigest()
                if event.get("tool_inputs", {}).get(read["tool_id"]) == digest:
                    print(
                        f"第 {read['call']} 次读取 {paths[read['tool_id']]}，工具返回 {len(read['result'])} 字符。"
                        f"第 {event['call']} 次模型请求实际收到的这段有 {len(message['content'])} 字符，与上游裁剪结果吻合。"
                    )
        pending.clear()


def show_run(label, archive):
    events, summary, verdict, patch_bytes = archive
    print(f"\n{label}")
    queries = {
        e["tool_id"]: e["arguments"] for e in events if e["event"] == "tool_start" and e["name"] == "search_migration_docs"
    }
    decisions = {(e["call"], e["tool_id"]): e for e in events if e["event"] == "check_decision"}
    first_edit = None
    for event in events:
        turn = event.get("call")
        if event["event"] == "repair_plan":
            print(f"第 {turn} 次请求留下的计划（模型原文）\n{event['text']}")
        elif event["event"] == "controller_check" or (event["event"] == "tool_result" and event["name"] == "run_public_checks"):
            source = "控制程序补测" if event["event"] == "controller_check" else "模型调用公开检查"
            raw = event["result"]
            if raw.startswith("{"):
                show_check(f"第 {turn} 次请求，{source}", json.loads(raw))
                decision = decisions.get((turn, event.get("tool_id")))
                if decision:
                    step = f"第 {decision['attempt']} 份计划的复测" if decision["retest"] else "调查中的检查"
                    print(f"  {step}，检查时的累计补丁 {decision['patch_bytes']} 字节。")
            else:
                print(f"第 {turn} 次请求，{source}的工具返回  {raw}")
        elif event["event"] == "tool_result" and event["name"] == "search_migration_docs":
            args = queries[event["tool_id"]]
            raw = event["result"]
            if raw.startswith("{"):
                sections = json.loads(raw).get("sections", [])
                raw = "、".join(section["chunk_id"] for section in sections) or "未命中"
            print(f"第 {turn} 次请求，查询 {args.get('query')}，返回  {raw}")
        elif (
            first_edit is None
            and event["event"] == "tool_result"
            and event["name"] == "edit_file"
            and event["result"].startswith("Edited ")
        ):
            first_edit = f"第 {turn} 次请求，第 {event['seconds']} 秒"
    if decisions:
        plan_count = sum(e["event"] == "repair_plan" for e in events)
        print(f"提交给程序的计划 {plan_count} 份。")
        show_shortened_reads(events)
    print(f"首次成功编辑  {first_edit or '未发生'}。共确认 {summary['confirmed_edits']} 次编辑，最终补丁 {patch_bytes} 字节。")
    print(
        f"停止原因  {summary['stop_reason']}。请求 {summary['model_requests']} 次，完整回复 {summary['model_responses']} 次，"
        f"整题耗时 {summary['agent_seconds']} 秒。"
    )
    show_check("独立验收", verdict)


def replay(directory):
    check_reference()
    baseline = read_archive(REFERENCE)
    migration = read_archive(directory)
    old, new = baseline[0][0], migration[0][0]
    doc_tools = [tool for tool in new["tools"] if tool["function"]["name"] == SearchMigrationDocs.name]
    shared_tools = [tool for tool in new["tools"] if tool not in doc_tools]
    same_conditions = (
        baseline[1]["group"] == "corecoder-generic"
        and migration[1]["group"] == "corecoder-migration"
        and len(doc_tools) == 1
        and new.get("guide_sha256") == GUIDE_SHA256
        and all(old[key] == new[key] for key in ("question", "context_tokens", "model"))
        and shared_tools == old["tools"]
        and all(
            baseline[1][key] == migration[1][key]
            for key in ("case", "base", "model", "endpoint", "budget", "attempts", "registry_sha256")
        )
        and all(
            baseline[2][key] == migration[2][key] for key in ("target", "expected_environment", "environment", "suite_sha256")
        )
    )
    if not same_conditions:
        raise ValueError("The two saved runs have different comparison conditions")
    print("回放已归档的两次运行。题面、基础提交、模型、预算、共同工具、验收环境和检查集均已核对。")
    print(f"给 Qwen 的原题\n{new['question']}")
    show_run("阶段三 · 通用版", baseline)
    show_run("阶段四 · 迁移版", migration)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--output", type=Path, help="New evidence directory (default: unique directory under .tmp)")
    modes.add_argument(
        "--replay", type=Path, nargs="?", const=ARCHIVE, help="Compare the saved runs offline (default: registered first run)"
    )
    modes.add_argument("--worker", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        sys.exit(worker(Path(args.worker[0]), float(args.worker[1])))
    if args.replay:
        replay(args.replay)
        sys.exit(0)
    check_reference()
    directory, summary = collect_run(args.output, [str(Path(__file__).resolve()), "--worker"], "corecoder-migration")
    print(f"正式运行结束  {summary['stop_reason']}，独立验收  {summary['verdict']['status']}，记录保存在 {directory}")
    if summary["stop_reason"] in {"worker_error", "interrupted", "check_error"} or summary["verdict"]["status"] == "error":
        sys.exit(2)
    sys.exit(0 if summary["verdict"]["status"] == "passed" else 1)
