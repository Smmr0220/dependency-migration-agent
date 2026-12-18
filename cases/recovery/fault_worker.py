"""Test-only subprocess. Observe actual worktree replacements and kill at a real, durable boundary."""

import json
import os
import signal
import sys
from pathlib import Path

from corecoder.cli import main
from corecoder.llm import LLMResponse, ToolCall
from corecoder.migration import runner as migrate_repo
from corecoder.migration.execution import MigrationWorker

HERE = Path(__file__).resolve().parent
REFERENCE = HERE.parent / "context/phase5-acceptance/migration-01"


def record(**fields):
    with observation.open("a", encoding="utf-8") as dest:
        dest.write(json.dumps({"pid": os.getpid(), **fields}, ensure_ascii=False) + "\n")


class ArchivedDecisions:
    def __init__(self, model, **kwargs):
        self.model = model
        self.extra = kwargs
        self.decisions = {e["call"]: e["message"] for e in map(json.loads, (REFERENCE / "trace.jsonl").read_text().splitlines())
                          if e["event"] == "model_response"}
        self.turn = 0

    def chat(self, messages, tools):
        message = self.decisions[self.turn]
        return LLMResponse(content=message["content"], tool_calls=[
            ToolCall(c["id"], c["function"]["name"], json.loads(c["function"]["arguments"])) for c in message["tool_calls"]
        ])


replace = Path.replace
emit = MigrationWorker.emit


def observe_replace(path, target):
    dest = Path(target)
    observed = dest.is_relative_to(output / "work") and dest.suffix == ".py"
    before = dest.stat().st_ino if observed else None
    result = replace(path, target)
    if observed:
        record(event="disk_replace", file=dest.relative_to(output / "work").as_posix(),
               old_inode=before, new_inode=dest.stat().st_ino)
    return result


def observe_event(worker, event, **data):
    emit(worker, event, **data)
    if event == "model_request":
        if isinstance(worker.llm, ArchivedDecisions):
            worker.llm.turn = data["call"]
        record(event=event, turn=data["call"])
    elif event in ("baseline", "check"):
        record(event=event, turn=data["call"], status=data["report"]["status"])
    boundary = os.environ.get("RECOVERY_BOUNDARY")
    at_check = event == "check" and data["call"] > 0 and boundary == "saved_check"
    if at_check or boundary == event:
        action = os.environ.get("RECOVERY_SIGNAL", "KILL")
        record(event="interrupt", boundary=boundary, turn=data.get("call"), signal=action)
        os.kill(os.getpid(), {"KILL": signal.SIGKILL, "STOP": signal.SIGSTOP}[action])


def install_observer(directory, logfile):
    global output, observation
    output, observation = directory, logfile
    if os.environ.get("RECOVERY_DECISIONS") == "archived":
        migrate_repo.LLM = ArchivedDecisions
    Path.replace = observe_replace
    MigrationWorker.emit = observe_event


if __name__ == "__main__":
    arguments = sys.argv[1:]
    directory = Path(arguments[arguments.index("--output") + 1] if "--output" in arguments else arguments[-1]).resolve()
    install_observer(directory, directory.parent / (directory.name + ".observer.jsonl"))
    main()
