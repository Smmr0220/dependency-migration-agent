"""Apply a model's line edits to the version and lines shown in the current request."""

from functools import partial
from typing import ClassVar

from .edit import _unified_diff
from .scoped_source import SourceEditTool


def source_ranges(before, changes, visible):
    """Resolve all inclusive line ranges against the same revision before writing anything."""
    lines = before.splitlines(keepends=True)
    if not isinstance(changes, list) or not changes:
        raise ValueError("Supply a nonempty list of changes")
    previous = len(lines) + 1
    for change in sorted(changes, key=lambda change: change["start"], reverse=True):
        start, end, replacement = change["start"], change["end"], change["replacement"]
        if type(start) is not int or type(end) is not int or not isinstance(replacement, str):
            raise ValueError("Edits require integer start/end lines and a replacement string")
        if not 1 <= start <= end < previous:
            raise ValueError("Edit ranges must be inside the file and must not overlap")
        missing = next((i for i in range(start, end + 1) if i not in visible), None)
        if missing is not None:
            raise ValueError(f"Line {missing} was not visible in this request. Use request_evidence with read_file "
                             f"at offset {start}, limit {end - start + 1}, then edit the displayed lines.")
        previous = start
        newline = "\r\n" if lines[start - 1].endswith("\r\n") else "\n"
        if replacement:
            replacement = replacement.replace("\r\n", "\n").removesuffix("\n").replace("\n", newline)
            if lines[end - 1].endswith("\n"):
                replacement += newline
        lines[start - 1:end] = [replacement]
    return "".join(lines)


class ApplySourceEditsTool(SourceEditTool):
    name = "apply_source_edits"
    description = "Apply one coherent group of changes to one previously read file, then automatically run the checks."
    parameters: ClassVar[dict] = {
        "type": "object", "additionalProperties": False, "required": ["reason", "file_path", "changes"],
        "properties": {
            "reason": {"type": "string", "description": "Link the current failure and the observed source or documentation."},
            "file_path": {"type": "string", "description": "One checkout-relative source path you have read."},
            "changes": {"type": "array", "minItems": 1, "items": {
                "type": "object", "additionalProperties": False, "required": ["start", "end", "replacement"],
                "properties": {
                    "start": {"type": "integer", "minimum": 1, "description": "First original line, inclusive."},
                    "end": {"type": "integer", "minimum": 1, "description": "Last original line, inclusive."},
                    "replacement": {"type": "string", "description": "Complete replacement lines, no line numbers. Empty deletes."},
                },
            }},
        },
    }

    def __init__(self, sources, visible):
        super().__init__(sources)
        self.visible = visible
        self.install = None

    def execute(self, file_path: str, changes: list, reason: str) -> str:
        if not isinstance(file_path, str):
            raise TypeError("Supply a source file path")
        file = self.sources.root / file_path
        version = self.sources.read_versions.get(file)
        if version is None:
            raise ValueError("Read the authorized file before editing it")
        relative = file.relative_to(self.sources.root).as_posix()
        visible = self.visible.get((relative, version), set())

        def replace_lines(before, name):
            updated = source_ranges(before, changes, visible)
            return updated, _unified_diff(before, updated, name)

        install = partial(self.install, {"file": relative, "reason": reason, "changes": changes}) if self.install else None
        return self.apply_checked(str(file), version, replace_lines, install=install)
