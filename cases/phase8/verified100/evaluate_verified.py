"""First-attempt paired evaluation on all 100 official Verified task IDs."""

import argparse
import gzip
import json
import shutil
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from adapter import BUDGET, GUIDE, make_task, official_checks
from suite import official_test
from prepare import BASE, HERE, ROOT, git, rows, save

import evaluate
from corecoder.migration.repository import apply_candidate

EVIDENCE = HERE / "evidence"
GROUPS = ("generic", "migration")
REGISTER = HERE / "protocol-v3.json"


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def seal(items):
    if REGISTER.exists():
        raise FileExistsError(REGISTER)
    files = [*sorted((ROOT / "corecoder").rglob("*.py")), *(HERE / name for name in ("evaluate_verified.py", "worker.py", "adapter.py", "prepare.py", "suite.py", "packages.py", "calibrate_environment.py")),
             HERE / "manifest.json", ROOT / "cases/phase8/worker.py", ROOT / "cases/phase8/evaluate.py",
             ROOT / "cases/run_baseline.py", GUIDE]
    trees = {}
    for row in items:
        repo = BASE / "original" / row["slug"]
        trees[row["id"]] = git(repo, "rev-parse", "tm-harness^{tree}").stdout.strip()
    save(REGISTER, dict(registered_at_utc=datetime.now(timezone.utc).isoformat(), trees=trees,
                        earlier_protocol_sha256=digest(HERE / "protocol-v2.json"),
                        amendment="Before any official-suite model attempts, tm-023 original and tm-056 reference reached the provisional 240s test timeout. Use the published 600s per test execution for both arms, original, reference and grading; timed-out test children are stopped together.",
                        sources={str(p.relative_to(ROOT)): digest(p) for p in files}, model=evaluate.LOCAL,
                        budget=BUDGET, groups=list(GROUPS), score="one attempt per agent; full target test script passes twice with a nonempty production-only patch; coverage is cross-checked against the upstream reference in the same target environment"))
    REGISTER.with_suffix(".sha256").write_text(digest(REGISTER) + "  " + REGISTER.name + "\n")


def verify():
    if digest(REGISTER) != REGISTER.with_suffix(".sha256").read_text().split()[0]:
        raise ValueError("Different Verified run protocol")
    protocol = json.loads(REGISTER.read_bytes())
    for k, value in protocol["sources"].items():
        if digest(ROOT / k) != value:
            raise ValueError("Registered evaluator changed: " + k)
    return protocol


def ready(row):
    path = EVIDENCE / "target" / (row["id"] + ".json")
    state = json.loads(path.read_bytes()).get("status") if path.is_file() else "pending_environment"
    if state == "target_failed":
        control = EVIDENCE / "controls" / (row["id"] + ".json")
        return json.loads(control.read_bytes())["status"] if control.is_file() else "awaiting_reference_control"
    return state


def pair_input(row):
    return {k: row[k] for k in ("id", "row", "repo_name", "commit_hash", "slug", "test_type", "test_files",
                                  "test_count", "reproduction_target_version", "migration_target_version")}


def independent(row, task, candidate):
    with TemporaryDirectory(prefix="tm-independent-") as scratch, official_checks(row, task):
        root = Path(scratch) / "source"
        changed = apply_candidate(task.checkout(root), candidate.read_bytes())
        result = official_test(row, root)
        result["changed"] = changed
        return result


