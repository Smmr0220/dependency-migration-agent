"""Create paired, isolated Python environments for the selected dependency changes."""

import argparse
import json
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fetch_sources import CACHE, ROOT

# Both sides use the same interpreter and supporting packages. freeze captures transitive versions.
PROFILES = {
    "numpy": (
        "311",
        "numpy",
        ("1.23.5", "2.2.6"),
        "pandas==2.2.3 scipy==1.13.1 matplotlib==3.9.4 contourpy==1.3.2 h5py==3.13.0 attrs==24.3.0 future==1.0.0 tqdm==4.67.1 PyYAML==6.0.2",
    ),
    "yaml": ("39", "PyYAML", ("5.4.1", "6.0.2"), "hvac==0.11.2 requests-mock==1.12.1 requests==2.32.3"),
    "marshmallow": (
        "39",
        "marshmallow",
        ("3.13.0", "4.0.0"),
        "typing-inspect==0.9.0 marshmallow-enum==1.5.1 Django==3.2.25 djangorestframework==3.12.4 docutils==0.20.1 packaging==24.2 backports-datetime-fromisoformat==2.0.3",
    ),
    "rice": (
        "39",
        "marshmallow",
        ("2.21.0", "4.0.0"),
        "marshmallow-enum==1.5.1 docutils==0.20.1 packaging==24.2 backports-datetime-fromisoformat==2.0.3",
    ),
    "networkx": ("311", "networkx", ("2.8.8", "3.4.2"), "numpy==1.23.5 scipy==1.10.1"),
    "flask": ("311", "Flask", ("2.2.5", "3.0.3"), "Werkzeug==3.0.6 click==8.1.8 blinker==1.8.2"),
    "openpyxl": ("39", "openpyxl", ("3.0.10", "3.1.5"), "et-xmlfile==1.1.0 jdcal==1.4.1"),
}


def provision(job):
    profile, side, python, package, version, support, uv = job
    folder = CACHE / "envs" / profile / side
    folder.parent.mkdir(parents=True, exist_ok=True)
    executable = folder / "bin/python"
    if not executable.is_file():
        subprocess.run([python, "-m", "venv", "--without-pip", folder], check=True)
    lock = Path(__file__).parent / "locks" / f"{profile}-{side}.txt"
    reqs = (
        ["-r", str(lock)]
        if lock.is_file()
        else [f"{package}=={version}", "pytest==8.3.5", "setuptools==75.8.0", *support.split()]
    )
    env = os.environ | {"UV_CACHE_DIR": str(CACHE / "wheels"), "UV_CONCURRENT_DOWNLOADS": "3"}
    proc = subprocess.run(
        [uv, "pip", "install", "--python", executable, "--index-url", "https://pypi.org/simple", "--only-binary", ":all:", *reqs],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    if proc.returncode:
        raise RuntimeError(proc.stderr[-2000:])
    installed = subprocess.check_output([uv, "pip", "freeze", "--python", executable], text=True, env=env)
    (folder / "installed.txt").write_text(installed)
    return f"{profile}/{side}: {version}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python39", default="python3.9")
    parser.add_argument("--python311", default=str(ROOT / ".tmp/geojson-pydantic/v1/bin/python"))
    parser.add_argument("profiles", nargs="*", default=[])
    args = parser.parse_args()
    uv = shutil.which("uv")
    if not uv:
        parser.error("uv is required to install locked wheels")
    jobs = []
    for profile in args.profiles or PROFILES:
        py, pkg, versions, support = PROFILES[profile]
        for side, version in zip(("old", "target"), versions):
            jobs.append((profile, side, getattr(args, f"python{py}"), pkg, version, support, uv))
    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = [(job, pool.submit(provision, job)) for job in jobs]
        failures = {}
        for job, result in pending:
            try:
                print(result.result(), flush=True)
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                failures["/".join(job[:2])] = str(exc)
        print(json.dumps(failures, indent=2), flush=True)
        raise SystemExit(bool(failures))
