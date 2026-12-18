"""Submit the GeoJSON case, restart the real API, then look up the same task over HTTP."""

import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[2]
INPUT = Path(__file__).with_name("geojson-submit.json")


class ModelProbe(BaseHTTPRequestHandler):
    def do_POST(self):
        self.server.model_requests.append(self.path)
        self.send_error(400, "No model is needed for task registration")

    do_GET = do_POST

    def log_message(self, *args):
        pass


@contextmanager
def api_process(directory, log_name, model_url, *, env_overrides=None):
    log_path = directory / log_name
    env = os.environ | {"OPENAI_BASE_URL": model_url, "CORECODER_BASE_URL": model_url,
                        "OPENAI_API_KEY": "local", "CORECODER_API_KEY": "local"} | (env_overrides or {})
    with log_path.open("w") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "corecoder", "serve-migrations", "--state-dir", str(directory / "registry"), "--port", "0"],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
        )
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and process.poll() is None:
            # Port 0 lets the operating system assign a free port to this particular process.
            match = re.search(r"Uvicorn running on (http://127\.0\.0\.1:\d+)", log_path.read_text())
            if match:
                yield process.pid, match.group(1)
                return
            time.sleep(0.05)
        raise RuntimeError(f"API did not start: {log_path.read_text()}")
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def request(url, data=None):
    headers = {"Content-Type": "application/json", "Idempotency-Key": "geojson-phase7-1"} if data is not None else {}
    with build_opener(ProxyHandler({})).open(Request(url, data=data, headers=headers), timeout=10) as reply:
        return {"status_code": reply.status, "location": reply.getheader("Location"), "body": json.load(reply)}


def main():
    scratch = ROOT / ".tmp"
    scratch.mkdir(exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="phase7-1-", dir=scratch))
    body = INPUT.read_bytes()
    print(f"Run directory: {directory}", flush=True)
    with HTTPServer(("127.0.0.1", 0), ModelProbe) as probe:
        probe.model_requests = []
        thread = threading.Thread(target=probe.serve_forever, daemon=True)
        thread.start()
        model_url = f"http://127.0.0.1:{probe.server_port}/v1"
        try:
            with api_process(directory, "first-api.log", model_url) as (first_pid, first_url):
                submitted = request(first_url + "/tasks", body)
                assert submitted["status_code"] == 202, submitted
                task_id = submitted["body"]["task_id"]
                location = submitted["location"]
                assert location == f"/tasks/{task_id}", submitted
                before = request(first_url + location)
            with api_process(directory, "second-api.log", model_url) as (second_pid, second_url):
                after = request(second_url + location)
        finally:
            probe.shutdown()
            thread.join()

    database = directory / "registry" / "tasks.sqlite3"
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT task_id, status, rounds FROM tasks").fetchall()
    assert first_pid != second_pid and before == after, (first_pid, second_pid, before, after)
    assert after["status_code"] == 200 and after["body"]["task_id"] == task_id
    assert after["body"]["status"] == "queued" and after["body"]["rounds"] == 0
    assert after["body"]["base"] == json.loads(body)["ref"]
    assert rows == [(task_id, "queued", 0)] and not probe.model_requests
    result = {"input": str(INPUT.relative_to(ROOT)), "request_key": "geojson-phase7-1",
              "api_pids": [first_pid, second_pid], "submit": submitted, "before_restart": before, "after_restart": after,
              "database": str(database.relative_to(ROOT)), "stored_tasks": len(rows), "model_http_requests": probe.model_requests}
    output = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
    (directory / "result.json").write_text(output, encoding="utf-8")
    print(output, end="")


if __name__ == "__main__":
    main()
