"""Run the checks registered for a task and capture their output in its chosen environment."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from .base import Tool
from .scoped_source import checkout_git_env

if TYPE_CHECKING:
    from ..migration.repository import RepositoryTask


def _environment(checkout, python, dependencies):
    env = checkout_git_env()
    for key in ("PYTHONHOME", "VIRTUAL_ENV", "CONDA_PREFIX", "CONDA_DEFAULT_ENV"):
        env.pop(key, None)
    prefix = python.parent.parent
    if (prefix / "pyvenv.cfg").is_file():
        env["VIRTUAL_ENV"] = str(prefix)
    if (prefix / "conda-meta").is_dir():
        env["CONDA_PREFIX"] = str(prefix)
        env["CONDA_DEFAULT_ENV"] = prefix.name
    env["PATH"] = os.pathsep.join([str(python.parent), env.get("PATH", os.defpath)])
    paths = [checkout]
    if (checkout / "src").is_dir():
        paths.append(checkout / "src")
    env["PYTHONPATH"] = os.pathsep.join(map(str, [*paths, *dependencies]))
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


@contextmanager
def _guarded_process(argv, options, register_group):
    if register_group is None or os.name != "posix":
        with subprocess.Popen(argv, **options) as process:
            yield process
        return
    # The child cannot exec the user's command until its process group is committed.
    # If the worker dies first, closing the pipe makes the gate exit without running the check.
    reader, writer = os.pipe()
    gate = ("import os,sys; fd=int(sys.argv[1]); go=os.read(fd,1); os.close(fd); "
            "os.execvpe(sys.argv[2],sys.argv[2:],os.environ) if go==b'1' else sys.exit(125)")
    with (os.fdopen(reader, "rb") as r, os.fdopen(writer, "wb", buffering=0) as w,
          subprocess.Popen([sys.executable, "-I", "-S", "-c", gate, str(reader), *argv],
                           pass_fds=(r.fileno(),), **options) as process):
        try:
            register_group(process.pid)
            w.write(b"1")
        finally:
            w.close()
        yield process


def _run_command(argv, cwd, env, timeout, *, save_log=None, register_group=None):
    with tempfile.TemporaryFile() as output:
        options = {"cwd": cwd, "env": env, "stdin": subprocess.DEVNULL, "stdout": output, "stderr": subprocess.STDOUT,
                   "start_new_session": os.name == "posix"}
        with _guarded_process(argv, options, register_group) as process:
            try:
                code = process.wait(timeout=timeout)
                status = "passed" if code == 0 else "failed"
            except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
                if os.name == "posix":
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    process.kill()
                code = process.wait()
                if isinstance(exc, KeyboardInterrupt):
                    raise
                status = "timeout"
        size = output.seek(0, os.SEEK_END)
        log = save_log(output, size) if save_log is not None else None
        start = max(0, size - 32768)
        output.seek(start)
        report = {
            "status": status, "returncode": code, "output": output.read(size - start).decode(errors="replace"),
            "omitted_output_bytes": start,
        }
        if log is not None:
            report["check_log"] = log
        return report


class RepositoryChecks(Tool):
    """The zero-argument tool operates on the task's current working copy, including local edits."""

    name = "run_public_checks"
    description = "Run the maintainer's test command in the current checkout and return its output and exit status."
    parameters: ClassVar[dict] = {"type": "object", "properties": {}, "additionalProperties": False}

    def __init__(self, task: RepositoryTask, checkout: Path, *, baseline: bool = False):
        self.task = task
        self.checkout = checkout
        self.python = task.old_python if baseline else task.target_python
        self.baseline = baseline

    def run(self, *, save_log=None, register_group=None):
        env = _environment(self.checkout, self.python, self.task.dependencies)
        argv = list(self.task.command)
        binary = Path(argv[0]).name.lower().removesuffix(".exe")
        if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", binary):
            argv[0] = str(self.python)
        elif binary in ("pytest", "py.test"):
            argv[:1] = [str(self.python), "-m", "pytest"]
        module = argv[2] if argv[:2] == [str(self.python), "-m"] and len(argv) > 2 else ""
        # Check installed distributions in the isolated interpreter first. The test runner itself
        # may live in the checkout or a test directory mounted by the maintainer.
        probe = """
import importlib.metadata as metadata
import importlib.util, json, platform, sys
versions = {}
for name in json.loads(sys.argv[1]):
    try:
        versions[name] = metadata.version(name)
    except metadata.PackageNotFoundError:
        versions[name] = None
sys.path[:0] = json.loads(sys.argv[3])
print(json.dumps([platform.python_version(), versions, not sys.argv[2] or importlib.util.find_spec(sys.argv[2]) is not None]))
"""
        report = {"status": "error", "stage": "environment", "interpreter": str(self.python)}
        try:
            upgrades = self.task.selected_upgrades
            probe_args = [json.dumps([u.package for u in upgrades]), module, json.dumps(env["PYTHONPATH"].split(os.pathsep))]
            info = _run_command([self.python, "-I", "-c", probe, *probe_args], self.checkout, env, self.task.timeout)
            if info["status"] != "passed":
                report.update(detail="Could not inspect the selected Python environment", probe=info)
                return report
            py_version, versions, has_runner = json.loads(info["output"].strip().splitlines()[-1])
            report["environment"] = {"python": py_version, **versions}
            for upgrade in upgrades:
                expected = upgrade.old_version if self.baseline else upgrade.target_version
                actual = versions[upgrade.package]
                if self.task.upgrades:
                    matches = actual == expected
                else:
                    major = "1" if self.baseline else "2"
                    matches = actual and actual.split(".")[0] == major and expected in (actual, major + ".x")
                if not matches:
                    report["detail"] = f"Expected {upgrade.package} {expected}, found {actual or 'not installed'}"
                    return report
            if not has_runner:
                report["detail"] = f"Missing check module {module!r} in {self.python}"
                return report
            report["stage"] = "command"
            result = _run_command(argv, self.checkout, env, self.task.timeout, save_log=save_log, register_group=register_group)
            empty_unittest = module == "unittest" and result["status"] == "passed" and re.search(
                r"(?m)^Ran 0 tests? in ", result["output"]
            )
            if empty_unittest or (module == "pytest" and result["returncode"] == 5):
                result["status"] = "no_tests"
            report.update(result)
        except (OSError, ValueError, IndexError) as exc:
            report["detail"] = str(exc)
        return report

    def execute(self) -> str:
        return json.dumps(self.run(), ensure_ascii=False)
