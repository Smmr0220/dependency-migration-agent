"""Run the GeoJSON kill/resume experiment with frozen model choices or the real local Qwen."""

import argparse
import json
import os
import signal
import sqlite3
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
REFERENCE = HERE.parent / "fixtures/geojson/recovery"
CACHE = ROOT / ".tmp/geojson-pydantic"
CHECKS = ROOT / "cases/geojson-pydantic"


def read(path):
    return json.loads(path.read_text())


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def rows(path):
    return list(map(json.loads, path.read_text().splitlines()))


def repo_args():
    reference = read(REFERENCE / "summary.json")
    return [str(CACHE / "source"), "--ref", reference["base"], "--editable", reference["editable"],
            "--old-python", str(CACHE / "v1/bin/python"), "--target-python", str(CACHE / "v2/bin/python"),
            "--target-version", "2.0.2", "--dependency-path", str(CHECKS),
            "--goal", reference["goal"], "--check", *reference["command"]]


def run_case(root, mode, boundary):
    directory = root / boundary
    name = "qwen38-flash-next" if mode == "live" else "archived-decisions"
    env = os.environ | {"CORECODER_MAX_CONTEXT": "16384", "CORECODER_MAX_TOKENS": "3072", "CORECODER_TEMPERATURE": "0",
                        "NO_PROXY": "localhost,127.0.0.1", "no_proxy": "localhost,127.0.0.1",
                        "RECOVERY_DECISIONS": mode, "RECOVERY_BOUNDARY": "", "RECOVERY_SIGNAL": "KILL"}
    prefix = [sys.executable, str(HERE / "fault_worker.py")]
    first = [*prefix, "--model", name, "--base-url", "http://127.0.0.1:8000/v1", "--api-key", "local",
             "migrate-repo", "--output", str(directory), "--max-calls", "60", "--repeatable-check", *repo_args()]
    terminal = root / (boundary + ".stdout")
    observer = root / (boundary + ".observer.jsonl")
    killed = boundary != "continuous"
    evidence = {"mode": mode, "boundary": boundary}
    resume = [*prefix, "--api-key", "local", "resume-migration", str(directory)]
    with terminal.open("x") as output:
        first_run = subprocess.run(first, env=env | {"RECOVERY_BOUNDARY": boundary if killed else ""},
                                   stdout=output, stderr=subprocess.STDOUT, check=False)
        evidence["first_exit"] = first_run.returncode
        if first_run.returncode != (-signal.SIGKILL if killed else 0):
            raise RuntimeError(f"Unexpected first exit {first_run.returncode}: see {terminal}")
        if killed:
            with sqlite3.connect(directory / "state.sqlite3") as db:
                evidence["at_interrupt"] = {"worker": db.execute("SELECT step,rounds FROM run").fetchone(),
                                            "edits": db.execute("SELECT turn,path,state FROM edits ORDER BY turn").fetchall()}
            evidence["disk_writes_before_resume"] = sum(e["event"] == "disk_replace" for e in rows(observer))
            result = subprocess.run(resume, env=env, stdout=output, stderr=subprocess.STDOUT, check=False)
            evidence["resume_exit"] = result.returncode
            if result.returncode:
                raise RuntimeError(f"Resume exited {result.returncode}: see {terminal}")
        before_repeat = rows(observer)
        again = subprocess.run(resume, env=env, stdout=output, stderr=subprocess.STDOUT, check=False)
        assert again.returncode == 0 and rows(observer) == before_repeat
    summary = read(directory / "summary.json")
    patch = (directory / "candidate.patch").read_bytes()
    external = subprocess.run([sys.executable, "-m", "corecoder", "check-repo", "--patch", str(directory / "candidate.patch"),
                               *repo_args()], capture_output=True, text=True, check=True)
    verified = json.loads(external.stdout)
    save(root / (boundary + ".independent.json"), verified)
    assert verified["status"] == summary["stop_reason"] == "checks_passed"
    assert all(verified[r]["output"].count(" ... ok") == 4 and "Ran 4 tests" in verified[r]["output"] for r in ("baseline", "target"))
    timeline = rows(directory / "trace.jsonl")
    writes = [e for e in before_repeat if e["event"] == "disk_replace"]
    requests = [e for e in before_repeat if e["event"] == "model_request"]
    assert len(writes) == summary["accepted_edits"] and len(requests) == summary["rounds"]
    assert all(e["new_inode"] != e["old_inode"] for e in writes)
    if mode == "archived":
        assert patch == (REFERENCE / "candidate.patch").read_bytes()
        assert (len(requests), len(writes)) == (11, 3)
        assert any(e["event"] == "tool_result" and e["tool"] == "read_check_log" and "ErrorWrapper" in e["result"] for e in timeline)
    evidence.update(rounds=summary["rounds"], writes=len(writes), replaced_files=[e["file"] for e in writes],
                    patch_bytes=len(patch), patch_sha256=sha256(patch).hexdigest(), stop_reason=summary["stop_reason"],
                    accepted_edits=summary["accepted_edits"], repeated_resume={"new_writes": 0, "new_model_calls": 0, "new_checks": 0},
                    clean_tests={"baseline": 4, "target": 4}, check_count=sum(e["event"] in ("check", "baseline") for e in before_repeat),
                    acknowledgements=[{"turn": e["call"], "action": e["action"]} for e in timeline if e["event"] == "edit_applied"])
    save(root / (boundary + ".result.json"), evidence)
    print(f"{mode} {boundary}: {summary['stop_reason']}, {len(requests)} turns, {len(writes)} physical writes, V1/V2 4/4", flush=True)
    return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["archived", "live"])
    parser.add_argument("--output", type=Path, required=True, help="A new directory outside the dependency or source tree")
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    boundaries = ["edit_replaced"] if args.mode == "live" else ["continuous", "edit_prepared", "edit_replaced", "edit_applied", "saved_check"]
    evidence = [run_case(root, args.mode, b) for b in boundaries]
    save(root / "results.json", evidence)


if __name__ == "__main__":
    main()
