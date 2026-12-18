"""Check recorded plans, edits and retests from the single-repair experiment."""

import json
import re
from hashlib import sha256
from pathlib import Path

from baseline_worker import OrderedEditsAgent
from public_checks import PUBLIC_CASE, RunPublicChecks

from corecoder.tools.scoped_source import SourceEditTool, SourceReadTool
from corecoder.tools.search_migration_docs import SearchMigrationDocs

ARCHIVE = Path(__file__).resolve().parents[1] / "fixtures/geojson/repair"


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
