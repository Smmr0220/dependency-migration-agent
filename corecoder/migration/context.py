"""Assemble one migration turn and account for the complete chat request before generation."""

import json
import re
from dataclasses import dataclass
from itertools import groupby
from operator import itemgetter

from openai import APIError

from ..context import estimate_tokens


def numbered_rows(text):
    return {int(i): line for i, line in re.findall(r"^(\d+)\t([^\n]*)", text, re.MULTILINE)}


def observation_key(tool, arguments):
    return tool, json.dumps(arguments, sort_keys=True)


def line_ranges(numbers):
    ranges = []
    for _, group in groupby(enumerate(sorted(numbers)), key=lambda row: row[1] - row[0]):
        lines = list(map(itemgetter(1), group))
        ranges.append([lines[0], lines[-1]])
    return ranges


def estimate_request(messages, tools):
    schema = json.dumps(tools, ensure_ascii=False)
    return estimate_tokens([*messages, {"content": schema}]) + 4 * (len(messages) + 1)


class InputBudgetExceeded(ValueError):
    def __init__(self, audit):
        self.audit = audit
        super().__init__(f"Minimum migration request needs {audit['input_tokens']} input tokens, "
                         f"budget is {audit['input_limit']}")


class RequestBudget:
    def __init__(self, window=16384, output=3072, *, reserve=1024, tokenize=None, method="vllm/tokenize"):
        if window < 1 or output < 1 or reserve < 0:
            raise ValueError("Supply a positive context window and output allowance, and a nonnegative reserve")
        self.configured_window = window
        self.window = window
        self.output = output
        self.reserve = reserve
        self.tokenize = tokenize
        self.method = method
        self.server_window = None
        self.counter_error = None

    @classmethod
    def for_llm(cls, llm, window):
        output = getattr(llm, "extra", {}).get("max_tokens") or 3072
        client = getattr(llm, "client", None)
        if client is None or client.base_url.host not in ("127.0.0.1", "localhost", "::1"):
            return cls(window, output)
        local = client.with_options(timeout=10, max_retries=0)
        prefix = local.base_url.path.rstrip("/").removesuffix("/v1")
        url = str(local.base_url.copy_with(path=prefix + "/tokenize"))

        def tokenize(messages, tools):
            result = local.post(url, cast_to=object, body={"model": llm.model, "messages": messages, "tools": tools})
            return result["count"], result["max_model_len"]

        budget = cls(window, output, tokenize=tokenize)
        # Also covers compatible local endpoints which advertise a window but lack /tokenize.
        try:
            models = local.models.list()
            reported = next((getattr(m, "max_model_len", None) for m in models.data if m.id == llm.model), None)
        except APIError:
            reported = None
        if type(reported) is not int or reported < 1:
            reported = None
        budget.window = min(window, reported or 16384)
        budget.server_window = reported
        return budget

    @property
    def input_limit(self):
        return self.window - self.output - self.reserve

    def measure(self, messages, tools):
        estimate = estimate_request(messages, tools)
        count, method = estimate, "estimate"
        if self.tokenize is not None:
            try:
                count, reported = self.tokenize(messages, tools)
                if type(count) is not int or count < 1 or type(reported) is not int or reported < 1:
                    raise ValueError("Unexpected tokenization response")
                self.server_window = reported
                self.window = min(self.configured_window, reported)
                method = self.method
            except (APIError, ValueError, KeyError, TypeError) as exc:
                self.counter_error = type(exc).__name__
                self.tokenize = None
                count = estimate
        return {"method": method, "estimated_tokens": estimate, "input_tokens": count,
                "configured_window": self.configured_window, "server_window": self.server_window,
                "window": self.window, "output": self.output, "reserve": self.reserve,
                "input_limit": self.input_limit, "counter_error": self.counter_error}


