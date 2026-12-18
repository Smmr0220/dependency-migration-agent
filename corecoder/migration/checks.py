"""Identify checks across restarts and establish whether an interrupted command can run again."""

import json
import os
import subprocess
import tempfile
from dataclasses import asdict
from functools import partial
from hashlib import sha256
from pathlib import Path

from ..tools.run_public_checks import RepositoryChecks
from .journal import NeedsReview
from .repository import apply_candidate


def check_candidate(task, patch, baseline=False, *, logs=None, register_group=None):
    with tempfile.TemporaryDirectory(prefix="corecoder-migration-check-") as scratch:
        checkout = Path(scratch) / "source"
        sources = task.checkout(checkout)
        apply_candidate(sources, patch)
        save_log = None if logs is None else partial(
            logs.capture, environment="baseline" if baseline else "target", patch_sha256=sha256(patch).hexdigest(),
        )
        report = RepositoryChecks(task, checkout, baseline=baseline).run(save_log=save_log, register_group=register_group)
        output = report.get("output", report.get("detail", ""))
        log = report.get("check_log")
        if log and log["diagnostic_lines"]:
            output = logs.read_lines(log["check_id"], *log["diagnostic_lines"]).decode(errors="replace")
        return report, output.replace(str(checkout) + "/", "")


def check_identity(task, baseline):
    python = task.old_python if baseline else task.target_python
    probe = ("import importlib.metadata as m,json,platform,sys; "
             "print(json.dumps([platform.python_version(),sys.implementation.name,"
             "sorted((d.metadata.get('Name') or '',d.version) for d in m.distributions())]))")
    environment = subprocess.check_output([python, "-I", "-c", probe], timeout=task.timeout)
    fields = asdict(task)
    if not task.upgrades:
        fields.pop("upgrades")  # Old run receipts were hashed before this optional field existed.
    key = sha256(json.dumps(fields, sort_keys=True, default=os.fspath).encode())
    for upgrade in task.upgrades:
        if upgrade.guide and sha256(upgrade.guide.read_bytes()).hexdigest() != upgrade.guide_sha256:
            raise ValueError(f"Registered migration guide changed: {upgrade.guide}")
    key.update(str(python).encode() + environment)
    # Explicitly mounted check code and data can change even when the Git commit stays the same.
    for root in task.dependencies:
        if not root.is_dir():
            raise ValueError(f"Missing dependency directory: {root}")
        for directory, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in {".git", "__pycache__"})
            for name in sorted(files):
                if name.endswith((".pyc", ".pyo")):
                    continue
                path = Path(directory) / name
                if path.is_file():
                    with path.open("rb") as file:
                        content = sha256()
                        for chunk in iter(lambda: file.read(131072), b""):
                            content.update(chunk)
                    key.update(os.fsencode(path.relative_to(root)) + b"\0" + content.digest())
    return key.hexdigest()


def boot_id():
    path = Path("/proc/sys/kernel/random/boot_id")
    return path.read_text().strip() if path.is_file() else None


def pid_namespace():
    path = Path("/proc/self/ns/pid")
    return os.readlink(path) if path.is_symlink() else None


def confirm_repeatable(active, repeatable):
    if not repeatable or not boot_id() or not active["boot"]:
        raise NeedsReview("Incomplete check: its external effects are unknown. Automatic retry requires a task registered "
                          "with --repeatable-check on Linux.")
    group = active["group"]
    if group is None or active["boot"] != boot_id():
        return
    if not active.get("namespace") or active["namespace"] != pid_namespace():
        raise NeedsReview("Cannot inspect the old check from a different PID namespace")
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return
    except PermissionError as exc:
        raise NeedsReview(f"Cannot confirm that old check process group {group} has ended") from exc
    raise NeedsReview(f"Old check process group {group} still exists. Wait for it to exit before resuming.")
