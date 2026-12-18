"""Persistent registrations for the local migration service."""

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from ...config import Config
from ..execution import json_bytes
from ..journal import NeedsReview, digest
from ..repository import LEGACY_GOAL


def service_config():
    config = Config.from_env()
    config.model = os.getenv("CORECODER_MODEL", "qwen38-flash-next")
    config.base_url = config.base_url or "http://127.0.0.1:8000/v1"
    config.max_context_tokens = int(os.getenv("CORECODER_MAX_CONTEXT", "16384"))
    config.max_tokens = int(os.getenv("CORECODER_MAX_TOKENS", "3072"))
    return config


class SubmissionKeyInUse(ValueError):
    pass


class TaskRegistry:
    def __init__(self, directory: Path):
        directory = directory.expanduser().resolve()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.database = directory / "tasks.sqlite3"
        self.directory = directory
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    request_key TEXT NOT NULL UNIQUE,
                    submission TEXT NOT NULL,
                    task TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    rounds INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                )
            """)
            columns = {r[1] for r in db.execute("PRAGMA table_info(tasks)")}
            if "request_sha256" not in columns:
                db.execute("ALTER TABLE tasks ADD COLUMN request_sha256 TEXT")
                for task_id, submitted in db.execute("SELECT task_id, submission FROM tasks").fetchall():
                    fingerprint = self.fingerprint(json.loads(submitted))
                    db.execute("UPDATE tasks SET request_sha256=? WHERE task_id=?", (fingerprint, task_id))
            for name, definition in (("settings", "TEXT"), ("attempt", "INTEGER NOT NULL DEFAULT 1"),
                                     ("ready", "INTEGER NOT NULL DEFAULT 0"), ("reason", "TEXT"), ("detail", "TEXT"),
                                     ("updated_at", "TEXT")):
                if name not in columns:
                    db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {definition}")

    @contextmanager
    def connect(self, *, readonly=False):
        mode = "ro" if readonly else "rw"
        with closing(sqlite3.connect(f"{self.database.as_uri()}?mode={mode}", uri=True)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def run_directory(self, task_id):
        parent = self.directory / "runs"
        directory = parent / task_id
        if parent.is_symlink() or directory.is_symlink():
            raise NeedsReview("Task directory is a symbolic link")
        return directory

    @staticmethod
    def fingerprint(submission):
        if not submission.get("completion_review"):
            submission = {k: v for k, v in submission.items() if k != "completion_review"}
        if submission.get("upgrades") is None:
            # A retry of a pre-upgrades HTTP request must keep its original idempotency key.
            submission = {k: v for k, v in submission.items() if k != "upgrades"}
            submission["goal"] = submission.get("goal") or LEGACY_GOAL
        encoded = json.dumps(submission, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return digest(encoded.encode())

    def register(self, key, submission, prepare, settings):
        fingerprint = self.fingerprint(submission)

        def existing(db):
            row = db.execute("SELECT task_id,status,request_sha256 FROM tasks WHERE request_key=?", (key,)).fetchone()
            if row and row[2] != fingerprint:
                raise SubmissionKeyInUse("This submission key belongs to a different request")
            if row:
                return {"task_id": row[0], "status": row[1]}

        with self.connect() as db:
            if previous := existing(db):
                return previous, False
            try:
                task = prepare()  # No database write lock while Git validates a new request.
            except (OSError, ValueError):
                if previous := existing(db):
                    return previous, False
                raise
            task_id = uuid4().hex
            inserted = db.execute("""
                INSERT INTO tasks (task_id, request_key, request_sha256, submission, task, settings)
                VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(request_key) DO NOTHING
            """, (task_id, key, fingerprint, json.dumps(submission, ensure_ascii=False),
                  json.dumps(asdict(task), default=os.fspath, ensure_ascii=False), json.dumps(settings)))
            if not inserted.rowcount:
                return existing(db), False
        return {"task_id": task_id, "status": "queued"}, True

    def get(self, task_id: str) -> dict | None:
        with self.connect(readonly=True) as db:
            row = db.execute("""
                SELECT task_id, status, rounds, created_at, COALESCE(updated_at,created_at) AS updated_at,
                       task, ready, attempt, reason AS stop_reason, detail FROM tasks WHERE task_id=?
            """, (task_id,)).fetchone()
        if row is None:
            return None
        saved = dict(row)
        saved["base"] = json.loads(saved.pop("task"))["commit"]
        ready = saved.pop("ready")
        saved["step"] = saved["stop_reason"] or saved["status"]
        saved["artifacts"] = ["patch", "report"] if saved["status"] in ("succeeded", "failed") else []
        if ready and saved["status"] not in ("succeeded", "failed"):
            try:
                with self.read_state(task_id) as state:
                    progress = state.execute("SELECT id,step,rounds FROM run").fetchone()
                    if progress is None or progress[0] != task_id:
                        raise NeedsReview("Unexpected task identity in the working directory")
                    saved.update(step=progress[1], rounds=progress[2])
            except (sqlite3.Error, NeedsReview, OSError) as exc:
                saved["detail"] = saved["detail"] or str(exc)
        return saved

    @contextmanager
    def read_state(self, task_id):
        path = self.run_directory(task_id) / "state.sqlite3"
        if path.is_symlink() or not path.is_file():
            raise NeedsReview("Missing or invalid task database")
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as state:
            yield state

    def claim(self, defaults):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT task_id FROM tasks WHERE status='queued'
                                ORDER BY COALESCE(updated_at, created_at),rowid LIMIT 1""").fetchone()
            if row is None:
                return None
            db.execute("""UPDATE tasks SET status='running',settings=COALESCE(settings,?),
                          updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE task_id=?""",
                       (json.dumps(defaults), row[0]))
            return dict(db.execute("SELECT * FROM tasks WHERE task_id=?", (row[0],)).fetchone())

    def running(self):
        with self.connect(readonly=True) as db:
            return [dict(row) for row in db.execute("SELECT * FROM tasks WHERE status='running'")]

    def mark_ready(self, job):
        with self.connect() as db:
            changed = db.execute("UPDATE tasks SET ready=1 WHERE task_id=? AND attempt=? AND status='running'",
                                 (job["task_id"], job["attempt"]))
            if changed.rowcount != 1:
                raise NeedsReview("The worker no longer owns this task attempt")

    def record(self, job, status, reason, rounds, detail=None):
        with self.connect() as db:
            db.execute("""UPDATE tasks SET status=?,reason=?,rounds=?,detail=?,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
                          WHERE task_id=? AND attempt=? AND status='running'""",
                       (status, reason, rounds, detail, job["task_id"], job["attempt"]))

    def resume(self, task_id, attempt):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status,attempt FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                return None, False
            if attempt > row["attempt"]:
                raise ValueError("Attempt is newer than the recorded task")
            accepted = attempt == row["attempt"] and row["status"] in ("interrupted", "needs_review")
            if accepted:
                db.execute("""UPDATE tasks SET status='queued',attempt=attempt+1,reason=NULL,detail=NULL,
                              updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE task_id=?""", (task_id,))
                return {"task_id": task_id, "status": "queued", "attempt": attempt + 1}, True
            return {"task_id": task_id, **dict(row)}, False

    def artifact(self, task_id, kind):
        if kind not in ("report", "patch"):
            raise KeyError(kind)
        status = self.get(task_id)
        if status is None:
            raise KeyError(task_id)
        if status["status"] not in ("succeeded", "failed"):
            raise NeedsReview(f"Final artifacts are unavailable while the task is {status['status']}")
        try:
            directory = self.run_directory(task_id)
            with self.read_state(task_id) as state:
                row = state.execute("SELECT run.id, progress.value FROM run CROSS JOIN progress").fetchone()
            if row is None or row[0] != task_id:
                raise NeedsReview("Final record belongs to another task")
            final = json.loads(row[1])["final"]
            report_path, patch_path = directory / "summary.json", directory / "candidate.patch"
            if any(p.is_symlink() or not p.is_file() for p in (report_path, patch_path)):
                raise NeedsReview("Missing or invalid final artifacts")
            report, patch = report_path.read_bytes(), patch_path.read_bytes()
            if (not final or final["task_id"] != task_id or final["base"] != status["base"]
                    or final["stop_reason"] != status["stop_reason"] or final["rounds"] != status["rounds"]
                    or report != json_bytes(final) or digest(patch) != final["patch_sha256"]):
                raise NeedsReview("Published artifacts do not match the durable final record")
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            raise NeedsReview(f"Cannot verify final artifacts: {exc}") from exc
        return report if kind == "report" else patch
