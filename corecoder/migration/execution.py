"""Continue a migration from durable edits and check receipts, on its first run or after a crash."""

import json
import os
import subprocess
import time
from dataclasses import replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from openai import APIError

from ..tools.read_check_log import CheckLogs
from ..tools.scoped_source import CheckoutSources
from .agent import DirectMigration
from .checks import boot_id, check_candidate, check_identity, confirm_repeatable, pid_namespace
from .completion_review import REVIEW_CALLS, CompletionReview
from .context import InputBudgetExceeded, RequestBudget
from .journal import NeedsReview, digest
from .repository import RepositoryTask, _git, apply_candidate


def publish(path, data):
    if path.is_file() and not path.is_symlink() and path.read_bytes() == data:
        return
    with TemporaryDirectory(dir=path.parent, prefix=".publish-") as scratch:
        staged = Path(scratch) / "data"
        staged.write_bytes(data)
        os.replace(staged, path)


def json_bytes(obj):
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode()


class MigrationWorker:
    def __init__(self, run, trace, model_factory, budget=None):
        saved = run.snapshot()
        self.run, self.trace, self.model_factory = run, trace, model_factory
        self.directory = run.workspace.parent
        self.journal = run.journal
        self.state = self.journal.progress()
        self.settings = saved["settings"]
        self.task = RepositoryTask.from_record(saved["task"])
        self.rounds = saved["rounds"]
        self.task_id = saved["id"]
        self.llm = None
        self.budget = budget
        self.identities = {}
        self.patch = b""

    def emit(self, event, **data):
        if event == "model_request":
            self.rounds = data["call"]
            self.journal.save(self.state, step="model_turn", rounds=self.rounds)
            print(f"[{self.rounds}/{self.settings['max_calls']}] {data['stage']}", flush=True)
        if event == "model_response":
            self.state["usage"][0] += data["prompt_tokens"]
            self.state["usage"][1] += data["completion_tokens"]
            self.journal.save(self.state)
        item = {"event": event, "seconds": round(time.time() - self.settings["started"], 3), **data}
        self.trace.write(json.dumps(item, ensure_ascii=False) + "\n")
        self.trace.flush()

    def identity(self, role):
        if role not in self.identities:
            self.identities[role] = check_identity(self.task, role == "baseline")
        return self.identities[role]

    def check(self, role, turn, patch):
        sha = digest(patch)
        identity = self.identity(role)
        for entry in self.state["checks"]:
            if entry["role"] == role and entry["turn"] == turn:
                if (entry["identity"], entry["patch_sha256"]) != (identity, sha):
                    raise NeedsReview(f"Saved {role} check does not match the current environment or patch")
                return entry
        active = self.state["active"]
        if active:
            if (active["role"], active["turn"], active["patch_sha256"], active["identity"]) != (role, turn, sha, identity):
                raise NeedsReview("Incomplete check belongs to another candidate or environment")
            confirm_repeatable(active, self.settings["repeatable_check"])
            self.emit("check_retry", role=role, call=turn, previous_group=active["group"])
        active = {"role": role, "turn": turn, "identity": identity, "patch_sha256": sha,
                  "group": None, "boot": boot_id(), "namespace": pid_namespace()}
        self.state["active"] = active
        self.journal.save(self.state, step=role + "_check", rounds=self.rounds)

        def register(pid):
            active["group"] = pid
            self.journal.save(self.state)
            self.emit("check_registered", role=role, call=turn, group=pid)

        report, diagnostic = check_candidate(self.task, patch, role == "baseline", logs=self.logs, register_group=register)
        self.emit("check_output_saved", role=role, call=turn, check_id=report.get("check_log", {}).get("check_id"))
        entry = {k: active[k] for k in ("role", "turn", "identity", "patch_sha256")}
        entry.update(report=report, diagnostic=diagnostic)
        self.state["checks"].append(entry)
        self.state.update(active=None, turn_state={})
        self.journal.save(self.state, step="check_saved", rounds=self.rounds)
        self.emit("baseline" if role == "baseline" else "check", call=turn, patch_bytes=len(patch), patch_sha256=sha, report=report)
        return entry

    def history(self, edits):
        history = []
        by_turn = {c["turn"]: c for c in self.state["checks"] if c["role"] == "target"}
        previous = by_turn.get(0)
        for turn, args, file, *_ in edits:
            edit = {"file": file, "reason": json.loads(args)["reason"]}
            if previous and (ref := previous["report"].get("check_log")):
                edit["from_check"] = {key: ref[key] for key in ("check_id", "patch_sha256")}
            previous = by_turn.get(turn)
            if previous:
                result = previous["report"]
                edit["recheck"] = {"status": result["status"]}
                if ref := result.get("check_log"):
                    edit["recheck"].update({key: ref[key] for key in ("check_id", "patch_sha256")})
            history.append(edit)
        return history

    def result(self, reason, **extra):
        checks = {c["role"]: c["report"] for c in self.state["checks"]}
        if reason == "no_new_evidence":
            last = self.state["turn_state"]
            extra["detail"] = f"连续 {last['idle']} 轮没有获得新证据或完成编辑。"
            if last.get("feedback"):
                extra["detail"] += f"最后一轮反馈为「{last['feedback']}」"
        return {"repository": str(self.task.repository), "base": self.task.commit, "editable": str(self.task.editable),
                "goal": self.task.goal, "command": list(self.task.command), "task_id": self.task_id,
                "upgrades": [u.versions() for u in self.task.selected_upgrades],
                **{k: self.settings[k] for k in ("model", "max_calls", "temperature", "max_output_tokens")},
                "rounds": self.rounds, "accepted_edits": sum(e[-1] == "applied" for e in self.journal.edits()),
                "prompt_tokens": self.state["usage"][0], "completion_tokens": self.state["usage"][1],
                "seconds": round(time.time() - self.settings["started"], 3), "stop_reason": reason, **checks, **extra}

    def get_patch(self):
        self.journal.verify(self.sources)
        return _git(self.sources.root, "diff", "--no-ext-diff", "--binary", "HEAD", "--")

    def ensure_model(self):
        if self.llm is None:
            self.llm = self.model_factory(self.settings)
            if self.llm.model != self.settings["model"]:
                raise NeedsReview("Resume requires the model registered for this task")
            if self.budget is None:
                self.budget = RequestBudget.for_llm(self.llm, self.settings["context_window"])

    def review_after_pass(self, green):
        filename = self.directory / "first-green.patch"
        if "review" not in self.state:
            publish(filename, self.patch)
            self.state["review"] = {"green_turn": green["turn"], "green_sha256": green["patch_sha256"],
                                    "start_round": self.rounds, "started": time.time(), "usage_at_start": list(self.state["usage"])}
            self.journal.save(self.state)
            self.emit("completion_review_started", **self.state["review"])
        review = self.state["review"]
        green_patch = filename.read_bytes()
        if digest(green_patch) != green["patch_sha256"] or review["green_sha256"] != green["patch_sha256"]:
            raise NeedsReview("First passing patch does not match its public check receipt")
        limit = min(review["start_round"] + REVIEW_CALLS, self.settings["max_calls"])
        if "decision" not in review:
            try:
                if self.rounds < limit:
                    self.ensure_model()
                    agent = CompletionReview(self.llm, self.sources, self.task, self.emit,
                                             patch=green_patch, public=green["report"], budget=self.budget)
                    if "observations" in review:
                        agent.restore_observations(review["observations"])
                    while self.rounds < limit:
                        decision = agent.review_turn(self.rounds + 1, limit - self.rounds)
                        review["source_files_read"] = sorted({path for (path, _), lines in agent.evidence.reads.values() if lines})
                        if decision is not None:
                            review["decision"] = decision
                            break
                        review["observations"] = agent.save_observations()
                        self.journal.save(self.state)
                reason = "Review request budget exhausted"
                if feedback := review.get("observations", {}).get("feedback"):
                    reason += f". Last feedback: {feedback}"
                review.setdefault("decision", {"status": "unconfirmed", "reason": reason})
            except (APIError, ValueError, OSError) as exc:
                review["decision"] = {"status": "unconfirmed", "reason": str(exc)}
            self.journal.save(self.state)
        decision = review["decision"]
        target = green
        status = decision["status"]
        if status == "proposed":
            target = self.verify_review_edit(green_patch, decision, green)
            status = "applied" if target is not green else "rejected"
        summary = {k: v for k, v in review.items() if k not in ("observations", "decision")}
        reason = decision["edit"]["reason"] if "edit" in decision else decision["reason"]
        summary.update(status=status, reason=reason, extra_calls=self.rounds - review["start_round"],
                       extra_seconds=round(time.time() - review["started"], 3), selected_sha256=target["patch_sha256"])
        if status == "rejected":
            summary["outcome_detail"] = "The additional edit failed its public recheck; the first passing patch was retained."
        if "document_id" in decision:
            summary.update(document_id=decision["document_id"], file=decision["edit"]["file"])
        self.emit("review_selection", **summary)
        return self.result("checks_passed", target=target["report"], completion_review=summary)

    def verify_review_edit(self, green_patch, proposal, green):
        edit = proposal["edit"]
        replacement = proposal["replacement"].encode()
        with TemporaryDirectory(prefix="corecoder-review-") as tmp:
            trial = self.task.checkout(Path(tmp) / "source")
            apply_candidate(trial, green_patch)
            path = trial.root / edit["file"]
            if not trial.allows(path) or digest(before := path.read_bytes()) != proposal["before_sha256"]:
                raise NeedsReview("Review proposal no longer matches the public-green source")
            path.write_bytes(replacement)
            patch = _git(trial.root, "diff", "--no-ext-diff", "--binary", "HEAD")
        receipt = self.check("review_candidate", self.rounds, patch)
        if receipt["report"]["status"] != "passed":
            return green
        # Installing after a durable passing receipt keeps the first green worktree deliverable even on interruption.
        live = self.sources.root / edit["file"]
        self.journal.install(self.rounds, edit, self.sources, live, before, replacement, proposal["mode"], emit=self.emit)
        if digest(self.get_patch()) != receipt["patch_sha256"]:
            raise NeedsReview("Installed review patch differs from the tested candidate")
        return receipt

    def drive(self):
        baseline = self.check("baseline", 0, b"")["report"]
        if baseline["status"] != "passed":
            return self.result("baseline_failed")
        if review := self.state.get("review"):
            green = next(c for c in self.state["checks"] if c["role"] == "target" and c["turn"] == review["green_turn"])
            return self.review_after_pass(green)
        while True:
            edits = self.journal.edits()
            last = edits[-1][0] if edits else 0
            self.patch = self.get_patch()
            publish(self.directory / "candidate.patch", self.patch)
            current = self.check("target", last, self.patch)
            report = current["report"]
            if report["status"] == "passed" and self.patch and self.settings.get("completion_review"):
                return self.review_after_pass(current)
            if report["status"] != "failed":
                return self.result("checks_passed" if report["status"] == "passed" else "check_error")
            if any(c["role"] == "target" and c["turn"] != last and c["patch_sha256"] == current["patch_sha256"]
                   for c in self.state["checks"]):
                return self.result("repeated_candidate")
            saved = self.state["turn_state"]
            if saved.get("idle", 0) >= 3:
                return self.result("no_new_evidence")
            if self.rounds >= self.settings["max_calls"]:
                return self.result("call_limit")
            self.ensure_model()
            old, target = baseline.get("environment", {}), report.get("environment", {})
            upgrades = tuple(replace(u, old_version=old.get(u.package, u.old_version), target_version=target.get(u.package, u.target_version))
                             for u in self.task.selected_upgrades)
            agent = DirectMigration(self.llm, self.sources, upgrades[0].target_version, self.task.goal, self.emit,
                                    logs=self.logs, budget=self.budget, target_python=self.task.target_python, upgrades=upgrades,
                                    python_versions={"old": old.get("python"), "target": target.get("python")})
            agent.history = self.history(edits)
            agent.start_fault(current["diagnostic"], report.get("check_log"))
            if saved:
                agent.restore_observations(saved)
            while self.rounds < self.settings["max_calls"]:
                turn = self.rounds + 1
                agent.editor.install = partial(self.journal.install, turn, emit=self.emit)
                if agent.step(turn):
                    break
                self.state["turn_state"] = agent.save_observations()
                self.journal.save(self.state)
                self.emit("observations_saved", call=turn, idle=agent.idle)
                if agent.idle >= 3:
                    return self.result("no_new_evidence")

    def execute(self, resumed):
        if resumed and (self.run.workspace.exists() or self.run.workspace.is_symlink()
                        or self.run.snapshot()["step"] != "preparing_workspace"):
            try:
                self.run.verify_workspace()
            except (OSError, ValueError) as exc:
                raise NeedsReview(f"{self.run.workspace}: {exc}") from exc
        if self.run.workspace.is_dir():
            self.sources = CheckoutSources(self.run.workspace, str(self.task.editable))
        else:
            self.sources = self.run.create_workspace(self.task)
        self.journal.verify(self.sources)
        if self.state["final"]:
            report = self.state["final"]
            self.patch = self.get_patch()
            if digest(self.patch) != report["patch_sha256"]:
                raise NeedsReview("Working copy differs from the completed task")
        else:
            if resumed:
                self.emit("resume", rounds=self.rounds, task_id=self.task_id)
            else:
                self.emit("task", **self.result("interrupted"))
            # Verify earlier environments and logs before writing any pending bytes.
            for receipt in [*self.state["checks"], *([self.state["active"]] if self.state["active"] else [])]:
                try:
                    identity = self.identity(receipt["role"])
                except (ValueError, OSError, subprocess.SubprocessError) as exc:
                    raise NeedsReview(f"Cannot confirm the saved {receipt['role']} environment: {exc}") from exc
                if identity != receipt["identity"]:
                    raise NeedsReview(f"Environment or check inputs changed for {receipt['role']}")
            refs = [c["report"]["check_log"] for c in self.state["checks"] if "check_log" in c["report"]]
            try:
                self.logs = CheckLogs(self.directory / "check-logs", restore=refs)
            except ValueError as exc:
                raise NeedsReview(str(exc)) from exc
            self.journal.finish_pending(self.sources, self.emit)
            try:
                report = self.drive()
            except InputBudgetExceeded as exc:
                report = self.result("input_budget_exceeded", detail=str(exc), input_budget=exc.audit)
            except (OSError, ValueError, APIError) as exc:
                if self.state["active"] or any(e[-1] == "prepared" for e in self.journal.edits()):
                    raise NeedsReview(str(exc)) from exc
                report = self.result("error", detail=f"{type(exc).__name__}: {exc}")
            self.patch = self.get_patch()
            report.update(patch_bytes=len(self.patch), patch_sha256=digest(self.patch))
            self.state["final"] = report
            self.journal.save(self.state, step=report["stop_reason"], rounds=self.rounds)
            self.emit("stop", reason=report["stop_reason"])
        publish(self.directory / "candidate.patch", self.patch)
        publish(self.directory / "summary.json", json_bytes(report))
        return report
