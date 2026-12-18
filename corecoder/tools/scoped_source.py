"""Read, search and edit the tracked Python sources selected for one task checkout."""

import os
import subprocess
from hashlib import sha256
from pathlib import Path
from stat import S_IMODE
from tempfile import TemporaryDirectory
from typing import ClassVar

from .base import FILE_MUTATION_LOCK
from .edit import EditFileTool, prepare_edit
from .grep import GrepTool
from .read import ReadFileTool, numbered_lines


def version_digest(value: str) -> str:
    """Accept either the displayed version header or its digest."""
    return value.strip().removeprefix("version:").strip()


class SourceChanged(ValueError):
    pass


def replace_checked(sources, path, before, replacement, mode):
    """Stage beside the target and verify its contents and permissions immediately before rename."""
    with TemporaryDirectory(dir=path.parent, prefix=".corecoder-edit-") as scratch:
        staged = Path(scratch) / "replacement"
        staged.write_bytes(replacement)
        staged.chmod(mode)
        if not sources.allows(path) or S_IMODE(path.stat().st_mode) != mode or path.read_bytes() != before:
            raise SourceChanged("source changed while preparing the edit. Read it again.")
        staged.replace(path)


def checkout_git_env() -> dict[str, str]:
    """Use the requested checkout even when the caller was launched by a Git hook."""
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_PREFIX"):
        env.pop(key, None)
    return env


class CheckoutSources:
    def __init__(self, checkout: Path, scope: str):
        self.root = checkout.resolve()
        self.scope = scope
        entries = subprocess.check_output(
            ["git", "--literal-pathspecs", "ls-files", "--stage", "-z", "--", scope], cwd=self.root, env=checkout_git_env(),
        )
        paths = set()
        for entry in entries.split(b"\0"):
            if entry.endswith(b".py"):
                header, name = entry.split(b"\t", 1)
                mode, _, stage = header.split()
                if mode in (b"100644", b"100755") and stage == b"0":
                    paths.add(self.root / os.fsdecode(name))
        self.paths = frozenset(paths)
        self.read_versions: dict[Path, str] = {}

    def allows(self, path: Path) -> bool:
        # Check the current file as well as its registered name. A symlink is
        # not the regular source file that the tool is supposed to read.
        return path in self.paths and path.is_file() and path.resolve() == path

    def current_version(self, file_path: str) -> str | None:
        """Check a remembered file on disk without granting a read of its new version."""
        path = self.root / file_path
        with FILE_MUTATION_LOCK:
            current = None
            try:
                if self.allows(path):
                    digest = sha256()
                    with path.open("rb") as source:
                        for block in iter(lambda: source.read(128 * 1024), b""):
                            digest.update(block)
                    current = digest.hexdigest()
            except (OSError, RuntimeError):
                # A removed, unreadable or redirected file cannot support a pending edit.
                pass
            if self.read_versions.get(path) != current:
                self.read_versions.pop(path, None)
            return current


class SourceGrepTool(GrepTool):
    description = "Search the task's Python sources by regex. Returns matching file paths, line numbers and source lines."
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {"pattern": GrepTool.parameters["properties"]["pattern"]},
        "required": ["pattern"],
        "additionalProperties": False,
    }

    def __init__(self, sources: CheckoutSources):
        self.sources = sources

    def execute(self, pattern: str) -> str:
        return super().execute(pattern, path=str(self.sources.root))

    def _walk(self, root: Path, include: str | None) -> tuple[list[Path], bool]:
        # Supply the candidate files to the upstream matcher and keep its scan limit.
        paths = sorted(path for path in self.sources.paths if self.sources.allows(path))
        return paths[:5000], len(paths) > 5000


class SourceReadTool(ReadFileTool):
    description = "Read numbered lines from a task Python file using a path returned by grep or a checkout-relative path."

    def __init__(self, sources: CheckoutSources, *, include_version: bool = False):
        self.sources = sources
        self.include_version = include_version
        if include_version:
            self.description += " The version header identifies these bytes for edit_file."

    def execute(self, file_path: str, offset: int = 1, limit: int = 2000) -> str:
        path = self.sources.root / file_path
        if not self.sources.allows(path):
            return "Read denied: select a tracked Python source file in this task's scope."
        if not self.include_version:
            return super().execute(str(path), offset, limit)
        with FILE_MUTATION_LOCK:
            if not self.sources.allows(path):
                return "Read denied: source path changed."
            try:
                raw = path.read_bytes()
                lines = numbered_lines(raw.decode("utf-8"), offset, limit)
            except (OSError, UnicodeError) as exc:
                return f"Read failed: {exc}"
            version = sha256(raw).hexdigest()
            self.sources.read_versions[path] = version
            return f"version: {version}\n{lines}"


class SourceEditTool(EditFileTool):
    description = "Replace one unique string in a task source. First read it and copy its version header into expected_version."
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            **EditFileTool.parameters["properties"],
            "expected_version": {
                "type": "string",
                "description": "SHA-256 from read_file, optionally including the 'version:' label.",
            },
        },
        "required": [*EditFileTool.parameters["required"], "expected_version"],
        "additionalProperties": False,
    }

    def __init__(self, sources: CheckoutSources, *, max_edits: int | None = None):
        self.sources = sources
        self.max_edits = max_edits
        self.edits_applied = 0

    def execute(self, file_path: str, old_string: str, new_string: str, expected_version: str) -> str:
        return self.apply_checked(file_path, expected_version, lambda text, name: prepare_edit(text, old_string, new_string, name))

    def apply_checked(self, file_path, expected_version, prepare, *, install=None):
        """Compute the replacement on the verified bytes and atomically install that version."""
        path = self.sources.root / file_path
        with FILE_MUTATION_LOCK:
            if not self.sources.allows(path):
                return "Edit denied: outside the task's tracked regular Python sources."
            if self.max_edits is not None and self.edits_applied >= self.max_edits:
                return "Edit denied: edit budget reached. Run the public checks."
            if path not in self.sources.read_versions:
                return "Edit denied: read_file first and supply its version for this path."
            if not isinstance(expected_version, str):
                return "Edit denied: expected_version must be the version string from read_file."
            digest = version_digest(expected_version)
            if self.sources.read_versions[path] != digest:
                return "Edit denied: version does not match the latest read_file result for this path."
            try:
                before = path.read_bytes()
                if sha256(before).hexdigest() != digest:
                    del self.sources.read_versions[path]
                    return "Edit denied: file changed since read_file. Read it again."
                name = path.relative_to(self.sources.root).as_posix()
                updated, diff = prepare(before.decode("utf-8"), name)
                replacement = updated.encode("utf-8")
                if replacement == before:
                    return "Edit denied: replacement would make no change."
                mode = S_IMODE(path.stat().st_mode)
                (install or replace_checked)(self.sources, path, before, replacement, mode)
            except SourceChanged as exc:
                self.sources.read_versions.pop(path, None)
                return f"Edit denied: {exc}"
            except (OSError, ValueError) as exc:
                return f"Edit failed: {exc}"
            del self.sources.read_versions[path]
            self.edits_applied += 1
            return f"Edited {name}\n{diff}"
