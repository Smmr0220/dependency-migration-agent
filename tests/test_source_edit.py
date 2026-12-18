"""Exercise the task-scoped read version and edit boundary without a model."""

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from stat import S_IMODE

import pytest

from corecoder import checkpoints
from corecoder.tools.scoped_source import CheckoutSources, SourceEditTool, SourceReadTool


@pytest.fixture
def worktree(tmp_path):
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", checkout], check=True)
    (checkout / "src").mkdir()
    (checkout / "tests").mkdir()
    (checkout / "src/app.py").write_bytes(b"target = 1\r\nother = 0\r\n")
    (checkout / "tests/check.py").write_bytes(b"target = 1\n")
    subprocess.run(["git", "-C", checkout, "add", "--", "src/app.py", "tests/check.py"], check=True)
    sources = CheckoutSources(checkout, "src")
    return checkout, SourceReadTool(sources, include_version=True), SourceEditTool(sources, max_edits=1)


@pytest.mark.parametrize("prefix", ["", "version: "], ids=["digest", "copied-header"])
def test_only_a_matching_read_can_authorize_one_edit(worktree, prefix):
    checkout, read, edit = worktree
    path = checkout / "src/app.py"
    before = path.read_bytes()
    version = sha256(before).hexdigest()
    assert "read_file first" in edit.execute("src/app.py", "target = 1", "target = 2", version)
    assert read.execute("src/app.py", limit=1).splitlines()[:2] == [f"version: {version}", "1\ttarget = 1"]
    assert "does not match" in edit.execute("src/app.py", "target = 1", "target = 2", prefix + "incorrect")
    assert "appears 2 times" in edit.execute("src/app.py", " = ", "=", version)
    assert "no change" in edit.execute("src/app.py", "target", "target", version)
    assert path.read_bytes() == before
    permissions = S_IMODE(path.stat().st_mode)
    feedback = edit.execute("src/app.py", "target = 1", "target = 2", prefix + version)
    assert feedback.startswith("Edited src/app.py") and "+target = 2" in feedback
    assert path.read_bytes() == before.replace(b"target = 1", b"target = 2")
    assert S_IMODE(path.stat().st_mode) == permissions and checkpoints.pending() == 0
    again = read.execute("src/app.py").splitlines()[0].split()[1]
    assert "budget reached" in edit.execute("src/app.py", "target = 2", "target = 3", again)


def test_changed_unrelated_line_rejects_stale_read_until_reread(worktree):
    checkout, read, edit = worktree
    path = checkout / "src/app.py"
    old = read.execute("src/app.py", limit=1).splitlines()[0].split()[1]
    external = path.read_bytes().replace(b"other = 0", b"other = 9")
    path.write_bytes(external)
    assert "changed since read_file" in edit.execute("src/app.py", "target = 1", "target = 2", "version: " + old)
    assert path.read_bytes() == external and edit.edits_applied == 0
    fresh = read.execute("src/app.py").splitlines()[0].split()[1]
    assert fresh != old
    assert edit.execute("src/app.py", "target = 1", "target = 2", fresh).startswith("Edited")
    assert path.read_bytes() == external.replace(b"target = 1", b"target = 2")


def test_writes_outside_registered_sources_are_rejected(worktree):
    checkout, read, edit = worktree
    version = read.execute("src/app.py").splitlines()[0].split()[1]
    (checkout / "src/untracked.py").write_bytes(b"target = 1\n")
    for name in ("tests/check.py", "src/../tests/check.py", "src/untracked.py", str(checkout / "tests/check.py")):
        assert "outside" in edit.execute(name, "target = 1", "target = 2", version)
        assert (checkout / name).read_bytes() == b"target = 1\n"
    path = checkout / "src/app.py"
    path.unlink()
    try:
        path.symlink_to(checkout / "tests/check.py")
    except OSError as exc:
        pytest.skip(f"Filesystem cannot create a symlink: {exc}")
    assert "outside" in edit.execute("src/app.py", "target = 1", "target = 2", version)
    assert (checkout / "tests/check.py").read_bytes() == b"target = 1\n"


def test_parallel_edits_cannot_both_consume_the_same_read(worktree):
    checkout, read, limited = worktree
    edit = SourceEditTool(limited.sources)
    version = read.execute("src/app.py").splitlines()[0].split()[1]
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(edit.execute, "src/app.py", "target = 1", f"target = {n}", version) for n in (2, 3)]
        results = [f.result(timeout=5) for f in futures]
    assert sum(result.startswith("Edited") for result in results) == 1
    assert edit.edits_applied == 1
    assert (checkout / "src/app.py").read_bytes().splitlines()[0] in (b"target = 2", b"target = 3")


def test_recheck_requested_in_same_turn_as_edit_is_not_evidence(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "cases"))
    from edit_exercise import verify_edit_trace

    source = "src/app.py"
    before = {"status": "failed", "stage": "import", "tests_run": 0, "detail": "ImportError: cannot import name 'GenericModel'"}
    after = {"status": "passed", "stage": "tests", "tests_run": 2}
    actions = [
        ("run_public_checks", {}, json.dumps(before)),
        ("read_file", {"file_path": source}, "version: known\n1\ttarget = 1"),
        ("edit_file", {"file_path": source, "expected_version": "version: known"}, "Edited src/app.py\n"),
        ("run_public_checks", {}, json.dumps(after)),
    ]
    messages = []
    for index, (name, args, result) in enumerate(actions):
        call = {"id": str(index), "function": {"name": name, "arguments": json.dumps(args)}}
        messages.append({"role": "assistant", "tool_calls": [call]})
        messages.append({"role": "tool", "tool_call_id": str(index), "content": result})
    messages.append({"role": "assistant", "content": json.dumps(after)})
    verify_edit_trace(messages, tmp_path, [source])
    parallel = {"role": "assistant", "tool_calls": messages[4]["tool_calls"] + messages[6]["tool_calls"]}
    with pytest.raises(ValueError, match="separate"):
        verify_edit_trace([*messages[:4], parallel, messages[5], *messages[7:]], tmp_path, [source])
