"""Check a maintainer's local Git snapshot in its old and target Python environments."""

import json
import os
import subprocess
import tempfile
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from ..tools.run_public_checks import RepositoryChecks
from ..tools.scoped_source import CheckoutSources, checkout_git_env
from .dependencies import DependencyUpgrade, legacy_upgrade

DEFAULT_GOAL = "Adapt the repository to the submitted dependency upgrades and pass the specified checks."
LEGACY_GOAL = "Migrate to Pydantic V2 and pass the specified checks."


def _git(cwd, *args, data=None):
    result = subprocess.run(["git", *args], cwd=cwd, env=checkout_git_env(), input=data, capture_output=True, check=False)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or f"git {args[0]} failed")
    return result.stdout


@dataclass(frozen=True)
class RepositoryTask:
    repository: Path
    commit: str
    editable: Path
    goal: str
    old_python: Path
    target_python: Path
    target_version: str | None
    command: tuple[str, ...]
    dependencies: tuple[Path, ...]
    timeout: int
    upgrades: tuple[DependencyUpgrade, ...] = ()

    @property
    def selected_upgrades(self):
        return self.upgrades or (legacy_upgrade(self.target_version),)

    @classmethod
    def from_record(cls, record):
        paths = {key: Path(record[key]) for key in ("repository", "editable", "old_python", "target_python")}
        upgrades = tuple(DependencyUpgrade(**(item | {"guide": Path(item["guide"]) if item.get("guide") else None}))
                         for item in record.get("upgrades", ()))
        return cls(**(record | paths | {"command": tuple(record["command"]), "dependencies": tuple(map(Path, record["dependencies"])),
                                        "upgrades": upgrades}))

    @classmethod
    def from_inputs(cls, *, repository, ref, editable, goal, old_python, target_python, target_version,
                    check, dependency_paths, timeout_seconds, upgrades=()):
        if not check or not check[0] or timeout_seconds <= 0:
            raise ValueError("Supply a test command after --check and a positive --timeout")
        if editable.is_absolute() or ".." in editable.parts:
            raise ValueError("--editable must be a path inside the repository")
        if upgrades and target_version is not None:
            raise ValueError("Use each upgrade's target_version instead of the legacy --target-version")
        upgrades = tuple(u.bind() for u in upgrades)
        if len({u.package for u in upgrades}) != len(upgrades):
            raise ValueError("List each distribution only once in upgrades")
        repository = repository.expanduser().resolve(strict=True)
        commit = _git(repository, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()
        dependencies = tuple(path.expanduser().resolve(strict=True) for path in dependency_paths)
        if any(not path.is_dir() for path in dependencies):
            raise ValueError("--dependency-path must name a directory")
        # A venv's interpreter can be a symlink. Preserve the path used to launch it.
        return cls(
            repository=repository, commit=commit, editable=editable, goal=goal,
            old_python=old_python.expanduser().absolute(), target_python=target_python.expanduser().absolute(),
            target_version=target_version, command=tuple(check), dependencies=dependencies, timeout=timeout_seconds, upgrades=upgrades,
        )

    def validate_registration(self):
        """Check a queued task against its Git snapshot without cloning or running repository code."""
        # rev-parse walks up from a package directory, but git clone needs the actual repository.
        git_dir = Path(os.fsdecode(_git(self.repository, "rev-parse", "--absolute-git-dir").removesuffix(b"\n")))
        if git_dir != self.repository:
            top = _git(self.repository, "rev-parse", "--show-toplevel").removesuffix(b"\n")
            if Path(os.fsdecode(top)) != self.repository:
                raise ValueError("repository must name the Git root; use editable for its source subdirectory")
        for interpreter in (self.old_python, self.target_python):
            if not interpreter.is_file() or not os.access(interpreter, os.X_OK):
                raise ValueError(f"Python interpreter is not executable: {interpreter}")
        entries = _git(self.repository, "--literal-pathspecs", "ls-tree", "-r", "-z", self.commit, "--", str(self.editable))
        if not any(entry.startswith((b"100644 blob ", b"100755 blob ")) and entry.endswith(b".py")
                   for entry in entries.split(b"\0")):
            raise ValueError(f"No tracked Python sources in {self.editable} at {self.commit}")

    def checkout(self, destination: Path) -> CheckoutSources:
        _git(destination.parent, "clone", "--quiet", "--no-hardlinks", "--no-checkout", "--", self.repository, destination)
        _git(destination, "checkout", "--quiet", "--detach", self.commit)
        sources = CheckoutSources(destination, str(self.editable))
        if not sources.paths:
            raise ValueError(f"No tracked Python sources in {self.editable} at {self.commit}")
        return sources


def apply_candidate(sources: CheckoutSources, patch: bytes) -> list[str]:
    """Ask Git for the affected files before changing the index or working tree."""
    if not patch:
        return []
    root = sources.root
    message = "Candidate may only modify the contents of existing Python files inside --editable"
    if _git(root, "apply", "--summary", "-", data=patch):  # creations, deletions, renames or mode changes
        raise ValueError(message)
    stats = _git(root, "apply", "--numstat", "-z", "-", data=patch).split(b"\0")
    changed = [os.fsdecode(entry.split(b"\t", 2)[2]) for entry in stats if entry]
    if not changed or any(not sources.allows(root / name) for name in changed):
        raise ValueError(message)
    _git(root, "apply", "--index", "--whitespace=nowarn", "-", data=patch)
    return changed


def check_repository(submission, patch_path) -> int:
    report = {"status": "error", "baseline": {"status": "not_run"}, "target": {"status": "not_run"}}
    try:
        task = submission.repository_task()
        patch = patch_path.read_bytes() if patch_path else b""
        report.update(
            repository=str(task.repository), base=task.commit, ref=submission.ref, editable=str(task.editable),
            goal=task.goal, check=task.command, upgrades=[u.versions() for u in task.selected_upgrades],
            dependency_paths=[str(path) for path in task.dependencies], timeout_seconds=task.timeout,
            patch_sha256=sha256(patch).hexdigest() if patch_path else None,
        )
        if len(task.selected_upgrades) == 1:
            report["target_version"] = task.selected_upgrades[0].target_version
        report["target"]["interpreter"] = str(task.target_python)
        with tempfile.TemporaryDirectory(prefix="corecoder-repo-") as tmp:
            baseline = Path(tmp) / "baseline"
            task.checkout(baseline)
            report["baseline"] = RepositoryChecks(task, baseline, baseline=True).run()
            if report["baseline"]["status"] == "passed":
                target = Path(tmp) / "target"
                sources = task.checkout(target)
                report["changed_files"] = apply_candidate(sources, patch)
                report["target"] = RepositoryChecks(task, target).run()
                report["status"] = {"passed": "checks_passed", "failed": "target_failed"}.get(report["target"]["status"], "error")
            else:
                report["status"] = "baseline_failed" if report["baseline"]["status"] == "failed" else "error"
    except (OSError, ValueError) as exc:
        report["detail"] = str(exc)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return {"checks_passed": 0, "target_failed": 1}.get(report["status"], 2)
