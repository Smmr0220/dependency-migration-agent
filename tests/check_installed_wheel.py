"""Run after installing the built wheel, not an editable checkout."""

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import zipfile
from importlib import metadata
from pathlib import Path, PurePosixPath


def main():
    wheel = Path(sys.argv[1]).resolve()
    checkout = Path(__file__).resolve().parent.parent
    import depagent
    from depagent.migration.docs import GUIDE_PATH, GUIDE_SHA256

    package = Path(depagent.__file__).resolve().parent
    assert not package.is_relative_to(checkout / "depagent"), "checkout shadows the installed wheel"
    assert depagent.__version__ == metadata.version("dependency-migration-agent")
    with zipfile.ZipFile(wheel) as archive:
        for notice in ("LICENSE", "NOTICE.md"):
            [entry] = [n for n in archive.namelist() if n.endswith(f".dist-info/licenses/{notice}")]
            assert archive.read(entry) == (checkout / notice).read_bytes(), notice
        for resource in (GUIDE_PATH, GUIDE_PATH.parent / "LICENSE"):
            assert resource.is_relative_to(package)
            name = resource.relative_to(package.parent).as_posix()
            assert resource.read_bytes() == archive.read(name) == (checkout / name).read_bytes()
        assert hashlib.sha256(GUIDE_PATH.read_bytes()).hexdigest() == GUIDE_SHA256
        sources = [name for name in archive.namelist() if name.startswith("depagent/") and name.endswith(".py")]
        expected = {path.relative_to(checkout).as_posix() for path in (checkout / "depagent").rglob("*.py")}
        assert set(sources) == expected and len(sources) == len(expected), "wheel source inventory differs"
        for name in sources:
            relative = PurePosixPath(name)
            assert ".." not in relative.parts
            assert (checkout / relative).read_bytes() == archive.read(name), name
            assert (package.parent / relative).read_bytes() == archive.read(name), name
    with tempfile.TemporaryDirectory(prefix="depagent-wheel-") as work:
        cli = shutil.which("depagent")
        assert cli, "installed console entry point is missing"
        help_result = subprocess.run([cli, "--help"], cwd=work, capture_output=True, text=True, check=True)
        assert "depagent" in help_result.stdout.lower()
        # The package is already imported from site-packages; this path is only for test fixtures.
        sys.path.insert(0, str(checkout))
        import pytest

        result = int(pytest.main([
            "-q", "--import-mode=importlib", str(checkout / "tests/test_mcp_resources.py"),
            "--basetemp=" + str(Path(work) / "pytest"), "-o", "cache_dir=" + str(Path(work) / "cache"),
        ]))
        loaded = {name: Path(module.__file__).resolve() for name, module in list(sys.modules.items())
                  if (name == "depagent" or name.startswith("depagent.")) and getattr(module, "__file__", None)}
        assert all(path.is_relative_to(package) for path in loaded.values()), loaded
    print(json.dumps({"version": depagent.__version__, "wheelSha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                      "packageRoot": str(package), "matchingPythonFiles": len(sources),
                      "consoleExit": help_result.returncode, "resourceTestsExit": result}, indent=2))
    raise SystemExit(result)


if __name__ == "__main__":
    main()
