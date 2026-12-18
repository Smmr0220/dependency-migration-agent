"""Verify the 100 calibrated source trees, original failure logs and cached public package bytes."""

import gzip
import json
from hashlib import file_digest

from evaluate_verified import verify
from packages import BUILD_TOOLS, STORE, WHEELS, requirements
from prepare import BASE, EVIDENCE, git, rows, save
from suite import test_outcome


def main():
    items = rows()
    trees = verify()["trees"]
    pins = sorted(set(BUILD_TOOLS).union(*(set(requirements(r)) for r in items)))
    packages = []
    for pin in pins:
        entry = json.loads((STORE / "records" / (pin + ".json")).read_bytes())
        archive = WHEELS / entry["filename"]
        with archive.open("rb") as file:
            digest = file_digest(file, "sha256").hexdigest()
        if entry["status"] != "fetched" or entry["size"] != archive.stat().st_size or entry["sha256"] != digest:
            raise ValueError("Different package archive for " + pin)
        packages.append({k: entry[k] for k in ("pin", "filename", "sha256", "size", "format")})
    results = []
    for row in items:
        label = row["id"]
        if git(BASE / "original" / row["slug"], "rev-parse", "tm-harness^{tree}").stdout.strip() != trees[label]:
            raise ValueError("Different original tree for " + label)
        original = json.loads((EVIDENCE / "target" / (label + ".json")).read_bytes())
        reference = json.loads((EVIDENCE / "controls" / (label + ".json")).read_bytes())
        observed = original["observed"]
        if (original["status"] != "target_failed" or observed.get("timed_out", False)
                or observed["returncode"] <= 0 or not reference["observed"]["passed"]):
            raise ValueError("Unconfirmed upgrade failure or reference for " + label)
        with gzip.open(EVIDENCE / original["log"], "rt") as stream:
            checked = test_outcome(row, stream.read(), observed["returncode"])
        if any(observed[k] != v for k, v in checked.items()):
            raise ValueError("Original test log differs for " + label)
        results.append(dict(id=label, upstream_tests=row["test_count"], original_reported=checked["reported_tests"],
                            reference_reported=reference["observed"]["reported_tests"], reference_status=reference["status"]))
    summary = dict(repositories=len(items), verified_initial_trees=len(results), original_failures=len(results),
                   reference_passes=len(results), historical_source="upstream_verified", historical_run_locally=False,
                   locked_distributions_verified=len(packages), upstream_metadata_tests=sum(r["upstream_tests"] for r in results),
                   reference_reported_tests=sum(r["reference_reported"] for r in results),
                   reference_count_differences={r["id"]: [r["upstream_tests"], r["reference_reported"]] for r in results
                                                if r["upstream_tests"] != r["reference_reported"]})
    save(EVIDENCE / "environments.json", dict(summary=summary, results=results, files=packages))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
