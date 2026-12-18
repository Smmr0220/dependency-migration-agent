"""Install published target locks offline, then run the official test script in a fresh copy."""

import argparse
import gzip
import json
import os
import shutil
import subprocess
import tarfile
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from packaging.utils import canonicalize_name

from packages import BUILD_TOOLS, STORE, WHEELS, requirements
from prepare import BASE, HERE, git, rows, save
from socket_test import CASES as LOOPBACK_CASES, IMAGE as LOOPBACK_IMAGE, install as install_loopback_test
from suite import PACKAGE_ENV, official_test

UV = shutil.which("uv")
PYTHON = BASE / "interpreters/cpython-3.12.11-linux-x86_64-gnu/bin/python3.12"
EVIDENCE = HERE / "evidence"
CACHE = BASE / "offline-build-cache"


def installed(python):
    command = "import importlib.metadata as m,json,platform; print(json.dumps([platform.python_version(),[(d.metadata['Name'], d.version) for d in m.distributions()]]))"
    output = subprocess.check_output([python, "-I", "-c", command], env=PACKAGE_ENV, text=True)
    version, packages = json.loads(output)
    return version, {canonicalize_name(k): v for k, v in packages}


def uv(home, *args):
    build_path = [str(PYTHON.parent), os.defpath]
    env = PACKAGE_ENV | {"HOME": str(home), "PIP_FIND_LINKS": str(WHEELS)}
    if any("psycopg2-" in str(arg) for arg in args) and (pg_config := shutil.which("pg_config")):
        build_path.append(str(Path(pg_config).parent))
        lib = subprocess.check_output([pg_config, "--libdir"], text=True).strip()
        env["LDFLAGS"] = f"-Wl,-rpath,{lib}"
    if any("mysqlclient-" in str(arg) for arg in args) and (mysql := shutil.which("mysql_config")):
        env["MYSQLCLIENT_CFLAGS"] = subprocess.check_output([mysql, "--cflags"], text=True).strip()
        libs = subprocess.check_output([mysql, "--libs"], text=True).strip()
        libdir = Path(mysql).parent.parent / "lib"
        env["MYSQLCLIENT_LDFLAGS"] = f"{libs} -Wl,-rpath,{libdir}"
    if any("typed_ast-" in str(arg) for arg in args):
        # Its parser declares bool itself; the host compiler defaults to C23 where bool is a keyword.
        env["CFLAGS"] = "-std=gnu17"
    env["PATH"] = os.pathsep.join(build_path)
    return subprocess.run([UV, "--no-config", "--offline", "--cache-dir", CACHE, *args],
                          env=env, capture_output=True, text=True, check=True, timeout=900)


