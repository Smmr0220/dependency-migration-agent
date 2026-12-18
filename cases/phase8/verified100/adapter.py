"""Connect the published target-only task to CoreCoder's normal model and source tools."""

import json
import re
import sys
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from packaging.utils import canonicalize_name

from suite import SUITE_TIMEOUT, test_env, test_outcome
from packages import requirements
from prepare import BASE, DATA_SHA, ROOT, git, save

sys.path.insert(1, str(ROOT / "cases/phase8"))

from corecoder.migration import execution
from corecoder.migration.dependencies import DependencyUpgrade
from corecoder.migration.repository import RepositoryTask
from corecoder.tools.run_public_checks import RepositoryChecks, _run_command
from corecoder.tools.scoped_source import CheckoutSources

GUIDE_URL = "https://raw.githubusercontent.com/python/cpython/v3.12.11/Doc/whatsnew/3.12.rst"
GUIDE = BASE / "assets/python-3.12.11.rst"
BUDGET = {"calls": 60, "target_checks": 10, "seconds": 1800}


def declared_packages(repo, pins):
    # Use the repository's public declarations. The authors' post-hoc related_modules labels never enter an input.
    files = [repo / name for name in ("setup.py", "setup.cfg", "pyproject.toml", "Pipfile")]
    files += list(repo.glob("requirements*.txt")) + list(repo.glob("requirements/*.txt"))
    declarations = "\n".join(p.read_text(errors="replace") for p in files if p.is_file())
    names = {canonicalize_name(n) for n in re.findall(r"[A-Za-z][A-Za-z0-9_.-]*", declarations)}
    return [(name, version) for name, version in (pin.split("==") for pin in pins) if name in names]


def make_task(row):
    repo = BASE / "original" / row["slug"]
    pins = requirements(row)
    old = row["reproduction_target_version"]
    target = row["migration_target_version"]
    published = {
        "status": "passed", "stage": "upstream_verified", "executed_locally": False,
        "source": "TimeMachine-bench Verified historical qualification", "dataset_sha256": DATA_SHA,
        "repository": row["repo_name"], "commit": row["commit_hash"], "environment": {"python": old},
        "date": row["reproduction_target_date"],
    }
    receipt = BASE / "assets" / row["id"] / "upstream-qualification.json"
    if receipt.exists():
        if json.loads(receipt.read_bytes()) != published:
            raise ValueError("Different previously registered historical qualification")
    else:
        save(receipt, published)
    upgrades = [DependencyUpgrade("python", old, target, GUIDE, GUIDE_URL, sha256(GUIDE.read_bytes()).hexdigest()).bind()]
    for name, version in declared_packages(repo, pins):
        if name != "python":
            upgrades.append(DependencyUpgrade(name, "historical version unpublished", version).bind())
    goal = (f"Migrate the production Python source to CPython {target} and the supplied target distribution versions. "
            f"Preserve the behavior exercised by the complete upstream {row['test_type']} test script. "
            "The published tests and setup are fixed. Target distributions: " + ", ".join(pins))
    return RepositoryTask(repository=repo, commit=git(repo, "rev-parse", "tm-harness^{commit}").stdout.strip(),
                          editable=Path("."), goal=goal, old_python=receipt, target_python=BASE / "target" / row["id"] / "bin/python",
                          target_version=None, command=("/bin/bash", "test_" + row["slug"] + ".sh"), dependencies=(),
                          timeout=SUITE_TIMEOUT, upgrades=tuple(upgrades))


def test_file(path, test_files):
    return (path.as_posix() in test_files or any(s.lower() in {"tests", "test", "testing"} for s in path.parts[:-1])
            or path.name in {"conftest.py", "setup.py"} or path.name.startswith("test_") or path.name.endswith("_test.py"))


@contextmanager
def official_checks(row, task):
    known = {s.strip() for s in row["test_files"].split(",")}
    original_sources = CheckoutSources.__init__
    def scoped(self, checkout, scope):
        original_sources(self, checkout, scope)
        self.paths = frozenset(p for p in self.paths if not test_file(p.relative_to(self.root), known))

    def run(check, *, save_log=None, register_group=None):
        if check.baseline:
            # This is the benchmark authors' qualification; no historical subprocess is launched here.
            return json.loads(check.task.old_python.read_bytes())
        result = _run_command(list(check.task.command), check.checkout, test_env(check.python, check.checkout),
                              check.task.timeout, save_log=save_log, register_group=register_group)
        counted = test_outcome(row, result["output"], result["returncode"])
        if result["status"] == "passed" and not counted["passed"]:
            result["status"] = "no_tests"
        result.update(stage="command", reported_tests=counted["reported_tests"], interpreter=str(check.python),
                      environment={"python": row["migration_target_version"]}, executed_locally=True)
        return result

    original_identity = execution.check_identity
    def identity(task, baseline):
        if baseline:
            return sha256(task.old_python.read_bytes()).hexdigest()
        return original_identity(task, False)

    with patch.object(CheckoutSources, "__init__", scoped), patch.object(RepositoryChecks, "run", run), patch.object(execution, "check_identity", identity):
        yield
