"""Search-and-replace file editing (Claude Code's key innovation).

The core idea: instead of sending whole-file rewrites or line-number patches,
the LLM specifies an *exact* substring to find and its replacement. The
substring must appear exactly once in the file, which eliminates ambiguity
and makes edits safe and reviewable.
"""

import difflib
import os
from pathlib import Path
from typing import ClassVar

from ..checkpoints import record as _record_checkpoint
from ..checkpoints import wrote as _record_write
from .base import Tool

# track files changed this session for /diff
_changed_files: set[str] = set()


class EditFileTool(Tool):
    name = "edit_file"
    description = (
        "Edit a file by replacing an exact string match. "
        "old_string must appear exactly once in the file for safety. "
        "Include enough surrounding context to ensure uniqueness."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "Path to the file to edit",
            },
            "old_string": {
                "type": "string",
                "description": "Exact text to find (must be unique in file)",
            },
            "new_string": {
                "type": "string",
                "description": "Replacement text",
            },
        },
        "required": ["file_path", "old_string", "new_string"],
    }

    def execute(self, file_path: str, old_string: str, new_string: str) -> str:
        from .base import FILE_MUTATION_LOCK

        try:
            with FILE_MUTATION_LOCK:
                p = Path(file_path).expanduser().resolve()
                if not p.exists():
                    return f"Error: {file_path} not found"

                try:
                    # newline="" reads the file's own line endings, untranslated
                    with p.open(encoding="utf-8", newline="") as f:
                        raw = f.read()
                except UnicodeDecodeError:
                    return f"Error: {file_path} is not a UTF-8 text file (edit_file only edits text files)"
                out, diff = prepare_edit(raw, old_string, new_string, file_path, diff_path=str(p))
                _record_checkpoint(p)
                with p.open("w", encoding="utf-8", newline="") as f:
                    f.write(out)
                _record_write(p, p.read_bytes())
                _changed_files.add(str(p))

            return f"Edited {file_path}\n{diff}"
        except Exception as e:  # noqa: BLE001
            # boundary: the agent gets an error string, not a traceback
            return f"Error: {e}"


def prepare_edit(raw: str, old_string: str, new_string: str, file_path: str, *, diff_path: str | None = None) -> tuple[str, str]:
    """Compute the proposed bytes (as text) and display diff without touching the file."""
    crlf = raw.count("\r\n")
    counts = {"\n": raw.count("\n") - crlf, "\r\n": crlf, "\r": raw.count("\r") - crlf}
    eol = max(counts, key=counts.get) if any(counts.values()) else os.linesep
    content = raw.replace("\r\n", "\n").replace("\r", "\n")
    old_string = old_string.replace("\r\n", "\n")
    new_string = new_string.replace("\r\n", "\n")
    occurrences = content.count(old_string)
    if occurrences == 0:
        preview = content[:500] + ("..." if len(content) > 500 else "")
        raise ValueError(f"old_string not found in {file_path}.\nFile starts with:\n{preview}")
    if occurrences > 1:
        raise ValueError(f"old_string appears {occurrences} times in {file_path}. Include more surrounding lines to make it unique.")
    new_content = content.replace(old_string, new_string, 1)
    if "\n" in old_string + new_string:
        out = new_content.replace("\n", eol)
    else:  # Keep unrelated line endings intact for a one-line replacement.
        out = raw.replace(old_string, new_string, 1)
    return out, _unified_diff(content, new_content, diff_path or file_path)


def _unified_diff(old: str, new: str, filename: str, context: int = 3) -> str:
    """Generate a compact unified diff between old and new file content."""
    old_lines = old.splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    diff = difflib.unified_diff(
        old_lines, new_lines,
        fromfile=f"a/{filename}", tofile=f"b/{filename}",
        n=context,
    )
    result = "".join(diff)
    # truncate enormous diffs
    if len(result) > 3000:
        result = result[:2500] + "\n... (diff truncated)\n"
    return result