def install(row):
    pins = requirements(row)
    stage = BASE / "target" / row["id"]
    stage.mkdir(parents=True, exist_ok=True)
    python = stage / "bin/python"
    archive_files = {}
    for pin in dict.fromkeys([*BUILD_TOOLS, *pins]):
        receipt = STORE / "records" / (pin + ".json")
        if not receipt.is_file():
            return {"status": "waiting_for_download", "package": pin}
        metadata = json.loads(receipt.read_bytes())
        if metadata["status"] != "fetched":
            return {"status": "download_error", "package": pin, "detail": metadata.get("detail")}
        archive_files[pin] = metadata
    setup = BASE / "original" / row["slug"]
    if not setup.is_dir() or not (BASE / "checkout" / (row["id"] + ".json")).is_file():
        return {"status": "waiting_for_source"}
    if not python.is_file():
        uv(stage, "venv", "--allow-existing", "--python", PYTHON, stage)
    command = (setup / ("test_" + row["slug"] + ".sh")).read_text()
    if any(line.lstrip().startswith("poetry run ") for line in command.splitlines()):
        tool = BASE / "auxiliary/poetry/bin/poetry"
        if not tool.is_file():
            return {"status": "missing_test_tool", "detail": "The published script requires the Poetry executable"}
        entry = stage / "bin/poetry"
        if not entry.exists():
            entry.symlink_to(tool)
    args = ("pip", "install", "--no-index", "--find-links", str(WHEELS), "--no-deps", "--python", str(python))
    def paths(selected):
        return [WHEELS / archive_files[pin]["filename"] for pin in selected]
    wheels = [pin for pin in pins if archive_files[pin]["format"] == "bdist_wheel"]
    sdists = [pin for pin in pins if pin not in wheels]
    local_package = any(line.strip() == "-e /work" or line.strip().endswith(" @ file:///work")
                        for line in row["assets"]["dependency_versions"].splitlines())
    if sdists or local_package:
        # Build extensions using this repository's locked runtime dependencies.
        seeds = [pin for pin in BUILD_TOOLS if not any(other.split("==")[0] == pin.split("==")[0] for other in pins)]
        if seeds:
            uv(stage, *args, *paths(seeds))
    if wheels:
        uv(stage, *args, *paths(wheels))
    for source in paths(sdists):
        declared = False
        if tarfile.is_tarfile(source):
            with tarfile.open(source) as archive:
                pyproject = next((p for p in archive.getmembers() if len(Path(p.name).parts) == 2 and p.name.endswith("/pyproject.toml")), None)
                if pyproject is not None:
                    declared = bool(tomllib.loads(archive.extractfile(pyproject).read().decode()).get("build-system"))
        uv(stage, *args, *([] if declared else ["--no-build-isolation"]), source)
    if local_package:
        # Install only distribution metadata and entry points from the harness checkout. Tests prepend the candidate source.
        with TemporaryDirectory(prefix="tm-installed-source-") as scratch:
            work = Path(scratch) / "source"
            git(setup, "clone", "-q", "--no-hardlinks", "--", str(setup), str(work))
            pyproject = work / "pyproject.toml"
            declared = tomllib.loads(pyproject.read_text()).get("build-system") if pyproject.is_file() else None
            isolation = [] if declared else ["--no-build-isolation"]
            uv(stage, *args, *isolation, str(work))
    version, packages = installed(python)
    different = {name: [ver, packages.get(name)] for name, ver in (p.split("==") for p in pins) if packages.get(name) != ver}
    if version != row["migration_target_version"] or different:
        return {"status": "lock_mismatch", "python": version, "different": different}
    options = {}
    if row["id"] in {"tm-023", "tm-089"}:
        # The original 3-D mask and optics matrix allocations stall on this host with NumPy's huge-page advice.
        options["NUMPY_MADVISE_HUGEPAGE"] = "0"
        site = stage / "lib/python3.12/site-packages"
        (site / "verified_numpy_allocator.pth").write_text('import os; os.environ["NUMPY_MADVISE_HUGEPAGE"] = "0"\n')
    if row["id"] in LOOPBACK_CASES:
        install_loopback_test(row["id"])
        options["loopback_test_image"] = LOOPBACK_IMAGE
    locked_names = {pin.split("==")[0] for pin in pins}
    return {"status": "installed", "python": version, "locked_packages": len(pins), "source_distributions": sdists,
            "environment_options": options, "additional_installed": {name: value for name, value in packages.items() if name not in locked_names}}


def preflight(row):
    destination = EVIDENCE / "target" / (row["id"] + ".json")
    if destination.is_file():
        saved = json.loads(destination.read_bytes())
        if saved["status"] in {"target_failed", "target_original_passed"}:
            return saved
    try:
        result = install(row)
        if result["status"] == "installed":
            setup = BASE / "original" / row["slug"]
            with TemporaryDirectory(prefix="tm-original-test-") as scratch:
                copy = Path(scratch) / "source"
                git(setup, "clone", "-q", "--no-hardlinks", "--", str(setup), str(copy))
                observed = official_test(row, copy)
            log = EVIDENCE / "logs" / (row["id"] + ".txt.gz")
            log.parent.mkdir(parents=True, exist_ok=True)
            with gzip.open(log, "wt", encoding="utf-8") as file:
                file.write(observed.pop("output"))
            if observed["timed_out"]:
                status = "original_timeout"
            elif observed["returncode"] == 127:
                status = "missing_test_tool"
            else:
                status = "target_original_passed" if observed["passed"] else "target_failed"
            result.update(status=status,
                          observed=observed, upstream_count=row["test_count"], log=log.relative_to(EVIDENCE).as_posix())
    except subprocess.TimeoutExpired as exc:
        result = {"status": "setup_or_test_timeout", "detail": str(exc)}
    except (subprocess.CalledProcessError, OSError, ValueError) as exc:
        detail = getattr(exc, "stderr", None) or getattr(exc, "stdout", None) or str(exc)
        result = {"status": "setup_error", "detail": str(detail)[-3500:]}
    if not result["status"].startswith("waiting_"):
        save(destination, {"id": row["id"], **result})
        print(row["id"], result["status"], flush=True)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ids", nargs="+")
    parser.add_argument("--jobs", type=int, default=3)
    args = parser.parse_args()
    items = [r for r in rows() if not args.ids or r["id"] in args.ids]
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        results = list(pool.map(preflight, items))
    from collections import Counter
    print(dict(Counter(r["status"] for r in results)), flush=True)
