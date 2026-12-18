"""A bounded inspection of other dependency uses after the first passing public check."""

import json
from hashlib import sha256

from ..llm import ToolCall
from .agent import EDIT, DirectMigration
from .context import prepare_request

REVIEW_CALLS = 4
FINISH = "finish_review"
SYSTEM = (
    "公开检查已经通过。你负责交付前的一次依赖迁移复核。查看本次补丁之外仍可能受同一升级影响的业务调用。"
    "用 read_file 看授权文件中的真实调用，必要时 grep 找到导入、别名或对象来源。用 search_migration_docs 查目标版本。"
    "手册可能把类名写在标题、方法名写在表里，查询中可同时给出完整调用名和单独的方法名。"
    "先读尚未检查的有关源码，可在一次回复并列多个只读工具。按当前代码与具体文档判断，"
    "不要把仍兼容的用法、仅有弃用警告的代码或猜测当作故障。"
    "没有发现需要补改时用 finish_review 提交 clear；无法核实时提交 unconfirmed，并说明范围。"
)


class CompletionReview(DirectMigration):
    def __init__(self, llm, sources, task, emit, *, patch, public, budget, readonly=False):
        upgrades = task.selected_upgrades
        super().__init__(llm, sources, upgrades[0].target_version, task.goal, emit, budget=budget,
                         target_python=task.target_python, upgrades=upgrades)
        self.start_fault(public.get("output", "")[-1200:], status="passed")
        self.readonly = readonly
        self.generation_options["single_attempt"] = True
        self.diff = patch.decode(errors="replace")
        if len(self.diff) > 3600:
            self.diff = self.diff[:1800] + "\n[… patch excerpt …]\n" + self.diff[-1800:]
        self.decision = None
        self.editor.install = self.propose

    def schemas(self):
        schemas = [tool.schema() for tool in self.tools] if self.turns_left > 1 else []
        status = ["clear", "unconfirmed", "finding"] if self.readonly else ["clear", "unconfirmed"]
        fields = {"status": {"type": "string", "enum": status}, "reason": {"type": "string"}}
        if self.readonly:
            fields.update(file_path={"type": "string"}, line={"type": "integer"}, document_id={"type": "string"})
        schemas.append({"type": "function", "function": {"name": FINISH,
                        "description": "Report the inspected behavior and grounds for finishing the review.",
                        "parameters": {"type": "object", "properties": fields, "required": ["status", "reason"],
                                       "additionalProperties": False}}})
        if not self.readonly:
            editor = self.editor.schema()["function"]
            params = editor["parameters"]
            fields = dict(params["properties"], document_id={"type": "string", "description": "A visible target-version chunk_id supporting this change."})
            schemas.append({"type": "function", "function": dict(editor, parameters=dict(params, properties=fields,
                           required=[*params["required"], "document_id"]))})
        return schemas

    def prepare(self):
        self.evidence.refresh_sources(self.sources)
        instruction = ("只读调查。有明确遗漏，用 finish_review 的 finding 提交文件、行号、实际文档 chunk_id 及判断。"
                       if self.readonly else "确认有遗漏时，单独调用 apply_source_edits，引用实际文档 chunk_id，提交一组有依据的改动。")
        if self.turns_left == 1:
            instruction += " 这是最后一次决策。根据已经看到的源码和官方资料提交决定，证据不足时明确标注 unconfirmed。"
        state = dict(self.task_description, stage="completion_review", editable=self.sources.scope,
                     source_files=self.paths[:250], first_passing_diff=self.diff, checks=self.output,
                     prior_edits=[], feedback=self.feedback, turns_left=self.turns_left, instruction=instruction)
        return prepare_request({"role": "system", "content": SYSTEM}, state, self.evidence, self.schemas(), self.budget)

    def require_document(self, document_id):
        for (tool, _), result in self.presented.items():
            if (tool == "search_migration_docs" and result.startswith("{")
                    and any(hit["chunk_id"] == document_id for hit in json.loads(result)["sections"])):
                return
        raise ValueError("Cite a chunk_id returned by a target-version document visible in this request.")

    def propose(self, args, sources, path, before, replacement, mode):
        # The editor validated the actual source version and visible lines. Keep the live green tree untouched.
        self.decision = {"status": "proposed", "edit": args, "before_sha256": sha256(before).hexdigest(),
                         "replacement": replacement.decode(), "mode": mode}

    def review_turn(self, number, remaining):
        self.turns_left = remaining
        response, _ = self.request_action(number, "completion_review")
        self.feedback = ""
        for call in response.tool_calls:
            try:
                args = dict(call.arguments)
                if call.name not in (FINISH, EDIT):
                    if remaining == 1:
                        raise ValueError("The last review turn is reserved for the delivery decision.")
                    args.setdefault("reason", "Inspect related dependency usage before delivery")
                    self.act(ToolCall(call.id, call.name, args), stage="investigate")
                    continue
                if len(response.tool_calls) != 1:
                    raise ValueError("Submit the final decision alone after reading the tool results.")
                if not isinstance(args.get("reason"), str) or not args["reason"].strip():
                    raise ValueError("Explain the remaining behavior and its evidence.")
                if call.name == FINISH:
                    status = args["status"]
                    if status not in (["clear", "unconfirmed", "finding"] if self.readonly else ["clear", "unconfirmed"]):
                        raise ValueError("Choose one of the available review outcomes.")
                    if status == "clear" and not self.visible:
                        raise ValueError("Inspect current related source before reporting no further issue.")
                    if status == "finding":
                        self.require_document(args.get("document_id"))
                        if not any(path == args.get("file_path") and args.get("line") in rows for (path, _), rows in self.visible.items()):
                            raise ValueError("Identify a line in the currently displayed source.")
                    self.decision = args
                elif self.readonly:
                    raise ValueError("This inspection is read-only.")
                else:
                    document = args.pop("document_id", None)
                    self.require_document(document)
                    result = self.editor.execute(**args)
                    if self.decision is None:
                        raise ValueError(result)
                    self.decision["document_id"] = document
                self.emit("review_decision", call=number, decision={k: v for k, v in self.decision.items() if k != "replacement"})
            except (ValueError, TypeError, KeyError, OSError) as exc:
                self.feedback = str(exc)
                self.emit("action_refused", tool=call.name, reason=self.feedback)
        if not response.tool_calls:
            self.feedback = f"No tool call received (finish_reason={response.finish_reason}). Choose one of the available tools."
        return self.decision