def short_document(text, terms, width):
    document = json.loads(text)
    for section in document["sections"]:
        body = section["excerpt"]
        hits = [i for term in terms if (i := body.lower().find(term.lower())) >= 0]
        start = max(0, min(hits, default=0) - width // 4)
        section["excerpt"] = body[start:start + width]
        section["excerpt_offset"] += start
    return json.dumps(document, ensure_ascii=False)


def short_log(text, args, width):
    header, sep, body = text.partition("\n")
    if not sep or len(body) <= width:
        return text
    header = re.sub(r" next_char_offset=\d+", "", header)
    return f"{header} next_char_offset={args.get('char_offset', 0) + width}\n{body[:width]}"


class EvidenceWindows:
    def __init__(self, evidence, state):
        self.evidence = evidence
        self.required = list(dict.fromkeys(k for k in (
            *evidence.requested_keys, evidence.source_key, evidence.docs_key, evidence.log_key,
        ) if k is not None))
        self.args = {key: json.loads(key[1]) for key in evidence.views}
        self.terms = set(re.findall(r"['`\"]([A-Za-z_][\w.]*)['`\"]", state["checks"]))
        if evidence.docs_key:
            self.terms.update(self.args[evidence.docs_key].get("query", []))
        self.reads = evidence.reads
        self.known = {}
        for identity, rows in self.reads.values():
            self.known.setdefault(identity, set()).update(rows)
        # A narrower reread of the failing line should not evict its already observed uses.
        if evidence.source_key in self.reads:
            current_file, current_rows = self.reads[evidence.source_key]
            covered = set(current_rows)
            for key in reversed(self.reads):
                identity, rows = self.reads[key]
                if identity == current_file and key not in self.required and self.matching_rows(rows) - covered:
                    self.required.append(key)
                    covered.update(rows)
        self.recent = [k for k in reversed(evidence.views) if k not in self.required]

    def matching_rows(self, rows):
        return {i for i, line in rows.items() if any(term and term in line for term in self.terms)}

    def source_selection(self, key, rows, level):
        if level == 0 or key not in self.required or not rows:
            return rows.keys()
        anchors = set()
        if key in self.evidence.requested_keys:
            anchors.add(min(rows))
        if self.evidence.location:
            path, line = self.evidence.location
            if self.reads[key][0][0] == path and line in rows:
                anchors.add(line)
        matches = self.matching_rows(rows)
        if level == 1:
            anchors.update(matches)
        if not anchors:
            anchors.add(min(matches or rows))
        radius = 2 if level == 1 else 0
        return {n for i in anchors for n in range(i - radius, i + radius + 1) if n in rows}

    def select(self, level, extra, *, keep_requested_page=False):
        chosen = self.required + self.recent[:extra]
        shown = {}
        observations = {}
        for key in chosen:
            name, args, body = key[0], self.args[key], self.evidence.views[key]
            # A decision can ask to see a specific source or log page again, including lines the excerpt omitted.
            page_level = 0 if keep_requested_page and key in self.evidence.requested_keys else level
            if key in self.reads:
                identity, rows = self.reads[key]
                saved = shown.setdefault(identity, set())
                lines = sorted(set(self.source_selection(key, rows, page_level)) - saved)
                if rows and not lines:
                    continue
                saved.update(lines)
                if len(lines) != len(rows):
                    body = "version: " + identity[1] + "\n" + "\n".join(f"{n}\t{rows[n]}" for n in lines)
            elif level and name == "search_migration_docs" and body.startswith("{"):
                body = short_document(body, args["query"], 600 if level == 1 else 120)
            elif page_level and name == "read_check_log":
                body = short_log(body, args, 800 if page_level == 1 else 120)
            observations[key] = {"tool": name, "arguments": args, "result": body}
            if name == "grep":
                observations[key]["usage"] = "这是搜索当时的位置。请用 read_file 确认当前源码和行号后再编辑。"
        missing = []
        for (path, version), known in self.known.items():
            absent = known - shown.get((path, version), set())
            if absent:
                missing.append({"tool": "read_file", "file_path": path, "version": version, "lines": line_ranges(absent)})
        for key in self.recent[extra:]:
            # Valid file reads already have versioned line ranges above. A denied read has no page to retrieve.
            if key[0] != "read_file":
                missing.append({"tool": key[0], "arguments": self.args[key]})
        return [observations[k] for k in self.evidence.views if k in observations], missing


@dataclass
class PreparedRequest:
    messages: list
    tools: list
    visible: dict
    audit: dict
    observations: dict


def prepare_request(system, state, evidence, tools, budget, *, focused=False):
    windows = EvidenceWindows(evidence, state)

    def render(level, extra, *, focus=False):
        observations, omitted = windows.select(level, extra, keep_requested_page=focus)
        task = dict(state, observations=observations)
        if omitted:
            task["reread"] = omitted
        if level and not focus:
            task["source_files"] = [evidence.location[0]] if evidence.location else []
            task["prior_edits"] = [dict(e, reason=e["reason"][:240]) for e in state["prior_edits"][-1:]]
            task["feedback"] = state["feedback"][:400]
            if task.get("check_log"):
                task["checks"] = task["checks"][:400]
        return [system, {"role": "user", "content": json.dumps(task, ensure_ascii=False)}]

    def trial(level, extra, *, focus=False):
        messages = render(level, extra, focus=focus)
        audit = budget.measure(messages, tools)
        audit.update(detail="focused" if focus else ("full", "excerpt", "minimum")[level], optional_kept=extra,
                     optional_available=len(windows.recent))
        return messages, audit

    if focused:
        messages, audit = trial(1, 0, focus=True)
    else:
        n = len(windows.recent)
        # Find a starting point cheaply, then check the actual rendered request including tools.
        low, high = 0, n
        while low < high:
            mid = (low + high + 1) // 2
            if estimate_request(render(0, mid), tools) <= budget.input_limit:
                low = mid
            else:
                high = mid - 1
        guess = low
        messages, audit = trial(0, guess)
        if audit["input_tokens"] <= budget.input_limit:
            low, high = guess + 1, n
        else:
            low, high = 0, guess - 1
        while low <= high:
            mid = (low + high) // 2
            candidate, measured = trial(0, mid)
            if measured["input_tokens"] <= budget.input_limit:
                messages, audit = candidate, measured
                low = mid + 1
            else:
                high = mid - 1
    for level in (1, 2):
        if audit["input_tokens"] <= budget.input_limit:
            break
        messages, audit = trial(level, 0)
    if audit["input_tokens"] > budget.input_limit:
        raise InputBudgetExceeded(audit)
    # Derive write permissions from the final wire messages, including any clipping and deduplication.
    visible = {}
    presented = {}
    for item in json.loads(messages[-1]["content"])["observations"]:
        result = item["result"]
        presented[observation_key(item["tool"], item["arguments"])] = result
        if item["tool"] == "read_file" and result.startswith("version: "):
            version = result.split("\n", 1)[0].removeprefix("version: ")
            key = (item["arguments"]["file_path"], version)
            visible.setdefault(key, set()).update(numbered_rows(result))
    return PreparedRequest(messages, tools, visible, audit, presented)
