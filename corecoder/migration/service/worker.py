"""Deliver registered jobs to the existing migration engine on one host."""

import json
import sqlite3
import subprocess
import time
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from ...tools.scoped_source import CheckoutSources
from ..journal import NeedsReview
from ..repository import RepositoryTask
from ..run import RunBusy, _lock_worker, open_migration_run
from ..runner import configured_model, execute_run, model_configuration
from .registry import TaskRegistry


@contextmanager
def job_run(registry, job, *, create):
    task_id = job["task_id"]
    directory = registry.run_directory(task_id)
    task = json.loads(job["task"])
    submitted = json.loads(job["submission"])
    settings = json.loads(job["settings"]) | {k: submitted[k] for k in ("max_calls", "repeatable_check")}
    if submitted.get("completion_review"):
        settings["completion_review"] = True
    fresh = not directory.exists()
    if fresh:
        if job["ready"]:
            raise NeedsReview("Previously initialized task directory is missing")
        if not create:
            yield None, False
            return
        directory.parent.mkdir(mode=0o700, exist_ok=True)
        with TemporaryDirectory(dir=directory.parent, prefix=".initializing-") as temp:
            staged = Path(temp) / "run"
            with open_migration_run(staged, task=RepositoryTask.from_record(task), task_id=task_id,
                                    settings=settings | {"started": time.time()}):
                pass
            staged.rename(directory)
    with open_migration_run(directory, verify_on_open=False) as run:
        saved = run.snapshot()
        if (saved["id"] != task_id or saved["task"] != task or
                any(saved["settings"].get(key) != value for key, value in settings.items())):
            raise NeedsReview("Working directory does not match the registered task and model settings")
        if not run.journal.available():
            raise NeedsReview("Working directory has no migration journal")
        if not job["ready"]:
            registry.mark_ready(job)
        yield run, fresh


def handle_job(registry, job, model_factory, *, reconcile=False):
    rounds = job["rounds"]
    try:
        with job_run(registry, job, create=not reconcile) as (run, fresh):
            if run is not None:
                rounds = run.snapshot()["rounds"]
            if reconcile and (run is None or run.journal.progress()["final"] is None):
                if run and (run.workspace.exists() or run.workspace.is_symlink() or run.snapshot()["step"] != "preparing_workspace"):
                    run.verify_workspace()
                    run.journal.verify(CheckoutSources(run.workspace, json.loads(job["task"])["editable"]))
                registry.record(job, "interrupted", "worker_exited", rounds, "Previous worker exited before completion")
                return
            report = execute_run(run, model_factory, resumed=not fresh)
            reason = report["stop_reason"]
            status = {"checks_passed": "succeeded", "needs_review": "needs_review"}.get(reason, "failed")
            registry.record(job, status, reason, report["rounds"], report.get("detail"))
    except RunBusy:
        # A CLI recovery may still own this directory. Inspect again after it releases its lock.
        return
    except (NeedsReview, OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        registry.record(job, "needs_review", "needs_review", rounds, str(exc))


def run_service_worker(directory, config, *, once=False):
    registry = TaskRegistry(directory)
    factory = partial(configured_model, config)
    defaults = model_configuration(config)
    with (registry.directory / "service-worker.lock").open("a+b") as lock:
        try:
            _lock_worker(lock)
        except RunBusy as exc:
            raise RunBusy("A worker already owns this migration service") from exc
        while True:
            for unfinished in registry.running():
                handle_job(registry, unfinished, factory, reconcile=True)
            job = registry.claim(defaults)
            if job is not None:
                handle_job(registry, job, factory)
            if once:
                return
            if job is None:
                time.sleep(0.5)
