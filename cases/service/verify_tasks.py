"""Exercise the task service over HTTP, kill its worker, and verify the downloaded patch independently."""

import argparse
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from hashlib import sha256
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from cases.recovery.verify_recovery import REFERENCE, repo_args, save
from cases.service.verify_registration import INPUT, ROOT, api_process

MODEL_URL = "http://127.0.0.1:8000/v1"


def http(url, body=None, *, key=None, raw=False):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Idempotency-Key"] = key
    request = Request(url, data=None if body is None else json.dumps(body).encode(), headers=headers)
    try:
        reply = build_opener(ProxyHandler({})).open(request, timeout=15)
    except HTTPError as exc:
        reply = exc
    with reply:
        data = reply.read()
        return reply.status, data if raw else json.loads(data)


@contextmanager
def worker(root, task_id, env, boundary=""):
    with (root / "workers.log").open("a") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "cases.service.observed_worker", "migration-worker", "--once", "--state-dir", str(root / "registry")],
            cwd=ROOT, env=os.environ | env | {"SERVICE_TEST_TASK": task_id, "RECOVERY_BOUNDARY": boundary},
            stdout=log, stderr=subprocess.STDOUT)
    try:
        yield process
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def events(root):
    path = root / "observer.jsonl"
    return [json.loads(line) for line in path.read_bytes().splitlines(keepends=True) if line.endswith(b"\n")] if path.exists() else []


def counts(root):
    seen = [event["event"] for event in events(root)]
    return {key: seen.count(key) for key in ("claim", "model_request", "disk_replace", "check_started")}


def wait_event(root, event, minimum=1):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if sum(e["event"] == event for e in events(root)) >= minimum:
            return
        time.sleep(0.05)
    raise RuntimeError(f"Worker did not reach {event}: {root / 'workers.log'}")


