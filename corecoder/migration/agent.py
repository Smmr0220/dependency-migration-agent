"""Choose scoped source edits or targeted evidence after a real migration failure."""

import json
import re
from collections import OrderedDict
from pathlib import Path

from ..agent import Agent
from ..llm import ToolCall
from ..tools.apply_source_edits import ApplySourceEditsTool
from ..tools.read_check_log import CheckLogs, brief_diagnostic
from ..tools.request_evidence import MORE, more_schema
from ..tools.scoped_source import SourceGrepTool, SourceReadTool
from ..tools.search_migration_docs import SearchMigrationDocs
from .context import InputBudgetExceeded, RequestBudget, numbered_rows, observation_key, prepare_request
from .dependencies import legacy_upgrade


class FaultEvidence:
    """Keep evidence for this check only. A successful empty document search is an observation."""

    read_again = "文件在上次读取后有变化，请重新定位并读取要修改的源码。"

    def __init__(self, output, paths):
        self.location = None
        for filename, number in re.findall(r'File "([^"]+)", line (\d+)', output):
            name = filename if filename in paths else max((p for p in paths if filename.endswith("/" + p)),
                                                          key=len, default=None)
            if name is not None:
                self.location = name, int(number)
        self.views = OrderedDict()
        self.reads = {}
        self.needs_read = {}
        self.previous_location = None
        self.docs_key = None
        self.log_key = None
        self.requested_keys = ()
        self.docs_hit = False

    @property
    def requested_key(self):
        return self.requested_keys[-1] if self.requested_keys else None

    @property
    def source_key(self):
        location = self.location or self.previous_location
        for key, ((path, _), rows) in reversed(self.reads.items()):
            if location and path != location[0] and not (Path(path).is_absolute() and path.endswith("/" + location[0])):
                continue
            if rows and (not self.location or self.location[1] in rows):
                return key
        return None

    @property
    def stage(self):
        return "decide" if self.source_key and self.docs_key else "investigate"

    def discard_source_views(self, paths):
        if self.location and self.location[0] in paths:
            self.previous_location, self.location = self.location, None
        # A search can span changed files, including a former "no matches" result.
        expired = [k for k, ((path, _), _) in self.reads.items() if path in paths]
        expired.extend(k for k in self.views if k[0] == "grep")
        for key in expired:
            self.reads.pop(key, None)
            self.views.pop(key, None)
        self.requested_keys = tuple(key for key in self.requested_keys if key not in expired)
        self.needs_read.update(dict.fromkeys(sorted(paths), self.read_again))

    def refresh_sources(self, sources):
        remembered = {path: version for (path, version), _ in self.reads.values()}
        current = {path: sources.current_version(path) for path in sorted(remembered.keys() | self.needs_read.keys())}
        expired = {path for path, version in remembered.items() if current[path] != version}
        if expired:
            self.discard_source_views(expired)
        for path in self.needs_read:
            self.needs_read[path] = self.read_again if current[path] else "文件目前无法在授权范围内读取，请核对路径。"
        return bool(expired)

    def observe(self, name, args, result, *, requested=False, presented=None, turn_requests=None):
        key = observation_key(name, args)
        changed = self.views.get(key) != result
        restored = requested and key not in self.requested_keys and presented is not None and presented.get(key) != result
        if name == "read_file":
            path = args["file_path"]
            if result.startswith("version: "):
                version = result.split("\n", 1)[0].removeprefix("version: ")
                if any(p == path and v != version for (p, v), _ in self.reads.values()):
                    self.discard_source_views({path})
                rows = numbered_rows(result)
                self.reads.pop(key, None)  # Make a reread the most recent source window.
                self.reads[key] = (path, version), rows
                if rows:
                    self.needs_read.pop(path, None)
            elif key in self.reads:
                self.discard_source_views({path})
        if requested and (name != "read_file" or key in self.reads):
            if turn_requests is None:
                self.requested_keys = (key,)
            else:
                turn_requests.append(key)
        if name == CheckLogs.name:
            self.log_key = key
        if name == "search_migration_docs" and result.startswith("{"):
            document = json.loads(result)
            if isinstance(document.get("sections"), list) and (not self.docs_key or not self.docs_hit):
                self.docs_key = key
                self.docs_hit = bool(document["sections"])
        self.views[key] = result
        self.views.move_to_end(key)
        return changed or restored

EDIT = ApplySourceEditsTool.name

