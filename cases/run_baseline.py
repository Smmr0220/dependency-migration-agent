"""Run the generic GeoJSON baseline once and independently verify the resulting patch."""

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from hashlib import sha256
from pathlib import Path

from baseline_worker import ENDPOINT, MODEL
from public_checks import PUBLIC_CASE, TARGET_PYTHON
from verify import CACHE, CASES, REGISTRY, git, prepare_checkout, suite_digest, verify


def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def supervise(command, checkout, deadline):
    """Stop this worker and its test children together, leaving its checkout to the parent."""
    with subprocess.Popen(command, cwd=checkout, start_new_session=True) as worker:
        try:
            return None, worker.wait(timeout=max(0, deadline - time.monotonic()))
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            try:
                os.killpg(worker.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            return ("wall_limit" if isinstance(exc, subprocess.TimeoutExpired) else "interrupted"), worker.wait()


def read_events(path):
    """A killed process can leave one unterminated line. Keep only committed JSONL records."""
    events = []
    partial_bytes = 0
    with path.open("a+b") as file:
        file.seek(0)
        for line in file:
            if not line.endswith(b"\n"):
                partial_bytes = len(line)
                file.truncate(file.tell() - partial_bytes)
                break
            events.append(json.loads(line))
    return events, partial_bytes


def measurements(events):
    requests = [e for e in events if e["event"] == "model_request"]
    responses = [e for e in events if e["event"] == "model_response"]
    usages = [e["usage"] for e in responses if e["usage"] and all(v is not None for v in e["usage"].values())]
    tools = [e for e in events if e["event"] == "tool_result"]
    public = []
    for event in tools:
        if event["name"] == "run_public_checks" and event["result"].startswith("{"):
            report = json.loads(event["result"])
            public.append({"call": event["call"], **{k: report[k] for k in ("status", "stage", "tests_run")}})
    return {
        "model_requests": len(requests),
        "requests_by_purpose": dict(Counter(e["purpose"] for e in requests)),
        "model_responses": len(responses),
        "requests_without_usage": len(requests) - len(usages),
        "reported_prompt_tokens": sum(u["prompt_tokens"] for u in usages),
        "reported_completion_tokens": sum(u["completion_tokens"] for u in usages),
        "tool_requests": sum(e["event"] == "tool_start" for e in events),
        "tool_results": dict(Counter(e["name"] for e in tools)),
        "confirmed_edits": sum(e["name"] == "edit_file" and e["result"].startswith("Edited ") for e in tools),
        "public_checks": public,
    }


def candidate_patch(checkout):
    return git(checkout, "diff", "--no-ext-diff", "--binary", "HEAD", "--")


def collect_run(output, worker_command, group):
    """Run a GeoJSON worker on the pinned snapshot, save its actual diff, and verify it on a second checkout."""
    registry_bytes = REGISTRY.read_bytes()
    registry = json.loads(registry_bytes)
    case = registry["cases"][PUBLIC_CASE]
    budget = registry["comparison"]["model_groups"]
    if not TARGET_PYTHON.is_file() or suite_digest(CASES / PUBLIC_CASE, case["tests"]) != case["suite_sha256"]:
        raise ValueError("Check the pinned V2 interpreter and registered public suite before starting")
    if output is None:
        CACHE.mkdir(exist_ok=True)
        output = Path(tempfile.mkdtemp(prefix=f"geojson-{group.removeprefix('corecoder-')}-", dir=CACHE))
    else:
        output = output.resolve()
        output.mkdir(parents=True, exist_ok=False)
    print(f"本次工件目录 {output}", flush=True)
    trace = output / "trace.jsonl"
    patch_file = output / "candidate.patch"
    with tempfile.TemporaryDirectory(prefix=f"{group}-") as directory:
        checkout = Path(directory) / "checkout"
        base = prepare_checkout(CASES / PUBLIC_CASE, case, checkout)
        if git(checkout, "status", "--porcelain"):
            raise ValueError("The initial checkout is dirty")
        started = time.monotonic()
        stop, worker_code = supervise(
            [sys.executable, "-B", *worker_command, str(trace), str(started)],
            checkout,
            started + budget["wall_seconds_per_task"],
        )
        task_seconds = round(time.monotonic() - started, 3)
        patch_file.write_bytes(candidate_patch(checkout))

    events, partial_bytes = read_events(trace)
    worker_stop = next((e for e in reversed(events) if e["event"] == "worker_stop"), {})
    reason = stop or worker_stop.get("reason", "worker_error")
    verification_start = time.monotonic()
    verdict = verify(registry, PUBLIC_CASE, "v2", patch_file, TARGET_PYTHON)
    verification_seconds = round(time.monotonic() - verification_start, 3)
    save_json(output / "verdict.json", verdict)
    summary = {
        "group": group,
        "case": PUBLIC_CASE,
        "split": case["split"],
        "base": base,
        "model": MODEL,
        "endpoint": ENDPOINT,
        "budget": budget,
        "attempts": 1,
        "registry_sha256": sha256(registry_bytes).hexdigest(),
        "patch_sha256": sha256(patch_file.read_bytes()).hexdigest(),
        "stop_reason": reason,
        "worker_exit": worker_code,
        "worker_error": worker_stop.get("error"),
        "agent_seconds": task_seconds,
        "verification_seconds": verification_seconds,
        "partial_log_bytes": partial_bytes,
        **measurements(events),
        "verdict": {k: verdict.get(k) for k in ("status", "stage", "tests_run", "changed_files", "candidate_tree")},
    }
    save_json(output / "summary.json", summary)
    return output, summary


def run(output):
    _, summary = collect_run(output, [str(CASES / "baseline_worker.py")], "corecoder-generic")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    status = summary["verdict"]["status"]
    if summary["stop_reason"] in {"worker_error", "interrupted"} or status == "error":
        return 2
    return 0 if status == "passed" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="New evidence directory (default: a unique directory under .tmp)")
    sys.exit(run(parser.parse_args().output))
