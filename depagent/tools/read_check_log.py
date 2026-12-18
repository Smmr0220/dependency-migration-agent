"""Archive the bounded public output of one migration and expose it by check ID."""

import io
import re
from hashlib import sha256
from itertools import islice
from typing import ClassVar

from .base import Tool


def diagnostic_window(lines):
    """Prefer the exception closing a traceback to an outer test-runner error."""
    if not lines:
        return [], None
    traceback_start = None
    standalone = None
    for number, raw in enumerate(lines, 1):
        line = raw.rstrip(b"\r\n")
        if line.startswith(b"Traceback (most recent call last):"):
            traceback_start = number
        elif traceback_start and re.fullmatch(rb"[A-Za-z_][\w.]*(?::.*)?", line):
            start, error = traceback_start, number
            break
        elif standalone is None and re.match(rb"^(?:E\s+)?[\w.]*(?:Error|Exception)(?::|$)", line):
            standalone = number
    else:
        if standalone is None:
            return [max(1, len(lines) - 4), len(lines)], None
        start = error = standalone
    # Some exceptions put their field name and explanation on the following lines.
    end = error
    while end < min(error + 3, len(lines)) and lines[end].strip() and not lines[end].startswith(b"Traceback "):
        end += 1
    return [start, end], error


def brief_diagnostic(text):
    lines = io.BytesIO(text.encode()).readlines()
    window, error = diagnostic_window(lines)
    if not window:
        return ""
    start = error or window[0]
    excerpt = b"".join(lines[start - 1:window[1]]).decode()
    if len(excerpt) > 1600:
        return excerpt[:1600] + "\n[diagnostic excerpt truncated]"
    return excerpt


class CheckLogs(Tool):
    """The runner registers raw output. The model can only request lines of a registered check."""

    name = "read_check_log"
    description = (
        "Read original public test output for a registered check_id in this task. "
        "Use inclusive 1-based log line numbers. For a long selection continue at the returned next_char_offset."
    )
    parameters: ClassVar[dict] = {
        "type": "object", "additionalProperties": False, "required": ["check_id", "start_line", "end_line"],
        "properties": {
            "check_id": {"type": "string", "description": "ID from a public check in this task."},
            "start_line": {"type": "integer", "minimum": 1}, "end_line": {"type": "integer", "minimum": 1},
            "char_offset": {"type": "integer", "minimum": 0, "description": "Character offset within the same line range."},
        },
    }
    page_chars = 4000

    def __init__(self, directory, *, per_check_bytes=1024 * 1024, total_bytes=8 * 1024 * 1024, restore=None):
        self.directory = directory
        self.directory.mkdir(exist_ok=restore is not None)
        self.per_check_bytes = per_check_bytes
        self.remaining_bytes = total_bytes
        self.records = {}
        self.sequence = 0
        if restore is not None:
            # A crash can leave raw output without a committed check result. Reserve its ID and bytes too.
            for path in directory.glob("check-*.log"):
                match = re.fullmatch(r"check-(\d+)\.log", path.name)
                if match and path.is_file() and not path.is_symlink():
                    self.sequence = max(self.sequence, int(match[1]))
                    self.remaining_bytes = max(0, self.remaining_bytes - path.stat().st_size)
            for record in restore:
                key = record["check_id"]
                path = directory / f"{key}.log"
                if path.is_symlink() or not path.is_file() or sha256(path.read_bytes()).hexdigest() != record["stored_sha256"]:
                    raise ValueError(f"Cannot restore original output of {key}")
                self.records[key] = record

    def capture(self, stream, size, *, environment, patch_sha256):
        stream.seek(0)
        data = stream.read(min(size, self.per_check_bytes, self.remaining_bytes))
        if len(data) < size:
            # A partial UTF-8 character or half of a line must never masquerade as an original line.
            data = data[:data.rfind(b"\n") + 1]
        lines = io.BytesIO(data).readlines()
        window, error = diagnostic_window(lines)
        # The old report can still contain a late error beyond the retained prefix.
        use_tail = len(data) < size and error is None
        self.sequence += 1
        check_id = f"check-{self.sequence:04d}"
        with (self.directory / f"{check_id}.log").open("xb") as dest:
            dest.write(data)
        record = {
            "check_id": check_id, "environment": environment, "patch_sha256": patch_sha256,
            "total_bytes": size, "omitted_bytes": size - len(data),
            "stored_sha256": sha256(data).hexdigest(),
            "readable_lines": [1, len(lines)] if lines else [], "exception_line": error,
            "diagnostic_source": "report_tail" if use_tail else "archive",
            "diagnostic_lines": [] if use_tail else window,
        }
        self.records[check_id] = record
        self.remaining_bytes -= len(data)
        return record

    def read_lines(self, check_id, start_line, end_line):
        if not isinstance(check_id, str) or check_id not in self.records:
            raise ValueError("Unknown check_id for this task. Use an ID from a registered public check.")
        record = self.records[check_id]
        available = record["readable_lines"]
        if (type(start_line) is not int or type(end_line) is not int or
                not available or not 1 <= start_line <= end_line <= available[1]):
            raise ValueError(f"{check_id}: readable_lines={available}, omitted_bytes={record['omitted_bytes']}. "
                             "Choose an inclusive range inside the saved lines.")
        path = self.directory / f"{check_id}.log"
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"{check_id}: the registered log is no longer a regular file.")
        stored_size = record["total_bytes"] - record["omitted_bytes"]
        with path.open("rb") as src:
            data = src.read(stored_size + 1)
        if sha256(data).hexdigest() != record["stored_sha256"]:
            raise ValueError(f"{check_id}: the stored output has changed since this check.")
        return b"".join(islice(io.BytesIO(data), start_line - 1, end_line))

    def execute(self, check_id: str, start_line: int, end_line: int, char_offset: int = 0) -> str:
        data = self.read_lines(check_id, start_line, end_line)
        encoding_note = ""
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("utf-8", errors="backslashreplace")
            encoding_note = " [invalid UTF-8 bytes shown as escapes]"
        if type(char_offset) is not int or not 0 <= char_offset < len(text):
            raise ValueError("char_offset must point inside the requested log lines.")
        end = char_offset + self.page_chars
        record = self.records[check_id]
        header = (f"{check_id} {record['environment']} patch_sha256={record['patch_sha256']} "
                  f"lines={start_line}-{end_line} char_offset={char_offset}{encoding_note}")
        if end < len(text):
            header += f" next_char_offset={end}"
        return header + "\n" + text[char_offset:end]
