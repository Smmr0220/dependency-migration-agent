"""One model attempt. The evaluator supplies public inputs and enforces shared budgets."""

import argparse
import json
import os
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

from corecoder.agent import Agent
from corecoder.llm import LLM
from corecoder.migration import execution
from corecoder.migration.docs import GUIDE_PATH
from corecoder.migration.repository import RepositoryTask
from corecoder.migration.runner import run_migration
from corecoder.tools.base import Tool
from corecoder.tools.run_public_checks import RepositoryChecks
from corecoder.tools.scoped_source import SourceEditTool, SourceGrepTool, SourceReadTool


class Limit(Exception):
    pass


class RunLog:
    def __init__(self, path):
        self.file = path.open("x", encoding="utf-8", buffering=1)

    def emit(self, event, **fields):
        self.file.write(json.dumps(dict(event=event, **fields), ensure_ascii=False) + "\n")


class MeteredModel(LLM):
    def __init__(self, profile, limit, logs):
        super().__init__(
            model=profile["model"],
            base_url=profile["url"],
            api_key=os.getenv("PHASE8_MODEL_KEY", "local"),
            temperature=0,
            max_tokens=3072,
        )
        self.client = self.client.with_options(max_retries=0, timeout=240)
        self.limit, self.calls, self.logs = limit, 0, logs
        self.thinking = profile.get("thinking_token_budget")

    def _call_with_retry(self, params, max_retries=1):
        if self.calls >= self.limit:
            raise Limit("call_limit")
        self.calls += 1
        if self.thinking is not None:
            params["extra_body"] = dict(params.get("extra_body", {}), thinking_token_budget=self.thinking)
        sent = dict(params, messages=[{k: v for k, v in m.items() if k != "reasoning_content"} for m in params["messages"]])
        self.logs.emit("submission", call=self.calls, params=sent)
        return self.client.chat.completions.create(**params)

    def _drain(self, stream, on_token, on_reasoning):
        answer = super()._drain(stream, on_token, on_reasoning)
        self.logs.emit(
            "answer",
            call=self.calls,
            finish=answer.finish_reason,
            prompt_tokens=answer.prompt_tokens,
            completion_tokens=answer.completion_tokens,
            message={k: v for k, v in answer.message.items() if k != "reasoning_content"},
        )
        return answer


class GuideReader(Tool):
    name = "read_migration_guide"
    description = "Read lines of the official dependency guide. Supply offset and limit, or find literal text with query."
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {"query": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}},
    }

    def __init__(self, path):
        self.lines = path.read_text().splitlines()

    def execute(self, query="", offset=1, limit=40):
        rows = [(i, s) for i, s in enumerate(self.lines, 1) if i >= max(1, offset) and query.casefold() in s.casefold()]
        return "\n".join(f"{i} {s}" for i, s in rows[: max(1, min(limit, 100))]) or "No matching lines."


class PublicChecks(RepositoryChecks):
    def __init__(self, task, root, check_slot):
        super().__init__(task, root)
        self.check_slot = check_slot

    def execute(self):
        self.check_slot()
        return super().execute()


class LoggedAgent(Agent):
    def _exec_tool(self, tc):
        answer = super()._exec_tool(tc)
        self.llm.logs.emit("tool", call=self.llm.calls, name=tc.name, args=tc.arguments, result=answer)
        return answer

    def _exec_tools_parallel(self, calls, on_tool=None):
        if any(tc.name == "edit_file" for tc in calls):
            return [super(LoggedAgent, self)._exec_tools_parallel([tc], on_tool)[0] for tc in calls]
        return super()._exec_tools_parallel(calls, on_tool)


def attempt(group, task, folder, profile, budget):
    logs = RunLog(folder / "requests.jsonl")
    model = MeteredModel(profile, budget["calls"], logs)
    os.environ.pop("PHASE8_MODEL_KEY", None)
    count = 0

    def check_slot():
        nonlocal count
        if budget["target_checks"] is not None and count >= budget["target_checks"]:
            raise Limit("check_limit")
        count += 1
        logs.emit("target_check", number=count)

    try:
        if group == "migration":
            original = execution.check_candidate

            def measured(task, candidate, baseline=False, **kw):
                if not baseline:
                    check_slot()
                return original(task, candidate, baseline, **kw)

            with patch.object(execution, "check_candidate", measured):
                summary = run_migration(task, folder / "run", budget["calls"], model, context_window=16384, repeatable_check=True)
            logs.emit("stop", reason=summary["stop_reason"], detail=summary.get("detail"))
            return
        else:
            sources = task.checkout(folder / "work")
            check = PublicChecks(task, sources.root, check_slot)
            tools = [check, SourceGrepTool(sources), SourceReadTool(sources, include_version=True), SourceEditTool(sources)]
            for up in task.selected_upgrades:
                guide = up.guide or (GUIDE_PATH if up.package == "pydantic" and up.target_version == "2.0.2" else None)
                if guide:
                    tools.append(GuideReader(guide))
            old = RepositoryChecks(task, sources.root, baseline=True).run()
            if old["status"] != "passed":
                raise ValueError("Old environment failed before model call")
            first = check.execute()
            question = json.dumps(
                {
                    "goal": task.goal,
                    "upgrades": [u.versions() for u in task.selected_upgrades],
                    "editable": str(task.editable),
                    "sources": sorted(str(p.relative_to(sources.root)) for p in sources.paths),
                    "old_environment": old["environment"],
                    "target_public_check": json.loads(first),
                },
                ensure_ascii=False,
            )
            agent = LoggedAgent(model, tools=tools, max_rounds=budget["calls"], max_context_tokens=16384)
            answer = agent.chat(question + "\nUse the available tools to edit the authorized sources and verify the migration.")
            stop = "call_limit" if answer == "(reached maximum tool-call rounds)" else "model_final"
        logs.emit("stop", reason=stop)
    except Limit as exc:
        logs.emit("stop", reason=str(exc))
    except Exception as exc:  # noqa: BLE001 -- retain failed first attempts and their cause
        logs.emit("stop", reason="error", detail=f"{type(exc).__name__}: {exc}")
    finally:
        logs.file.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group", choices=["generic", "migration"])
    parser.add_argument("input", type=Path)
    args = parser.parse_args()
    public = json.loads(args.input.read_bytes())
    attempt(args.group, RepositoryTask.from_record(public["task"]), args.input.parent, public["model"], public["budget"])
