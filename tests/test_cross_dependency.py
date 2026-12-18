"""Exercise the submitted dependencies through the public task format, environments and Agent."""

import argparse
import json
import os
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from corecoder.llm import LLMResponse, ToolCall
from corecoder.migration.checks import check_identity
from corecoder.migration.cli import add_check_repo_parser, read_submission
from corecoder.migration.repository import RepositoryTask
from corecoder.migration.runner import run_migration
from corecoder.migration.submission import TaskSubmission
from corecoder.tools.run_public_checks import RepositoryChecks
from corecoder.tools.search_migration_docs import SearchMigrationDocs
from tests.test_repo_checks import git


@pytest.fixture
def two_upgrades(tmp_path):
    repo = tmp_path / "consumer"
    repo.mkdir()
    (repo / "app.py").write_text("from rendering import render\n")
    (repo / "test_app.py").write_text(
        "import unittest\nfrom app import render\nclass TestApp(unittest.TestCase):\n"
        "    def test_render(self): self.assertEqual(render('x'), '[x]')\n"
    )
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Consumer before dependency upgrade")
    guide = tmp_path / "changes.rst"
    guide.write_text("New API\n-------\n\nThe render function is now called draw.\n")
    versions = [("1.0", "2.0.2"), ("3.0", "4.0")]
    interpreters = []
    for i, name in enumerate(("old", "target")):
        prefix = tmp_path / name
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", prefix], check=True)
        python = prefix / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        site = Path(subprocess.check_output([python, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True).strip())
        for dist, nums in zip(("render-engine", "layout-kit"), versions):
            info = site / f"{dist.replace('-', '_')}-{nums[i]}.dist-info"
            info.mkdir()
            (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {dist}\nVersion: {nums[i]}\n")
        (site / "rendering.py").write_text(f"def {('render', 'draw')[i]}(s): return '[' + s + ']'\n")
        interpreters.append(python)
    return TaskSubmission(repository=repo, editable="app.py", old_python=interpreters[0], target_python=interpreters[1],
                          check=["python", "-m", "unittest", "test_app"],
                          upgrades=[{"package": "Render_Engine", "old_version": "1.0", "target_version": "2.0.2", "guide": guide},
                                    {"package": "layout-kit", "old_version": "3.0", "target_version": "4.0"}])


def test_two_upgrades_reach_model_lookup_edit_and_fresh_checks(two_upgrades, tmp_path):
    task = two_upgrades.prepare()
    assert RepositoryTask.from_record(json.loads(json.dumps(asdict(task), default=os.fspath))) == task

    class Model:
        model, extra = "scripted", {}

        def chat(self, messages, tools):
            assert "pydantic" not in json.dumps([messages, tools]).lower()
            state = json.loads(messages[-1]["content"])
            assert state["upgrades"] == [u.versions() for u in task.upgrades]
            if state["stage"] == "investigate":
                return LLMResponse(tool_calls=[
                    ToolCall("file", "read_file", {"file_path": "app.py", "reason": "read the failing import"}),
                    ToolCall("docs", "search_migration_docs", {"package": "render-engine", "query": ["render"], "reason": "look up API"}),
                ])
            result = next(json.loads(r["result"]) for r in state["observations"] if r["tool"] == "search_migration_docs")
            assert result["package"] == "render-engine" and result["sections"][0]["excerpt"].endswith("called draw.")
            return LLMResponse(tool_calls=[ToolCall("edit", "apply_source_edits", {
                "file_path": "app.py", "reason": "preserve consumer API", "changes": [
                    {"start": 1, "end": 1, "replacement": "from rendering import draw as render"}],
            })])

    report = run_migration(task, tmp_path / "job", 2, Model())
    assert (report["stop_reason"], report["rounds"], report["accepted_edits"]) == ("checks_passed", 2, 1)
    for env, versions in (("baseline", ["1.0", "3.0"]), ("target", ["2.0.2", "4.0"])):
        assert [report[env]["environment"][u.package] for u in task.upgrades] == versions
    assert not git(task.repository, "status", "--porcelain")


def test_wrong_second_package_and_changed_guide_are_detected(two_upgrades, tmp_path):
    task = two_upgrades.prepare()
    lookup = SearchMigrationDocs(upgrades=task.upgrades, target_python=task.target_python)
    assert json.loads(lookup.execute(["GenericModel"], "render-engine"))["sections"] == []
    assert json.loads(lookup.execute(["render"], "layout-kit")) == {
        "target_version": "4.0", "sections": [], "package": "layout-kit", "guide_available": False}
    with pytest.raises(ValueError, match="Select a distribution"):
        lookup.execute(["render"])
    broken = replace(task, upgrades=(task.upgrades[0], replace(task.upgrades[1], target_version="9")))
    checkout = task.checkout(tmp_path / "fresh").root
    report = RepositoryChecks(broken, checkout).run()
    assert report["stage"] == "environment" and "Expected layout-kit 9, found 4.0" in report["detail"]
    task.upgrades[0].guide.write_text("Replaced after submission")
    with pytest.raises(ValueError, match="guide changed"):
        check_identity(task, False)


def test_repeated_inline_flag_and_http_use_the_same_upgrades(two_upgrades):
    spec = two_upgrades
    parser = argparse.ArgumentParser()
    add_check_repo_parser(parser.add_subparsers(dest="command"))
    args = ["check-repo", str(spec.repository), "--editable", str(spec.editable), "--old-python", str(spec.old_python),
            "--target-python", str(spec.target_python)]
    for u in spec.upgrades:
        args.extend(["--upgrade", u.package, u.old_version, u.target_version])
    task = read_submission(parser.parse_args([*args, "--check", *spec.check])).prepare()
    assert [u.versions() for u in task.upgrades] == [u.versions() for u in spec.prepare().upgrades]
    assert "pydantic" not in task.goal.casefold()


def test_http_retry_and_worker_keep_the_submitted_dependencies(two_upgrades, tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from corecoder.migration.service.api import create_app
    from corecoder.migration.service.registry import TaskRegistry

    directory = tmp_path / "queue"
    request = two_upgrades.model_dump(mode="json")
    headers = {"Idempotency-Key": "two-packages"}
    with TestClient(create_app(directory)) as client:
        first = client.post("/tasks", json=request, headers=headers)
        assert first.status_code == 202
        repeated = client.post("/tasks", json=request, headers=headers)
        assert repeated.status_code == 200 and repeated.json()["task_id"] == first.json()["task_id"]
        request["upgrades"][1]["target_version"] = "9"
        assert client.post("/tasks", json=request, headers=headers).status_code == 409
    job = TaskRegistry(directory).claim({})
    assert RepositoryTask.from_record(json.loads(job["task"])) == two_upgrades.prepare()
