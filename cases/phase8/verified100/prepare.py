"""Prepare the official Verified repository snapshots and harness inputs without reference fixes."""

import argparse
import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
BASE = ROOT / ".tmp/phase8-expanded/verified"
EVIDENCE = BASE / "evidence"
DATA = ROOT / ".tmp/phase8-verified.jsonl"
DATA_SHA = "eafedd60f623234fad760bf82a271cad98047ddcc2fdeed32cc89e96408ed3a9"
FIELDS = ("repo_name", "commit_hash", "test_type", "test_files", "test_count", "related_modules", "difficulty",
          "reproduction_target_version", "migration_target_version", "reproduction_target_date", "migration_target_date")


def rows():
    raw = DATA.read_bytes()
    if sha256(raw).hexdigest() != DATA_SHA:
        raise ValueError("Different Verified dataset")
    result = []
    for number, line in enumerate(raw.splitlines(), 1):
        record = json.loads(line)
        row = {key: record[key] for key in FIELDS}
        slug = row["repo_name"].replace("/", "__")
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", row["repo_name"]) or not re.fullmatch(r"[0-9a-f]{40}", row["commit_hash"]):
            raise ValueError("Invalid official repository identifier")
        row.update(id=f"tm-{number:03d}", slug=slug, row=number,
                   assets={k: record[k] for k in ("patch", "test_patch", "dependency_versions", "dockerfile")})
        result.append(row)
    if len(result) != 100 or len({r["repo_name"] for r in result}) != 100:
        raise ValueError("Expected the 100 distinct Verified repositories")
    return result


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def git(path, *args, check=True):
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "http.version=HTTP/1.1", "-C", path, *args],
                          capture_output=True, text=True, check=check, timeout=240,
                          env=os.environ | {"GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1"})


def fetch(row):
    slug, commit = row["slug"], row["commit_hash"]
    dest = BASE / "git" / slug
    dest.mkdir(parents=True, exist_ok=True)
    try:
        git(dest, "init", "--bare", "-q")
        if git(dest, "cat-file", "-e", commit + "^{commit}", check=False).returncode:
            cache = ROOT / ".tmp/phase8/repos" / slug
            local = cache.is_dir() and not git(cache, "cat-file", "-e", commit + "^{commit}", check=False).returncode
            remote = str(cache) if local else "https://github.com/" + row["repo_name"] + ".git"
            git(dest, "fetch", "--quiet", "--no-tags", "--depth=1", "--", remote, commit)
        actual = git(dest, "rev-parse", "--verify", commit + "^{commit}").stdout.strip()
        if actual != commit:
            raise ValueError(f"Expected {commit}, got {actual}")
        git(dest, "update-ref", "refs/heads/verified", commit)
        git(dest, "symbolic-ref", "HEAD", "refs/heads/verified")
        result = dict(status="fetched", commit=actual)
    except (subprocess.SubprocessError, OSError, ValueError) as error:
        result = dict(status="fetch_error", detail=(getattr(error, "stderr", "") or str(error))[-600:])
    save(BASE / "fetch" / (row["id"] + ".json"), result)
    print(row["id"], row["repo_name"], result["status"], flush=True)
    return result


def checkout(row):
    slug = row["slug"]
    work = BASE / "original" / slug
    if (work / ".git").is_dir() and git(work, "rev-parse", "--verify", "refs/tags/tm-harness", check=False).returncode == 0:
        return
    work.parent.mkdir(parents=True, exist_ok=True)
    if not work.exists():
        git(work.parent, "clone", "--quiet", "--no-hardlinks", "--", str(BASE / "git" / slug), str(work))
    if git(work, "rev-parse", "HEAD").stdout.strip() != row["commit_hash"]:
        raise ValueError("Unexpected original commit")
    for key in ("patch", "test_patch"):
        content = row["assets"][key]
        if content.strip():
            subprocess.run(["patch", "--batch", "--forward", "--fuzz=0", "-p0", "-d", work], input=content.encode(),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=True)
    # Store the official initial harness as a separate commit so every task sees the same starting point.
    git(work, "add", "-A", "-f", "--", ".")
    git(work, "-c", "user.name=DepAgent evaluation", "-c", "user.email=eval@localhost",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Official Verified task harness")
    git(work, "tag", "tm-harness")


def index(items):
    metadata = [{k: v for k, v in row.items() if k != "assets"} for row in items]
    for record, row in zip(metadata, items):
        record["asset_sha256"] = {k: sha256(v.encode()).hexdigest() for k, v in row["assets"].items()}
        assets = BASE / "assets" / row["id"]
        assets.mkdir(parents=True, exist_ok=True)
        (assets / "target-lock.txt").write_text(row["assets"]["dependency_versions"])
        (assets / "Dockerfile").write_text(row["assets"]["dockerfile"])
    expected = json.loads((HERE / "manifest.json").read_bytes())
    if expected["dataset_sha256"] != DATA_SHA or metadata != expected["repositories"]:
        raise ValueError("Verified metadata differs from the published manifest")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("index", "fetch", "checkout"))
    parser.add_argument("--ids", nargs="+")
    options = parser.parse_args()
    items = rows()
    if options.action == "index":
        index(items)
    else:
        if options.ids:
            items = [r for r in items if r["id"] in options.ids]
            if len(items) != len(set(options.ids)):
                parser.error("Unknown Verified ID")
        if options.action == "fetch":
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(fetch, items))
            raise SystemExit(int(any(r["status"] != "fetched" for r in results)))
        for row in items:
            status = BASE / "fetch" / (row["id"] + ".json")
            if not status.is_file() or json.loads(status.read_bytes())["status"] != "fetched":
                continue
            try:
                checkout(row)
                result = {"status": "ready", "harness_commit": git(BASE / "original" / row["slug"], "rev-parse", "HEAD").stdout.strip()}
            except (subprocess.SubprocessError, OSError, ValueError) as error:
                detail = getattr(error, "stdout", None) or getattr(error, "stderr", None) or str(error)
                result = {"status": "setup_error", "detail": str(detail)[-1200:]}
            save(BASE / "checkout" / (row["id"] + ".json"), result)
            print(row["id"], result["status"], flush=True)
