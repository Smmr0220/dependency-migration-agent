"""Run each frozen Agent/model pairing once. Retain raw patches, test output and usage."""

import argparse
import gzip
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

from grade import grade
from run_baseline import read_events, supervise
from screen import HERE, write
from tasks import CACHE, ROOT, load_tasks, task_for

LOCAL = {"model": "qwen38-flash-next", "url": "http://127.0.0.1:8000/v1", "thinking_token_budget": 2048}


def launch(folder, row, group, model, budget, task=None):
    task = task or task_for(row)
    folder.mkdir(parents=True, exist_ok=False)
    payload = {"task": asdict(task), "model": model, "budget": budget}
    entry = folder / "public-input.json"
    entry.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n")
    started = time.monotonic()
    stop, exitcode = supervise(
        [sys.executable, "-B", str(HERE / "worker.py"), group, str(entry)], ROOT, started + budget["seconds"]
    )
    seconds = round(time.monotonic() - started, 3)
    logs = folder / "requests.jsonl"
    if not logs.exists():
        raise RuntimeError(f"Worker failed before starting ({exitcode}): {folder}")
    events, partial = read_events(logs)
    last = next((e for e in reversed(events) if e["event"] == "stop"), {})
    stop = stop or last.get("reason", "worker_error")

    def counted(event):
        return [e for e in events if e["event"] == event]

    work = folder / ("run/work" if group == "migration" else "work")
    patch = folder / "candidate.patch"
    published = folder / "run/candidate.patch"
    if group == "migration":
        patch.write_bytes(published.read_bytes() if published.exists() else b"")
    else:
        patch.write_bytes(
            subprocess.check_output(["git", "-C", work, "diff", "--no-ext-diff", "--binary", "HEAD", "--"])
            if work.is_dir()
            else b""
        )
    answers = counted("answer")
    return {
        "id": row["id"],
        "group": group,
        "model": model["model"],
        "seconds": seconds,
        "stop": stop,
        "worker_exit": exitcode,
        "detail": last.get("detail"),
        "partial_trace_bytes": partial,
        "requests": len(counted("submission")),
        "responses": len(answers),
        "public_checks": len(counted("target_check")),
        "prompt_tokens": sum(e["prompt_tokens"] for e in answers),
        "completion_tokens": sum(e["completion_tokens"] for e in answers),
        "patch_sha256": sha256(patch.read_bytes()).hexdigest(),
    }


def archive(folder, dest):
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("public-input.json", "candidate.patch", "verdict.json", "result.json"):
        shutil.copyfile(folder / name, dest / name)
    for path in [folder / "requests.jsonl", folder / "run/trace.jsonl"]:
        if path.is_file():
            with path.open("rb") as inp, gzip.open(dest / (path.name + ".gz"), "wb") as out:
                shutil.copyfileobj(inp, out)


def run_one(row, group, model, run_root, results):
    slug = row["id"] + "/" + group
    folder = run_root / slug
    dest = results / slug
    if folder.exists() or dest.exists():
        raise ValueError(f"First attempt already exists for {slug}")
    result = launch(folder, row, group, model, row["budget"])
    verdict = grade(row, task_for(row), folder / "candidate.patch")
    result.update(resolved=verdict["resolved"], public_ok=verdict.get("public_ok"), suite_ok=verdict.get("suite_ok"))
    write(folder / "verdict.json", verdict)
    write(folder / "result.json", result)
    archive(folder, dest)
    print(row["id"], group, result["stop"], result["resolved"], result["requests"], flush=True)
    return result


def clean_environment():
    # The feedback commands need Python and the checkout, not unrelated provider credentials.
    saved = {
        k: v
        for k, v in os.environ.items()
        if k in {"PATH", "LANG", "LC_ALL", "TMPDIR", "PHASE8_MODEL_KEY", "PHASE8_INFERENCE_QUEUE", "PYTHONPATH", "PHASE8_BUMP"}
    }
    os.environ.clear()
    home = CACHE / "home"
    home.mkdir(parents=True, exist_ok=True)
    os.environ.update(
        saved,
        HOME=str(home),
        PYTHONDONTWRITEBYTECODE="1",
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        OPENBLAS_NUM_THREADS="1",
        OMP_NUM_THREADS="1",
        MPLBACKEND="Agg",
        NO_PROXY="127.0.0.1,localhost",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-config", type=Path)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--run-root", type=Path, required=True)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--tasks", nargs="+")
    args = parser.parse_args()
    model = json.loads(args.model_config.read_bytes()) if args.model_config else LOCAL
    clean_environment()
    rows = [r for r in load_tasks() if not args.tasks or r["id"] in args.tasks]
    if args.tasks and set(args.tasks) != {r["id"] for r in rows}:
        parser.error("Unknown task")
    from freeze import check_code

    check_code()
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        jobs = []
        for i, row in enumerate(rows):
            for group in ("generic", "migration") if i % 2 == 0 else ("migration", "generic"):
                jobs.append(pool.submit(run_one, row, group, model, args.run_root.resolve(), args.results.resolve()))
        for job in as_completed(jobs):
            job.result()