def run_one(row, group, series):
    task = make_task(row)
    work_root = BASE / "runs" / series / row["id"]
    work_root.mkdir(parents=True, exist_ok=True)
    folder = work_root / group
    dest = EVIDENCE / "attempts" / series / row["id"] / group
    if (dest / "result.json").is_file():
        return
    if folder.exists() or dest.exists():
        raise FileExistsError(f"First attempt already started; its output is retained in {folder}")
    # Both groups share exactly this public task metadata; reference patches and difficulty labels are not provided.
    meta = work_root / "benchmark-input.json"
    if json.loads(meta.read_bytes()) != pair_input(row):
        raise ValueError("Paired inputs changed")
    result = evaluate.launch(folder, row, group, evaluate.LOCAL, BUDGET, task)
    candidate = folder / "candidate.patch"
    checks = []
    dest.mkdir(parents=True)
    for index in (1, 2):
        try:
            score = independent(row, task, candidate)
            with gzip.open(dest / f"test-{index}.log.gz", "wt", encoding="utf-8") as out:
                out.write(score.pop("output"))
        except Exception as exc:
            score = dict(passed=False, detail=f"{type(exc).__name__}: {exc}", reported_tests=0)
        checks.append(score)
    script_pass = bool(checks[0].get("changed")) and all(c["passed"] for c in checks)
    control = json.loads((EVIDENCE / "controls" / (row["id"] + ".json")).read_bytes())
    reference_count = control["observed"]["reported_tests"]
    counts_match = all(c["reported_tests"] == reference_count for c in checks)
    result.update(script_pass=script_pass, resolved=script_pass and counts_match,
                  upstream_metadata_tests=row["test_count"], reference_target_tests=reference_count,
                  independent=checks, baseline_source="upstream_verified")
    for name in ("candidate.patch", "public-input.json"):
        shutil.copyfile(folder / name, dest / name)
    for file in (folder / "requests.jsonl", folder / "run/trace.jsonl"):
        if file.exists():
            with file.open("rb") as src, gzip.open(dest / (file.name + ".gz"), "wb") as out:
                shutil.copyfileobj(src, out)
    save(dest / "result.json", result)
    print(row["id"], group, result["stop"], result["resolved"], result["requests"], flush=True)


def run(items, protocol, series, jobs):
    underway = []
    with patch.object(evaluate, "HERE", HERE), ThreadPoolExecutor(max_workers=jobs) as pool:
        for row in items:
            if ready(row) not in {"confirmed", "reference_count_mismatch"}:
                continue
            repo = BASE / "original" / row["slug"]
            if git(repo, "rev-parse", "tm-harness^{tree}").stdout.strip() != protocol["trees"][row["id"]]:
                raise ValueError("Changed starting source for " + row["id"])
            work = BASE / "runs" / series / row["id"] / "benchmark-input.json"
            if not work.exists():
                save(work, pair_input(row))
            groups = GROUPS if row["row"] % 2 else reversed(GROUPS)
            for group in groups:
                underway.append(pool.submit(run_one, row, group, series))
        for job in as_completed(underway):
            job.result()


def report(items, series):
    details = []
    for row in items:
        root = EVIDENCE / "attempts" / series / row["id"]
        record = dict(id=row["id"], repo=row["repo_name"], environment=ready(row), arms={})
        for group in GROUPS:
            result = root / group / "result.json"
            if result.is_file():
                saved = json.loads(result.read_bytes())
                if digest(result.parent / "candidate.patch") != saved["patch_sha256"]:
                    raise ValueError("Candidate changed after grading")
                record["arms"][group] = {k: saved[k] for k in ("resolved", "script_pass", "stop", "requests", "seconds", "responses", "prompt_tokens", "completion_tokens")}
        if len(record["arms"]) == 2:
            if (root / "generic/public-input.json").read_bytes() != (root / "migration/public-input.json").read_bytes():
                raise ValueError("Different paired task")
        details.append(record)
    groups = {}
    for group in GROUPS:
        scored = [r["arms"][group] for r in details if group in r["arms"]]
        groups[group] = {"graded_attempts": len(scored), "with_model_response": sum(s["responses"] > 0 for s in scored),
                         "strict_passed": sum(s["resolved"] for s in scored), "script_passed": sum(s["script_pass"] for s in scored),
                         "requests": sum(s["requests"] for s in scored), "stops": dict(Counter(s["stop"] for s in scored))}
    stats = dict(repositories=len(details), paired_graded=sum(len(r["arms"]) == 2 for r in details),
                 environment=dict(Counter(r["environment"] for r in details)), groups=groups)
    save(EVIDENCE / ("report-" + series + ".json"), dict(summary=stats, results=details))
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("freeze", "run", "report"))
    parser.add_argument("--ids", nargs="+")
    parser.add_argument("--series", default="first")
    parser.add_argument("--jobs", type=int, choices=(1, 2), default=2)
    args = parser.parse_args()
    if Path(args.series).name != args.series or args.series in {"", ".", ".."}:
        parser.error("Use a single directory name for the series")
    items = rows()
    if args.ids and args.action != "run":
        parser.error("Only a run can be limited to selected IDs")
    if args.action == "freeze":
        seal(items)
    elif args.action == "report":
        report(items, args.series)
    else:
        protocol = verify()
        evaluate.clean_environment()
        if args.ids:
            items = [row for row in items if row["id"] in args.ids]
            if len(items) != len(set(args.ids)):
                parser.error("Unknown ID")
        run(items, protocol, args.series, args.jobs)
