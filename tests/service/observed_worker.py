"""Run the normal worker CLI with a test-only disk observer and a selected process interruption."""

import os
import signal
import sys
from pathlib import Path

from corecoder.cli import main
from corecoder.migration.execution import MigrationWorker
from corecoder.migration.service.registry import TaskRegistry
from tests.recovery.fault_worker import install_observer, observe_event, record


def observe():
    registry = Path(sys.argv[sys.argv.index("--state-dir") + 1]).resolve()
    task = os.environ["SERVICE_TEST_TASK"]
    install_observer(registry / "runs" / task, registry.parent / "observer.jsonl")
    claim = TaskRegistry.claim

    def observed_claim(store, defaults):
        job = claim(store, defaults)
        if job:
            record(event="claim", task_id=job["task_id"], attempt=job["attempt"])
            if os.environ.get("RECOVERY_BOUNDARY") == "claim":
                os.kill(os.getpid(), signal.SIGKILL)
        return job

    def observed_event(worker, event, **data):
        observe_event(worker, event, **data)
        if event == "check_registered":
            record(event="check_started", turn=data["call"])
        if event == "model_request" and data["call"] == 1 and os.environ.get("RECOVERY_BOUNDARY") == "pause":
            record(event="paused_for_api_restart")
            os.kill(os.getpid(), signal.SIGSTOP)

    TaskRegistry.claim = observed_claim
    MigrationWorker.emit = observed_event
    main()


if __name__ == "__main__":
    observe()
