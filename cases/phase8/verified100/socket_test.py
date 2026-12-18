"""Run the published tests that need local sockets inside a network-isolated container."""

import argparse
import base64
import json
import os
import re
import shlex
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
BASE = ROOT / ".tmp/phase8-expanded/verified"
CASES = {"tm-026": "miracle2k__k8s-snapshots", "tm-051": "polyatail__aiosocketpool", "tm-100": "joway__lemon"}
IMAGE = "python@sha256:c1a5d356638cc86bd865d9019efbc34a6b0c3ad15a21e5ab4eb57bd2d1c3f7ce"


def queue(case):
    return BASE / ("loopback-checks" if case == "tm-051" else "loopback-checks-" + case)


def install(case):
    python = BASE / "target" / case / "bin/python"
    native = python.with_name("python-locked")
    if not native.exists():
        if not python.is_symlink():
            raise ValueError("Expected the original environment's interpreter symlink")
        native.symlink_to(os.readlink(python))
    # All interpreter inspection and package queries still run in the native, version-locked venv.
    script = ("#!/bin/sh\n" + 'if [ "$#" = 3 ] && [ "$1" = -m ] && [ "$2" = pytest ] && [ "$3" = . ]; then\n'
              + "  exec " + shlex.join([sys.executable, "-I", str(Path(__file__).resolve()), "request", "--case", case]) + "\nfi\n"
              + "exec " + shlex.quote(str(native)) + ' "$@"\n')
    tmp = python.with_name("python-next")
    tmp.write_text(script)
    tmp.chmod(0o755)
    tmp.replace(python)
    queue(case).mkdir(exist_ok=True, mode=0o700)


def request(case):
    patch = subprocess.check_output(["git", "diff", "--no-ext-diff", "--binary", "HEAD", "--"])
    name = uuid4().hex
    staged = queue(case) / (name + ".part")
    staged.write_bytes(patch)
    staged.rename(staged.with_suffix(".req"))
    answer = staged.with_suffix(".json")
    end = time.monotonic() + 610
    while not answer.exists():
        if time.monotonic() >= end:
            raise RuntimeError("No response from the dedicated socket-test container")
        time.sleep(0.15)
    payload = json.loads(answer.read_bytes())
    answer.unlink()
    sys.stdout.buffer.write(base64.b64decode(payload["output"]))
    return payload["returncode"]


def handle(case, job):
    # Only the patch is accepted from callers. Image, mounts, program, user and resource limits are fixed here.
    slug = CASES[case]
    setup = ""
    extra_mounts = []
    if case == "tm-026":
        # The published script invokes Poetry. Keep the actual CLI and its dependencies separate from the tested lock.
        extra_mounts = ["--mount", f"type=bind,source={BASE / 'auxiliary/poetry/lib/python3.12/site-packages'},target=/poetry-tools,readonly"]
        setup = """python -m venv --without-pip /tmp/venv
export VIRTUAL_ENV=/tmp/venv PATH=/tmp/venv/bin:$PATH
poetry() {
    /usr/local/bin/python -c 'import sys; sys.path.insert(0, "/poetry-tools"); from poetry.console.application import main; sys.exit(main())' "$@"
}
export -f poetry
"""
    program = ('set -eu; mkdir /tmp/work; cp -R /initial/. /tmp/work/; cd /tmp/work; cat > /tmp/candidate; '
               'if test -s /tmp/candidate; then git apply --binary --whitespace=nowarn /tmp/candidate; fi; '
               + setup + f'exec timeout --kill-after=5 600 bash /initial/test_{slug}.sh')
    command = ["docker", "run", "--rm", "-i", "--network", "none", "--read-only", "--user", "65534:65534",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "256",
               "--memory", "2g", "--cpus", "2", "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m",
               "--mount", f"type=bind,source={BASE / 'original' / slug},target=/initial,readonly",
               "--mount", f"type=bind,source={BASE / 'target' / case / 'lib/python3.12/site-packages'},target=/locked,readonly",
               *extra_mounts,
               "-e", "HOME=/tmp", "-e", "PYTHONPATH=/tmp/work:/tmp/work/src:/locked", "-e", "PYTHONDONTWRITEBYTECODE=1",
               "--entrypoint", "/bin/bash", IMAGE, "-c", program]
    try:
        result = subprocess.run(command, input=job.read_bytes(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=610)
        code, data = result.returncode, result.stdout
    except (OSError, subprocess.SubprocessError) as error:
        code, data = 125, str(error).encode()
    interim = job.with_suffix(".reply")
    interim.write_text(json.dumps(dict(returncode=code, output=base64.b64encode(data).decode())))
    interim.rename(job.with_suffix(".json"))
    job.unlink()


def serve(case):
    folder = queue(case)
    folder.mkdir(exist_ok=True, mode=0o700)
    print("Ready for the fixed", case, "socket suite", flush=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        while not (folder / "STOP").exists():
            for item in folder.glob("*.req"):
                if not re.fullmatch("[0-9a-f]{32}", item.stem) or item.is_symlink():
                    continue
                claimed = item.with_suffix(".running")
                item.rename(claimed)
                pool.submit(handle, case, claimed)
            time.sleep(0.1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "request", "serve"))
    parser.add_argument("--case", choices=CASES, default="tm-051")
    args = parser.parse_args()
    if args.action == "install":
        install(args.case)
    elif args.action == "request":
        raise SystemExit(request(args.case))
    else:
        serve(args.case)
