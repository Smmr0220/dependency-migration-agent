"""Registration and lookup run against a local Git repository without starting a migration."""

import json
import os
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict

import pytest

from corecoder.llm import LLM
from corecoder.migration.runner import model_configuration
from corecoder.migration.service.registry import TaskRegistry, service_config
from corecoder.migration.service.worker import handle_job, job_run, run_service_worker
from corecoder.tools.run_public_checks import RepositoryChecks
from tests.test_repo_checks import git


@pytest.fixture
def open_client(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from corecoder.migration.service.api import create_app

    def open_again():
        return TestClient(create_app(tmp_path / "state #1"))

    return open_again


@pytest.fixture
def submission(tmp_path):
    repo = tmp_path / "orders repository"
    repo.mkdir()
    (repo / "orders.py").write_text("price = 10\n", encoding="utf-8")
    git(repo, "init", "-q")
    git(repo, "add", "orders.py")
    git(repo, "commit", "-qm", "Orders before migration")
    return {"repository": str(repo), "editable": ".", "old_python": sys.executable, "target_python": sys.executable,
            "check": ["python", "-m", "unittest"], "max_calls": 8}


def test_submit_and_read_pinned_task_after_reopening(tmp_path, submission, open_client, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Registration or lookup started migration work")

    monkeypatch.setattr(LLM, "chat", unexpected)
    monkeypatch.setattr(RepositoryChecks, "run", unexpected)
    repo = tmp_path / "orders repository"
    base = git(repo, "rev-parse", "HEAD").decode().strip()
    with open_client() as client:
        submitted = client.post("/tasks", json=submission, headers={"Idempotency-Key": "orders-1"})
        assert submitted.status_code == 202, submitted.text
        task_id = submitted.json()["task_id"]
        location = submitted.headers["Location"]
        assert location == f"/tasks/{task_id}"
        before = client.get(location)
        assert before.status_code == 200
        assert submitted.json()["status"] == before.json()["status"] == "queued"
        assert before.json()["rounds"] == 0 and before.json()["base"] == base
        assert before.json()["task_id"] == task_id

    repo.rename(tmp_path / "moved after submission")
    with open_client() as client:
        after = client.get(location)
        assert after.status_code == 200 and after.json() == before.json()
        assert client.get("/tasks/unknown").status_code == 404

    directory = tmp_path / "state #1"
    assert [p.name for p in directory.iterdir()] == ["tasks.sqlite3"]
    with closing(sqlite3.connect(directory / "tasks.sqlite3")) as db:
        key, request, task = db.execute("SELECT request_key, submission, task FROM tasks").fetchone()
    assert key == "orders-1" and json.loads(request)["max_calls"] == 8
    assert json.loads(request)["ref"] == "HEAD"
    assert json.loads(task)["commit"] == base
    assert json.loads(task)["command"] == submission["check"]
    assert json.loads(task)["old_python"] == sys.executable


@pytest.mark.parametrize("change", [
    {"ref": "missing-ref"}, {"editable": "../outside"}, {"editable": "missing.py"}, {"check": []},
    {"old_python": "missing-interpreter"}, {"max_calls": 0}, {"unknown_field": True},
])
def test_invalid_submission_creates_no_task(change, submission, open_client, tmp_path):
    with open_client() as client:
        result = client.post("/tasks", json=submission | change, headers={"Idempotency-Key": "bad"})
        assert result.status_code == 422, result.text
    with closing(sqlite3.connect(tmp_path / "state #1" / "tasks.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM tasks").fetchone() == (0,)


def test_registration_requires_a_new_nonempty_key(submission, open_client):
    with open_client() as client:
        for headers in ({}, {"Idempotency-Key": " "}):
            assert client.post("/tasks", json=submission, headers=headers).status_code == 422
        headers = {"Idempotency-Key": "already-registered"}
        assert client.post("/tasks", json=submission, headers=headers).status_code == 202
        conflict = client.post("/tasks", json=submission | {"goal": "Different work"}, headers=headers)
        assert conflict.status_code == 409


def test_source_subdirectory_is_an_editable_scope_not_a_clone_source(submission, open_client, tmp_path):
    repo = tmp_path / "orders repository"
    src = repo / "src"
    src.mkdir()
    (src / "model.py").write_text("price = 20\n", encoding="utf-8")
    git(repo, "add", "src")
    git(repo, "commit", "-qm", "Add a nested source package")
    with open_client() as client:
        headers = {"Idempotency-Key": "nested-scope"}
        wrong = client.post("/tasks", json=submission | {"repository": str(src)}, headers=headers)
        assert wrong.status_code == 422 and "Git root" in wrong.json()["detail"]
        right = client.post("/tasks", json=submission | {"editable": "src"}, headers=headers)
        assert right.status_code == 202
        bare = tmp_path / "bare.git"
        git(repo, "clone", "-q", "--bare", "--", str(repo), str(bare))
        result = client.post("/tasks", json=submission | {"repository": str(bare), "editable": "src"},
                             headers={"Idempotency-Key": "bare"})
        assert result.status_code == 202


def test_concurrent_retries_find_first_commit_even_when_branch_moves(tmp_path, submission, open_client):
    headers = {"Idempotency-Key": "unstable-connection"}
    with open_client() as client:
        with ThreadPoolExecutor(max_workers=8) as pool:
            replies = list(pool.map(lambda _: client.post("/tasks", headers=headers, json=submission), range(8)))
        assert sorted(r.status_code for r in replies) == [200] * 7 + [202]
        assert len({r.json()["task_id"] for r in replies}) == 1
        location = replies[0].headers["Location"]
        repo = tmp_path / "orders repository"
        base = git(repo, "rev-parse", "HEAD").decode().strip()
        git(repo, "commit", "--allow-empty", "-qm", "Advance HEAD")
        retry = client.post("/tasks", headers=headers, json=dict(reversed(submission.items())) | {"ref": "HEAD"})
        assert retry.status_code == 200 and retry.headers["Location"] == location
        assert client.get(location).json()["base"] == base != git(repo, "rev-parse", "HEAD").decode().strip()
        repo.rename(tmp_path / "offline")
        assert client.post("/tasks", headers=headers, json=submission).status_code == 200
        assert client.post("/tasks", headers=headers, json=submission | {"editable": "other"}).status_code == 409


def test_queued_71_database_upgrades_in_place(tmp_path, submission, open_client):
    from corecoder.migration.service.api import TaskSubmission

    directory = tmp_path / "state #1"
    directory.mkdir()
    old = TaskSubmission(**submission)
    task_id = "1" * 32
    with closing(sqlite3.connect(directory / "tasks.sqlite3")) as db, db:
        db.execute("""CREATE TABLE tasks(task_id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE,
                      submission TEXT NOT NULL, task TEXT NOT NULL, status TEXT DEFAULT 'queued',
                      rounds INTEGER DEFAULT 0, created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("INSERT INTO tasks(task_id,request_key,submission,task) VALUES (?,?,?,?)",
                   (task_id, "old", old.model_dump_json(), json.dumps(asdict(old.prepare()), default=os.fspath)))
    with open_client() as client:
        replay = client.post("/tasks", headers={"Idempotency-Key": "old"}, json=submission)
        assert replay.status_code == 200 and replay.json()["task_id"] == task_id
        assert client.get(f"/tasks/{task_id}").json()["attempt"] == 1
    defaults = model_configuration(service_config())
    claimed = TaskRegistry(directory).claim(defaults)
    assert claimed["task_id"] == task_id and json.loads(claimed["settings"]) == defaults


def test_missing_ready_directory_and_stale_resume_are_preserved(tmp_path, submission, open_client):
    directory = tmp_path / "state #1"
    store = TaskRegistry(directory)
    with open_client() as client:
        location = client.post("/tasks", headers={"Idempotency-Key": "one"}, json=submission).headers["Location"]
        job = store.claim({})
        with job_run(store, job, create=True):
            handle_job(store, store.running()[0], None, reconcile=True)
            assert client.get(location).json()["status"] == "running"  # The other writer still holds the task lock.
        original = store.run_directory(job["task_id"])
        original.rename(tmp_path / "removed-by-owner")
        handle_job(store, store.running()[0], None, reconcile=True)
        status = client.get(location).json()
        assert status["status"] == "needs_review" and "missing" in status["detail"]
        assert client.post(location + "/resume", json={"attempt": 1}).status_code == 202
        handle_job(store, store.claim({}), None)
        assert client.get(location).json()["status"] == "needs_review" and not original.exists()
        late = client.post(location + "/resume", json={"attempt": 1})
        assert late.status_code == 200 and late.json() == {"status": "needs_review", "task_id": job["task_id"], "attempt": 2}
        assert client.post(location + "/resume", json={"attempt": 3}).status_code == 409
        assert client.post("/tasks/missing/resume", json={"attempt": 1}).status_code == 404
        assert client.post(location + "/resume", json={"attempt": 0}).status_code == 422


def test_failed_task_artifacts_match_the_durable_report(submission, open_client, tmp_path, monkeypatch):
    monkeypatch.setattr(LLM, "chat", lambda *args: pytest.fail("Failing baseline should not call the model"))
    directory = tmp_path / "state #1"
    with open_client() as client:
        body = submission | {"check": ["python", "-c", "raise SystemExit(7)"]}
        location = client.post("/tasks", headers={"Idempotency-Key": "failed"}, json=body).headers["Location"]
        assert client.get(location + "/artifacts/report").status_code == 409
        assert client.get(location + "/artifacts/unknown").status_code == 404
        assert client.get("/tasks/unknown/artifacts/report").status_code == 404
        run_service_worker(directory, service_config(), once=True)
        status = client.get(location).json()
        assert status["status"] == "failed" and status["stop_reason"] == "baseline_failed"
        assert status["rounds"] == 0 and status["artifacts"] == ["patch", "report"]
        report = client.get(location + "/artifacts/report")
        assert report.status_code == 200 and report.json()["task_id"] == status["task_id"]
        patch = client.get(location + "/artifacts/patch")
        assert patch.status_code == 200 and patch.content == b""
        run = directory / "runs" / status["task_id"]
        (run / "candidate.patch").write_bytes(b"different content")
        assert client.get(location + "/artifacts/report").status_code == 409
        (run / "candidate.patch").write_bytes(patch.content)
        (run / "summary.json").write_bytes(b"{}")
        assert client.get(location + "/artifacts/patch").status_code == 409
        assert client.post(location + "/resume", json={"attempt": 1}).status_code == 200


def test_persistent_worker_waits_for_new_submissions(submission, open_client, tmp_path):
    directory = tmp_path / "state #1"
    with open_client() as client:
        proc = subprocess.Popen([sys.executable, "-m", "corecoder", "migration-worker", "--state-dir", str(directory)])
        try:
            deadline = time.monotonic() + 30
            while not (directory / "service-worker.lock").exists():
                assert proc.poll() is None and time.monotonic() < deadline
                time.sleep(0.05)
            body = submission | {"check": ["python", "-c", "raise SystemExit(7)"]}
            tasks = [client.post("/tasks", headers={"Idempotency-Key": key}, json=body).headers["Location"] for key in ("a", "b")]
            assert tasks[0] != tasks[1]
            while True:
                rows = [client.get(location).json() for location in tasks]
                if all(row["status"] == "failed" for row in rows):
                    break
                assert proc.poll() is None and time.monotonic() < deadline, rows
                time.sleep(0.05)
            assert all(row["attempt"] == 1 and row["stop_reason"] == "baseline_failed" for row in rows)
        finally:
            proc.terminate()
            proc.wait(timeout=10)
