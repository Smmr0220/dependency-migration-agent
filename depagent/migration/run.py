"""Own one on-disk migration run and reopen its original working copy."""

import errno
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from ..tools.scoped_source import CheckoutSources
from .journal import MigrationJournal
from .repository import _git


class RunBusy(ValueError):
    pass


def _lock_worker(stream):
    # Closing the descriptor releases ownership, even if the worker is killed.
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            raise RunBusy("Migration task is already running") from exc
        raise


class MigrationRun:
    def __init__(self, directory, db):
        self.workspace = directory / "work"
        self._db = db
        self.journal = MigrationJournal(db)

    def snapshot(self):
        row = self._db.execute("SELECT id, task, settings, step, rounds FROM run").fetchone()
        if row is None:
            raise ValueError("Migration task initialization is incomplete")
        task_id, task, settings, step, rounds = row
        return {"id": task_id, "task": json.loads(task), "settings": json.loads(settings),
                "workspace": str(self.workspace), "step": step, "rounds": rounds}

    def mark(self, step, rounds):
        with self._db:
            self._db.execute("UPDATE run SET step = ?, rounds = ?", (step, rounds))

    def create_workspace(self, task):
        # Publish only a fully checked-out copy. A failed clone never looks ready to reopen.
        with TemporaryDirectory(dir=self.workspace.parent, prefix=".checkout-") as scratch:
            staged = Path(scratch) / "work"
            task.checkout(staged)
            staged.rename(self.workspace)
        return CheckoutSources(self.workspace, str(task.editable))

    def verify_workspace(self):
        git_dir = self.workspace / ".git"
        if self.workspace.is_symlink() or git_dir.is_symlink() or not git_dir.is_dir():
            raise ValueError("Missing or invalid migration working copy")
        top = os.fsdecode(_git(self.workspace, "rev-parse", "--show-toplevel").removesuffix(b"\n"))
        base = _git(self.workspace, "rev-parse", "HEAD").decode().strip()
        if Path(top).resolve() != self.workspace or base != self.snapshot()["task"]["commit"]:
            raise ValueError("Migration working copy does not match the recorded base commit")


@contextmanager
def open_migration_run(directory, *, task=None, settings=None, task_id=None, verify_on_open=True):
    """Supply a task to create a new run, or just its directory to take it over."""
    directory = Path(directory).resolve()
    creating = task is not None
    database = directory / "state.sqlite3"
    lock = directory / "worker.lock"
    if creating:
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    elif not all(p.is_file() and not p.is_symlink() for p in (database, lock)):
        raise ValueError("This directory has no initialized migration state")

    # Keep the lock file across runs. Two workers must always lock the same inode.
    with lock.open("x+b" if creating else "r+b") as stream:
        _lock_worker(stream)
        mode = "rwc" if creating else "rw"
        with closing(sqlite3.connect(f"{database.as_uri()}?mode={mode}", uri=True)) as db:
            run = MigrationRun(directory, db)
            if creating:
                with db:
                    db.execute("CREATE TABLE run (id TEXT PRIMARY KEY, task TEXT NOT NULL, settings TEXT NOT NULL, "
                               "step TEXT NOT NULL, rounds INTEGER NOT NULL)")
                    db.execute("INSERT INTO run VALUES (?, ?, ?, 'preparing_workspace', 0)",
                               (task_id or uuid4().hex, json.dumps(asdict(task), default=os.fspath), json.dumps(settings or {})))
                run.journal.initialize()
            elif verify_on_open and (run.workspace.exists() or run.snapshot()["step"] != "preparing_workspace"):
                run.verify_workspace()
            yield run
