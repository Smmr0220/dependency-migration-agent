"""Version, symbol, path and provenance boundaries for the target environment's declaration fallback."""

import base64
import csv
import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

from corecoder.migration import declarations
from corecoder.migration.agent import document_view
from corecoder.tools.search_migration_docs import SearchMigrationDocs


def wheel(site, name, version, files, requirements=()):
    info = site / f"{name}-{version}.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n" +
                                  "".join(f"Requires-Dist: {req}\n" for req in requirements))
    with (info / "RECORD").open("w", newline="") as f:
        rows = csv.writer(f)
        for relative, body in files.items():
            file = site / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(body.encode())
            checksum = base64.urlsafe_b64encode(sha256(file.read_bytes()).digest()).decode().rstrip("=")
            rows.writerow([relative, "sha256=" + checksum, file.stat().st_size])


@pytest.fixture
def site(tmp_path, monkeypatch):
    site = tmp_path / "library"
    wheel(site, "pydantic", "2.0.2", {"pydantic/root.pyi": "class RootType: ...\n"},
          ("backing-impl (==1.7)", "unrelated>=1", "absent==1; extra == 'docs'"))
    wheel(site, "backing_impl", "1.7", {"backing/api.pyi": (
        "raise RuntimeError('a stub must only be parsed')\n"
        "class Receipt:\n    @staticmethod\n    def build(\n        data: str,\n    ) -> int:\n"
        "        \"\"\"Description after the signature.\"\"\"\n"
        "class Other:\n    def build(self) -> str: ...\n"
    )})
    wheel(site, "unrelated", "1.0", {"unrelated.pyi": "class Outside: ...\n"})
    monkeypatch.setattr(declarations, "target_library_paths", lambda python: [site])
    return site


def test_declared_package_and_exact_owner_with_the_installed_version(site):
    tool = SearchMigrationDocs("2.0.2", target_python="registered-python")
    query = ["build", "Receipt.build", "ValidationError"]
    raw = tool.execute(query)
    hit, = json.loads(raw)["sections"]
    assert (hit["package"], hit["package_version"], hit["path"], hit["title"]) == ("backing-impl", "1.7", "backing/api.pyi", "Receipt.build")
    assert hit["source_url"] == (site / "backing/api.pyi").as_uri() + "#L3-L6"
    assert hit["text"] == "\n".join((site / "backing/api.pyi").read_text().splitlines()[2:6])
    view, = json.loads(document_view(raw, query))["sections"]
    assert view["excerpt"] == hit["text"]
    for k in ("source_kind", "path", "package", "package_version", "first_line", "last_line", "source_url"):
        assert view[k] == hit[k]
    assert json.loads(tool.execute(["RootType"]))["sections"][0]["package"] == "pydantic"
    assert [h["title"] for h in json.loads(tool.execute(["build", "Receipt", "ValidationError"]))["sections"]] == ["Receipt.build"]
    assert [h["title"] for h in json.loads(tool.execute(["backing.api.Other.build"]))["sections"]] == ["Other.build"]
    assert json.loads(tool.execute(["MissingOwner.build", "build", "ValidationError"]))["sections"] == []
    assert json.loads(tool.execute(["Outside"]))["sections"] == []


def test_only_manifest_files_inside_the_distribution_are_eligible(site, tmp_path):
    declared = site / "backing/api.pyi"
    (site / "backing/unregistered.pyi").write_text("class Unregistered: ...\n")
    external = tmp_path / "external.pyi"
    declared.rename(external)
    declared.symlink_to(external)
    tool = SearchMigrationDocs("2.0.2", target_python="registered-python")
    assert json.loads(tool.execute(["Receipt.build"]))["sections"] == []
    assert json.loads(tool.execute(["Unregistered"]))["sections"] == []


def test_changed_bytes_or_versions_cannot_be_cited_as_the_pinned_original(site):
    file = site / "backing/api.pyi"
    file.write_text(file.read_text() + "# changed\n")
    with pytest.raises(ValueError, match="RECORD"):
        SearchMigrationDocs("2.0.2", target_python="registered-python").execute(["Receipt.build"])
    with pytest.raises(ValueError, match="pydantic==2.1.0"):
        SearchMigrationDocs("2.1.0", target_python="registered-python").execute(["Receipt.build"])
    meta = site / "backing_impl-1.7.dist-info/METADATA"
    meta.write_text(meta.read_text().replace("Version: 1.7", "Version: 2"))
    with pytest.raises(ValueError, match="backing-impl==1.7, found 2"):
        SearchMigrationDocs("2.0.2", target_python="registered-python").execute(["Receipt.build"])


def test_a_guide_hit_works_without_opening_the_target_interpreter(tmp_path):
    tool = SearchMigrationDocs("2.0.2", target_python=tmp_path / "unavailable")
    hit, = json.loads(tool.execute(["GenericModel", "generics"]))["sections"]
    assert hit["chunk_id"] == "pydantic/2.0.2/migration:L111"


def test_launcher_selects_the_target_venv_even_when_pythonpath_points_elsewhere(tmp_path, monkeypatch):
    env = tmp_path / "target"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", env], check=True)
    python = env / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "other"))
    paths = declarations.target_library_paths(python)
    assert paths and all(Path(p).is_relative_to(env) and Path(p).is_dir() for p in paths)