MIGRATION_SYSTEM_PROMPT = (
    "你负责将 Python 仓库迁移到任务指定的依赖环境。根据实际报错定位问题，在授权的业务源码中修改，保留任务要求的行为和公共接口。"
    "使用目标版本的 API，不降级依赖、不改测试、不绕过校验或硬编码样例。查不到手册时结合源码和测试结果判断。每次用工具作出实际行动。"
    "每组编辑后程序自动复测。行号来自 read_file，为含首尾的原始行号；保留 Python 缩进。"
)


def document_view(raw, terms):
    data = json.loads(raw)
    sections = []
    for section in data["sections"]:
        body = section["text"]
        hits = [n for term in terms if (n := body.lower().find(term.lower())) >= 0]
        start = max(0, min(hits) - 180) if hits and len(body) > 1700 else 0
        sections.append({k: section[k] for k in ("chunk_id", "title", "source_url")} | {
            "excerpt": body[start:start + 1700], "excerpt_offset": start, "section_chars": len(body),
        })
        if section.get("source_kind") == "installed_stub":
            sections[-1].update({k: section[k] for k in ("source_kind", "package", "package_version", "path", "first_line", "last_line")})
    return json.dumps(dict(data, sections=sections), ensure_ascii=False)


class DirectMigration(Agent):
    """Scope tools to an external checkout and select the next legal actions from its evidence."""

    read_page_limit = 2000  # Matches read_file's advertised default. The request budget selects the visible lines.

    def __init__(self, llm, sources, version, goal, emit, *, logs=None, budget=None, target_python=None, upgrades=(), python_versions=None):
        tools = [SourceReadTool(sources, include_version=True), SourceGrepTool(sources),
                 SearchMigrationDocs(version, target_python=target_python, upgrades=upgrades)]
        if logs is not None:
            tools.append(logs)
        super().__init__(llm, tools=tools)
        self.sources = sources
        self.paths = sorted(p.relative_to(sources.root).as_posix() for p in sources.paths)
        # The editor can use only the lines the controller put in this request.
        self.visible = {}
        self.editor = ApplySourceEditsTool(sources, self.visible)
        self.version = version
        self.goal = goal
        self._system = MIGRATION_SYSTEM_PROMPT
        self.task_description = {"goal": goal, "upgrades": [u.versions() for u in upgrades or (legacy_upgrade(version),)]}
        if python_versions:
            self.task_description["python_versions"] = python_versions
        self.emit = emit
        self.history = []
        self.budget = budget or RequestBudget.for_llm(llm, 16384)
        client = getattr(llm, "client", None)
        self.generation_options = {}
        if (getattr(llm, "model", None) == "qwen38-flash-next" and client is not None
                and client.base_url.host in ("127.0.0.1", "localhost", "::1")):
            # vLLM closes the thinking block at this budget, leaving room for tool arguments.
            self.generation_options["thinking_token_budget"] = self.budget.output * 2 // 3

    def start_fault(self, output, check_log=None, *, status="failed"):
        self.evidence = FaultEvidence(output, self.paths)
        self.check_log = check_log
        self.output = brief_diagnostic(output) if check_log else output
        self.feedback = ""
        self.idle = 0
        self.focused = False
        self.visible.clear()
        self.presented = {}
        if self.history:
            recheck = {"status": status}
            if check_log:
                recheck.update(check_id=check_log["check_id"], patch_sha256=check_log["patch_sha256"])
            self.history[-1]["recheck"] = recheck

    def schemas(self):
        if self.evidence.stage == "decide":
            return [self.editor.schema(), more_schema(self.tools)]
        schemas = []
        for tool in self.tools:
            # In the decision state a read must name the evidence gap.
            params = tool.parameters
            properties = dict(params["properties"], reason={"type": "string", "description": "What specific evidence is missing?"})
            schema = tool.schema()
            schema["function"]["parameters"] = dict(params, properties=properties, required=[*params["required"], "reason"])
            schemas.append(schema)
        return schemas

    def save_observations(self):
        state = {"views": [[name, args, value] for (name, args), value in self.evidence.views.items()],
                 "requested": self.evidence.requested_key, "idle": self.idle, "feedback": self.feedback, "focused": self.focused}
        if len(self.evidence.requested_keys) == 2:
            state["paired_request"] = self.evidence.requested_keys[0]
        return state

    def restore_observations(self, saved):
        for name, encoded, value in saved["views"]:
            args = json.loads(encoded)
            if name == "read_file" and value.startswith("version: "):
                # Recheck actual source pages. A refused call is only a record of its error and grants no edit.
                current = self._exec_tool(ToolCall("restore-read", name, args))
                if current != value:
                    self.evidence.discard_source_views({args["file_path"]})
                    continue
            self.evidence.observe(name, args, value)
        keys = [tuple(k) for k in (saved.get("paired_request"), saved.get("requested")) if k]
        self.evidence.requested_keys = tuple(k for k in keys if k in self.evidence.views
                                             and (k[0] != "read_file" or k in self.evidence.reads))
        self.idle, self.feedback = saved["idle"], saved["feedback"]
        self.focused = saved.get("focused", False)

    def prepare(self):
        if self.evidence.refresh_sources(self.sources):
            self.idle = 0
        mode = self.evidence.stage
        location = self.evidence.location
        instruction = (
            "调查当前错误。读取回溯指向的真实源码行，并用报错中的 API 名查询目标版本手册。可在同一回复调用两种工具。"
            if mode == "investigate" else
            "现在处理实际阻塞检查的第一处异常。只为这处异常提交一组最小而完整的修改，后面的错误会在复测时返回。"
            "两个动作选一个：已有可执行的局部改法就调用 apply_source_edits；确实无法判断时用 request_evidence "
            "说明影响这次具体修改的一个未知点，可单独补查一项，或同时请求一次读源码和一次查版本手册。编辑须单独提交。"
        )
        if mode == "investigate" and self.evidence.previous_location:
            instruction = "重新定位故障文件里的相关定义，用 read_file 查看当前原文。如还没查目标版本手册，用报错中的 API 名查询。"
        if self.evidence.previous_location:
            instruction += " 上次检查的行号属于旧文件，编辑以重新读取的原文为准。"
        if self.check_log:
            instruction += " 如需回溯原文，用 read_check_log 按 check_id 和日志行号取回。旧检查对应其注明的补丁。"
        system = {"role": "system", "content": self._system}
        state = {
            **self.task_description, "editable": self.sources.scope, "source_files": self.paths[:250],
            "checks": self.output[-5600:], "fault_source": location, "prior_edits": self.history[-6:],
            **({"check_log": self.check_log} if self.check_log else {}),
            "stage": mode, "instruction": instruction, "feedback": self.feedback,
        }
        if self.evidence.previous_location:
            state["last_check_source"] = self.evidence.previous_location
        if self.evidence.needs_read:
            state["source_refresh"] = self.evidence.needs_read
        return prepare_request(system, state, self.evidence, self.schemas(), self.budget, focused=self.focused and mode == "decide")

    def prompt(self):
        return self.prepare().messages

    def act(self, call, stage=None, *, turn_requests=None):
        """Dispatch a single model choice. Returns (applied edit, new evidence/progress)."""
        stage = stage or self.evidence.stage
        args = dict(call.arguments)
        reason = args.pop("reason", "")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("Supply a specific reason for this action")
        name = call.name
        if call.name == EDIT:
            path = args.get("file_path")
            if isinstance(path, str) and path in self.evidence.needs_read:
                raise ValueError(f"{path}: {self.evidence.needs_read[path]}")
            if stage != "decide":
                raise ValueError("Read the fault source and query the target manual before editing")
            result = self.editor.execute(args["file_path"], args["changes"], reason)
            self.emit("tool_result", tool=call.name, tool_id=call.id, result=result)
            if not result.startswith("Edited "):
                file = self.sources.root / path
                if file not in self.sources.read_versions or not self.sources.allows(file):
                    # A late change invalidates earlier observations on the next turn.
                    self.sources.read_versions.pop(file, None)
                    self.evidence.discard_source_views({file.relative_to(self.sources.root).as_posix()})
                raise ValueError(result)
            edit = {"file": args["file_path"], "reason": reason}
            if self.check_log:
                edit["from_check"] = {key: self.check_log[key] for key in ("check_id", "patch_sha256")}
            self.history.append(edit)
            return True, True
        if call.name == MORE:
            if stage != "decide":
                raise ValueError("Choose an investigation tool")
            name = args.pop("tool")
        elif stage == "decide":
            raise ValueError("Choose apply_source_edits or request_evidence")
        if name not in self._tool_by_name:
            raise ValueError("Choose one of the current tools")
        if name == "read_file":
            args["limit"] = min(self.read_page_limit, max(1, int(args.get("limit", self.read_page_limit))))
            file = self.sources.root / args["file_path"]
            if self.sources.allows(file):
                args["file_path"] = file.relative_to(self.sources.root).as_posix()
        raw = self._exec_tool(ToolCall(call.id, name, args))
        self.emit("tool_result", tool=name, tool_id=call.id, args=args, result=raw)
        if raw.startswith("Error: bad arguments for "):
            parameters = ", ".join(self._tool_by_name[name].parameters["properties"])
            raise ValueError(f"{raw}. {name} accepts: {parameters}. "
                             "grep 只搜索仓库源码。要查依赖接口，使用 search_migration_docs，query 可填写 ['类名.方法名']。")
        if name == "read_file" and not raw.startswith("version: "):
            self.evidence.observe(name, args, raw)  # Invalidate an earlier page if this path became unavailable.
            raise ValueError(f"{args['file_path']}: {raw}")
        view = raw
        if name == "search_migration_docs":
            if not raw.startswith("{"):
                raise ValueError(raw)
            view = document_view(raw, args["query"])
        elif name != "read_file" and len(raw) > 7000:
            view = raw[:7000].rsplit("\n", 1)[0] + "\n[window truncated; request a later offset]"
        return False, self.evidence.observe(name, args, view, requested=call.name == MORE,
                                            presented=self.presented, turn_requests=turn_requests)

    def request_action(self, number, stage):
        self.visible.clear()
        self.presented = {}
        try:
            turn = self.prepare()
        except InputBudgetExceeded as exc:
            self.emit("input_budget_exceeded", call=number, stage=stage, check_id=(self.check_log or {}).get("check_id"),
                      input_budget=exc.audit)
            raise
        self.emit("model_request", call=number, stage=stage, messages=turn.messages, tool_schemas=turn.tools,
                  tools=[s["function"]["name"] for s in turn.tools], input_budget=turn.audit, **self.generation_options)
        response = self.llm.chat(turn.messages, turn.tools, **self.generation_options)
        self.visible.update(turn.visible)
        self.presented = turn.observations
        message = response.message
        message.pop("reasoning_content", None)
        actual = response.prompt_tokens or None
        self.emit("model_response", call=number, message=message, finish_reason=response.finish_reason,
                  reasoning_tokens=response.reasoning_tokens,
                  prompt_tokens=response.prompt_tokens, completion_tokens=response.completion_tokens, actual_input_tokens=actual,
                  count_delta=actual - turn.audit["input_tokens"] if actual else None,
                  within_input_budget=actual <= turn.audit["input_limit"] if actual else None)
        return response, turn

    def step(self, number):
        stage = self.evidence.stage
        response, turn = self.request_action(number, stage)
        changed = False
        feedback = []
        turn_requests = []
        pending_before = set(self.evidence.needs_read)
        for call in response.tool_calls:
            try:
                if stage == "decide" and call.name == EDIT and len(response.tool_calls) > 1:
                    raise ValueError("请将一组编辑单独提交。补查过源码或手册后，在下一轮确认原文再编辑。")
                if turn_requests:
                    partner = {"read_file": "search_migration_docs", "search_migration_docs": "read_file"}.get(turn_requests[0][0])
                    if (len(turn_requests) != 1 or not partner or call.name != MORE
                            or not isinstance(call.arguments, dict) or call.arguments.get("tool") != partner):
                        raise ValueError("本轮可单独补查一项，或各请求一次 read_file 和 search_migration_docs。")
                applied, fresh = self.act(call, stage, turn_requests=turn_requests)
                changed |= fresh
                if applied:
                    return True
            except (ValueError, KeyError, TypeError, OSError) as exc:
                feedback.append(str(exc))
                self.emit("action_refused", tool=call.name, reason=str(exc))
        if turn_requests:
            self.evidence.requested_keys = tuple(turn_requests)
        if not response.tool_calls:
            feedback.append("模型本轮没有返回工具调用。")
        if feedback and response.finish_reason == "length":
            feedback.insert(0, f"模型服务因长度限制结束了本轮生成（finish_reason=length，输出上限 {turn.audit['output']} token）。")
        changed |= bool(self.evidence.needs_read.keys() - pending_before)
        if stage == "decide" and response.finish_reason == "length" and not changed:
            self.focused = True
        self.feedback = " ".join(feedback) or ("" if changed else "These observations are unchanged. Choose a concrete next action.")
        self.idle = 0 if changed else self.idle + 1
        return False
