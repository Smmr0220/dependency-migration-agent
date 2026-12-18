"""Apply one candidate to a fresh case snapshot and run the external checks."""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from hashlib import sha256
from pathlib import Path

CASES = Path(__file__).resolve().parent
CACHE = CASES.parent / ".tmp"
REGISTRY = CASES / "evaluation.json"


def git(repo, *args, data=None):
    return subprocess.run(["git", "-C", repo, *args], input=data, capture_output=True, check=True).stdout


def suite_digest(case_dir, tests):
    if not tests or len(set(tests)) != len(tests):
        raise ValueError("Expected a non-empty list of unique test IDs")
    names = {test_id.split(".")[0] + ".py" for test_id in tests}
    files = {name: sha256((case_dir / name).read_bytes()).hexdigest() for name in names}
    encoded = json.dumps([tests, files], sort_keys=True, separators=(",", ":")).encode()
    return sha256(encoded).hexdigest()


def prepare_checkout(case_dir, case, tree):
    if "commit" in case:
        source = CACHE / case_dir.name / "source"
        subprocess.run(["git", "clone", "-q", "--no-checkout", "--", source, tree], capture_output=True, check=True)
        git(tree, "checkout", "-q", "--detach", case["commit"])
        return case["commit"]

    fixture = case_dir / "base/app.py"
    if sha256(fixture.read_bytes()).hexdigest() != case["source_sha256"]:
        raise ValueError("Fixture source differs from the registered version")
    tree.mkdir()
    git(tree, "init", "-q")
    shutil.copyfile(fixture, tree / "app.py")
    git(tree, "add", "app.py")
    return git(tree, "write-tree").decode().strip()


class RejectedPatch(ValueError):
    pass


def changed_sources(tree, base, editable):
    fields = git(tree, "diff", "--cached", "--raw", "--no-renames", "-z", base, "--").split(b"\0")
    changed = []
    for header, name in zip(fields[0:-1:2], fields[1:-1:2]):
        old, new, _, _, status = header[1:].split()
        path = Path(name.decode())
        if old != new or new not in (b"100644", b"100755") or status != b"M":
            raise RejectedPatch(f"Only edits to existing regular files are allowed: {path}")
        if path.suffix != ".py" or not path.is_relative_to(editable):
            raise RejectedPatch(f"Outside the editable Python source scope: {path}")
        changed.append(str(path))
    return changed


def verify(registry, case_id, env, patch_path, python):
    case = registry["cases"][case_id]
    case_dir = CASES / case_id
    expected = registry["environments"][env] | case.get("extra_distributions", {})
    report = {
        "case": case_id,
        "split": case["split"],
        "base": case.get("commit") or case["source_sha256"],
        "target": env,
        "expected_environment": expected,
        "status": "error",
        "stage": "setup",
        "tests_run": 0,
        "tests": {t: {"status": "not_run"} for t in case["tests"]},
    }
    try:
        report["suite_sha256"] = suite_digest(case_dir, case["tests"])
        if report["suite_sha256"] != case["suite_sha256"]:
            raise ValueError("Registered test suite has changed")
        patch = patch_path.read_bytes() if patch_path else b""
        report["patch_sha256"] = sha256(patch).hexdigest()
        with tempfile.TemporaryDirectory(prefix="corecoder-verify-") as scratch:
            tree = Path(scratch) / "checkout"
            base = prepare_checkout(case_dir, case, tree)
            if patch:
                report["stage"] = "apply"
                try:
                    git(tree, "apply", "--cached", "--whitespace=nowarn", "-", data=patch)
                except subprocess.CalledProcessError as exc:
                    raise RejectedPatch(exc.stderr.decode(errors="replace").strip()) from exc
            report["stage"] = "scope"
            report["changed_files"] = changed_sources(tree, base, case["editable"])
            if patch:
                git(tree, "checkout-index", "--force", "--all")
            report["candidate_tree"] = git(tree, "write-tree").decode().strip()
            names = git(tree, "ls-files", "-z", "--", case["editable"]).decode().split("\0")
            request = {
                "tests": case["tests"],
                "module": case["module"],
                "case_dir": str(case_dir),
                "native_sources": [name for name in names if env == "v2" and name.endswith(".py")],
                "environment": expected,
                "extra_dir": str(CACHE / case_id / "deps") if "extra_distributions" in case else None,
            }
            result_file = Path(scratch) / "behavior.json"
            report["stage"] = "worker"
            proc = subprocess.run(
                [python, "-I", "-B", CASES / "_run_checks.py", result_file],
                cwd=tree,
                input=json.dumps(request),
                text=True,
                capture_output=True,
                check=False,
                timeout=registry["comparison"]["verification_timeout_seconds"],
            )
            if proc.returncode or not result_file.is_file():
                raise ValueError(f"Check process exited {proc.returncode} without a usable verdict: {proc.stderr[-2000:]}")
            report["stage"] = "suite"
            if suite_digest(case_dir, case["tests"]) != case["suite_sha256"]:
                raise ValueError("External suite changed during execution")
            data = json.loads(result_file.read_text(encoding="utf-8"))
            for outcome in [data, *data["tests"].values()]:
                if "detail" in outcome:
                    outcome["detail"] = outcome["detail"].replace(str(tree), "<checkout>").replace(str(CASES.parent), "<project>")
            report.update(data)
    except RejectedPatch as exc:
        report.update(status="rejected", detail=str(exc))
    except subprocess.TimeoutExpired:
        report.update(stage="timeout", detail="Independent verification exceeded its time budget")
    except subprocess.CalledProcessError as exc:
        report["detail"] = (exc.stderr or b"").decode(errors="replace").strip() or str(exc)
    except (OSError, ValueError, KeyError) as exc:
        report["detail"] = str(exc)
    return report


def main():
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=registry["cases"])
    parser.add_argument("--env", choices=registry["environments"], default="v2")
    parser.add_argument("--patch", type=Path, help="Unified Git patch against the registered base (default: unchanged source)")
    parser.add_argument("--python", type=Path, help="Override the interpreter; its versions must match the registry")
    parser.add_argument("--report", type=Path, help="Also save the JSON verdict to this path")
    args = parser.parse_args()
    python = args.python.absolute() if args.python else CACHE / "geojson-pydantic" / args.env / "bin/python"
    report = verify(registry, args.case, args.env, args.patch, python)
    output = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(output, encoding="utf-8")
    sys.stdout.write(output)
    return {"passed": 0, "failed": 1}.get(report["status"], 2)


if __name__ == "__main__":
    sys.exit(main())
