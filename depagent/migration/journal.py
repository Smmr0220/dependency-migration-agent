"""Durable edit intents and verified file replacement for one migration working copy."""

import json
import os
from hashlib import sha256
from stat import S_IMODE

from ..tools.scoped_source import replace_checked
from .repository import _git


class NeedsReview(RuntimeError):
    """Stop before any further writes and preserve the working copy."""


def digest(data):
    return sha256(data).hexdigest()


class MigrationJournal:
    def __init__(self, db):
        self.db = db

    def initialize(self):
        with self.db:
            self.db.execute("CREATE TABLE progress (value TEXT NOT NULL)")
            self.db.execute("INSERT INTO progress VALUES (?)", (json.dumps({
                "checks": [], "active": None, "turn_state": {}, "usage": [0, 0], "final": None,
            }),))
            self.db.execute("""CREATE TABLE edits (
                turn INTEGER PRIMARY KEY, args TEXT NOT NULL, path TEXT NOT NULL, mode INTEGER NOT NULL,
                before_sha TEXT NOT NULL, after_sha TEXT NOT NULL, replacement BLOB NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('prepared','applied')))""")

    def available(self):
        return bool(self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='progress'").fetchone())

    def progress(self):
        if not self.available():
            raise NeedsReview("This older task has no edit journal. Keep its evidence and start a new migration.")
        return json.loads(self.db.execute("SELECT value FROM progress").fetchone()[0])

    def save(self, state, *, step=None, rounds=None):
        with self.db:
            self.db.execute("UPDATE progress SET value=?", (json.dumps(state, ensure_ascii=False),))
            if step is not None:
                self.db.execute("UPDATE run SET step=?, rounds=?", (step, rounds))

    def edits(self):
        return self.db.execute("SELECT turn,args,path,mode,before_sha,after_sha,state FROM edits ORDER BY turn").fetchall()

    def verify(self, sources):
        """Check ALL tracked changes before finishing even one interrupted edit."""
        staged = _git(sources.root, "diff", "--cached", "--name-only", "-z", "HEAD")
        if staged:
            first = staged.split(b"\0", 1)[0]
            raise NeedsReview(f"Unexpected staged change: {os.fsdecode(first)}")
        changed = _git(sources.root, "diff", "--no-renames", "--name-only", "-z", "HEAD")
        latest = {row[2]: row for row in self.edits()}
        foreign = sorted({os.fsdecode(name) for name in changed.split(b"\0") if name} - latest.keys())
        if foreign:
            raise NeedsReview(f"Unrecorded change in working copy: {foreign[0]}")
        for name, (_, _, _, mode, before, after, status) in latest.items():
            path = sources.root / name
            if not sources.allows(path) or S_IMODE(path.stat().st_mode) != mode:
                raise NeedsReview(f"Source path or permissions changed: {name}")
            actual = digest(path.read_bytes())
            if actual != after and (status != "prepared" or actual != before):
                raise NeedsReview(f"Source differs from recorded contents: {name} (actual SHA-256 {actual})")

    def install(self, turn, args, sources, path, before, replacement, mode, *, emit):
        name = path.relative_to(sources.root).as_posix()
        encoded = json.dumps(args, sort_keys=True, ensure_ascii=False)
        intent = (turn, encoded, name, mode, digest(before), digest(replacement))
        existing = self.db.execute(
            "SELECT turn,args,path,mode,before_sha,after_sha FROM edits WHERE turn=?", (turn,)
        ).fetchone()
        if existing is not None and intent != existing:
            raise NeedsReview(f"Conflicting arguments for edit at turn {turn}: {name}")
        self.verify(sources)
        if existing is None:
            if not sources.allows(path) or S_IMODE(path.stat().st_mode) != mode or path.read_bytes() != before:
                raise NeedsReview(f"Source changed before edit registration: {name}")
            with self.db:
                self.db.execute("INSERT INTO edits VALUES (?,?,?,?,?,?,?,'prepared')", (*intent, replacement))
            emit("edit_prepared", call=turn, file=name, before_sha256=intent[4], after_sha256=intent[5])
        self.finish_pending(sources, emit)

    def finish_pending(self, sources, emit):
        rows = self.db.execute("SELECT turn,path,mode,before_sha,after_sha,replacement FROM edits WHERE state='prepared'").fetchall()
        for turn, name, mode, before, after, replacement in rows:
            path = sources.root / name
            if not sources.allows(path) or S_IMODE(path.stat().st_mode) != mode or digest(replacement) != after:
                raise NeedsReview(f"Cannot confirm pending edit at {name}")
            current = path.read_bytes()
            if digest(current) == before:
                try:
                    replace_checked(sources, path, current, replacement, mode)
                except (OSError, ValueError) as exc:
                    raise NeedsReview(f"Pending edit at {name}: {exc}") from exc
                emit("edit_replaced", call=turn, file=name)
                action = "wrote_saved_bytes"
            elif digest(current) == after:
                action = "confirmed_existing_bytes"
            else:
                raise NeedsReview(f"Pending edit conflicts with current file: {name}")
            with self.db:
                self.db.execute("UPDATE edits SET state='applied' WHERE turn=?", (turn,))
                self.db.execute("UPDATE run SET step='target_check'")
            emit("edit_applied", call=turn, file=name, action=action)
