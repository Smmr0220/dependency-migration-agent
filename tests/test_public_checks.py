"""Regression tests for the agent's work-in-progress feedback and the teaching trace."""

import json
import platform
import sys
from pathlib import Path

import pytest

CASES = Path(__file__).resolve().parents[1] / "cases"


@pytest.fixture
def config(monkeypatch):
    monkeypatch.syspath_prepend(str(CASES))
    import public_checks
    from verify import REGISTRY

    return public_checks, json.loads(REGISTRY.read_text(encoding="utf-8"))


def test_geojson_checks_follow_unstaged_edits(config, tmp_path):
    public, registry = config
    from verify import CACHE, git, prepare_checkout

    case_id = public.PUBLIC_CASE
    cache = CACHE / case_id
    controls = cache / "controls"
    reference = controls / "reference.patch"
    lost_sign = controls / "lost-sign.patch"
    if not all(p.exists() for p in (public.TARGET_PYTHON, cache / "source/.git", reference, lost_sign)):
        pytest.skip("Prepare the GeoJSON cache and calibration patches as described in cases/geojson-pydantic/README.md")
    checkout = tmp_path / "checkout"
    base = prepare_checkout(CASES / case_id, registry["cases"][case_id], checkout)
    tool = public.RunPublicChecks(checkout, case_id, registry)

    original = json.loads(tool.execute())
    assert (original["status"], original["stage"], original["tests_run"]) == ("failed", "import", 0)
    assert 'File "geojson_pydantic/features.py", line 6' in original["detail"]
    assert "ImportError: cannot import name 'GenericModel'" in original["detail"]
    assert str(checkout) not in original["detail"]
    assert [r["status"] for r in original["tests"].values()] == ["not_run", "not_run"]

    git(checkout, "apply", "--whitespace=nowarn", reference)
    fixed = json.loads(tool.execute())
    assert (fixed["status"], fixed["stage"], fixed["tests_run"]) == ("passed", "tests", 2)
    assert [r["status"] for r in fixed["tests"].values()] == ["passed", "passed"]

    git(checkout, "apply", "--reverse", "--whitespace=nowarn", reference)
    git(checkout, "apply", "--whitespace=nowarn", lost_sign)
    broken = json.loads(tool.execute())
    assert (broken["status"], broken["stage"], broken["tests_run"]) == ("failed", "tests", 2)
    east, west = broken["tests"].values()
    assert east["status"] == "passed" and west["status"] == "failed"
    assert "AssertionError:" in west["detail"]
    assert git(checkout, "rev-parse", "HEAD").decode().strip() == base
    assert not git(checkout, "diff", "--cached", "--name-only")


def test_only_approved_public_suite_can_run(config, tmp_path):
    public, registry = config
    case_id = public.PUBLIC_CASE
    with pytest.raises(ValueError, match="No public checks"):
        public.RunPublicChecks(tmp_path, "account-profile", registry)

    tool = public.RunPublicChecks(tmp_path, case_id, registry)
    assert tool.schema()["function"]["parameters"] == {"type": "object", "properties": {}, "additionalProperties": False}
    with pytest.raises(TypeError):
        tool.execute(command="anything")
    registry["cases"][case_id]["suite_sha256"] = "changed"
    changed = json.loads(public.RunPublicChecks(tmp_path, case_id, registry).execute())
    assert (changed["status"], changed["stage"], changed["tests_run"]) == ("error", "suite", 0)
    registry["cases"][case_id]["tests"].append("unpublished.Check.test_private")
    with pytest.raises(ValueError, match="approved public tests"):
        public.RunPublicChecks(tmp_path, case_id, registry)


def test_live_edits_without_the_optional_geojson_cache(config, tmp_path, monkeypatch):
    public, registry = config
    monkeypatch.setattr(public, "TARGET_PYTHON", Path(sys.executable))
    registry["environments"]["v2"] = {"python": platform.python_version()}
    model = tmp_path / "geojson_pydantic.py"
    model.write_text("raise ImportError('fixture')\n", encoding="utf-8")
    tool = public.RunPublicChecks(tmp_path, public.PUBLIC_CASE, registry)
    broken = json.loads(tool.execute())
    assert (broken["status"], broken["stage"], broken["tests_run"]) == ("failed", "import", 0)

    model.write_text(
        "class Point:\n"
        "    def __init__(self, *, type, coordinates):\n"
        "        x, y = coordinates\n"
        '        self.wkt = f"POINT ({x} {y})"\n',
        encoding="utf-8",
    )
    fixed = json.loads(tool.execute())
    assert (fixed["status"], fixed["stage"], fixed["tests_run"]) == ("passed", "tests", 2)


@pytest.mark.parametrize(
    ("source", "timeout", "stage"),
    [("import time\ntime.sleep(10)", 0.5, "timeout"), ("raise SystemExit(0)", 30, "worker")],
)
def test_interrupted_checks_do_not_invent_a_test_count(config, tmp_path, monkeypatch, source, timeout, stage):
    public, registry = config
    monkeypatch.setattr(public, "TARGET_PYTHON", Path(sys.executable))
    registry["environments"]["v2"] = {"python": platform.python_version()}
    registry["comparison"]["verification_timeout_seconds"] = timeout
    (tmp_path / "geojson_pydantic.py").write_text(source, encoding="utf-8")
    result = json.loads(public.RunPublicChecks(tmp_path, public.PUBLIC_CASE, registry).execute())
    assert (result["status"], result["stage"], result["tests_run"]) == ("error", stage, None)


def test_trace_needs_a_matched_call_and_a_faithful_answer():
    from tests.replay.observations import reported_public_failure

    messages = json.loads((Path(__file__).parent / "fixtures/geojson/public-check.json").read_text(encoding="utf-8"))["messages"]
    assert reported_public_failure(messages)
    wrong_id = dict(messages[-2], tool_call_id="different-call")
    assert not reported_public_failure([*messages[:-2], wrong_id, messages[-1]])
    wrong_answer = dict(messages[-1], content='{"status":"failed","stage":"tests","tests_run":2,"exception":null}')
    assert not reported_public_failure([*messages[:-1], wrong_answer])
