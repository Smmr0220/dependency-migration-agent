"""Recompute the comparison from published per-task outcomes. No network or model is used."""

import json
from collections import Counter
from pathlib import Path
from statistics import mean, median

HERE = Path(__file__).resolve().parent
GROUPS = ("generic", "migration")


def indexed(rows, expected):
    records = {r["id"]: r for r in rows}
    if len(records) != len(rows) or set(records) != expected:
        raise ValueError("Task IDs are missing, unexpected or duplicated")
    return records


def summarize():
    expected = {f"tm-{n:03d}" for n in range(1, 101)}
    manifest = indexed(json.loads((HERE / "manifest.json").read_bytes())["repositories"], expected)
    if len({r["repo_name"] for r in manifest.values()}) != len(expected):
        raise ValueError("Expected 100 different repositories")
    evidence = HERE / "evidence"
    report = indexed(json.loads((evidence / "report-first.json").read_bytes())["results"], expected)
    audit = json.loads((evidence / "audit-first.json").read_bytes())
    if audit["pair_replacements"]:
        raise ValueError("Use first attempts only")

    passes = {}
    for group in GROUPS:
        rows = indexed(audit["tasks"][group], expected)
        for task_id, row in rows.items():
            pair = report[task_id]
            if pair["repo"] != manifest[task_id]["repo_name"] or row["difficulty"] != manifest[task_id]["difficulty"]:
                raise ValueError(f"Repository or difficulty differs at {task_id}")
            for field in ("script_pass", "resolved", "requests", "responses", "stop", "seconds"):
                if row[field] != pair["arms"][group][field]:
                    raise ValueError(f"Reports disagree at {task_id} / {group} / {field}")
        passes[group] = {k for k, r in rows.items() if r["script_pass"]}
        requests = [r["requests"] for r in rows.values()]
        times = [r["seconds"] for r in rows.values() if r["seconds"] is not None]
        precision = mean(r["edit_precision"] for r in rows.values())
        print(f"{group:9}  pass@1 {len(passes[group])}/{len(rows)}  requests {sum(requests):,}  "
              f"median {median(requests):g}  median time {median(times) / 60:.1f} min (n={len(times)})  "
              f"mean edit precision {precision:.2%}")

    generic, migration = (passes[group] for group in GROUPS)
    print(f"Both {len(generic & migration)}  migration only {len(migration - generic)}  "
          f"generic only {len(generic - migration)}  neither {len(expected - generic - migration)}")
    totals = Counter(row["difficulty"] for row in manifest.values())
    for level, count in totals.items():
        ids = {k for k, row in manifest.items() if row["difficulty"] == level}
        print(f"{level:9}  generic {len(ids & generic)}/{count}  migration {len(ids & migration)}/{count}")


if __name__ == "__main__":
    summarize()
