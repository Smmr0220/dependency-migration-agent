"""Historical plan/execute loop for scripted tests. The released agent uses corecoder.migration.agent."""

import json
from collections.abc import Callable, Sequence
from hashlib import sha256

from baseline_worker import CallLimit, OrderedEditsAgent
from public_checks import RunPublicChecks
from run_baseline import candidate_patch

from corecoder.tools.scoped_source import SourceEditTool

from .repair import failure_location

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


class MigrationLoop:
    def __init__(self, tests: Sequence[str], failure_signature: Callable[[dict], object]):
        if not tests:
            raise ValueError("A migration needs registered checks")
        self.tests = tuple(tests)
        self.failure_signature = failure_signature
        self.report: dict | None = None
        self.plan: str | None = None
        self.attempt = 0
        self.stop_reason: str | None = None
        self._previous_retest: tuple[object, str] | None = None

    def begin(self, plan: str) -> None:
        if self.stop_reason or self.plan or not self.report or self.report.get("status") != "failed" or not plan.strip():
            raise ValueError("A new plan requires an observed failure and an open planning step")
        self.attempt += 1
        self.plan = plan

    def observe(self, report: dict, patch_sha256: str) -> str:
        if self.stop_reason:
            raise ValueError("The migration already stopped")
        was_applying = self.plan is not None
        self.plan = None
        self.report = report
        if report.get("status") == "passed":
            tests = report.get("tests", {})
            passed_all = (
                set(tests) == set(self.tests)
                and report.get("tests_run") == len(self.tests)
                and all(outcome.get("status") == "passed" for outcome in tests.values())
            )
            self.stop_reason = "public_passed" if passed_all else "check_error"
        elif report.get("status") != "failed":
            self.stop_reason = "check_error"
        elif was_applying:
            current = self.failure_signature(report), patch_sha256
            if current == self._previous_retest:
                self.stop_reason = "stalled"
            self._previous_retest = current
        return self.stop_reason or ("replan" if was_applying else "inspect")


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
