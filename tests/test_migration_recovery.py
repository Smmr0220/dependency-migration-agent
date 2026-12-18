"""Cross-process boundaries that cannot be tested by throwing a Python exception in the worker."""

import io
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from hashlib import sha256
from pathlib import Path

import pytest

from cases.recovery.verify_recovery import CACHE, HERE, REFERENCE, repo_args, rows
from corecoder.tools.read_check_log import CheckLogs

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux SIGKILL and process-group recovery")
WORKER = [sys.executable, str(HERE / "fault_worker.py")]
CLI = [sys.executable, "-m", "corecoder"]
ENV = os.environ | {"RECOVERY_DECISIONS": "archived", "CORECODER_MAX_TOKENS": "3072", "CORECODER_MAX_CONTEXT": "16384",
                    "RECOVERY_BOUNDARY": "", "RECOVERY_SIGNAL": "KILL"}


def command(directory, *, calls=60, repeatable=True, override=None):
    if not all((CACHE / path).exists() for path in ("source", "v1/bin/python", "v2/bin/python")):
        pytest.skip("Prepare the registered GeoJSON source and both Pydantic environments")
    inputs = repo_args()
    if override:
        inputs[inputs.index("--check") + 1:] = override
    return [*WORKER, "--model", "archived-decisions", "--api-key", "local", "migrate-repo", "--output", str(directory),
            "--max-calls", str(calls), *(["--repeatable-check"] if repeatable else []), *inputs]


def run(*args, **kwargs):
    return subprocess.run(*args, capture_output=True, text=True, timeout=45, check=False, **kwargs)


def killed_at(directory, boundary, **kwargs):
    proc = run(command(directory, **kwargs), env=ENV | {"RECOVERY_BOUNDARY": boundary})
    assert proc.returncode == -signal.SIGKILL, (proc.stdout, proc.stderr)


def resume(directory, *, env=ENV, instrument=True):
    return run([*(WORKER if instrument else CLI), "--api-key", "local", "resume-migration", str(directory)], env=env)


def wait_for(condition):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(.05)
    pytest.fail("Worker did not reach the observed boundary")


def audit(directory, **data):
    (directory.parent / "test-audit.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


@pytest.fixture(scope="module")
def seed(tmp_path_factory):
    directory = tmp_path_factory.mktemp("prepared") / "job"
    killed_at(directory, "edit_prepared")
    return directory


@pytest.mark.parametrize("change", ["third_version", "other_tracked_file", "symlink", "permissions", "staged", "wrong_base", "log_changed"])
def test_conflict_preserves_every_byte_and_stops_before_any_write(seed, tmp_path, change):
    directory = tmp_path / "run"
    shutil.copytree(seed, directory)
    work = directory / "work"
    source = work / "geojson_pydantic/features.py"
    changed = source
    if change == "other_tracked_file":
        changed = work / "geojson_pydantic/types.py"
    if change in ("third_version", "other_tracked_file", "staged"):
        changed.write_bytes(changed.read_bytes() + b"# maintainer edit\n")
        if change == "staged":
            subprocess.run(["git", "add", "--", str(changed)], cwd=work, check=True)
    elif change == "symlink":
        outsider = tmp_path / "untouchable"
        outsider.write_bytes(b"external data\n")
        source.unlink()
        source.symlink_to(outsider)
    elif change == "permissions":
        source.chmod(0o600)
    elif change == "wrong_base":
        subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "--quiet", "--allow-empty", "-m", "A different base"], cwd=work, check=True)
    else:
        changed = directory / "check-logs/check-0001.log"
        changed.write_bytes(b"changed check result\n")
    before = (changed.read_bytes(), changed.lstat().st_mode, source.read_bytes(), source.lstat().st_ino)
    for _ in range(2):
        proc = resume(directory)
        assert proc.returncode == 1 and "needs_review" in proc.stdout, proc.stdout + proc.stderr
        assert before == (changed.read_bytes(), changed.lstat().st_mode, source.read_bytes(), source.lstat().st_ino)
        assert not (tmp_path / "run.observer.jsonl").exists()
    report = json.loads((directory / "recovery.json").read_text())
    audit(directory, case=change, outcome=report, new_writes=0, repeated_resume=2)


