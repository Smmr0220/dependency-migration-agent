"""Audit paired first attempts offline and calculate the authors' edit-location precision after submission."""

import argparse
import gzip
import importlib.util
import json
import subprocess
from collections import Counter
from hashlib import sha256
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

from evaluate_verified import GROUPS, verify
from prepare import BASE, DATA, EVIDENCE, HERE, git, rows, save
from suite import test_outcome

SCORER = BASE.parent / "upstream/agents/src/evaluation"
AUTHOR_FILES = {
    "calc_metrics.py": "68e9b660b0565dd2f216a9f371094bbdfead57b5a7ae3e5479e26075aa4e0086",
    "get_patch.sh": "ebc9427f86f32e95dac5bb928d93c038dff478c32e0e065eadcc9ee24f1e5d9f",
}


def check(condition, message):
    if not condition:
        raise ValueError(message)


def edit_precision(author, row, reference, patch):
    if not patch.stat().st_size:
        return 0.0
    before = BASE / "original" / row["slug"]
    with TemporaryDirectory(prefix="tm-precision-") as tmp:
        folder = Path(tmp)
        after = folder / "after"
        git(before, "clone", "-q", "--no-hardlinks", "--", str(before), str(after))
        git(after, "apply", "--binary", "--whitespace=nowarn", str(patch))
        tests = folder / "test-files"
        tests.write_text("\n".join(name.strip() for name in row["test_files"].split(",")) + "\n")
        subprocess.run(["bash", SCORER / "get_patch.sh", "-n", row["repo_name"], "-b", before, "-a", after,
                        "-t", tests, "-s", folder / "diff"], cwd=folder, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        submitted = author.extract_edits_from_diff(folder / "diff/main" / (row["slug"] + ".patch"))
        gold = folder / "reference"
        gold.write_text(reference)
        return author.calc_prec(author.extract_edits_from_diff(gold), submitted)


def inspect_attempt(folder, row, reference_count):
    result = json.loads((folder / "result.json").read_bytes())
    patch = folder / "candidate.patch"
    check(sha256(patch.read_bytes()).hexdigest() == result["patch_sha256"], f"Patch differs at {folder}")
    with gzip.open(folder / "requests.jsonl.gz", "rt") as file:
        events = [json.loads(line) for line in file]
    counted = Counter(e["event"] for e in events)
    for key, event in (("requests", "submission"), ("responses", "answer"), ("public_checks", "target_check")):
        check(result[key] == counted[event], f"Incorrect {key} at {folder}")
    for field in ("prompt_tokens", "completion_tokens"):
        check(result[field] == sum(e[field] for e in events if e["event"] == "answer"), f"Incorrect {field} at {folder}")
    check(len(result["independent"]) == 2, f"Missing second grade at {folder}")
    for number, grade in enumerate(result["independent"], 1):
        log = folder / f"test-{number}.log.gz"
        if log.is_file():
            with gzip.open(log, "rt") as file:
                observed = test_outcome(row, file.read(), grade["returncode"])
            check(all(grade[k] == v for k, v in observed.items()), f"Grade differs from test log at {folder}")
        else:
            check("detail" in grade and not grade["passed"], f"Missing test output at {folder}")
    passed = patch.stat().st_size > 0 and all(g["passed"] and g["changed"] for g in result["independent"])
    check(result["script_pass"] == passed, f"Wrong script grade at {folder}")
    strict = passed and all(g["reported_tests"] == reference_count for g in result["independent"])
    check(result["resolved"] == strict, f"Wrong count-checked grade at {folder}")
    return result


def audit(series, *, with_infra_makeup=False):
    protocol = verify()
    items = rows()
    entries = EVIDENCE / "attempts"
    registrations = json.loads((HERE / "evidence/infra/interruption-makeup.json").read_bytes()) if with_infra_makeup else {}
    paired_series = {key: spec["series"] for key, spec in registrations.get("pairs", {}).items()}
    pairs = {r["id"]: entries / paired_series.get(r["id"], series) / r["id"] for r in items}
    missing = [r["id"] for r in items if any(not (pairs[r["id"]] / g / "result.json").exists() for g in GROUPS)]
    check(not missing, f"Awaiting paired submissions from {len(missing)} repositories before final audit")
    for filename, digest in AUTHOR_FILES.items():
        check(sha256((SCORER / filename).read_bytes()).hexdigest() == digest, "Unexpected official " + filename)
    spec = importlib.util.spec_from_file_location("timemachine_published_metrics", SCORER / "calc_metrics.py")
    author = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(author)
    scores = {g: [] for g in GROUPS}
    outcomes = Counter()
    reference_tests = 0
    for row, line in zip(items, DATA.read_bytes().splitlines(), strict=True):
        pair = pairs[row["id"]]
        inputs = [(pair / g / "public-input.json").read_bytes() for g in GROUPS]
        check(inputs[0] == inputs[1], f"Different paired inputs for {row['id']}")
        if row["id"] in paired_series:
            for group, actual in zip(GROUPS, inputs, strict=True):
                first_input = entries / series / row["id"] / group / "public-input.json"
                check(actual == first_input.read_bytes(), f"Makeup input differs from first attempt for {row['id']}/{group}")
        model_input = json.loads(inputs[0])
        check(model_input["model"] == protocol["model"] and model_input["budget"] == protocol["budget"],
              f"Different model or budget for {row['id']}")
        control = json.loads((EVIDENCE / "controls" / (row["id"] + ".json")).read_bytes())["observed"]
        check(control["passed"], f"Unconfirmed target for {row['id']}")
        reference_tests += control["reported_tests"]
        original = json.loads((EVIDENCE / "target" / (row["id"] + ".json")).read_bytes())
        # Receipts from the first preflight recorded timeouts as a separate status, before adding an explicit flag.
        check(original["status"] == "target_failed" and original["observed"]["returncode"] > 0
              and not original["observed"].get("timed_out", False),
              f"Original upgrade failure unverified for {row['id']}")
        with gzip.open(EVIDENCE / original["log"], "rt") as log:
            observed = test_outcome(row, log.read(), original["observed"]["returncode"])
        check(all(original["observed"][k] == v for k, v in observed.items()), f"Original log differs for {row['id']}")
        for group in GROUPS:
            folder = pair / group
            result = inspect_attempt(folder, row, control["reported_tests"])
            precision = edit_precision(author, row, json.loads(line)["gold_patch"], folder / "candidate.patch")
            scores[group].append({k: result[k] for k in ("id", "script_pass", "resolved", "requests", "responses", "stop", "seconds")}
                                 | {"difficulty": row["difficulty"], "edit_precision": precision})
        winners = [g for g in GROUPS if scores[g][-1]["script_pass"]]
        outcomes["+".join(winners) if winners else "neither"] += 1
    summary = {}
    for group, samples in scores.items():
        size = len(samples)
        durations = [s["seconds"] for s in samples if s["seconds"] is not None]
        summary[group] = {
            "attempts": size,
            "script_passed": sum(s["script_pass"] for s in samples),
            "pass_at_1_percent": 100 * sum(s["script_pass"] for s in samples) / size,
            "count_checked": sum(s["resolved"] for s in samples),
            "authors_prec_at_1_percent": 100 * sum(s["edit_precision"] for s in samples) / size,
            "with_model_response": sum(s["responses"] > 0 for s in samples),
            "requests": sum(s["requests"] for s in samples),
            "median_wall_seconds": median(durations) if durations else None,
            "known_wall_times": len(durations),
            "stop_reasons": dict(Counter(s["stop"] for s in samples)),
            "by_difficulty": {
                difficulty: dict(passed=sum(s["script_pass"] for s in samples if s["difficulty"] == difficulty),
                                 total=sum(s["difficulty"] == difficulty for s in samples))
                for difficulty in ("Easy", "Medium", "Hard")
            },
        }
    name = series + ("-with-infra-makeup" if with_infra_makeup else "")
    save(EVIDENCE / ("audit-" + name + ".json"),
         dict(series=series, pair_replacements=paired_series, summary=summary, paired_outcomes=dict(outcomes), original_failures_verified=len(items),
              upstream_metadata_tests=sum(r["test_count"] for r in items), reference_reported_tests=reference_tests,
              official_scorer_sha256=AUTHOR_FILES, tasks=scores))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--series", default="first")
    parser.add_argument("--with-infra-makeup", action="store_true",
                        help="Separately audit the first 100 pairs with whole paired replacements for recorded infrastructure interruptions.")
    args = parser.parse_args()
    selected = args.series
    if Path(selected).name != selected or selected in {"", ".", ".."}:
        parser.error("Use a single series directory name")
    if args.with_infra_makeup and selected != "first":
        parser.error("The registered interruptions occurred in the first series")
    audit(selected, with_infra_makeup=args.with_infra_makeup)