def verify(root, mode, scenario):
    root.mkdir(parents=True, exist_ok=False)
    model = "qwen38-flash-next" if mode == "live" else "archived-decisions"
    env = {"CORECODER_MODEL": model, "CORECODER_MAX_CONTEXT": "16384", "CORECODER_MAX_TOKENS": "3072",
           "CORECODER_TEMPERATURE": "0", "OPENAI_BASE_URL": MODEL_URL, "CORECODER_API_KEY": "local",
           "NO_PROXY": "localhost,127.0.0.1", "no_proxy": "localhost,127.0.0.1", "RECOVERY_DECISIONS": mode,
           "RECOVERY_SIGNAL": "KILL"}
    body = json.loads(INPUT.read_bytes())
    key = "geojson-upgrade"
    result = {"mode": mode, "scenario": scenario, "model": model, "http": []}
    with ExitStack() as servers:
        def start_api(log):
            pid, url = servers.enter_context(api_process(root, log, MODEL_URL, env_overrides=env))
            result.setdefault("api_pids", []).append(pid)
            return url

        api = start_api("api.log")
        def call(path, expected, body=None, *, key=None):
            status, data = http(api + path, body, key=key)
            result["http"].append({"path": path, "code": status, "reply": data})
            assert status == expected, (path, status, data, expected)
            return data

        task_id = call("/tasks", 202, body, key=key)["task_id"]
        task = f"/tasks/{task_id}"
        run = root / "registry/runs" / task_id
        result["task_id"] = task_id
        assert call("/tasks", 200, body, key=key)["task_id"] == task_id
        call("/tasks", 409, body | {"editable": "."}, key=key)
        call(task + "/artifacts/patch", 409)
        boundary = {"continuous": "pause", "conflict": "edit_replaced"}.get(scenario, scenario)
        print(f"{mode} {scenario} {task_id} — {root}", flush=True)
        with worker(root, task_id, env, boundary) as first:
            if scenario == "continuous":
                wait_event(root, "paused_for_api_restart")
                before = counts(root)
                for _ in range(3):
                    progress = call(task, 200)
                    assert (progress["status"], progress["rounds"]) == ("running", 1)
                call(task + "/artifacts/patch", 409)
                with worker(root, task_id, env) as competitor:
                    competing_exit = competitor.wait(timeout=15)
                    assert competing_exit != 0
                assert counts(root) == before
                servers.close()
                os.kill(first.pid, signal.SIGCONT)
                wait_event(root, "model_request", 2)
                result["api_restart"] = {"paused_turn": progress["rounds"], "polls": 3, "measurements_while_paused": before,
                                         "competing_worker_exit": competing_exit, "before_api_restarts": counts(root)}
                api = start_api("api-restart.log")
                assert call(task, 200)["rounds"] >= 2
                assert first.wait() == 0
            else:
                assert first.wait() == -signal.SIGKILL, (root / "workers.log").read_text()[-1500:]
        if scenario != "continuous":
            result["before_reconcile"] = counts(root)
            result["at_exit"] = call(task, 200)
            call(task + "/artifacts/patch", 409)
            if scenario == "stop":
                with closing(sqlite3.connect(run / "state.sqlite3")) as db:
                    final_record = json.loads(db.execute("SELECT value FROM progress").fetchone()[0])["final"]
                result["unpublished"] = {"stored_stop_reason": final_record["stop_reason"],
                                         "patch_bytes_on_disk": (run / "candidate.patch").stat().st_size,
                                         "report_on_disk": (run / "summary.json").exists()}
                assert result["unpublished"]["patch_bytes_on_disk"] and not result["unpublished"]["report_on_disk"]
            if scenario in ("conflict", "edit_replaced"):
                with closing(sqlite3.connect(run / "state.sqlite3")) as db:
                    edit = db.execute("SELECT path,state,after_sha FROM edits ORDER BY turn LIMIT 1").fetchone()
                assert edit[1] == "prepared"
                path = run / "work" / edit[0]
                original = path.read_bytes()
                assert sha256(original).hexdigest() == edit[2]
                if scenario == "conflict":
                    foreign = original + b"\n# external working-copy change\n"
                    path.write_bytes(foreign)
            with worker(root, task_id, env) as restarted:
                assert restarted.wait() == 0
            current = call(task, 200)
            result["after_reconcile"] = counts(root)
            assert result["after_reconcile"] == result["before_reconcile"]
            if scenario == "stop":
                assert current["status"] == "succeeded"
            else:
                if scenario == "conflict":
                    assert current["status"] == "needs_review" and path.read_bytes() == foreign
                    path.write_bytes(original)  # The maintainer restores exactly the recorded version.
                else:
                    assert current["status"] == "interrupted"
                with ThreadPoolExecutor(2) as pool:
                    resumes = list(pool.map(lambda _: http(api + task + "/resume", {"attempt": current["attempt"]}), range(2)))
                result["parallel_resume"] = resumes
                assert sorted(code for code, _ in resumes) == [200, 202]
                assert {r["attempt"] for _, r in resumes} == {current["attempt"] + 1}
                with worker(root, task_id, env) as resumed:
                    assert resumed.wait() == 0
        final = call(task, 200)
        save(root / "http-result.json", result)
        assert final["status"] == "succeeded", (final, root)
        for kind, name in (("patch", "candidate.patch"), ("report", "summary.json")):
            code, data = http(api + task + "/artifacts/" + kind, raw=True)
            assert code == 200 and data == (run / name).read_bytes()
            (root / name).write_bytes(data)
            result.setdefault("downloads", {})[name] = {"code": code, "bytes": len(data), "sha256": sha256(data).hexdigest()}
        summary = json.loads((root / "summary.json").read_bytes())
        measured = counts(root)
        assert measured["model_request"] == summary["rounds"] and measured["disk_replace"] == summary["accepted_edits"]
        if scenario in ("edit_replaced", "conflict"):
            trace = (json.loads(line) for line in (run / "trace.jsonl").read_bytes().splitlines())
            assert any(e["event"] == "edit_applied" and e["action"] == "confirmed_existing_bytes" for e in trace)
        call(task + "/resume", 200, {"attempt": final["attempt"]})
        assert call("/tasks", 200, body, key=key)["task_id"] == task_id
        with worker(root, task_id, env) as idle:
            assert idle.wait() == 0
        final_counts = counts(root)
        assert measured == final_counts
    patch = (root / "candidate.patch").read_bytes()
    assert sha256(patch).hexdigest() == summary["patch_sha256"] and summary["task_id"] == task_id
    if mode == "archived":
        assert patch == (REFERENCE / "candidate.patch").read_bytes() and (summary["rounds"], measured["disk_replace"]) == (11, 3)
    external = subprocess.run([sys.executable, "-m", "corecoder", "check-repo", "--patch",
                               str(root / "candidate.patch"), *repo_args()], cwd=ROOT, capture_output=True, text=True, check=False)
    verified = json.loads(external.stdout)
    save(root / "independent.json", verified)
    assert external.returncode == 0 and verified["patch_sha256"] == summary["patch_sha256"]
    assert all(verified[r]["output"].count(" ... ok") == 4 and "Ran 4 tests" in verified[r]["output"] for r in ("baseline", "target"))
    result.update(measured=measured, terminal_retry_delta={k: final_counts[k] - v for k, v in measured.items()},
                  patch_sha256=summary["patch_sha256"], clean_tests={"baseline": 4, "target": 4},
                  seconds=summary["seconds"], stop_reason=summary["stop_reason"])
    save(root / "http-result.json", result)
    print(f"{mode} {scenario}: {measured}, independent V1/V2 4/4", flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("archived", "live"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    directory = args.output.resolve()
    directory.mkdir(parents=True, exist_ok=False)
    scenarios = ["edit_replaced"] if args.mode == "live" else ["continuous", "claim", "edit_replaced", "stop", "conflict"]
    for scenario in scenarios:
        verify(directory / scenario, args.mode, scenario)


if __name__ == "__main__":
    main()