def test_kill_during_recovery_and_two_concurrent_resumers(seed, tmp_path):
    directory = tmp_path / "run"
    shutil.copytree(seed, directory)
    obs = tmp_path / "run.observer.jsonl"
    env = ENV | {"RECOVERY_BOUNDARY": "edit_replaced", "RECOVERY_SIGNAL": "STOP"}
    first = subprocess.Popen([*WORKER, "--api-key", "local", "resume-migration", str(directory)], env=env)
    try:
        wait_for(lambda: obs.exists() and '"interrupt"' in obs.read_text())
        competitor = resume(directory, instrument=False)
        assert competitor.returncode == 2 and "already running" in competitor.stdout
    finally:
        first.kill()
        assert first.wait(timeout=10) == -signal.SIGKILL
    assert len([e for e in rows(obs) if e["event"] == "disk_replace"]) == 1
    final = resume(directory)
    assert final.returncode == 0, final.stdout + final.stderr
    events = rows(obs)
    assert sum(e["event"] == "disk_replace" for e in events) == 3
    assert (directory / "candidate.patch").read_bytes() == (REFERENCE / "candidate.patch").read_bytes()
    assert resume(directory, instrument=False).returncode == 0 and rows(obs) == events
    audit(directory, competing_exit=competitor.returncode, recovering_worker_exit=first.returncode,
          total_replacements=3, final=final.stdout.splitlines()[-1])


def test_killed_generation_has_already_spent_its_turn(tmp_path):
    directory = tmp_path / "run"
    killed_at(directory, "model_request", calls=1)
    result = resume(directory)
    assert result.returncode == 1 and "call_limit" in result.stdout
    summary = json.loads((directory / "summary.json").read_text())
    assert summary["rounds"] == 1 and summary["accepted_edits"] == 0
    assert sum(e["event"] == "model_request" for e in rows(tmp_path / "run.observer.jsonl")) == 1
    audit(directory, reserved=summary["rounds"], stop_reason=summary["stop_reason"])


def test_resume_restores_last_observations_and_rereads_source_ranges(tmp_path):
    directory = tmp_path / "run"
    killed_at(directory, "observations_saved")
    result = resume(directory)
    assert result.returncode == 0, result.stdout + result.stderr
    trace = rows(directory / "trace.jsonl")
    second = next(e for e in trace if e["event"] == "model_request" and e["call"] == 2)
    assert second["stage"] == "decide"
    assert (directory / "candidate.patch").read_bytes() == (REFERENCE / "candidate.patch").read_bytes()
    audit(directory, resumed_stage=second["stage"], resumed_turn=second["call"], patch_matches=True)


def test_finished_phase61_task_reopens_read_only_and_unfinished_one_stops(seed, tmp_path):
    directory = tmp_path / "run"
    shutil.copytree(seed, directory)
    assert resume(directory).returncode == 0
    before = (directory / "trace.jsonl").read_bytes()
    database = directory / "state.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute("DROP TABLE progress")
        db.execute("DROP TABLE edits")
    assert resume(directory, instrument=False).returncode == 0
    assert (directory / "trace.jsonl").read_bytes() == before
    with sqlite3.connect(database) as db:
        db.execute("UPDATE run SET step='model_turn'")
    assert resume(directory, instrument=False).returncode == 1
    assert (directory / "trace.jsonl").read_bytes() == before


def test_changed_external_checks_invalidate_the_saved_result(tmp_path):
    directory = tmp_path / "run"
    inputs = tmp_path / "checks"
    inputs.mkdir()
    for name in ("check_point_wkt", "check_western_point", "probe_geometry_errors"):
        shutil.copy(HERE.parent / "geojson-pydantic" / f"{name}.py", inputs)
    cmd = command(directory)
    cmd[cmd.index("--dependency-path") + 1] = str(inputs)
    assert run(cmd, env=ENV | {"RECOVERY_BOUNDARY": "edit_prepared"}).returncode == -signal.SIGKILL
    (inputs / "check_point_wkt.py").write_text("raise RuntimeError('changed checks')\n")
    before = (directory / "work/geojson_pydantic/features.py").read_bytes()
    proc = resume(directory)
    assert proc.returncode == 1 and "Environment or check inputs changed" in proc.stdout
    assert before == (directory / "work/geojson_pydantic/features.py").read_bytes()
    audit(directory, stop_reason="needs_review", cause="external check source changed", new_writes=0)


@pytest.mark.parametrize("repeatable", [True, False])
def test_wait_for_old_check_and_only_rerun_declared_repeatable_commands(tmp_path, repeatable):
    directory = tmp_path / "run"
    marker, release = tmp_path / "started", tmp_path / "release"
    code = ("import os,time,pathlib,sys\n"
            "marker,release=map(pathlib.Path,sys.argv[1:])\n"
            "with marker.open('a') as f: print(os.getpid(),file=f)\n"
            "while not release.exists(): time.sleep(.05)\n")
    process = subprocess.Popen(command(directory, repeatable=repeatable,
                                       override=["python", "-c", code, str(marker), str(release)]), env=ENV)
    try:
        wait_for(lambda: marker.exists() and marker.read_text().strip())
        process.kill()
        assert process.wait(timeout=10) == -signal.SIGKILL
        child = int(marker.read_text())
        blocked = resume(directory, instrument=False)
        assert blocked.returncode == 1 and "needs_review" in blocked.stdout
        assert len(marker.read_text().splitlines()) == 1
    finally:
        release.touch()
        if process.poll() is None:
            process.kill()
            process.wait()
    # Exited but unreaped children can remain in /proc as zombies under a container init.
    stat = Path(f"/proc/{child}/stat")
    wait_for(lambda: not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] == "Z")
    done = resume(directory, instrument=False)
    assert done.returncode == (0 if repeatable else 1), done.stdout + done.stderr
    assert len(marker.read_text().splitlines()) == (3 if repeatable else 1)
    if repeatable:
        events = rows(directory / "trace.jsonl")
        assert sum(e["event"] == "check_retry" for e in events) == 1
    audit(directory, repeatable=repeatable, while_old_check_running=blocked.stdout, after_exit=done.stdout,
          command_launches=len(marker.read_text().splitlines()))


def test_reopen_logs_reserves_orphan_ids_and_preserves_task_quota(tmp_path):
    directory = tmp_path / "logs"
    first = CheckLogs(directory, per_check_bytes=10, total_bytes=14)
    ref = first.capture(io.BytesIO(b"first\n"), 6, environment="baseline", patch_sha256=sha256(b"").hexdigest())
    (directory / "check-0002.log").write_bytes(b"lost\n")
    reopened = CheckLogs(directory, per_check_bytes=10, total_bytes=14, restore=[ref])
    assert reopened.read_lines("check-0001", 1, 1) == b"first\n"
    with pytest.raises(ValueError, match="Unknown check_id"):
        reopened.read_lines("check-0002", 1, 1)
    new = reopened.capture(io.BytesIO(b"a\nb\n"), 4, environment="target", patch_sha256="x")
    assert new["check_id"] == "check-0003" and new["omitted_bytes"] == 2
    assert (directory / "check-0002.log").read_bytes() == b"lost\n"


def test_uncommitted_raw_check_output_is_preserved_and_safely_rechecked(tmp_path):
    directory = tmp_path / "run"
    killed_at(directory, "check_output_saved", override=["python", "-c", "print('receipt-test')"])
    raw = directory / "check-logs/check-0001.log"
    before = raw.read_bytes()
    result = resume(directory)
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((directory / "summary.json").read_text())
    assert raw.read_bytes() == before == b"receipt-test\n"
    assert report["baseline"]["check_log"]["check_id"] == "check-0002"
    assert report["target"]["check_log"]["check_id"] == "check-0003"
    audit(directory, first_raw_log_preserved=True, check_id_after_retry="check-0002",
          final=report["stop_reason"], accepted_edits=report["accepted_edits"])
