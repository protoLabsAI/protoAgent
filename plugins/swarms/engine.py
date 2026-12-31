"""A single event-loop owner per instance. Only model calls yield.

Persist reservations before dispatch. A reply can only commit while it still
owns the slot, even if the model ignored cancellation. A restart reissues
unfinished text generation only. No worker writes to the user's project. An
accepted result goes there in one step, when the operator or their agent asks.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import hmac
import io
import json
import logging
import re
import secrets
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

from langchain_core.messages import AIMessage
from pydantic import BaseModel, Field, ValidationError, model_validator

from graph import sdk
from graph.config import model_field_primary
from graph.mention_op import catchup_caps, catchup_window
from graph.mentions import parse_mention
from graph.room_rounds import plan_round
from infra.paths import atomic_write
from tools import project_files
from tools.fs_tools import code_pane_enabled
from tools.turn_undo import turn_key
from tools.turn_variants import MAX_VARIANTS, VariantConflict, VariantError, save_variant

from . import checks
from .plan import (
    CONTEXT_LIMIT, DELEGATE, FILE_LIMIT, RUN_LIMIT, WORKER, Answer, Assignment, Change, Checked, Delivery, Draft, Plan, QuestionDraft, Repair,
    Request, RunOptions, Verdict, decode, error_message, payload, too_long,
)

log = logging.getLogger("protoagent.plugins.swarms")
ACTIVE = {"planning", "running", "testing", "reviewing"}
PLAN, REVIEW, TEST = "@plan", "@review", "@test"
READ_FAILURES_S = 60  # reading the failing tests only helps the workers, so it must never hold up the run
MAX_FIXES = 2  # rounds of failing tests that go back to the workers on their own
RESUME = {"running": "pending", "checking": "waiting", "answering": "asking", "revising": "resume", "repairing": "repair"}
START = {state: ready for ready, state in RESUME.items()}
BUSY = set(RESUME)
PHASES = {"checking": "check", "answering": "answer", "revising": "revise", "running": "draft", "repairing": "repair"}
# Repeating these with the same input cannot help. The rest can clear on their own.
CONTENT = {"too_long", "wrong_files", "empty", "missing_text", "unreadable"}


class Conflict(ValueError):
    """A valid command incompatible with the current revision or lifecycle."""


class ConfirmRepeat(Conflict):
    """External work whose prior outcome the operator must verify before resending."""

    def __init__(self, attempts):
        super().__init__("Verify external outcomes before repeating these attempts")
        self.attempts = attempts


class Unavailable(Conflict):
    """A parent can requeue after an interruption or capacity refusal."""


class InvalidReply(ValueError):
    """A worker returned a completion that failed its output contract."""

    def __init__(self, message, kind="unreadable", reply=None):
        super().__init__(message)
        self.kind, self.reply = kind, reply


class Row(BaseModel):
    spec: Assignment
    state: str = "pending"
    result: Delivery | None = None
    draft: Draft | None = None
    question: str = ""
    reply: str = ""
    message_id: str = ""
    check_note: str = ""
    previous: Delivery | None = None
    feedback: str = ""
    error: str = ""
    collect: str = ""
    correcting: bool = False
    repaired: bool = False
    kind: str = ""
    rejected: Delivery | None = None
    attempt: int = 0
    started: float | None = None
    ended: float | None = None

    def reset(self, feedback="", *, independent=False):
        # After an outage the worker still needs the reason its own reply was refused.
        outage = self.kind and self.kind not in CONTENT
        own = (self.feedback if self.rejected and not self.draft else "") if outage else self.error
        if independent and self.draft:
            self.rejected = None  # written after reading other workers' findings
        if independent:
            # A prior check and collective feedback can contain other workers' findings.
            # A rejected reply's own error cannot, and the retry needs it.
            self.previous, self.feedback = None, own
        else:
            self.previous = self.result or self.previous
            self.feedback = own or feedback or self.feedback
        self.collect = self.kind = ""
        self.correcting = self.repaired = False
        self.draft, self.check_note = None, ""
        self.question = self.reply = self.message_id = ""
        self.state, self.result, self.error = "pending", None, ""
        self.started = self.ended = None


class Run(RunOptions):
    id: str = Field(default_factory=lambda: "sw-" + uuid.uuid4().hex[:16])
    owner: str = ""
    chat: str = ""
    review_instructions: str = Field(default="", exclude=True)
    review_error: str = Field(default="", exclude=True)
    used: int = 0
    revision: int = 1
    state: str = "running"
    rows: dict[str, Row] = Field(default_factory=dict)
    title: str = ""
    verdict: str = ""
    summary: str = ""
    problem: dict = Field(default_factory=dict)
    redone: bool = False
    accepted_by: str = ""
    plan_error: str = Field(default="", exclude=True)
    artifacts: dict[int, dict] = Field(default_factory=dict)
    base: dict[str, str] = Field(default_factory=dict)  # the project files this run started from
    saves: list[dict] = Field(default_factory=list)
    failed_assignments: list[str] = Field(default_factory=list)
    events: list[dict] = Field(default_factory=list)
    checks: dict = Field(default_factory=dict)  # what the project's tests said about the current files, per version
    fixes: int = 0
    retried: list[str] = Field(default_factory=list)  # calls the host repeated after a model failure
    sent: dict[str, str] = Field(default_factory=dict)  # last external attempt of each part. Outlives edits and removal
    updated: float = Field(default_factory=time.time)

    @model_validator(mode="after")
    def explain(self):
        """Runs stopped by an earlier version have no recorded problem."""
        if self.state == "blocked" and not self.problem:
            failed = [k for k, row in self.rows.items() if row.state == "failed"] or self.failed_assignments
            kind = ("attempts" if self.used >= self.budget else "planning" if not self.rows else
                    "direction" if self.failed_assignments else "temporary")
            self.problem = dict(kind=kind, parts=failed, message=self.summary)
        return self

    def record(self, action: str, target: str = "", **details):
        self.updated = time.time()
        self.events.append(dict(at=self.updated, revision=self.revision, action=action, target=target, **details))
        self.events = self.events[-320:]

    def attempt(self, key):
        return next(e for e in reversed(self.events) if e["target"] == key and "task_id" in e)

    def revoke(self, keys, state):
        for event in self.events:
            if event["target"] in keys and event.get("state") == "running":
                event["state"] = state

    def brief(self):
        return dict(id=self.id, owner=self.owner, state=self.state, revision=self.revision, goal=self.goal[:160],
                    title=self.title, problem=self.problem.get("kind", ""),
                    peer_checks=self.peer_checks,
                    updated=self.updated, total=len(self.rows),
                    done=sum(row.state == "done" for row in self.rows.values()))

    def install(self, plan: Plan):
        self.title = plan.title or self.title
        for spec in plan.tasks:
            spec.reads = [name for name in spec.reads if name in self.base]
        self.rows = {spec.id: Row(spec=spec) for spec in plan.tasks}

    def name(self, key):
        return (self.rows[key].spec.title or key) if key in self.rows else key

    def block(self, kind: str, parts, message: str):
        """Stop for the operator. `temporary` can clear on its own. `direction` needs a decision."""
        self.state = "blocked"
        self.problem = dict(kind=kind, parts=list(parts), message=message)
        self.record("blocked")

    def split_limit(self, key):
        """How many parts the lead may use to replace one assignment."""
        spec = self.rows[key].spec
        if self.versions > 1 or len(spec.files) < 2 or spec.requires or spec.ask or any(r.spec.ask == key for r in self.rows.values()):
            return 1
        spare = (self.budget - self.used - self.remaining()) // (2 if key in self.peers() else 1)
        return max(1, min(3, len(spec.files), 1 + spare, 13 - len(self.rows)))

    def repair(self, key, fix: Repair):
        """Replace one failed assignment. Finished work and its files stay."""
        row = self.rows[key]
        spec, files = row.spec, [name for part in fix.parts for name in part.files]
        if sorted(files) != sorted(spec.files) or len(fix.parts) > self.split_limit(key):
            raise ValueError("The lead's fix did not cover the same files")
        added = []
        for i, part in enumerate(fix.parts):
            values = spec.model_dump() | dict(prompt=part.prompt, files=part.files, title=part.title or spec.title)
            # Each part starts from what the last reply already contained.
            kept = row.rejected and Delivery(summary=row.rejected.summary, files={
                name: row.rejected.files[name] for name in part.files if name in row.rejected.files})
            if i:
                new = next(k for n in range(2, 99) if (k := f"{key[:36]}-{n}") not in self.rows)
                values["id"] = new
                added.append(new)
            fresh = Row(spec=Assignment.model_validate(values), repaired=True, kind=row.kind, rejected=kept,
                        feedback=row.feedback, attempt=0 if i else row.attempt)
            self.rows[values["id"]] = fresh
        for other in self.rows.values():
            if key in other.spec.needs:
                other.spec.needs = [*other.spec.needs, *added]
        Plan(tasks=[r.spec for r in self.rows.values()]).validate_contacts(self.peer_checks)
        if self.used + self.remaining() > self.budget:
            raise ValueError("Not enough attempts left for the lead's fix")
        self.record("repaired", key, note=fix.note, parts=[key, *added])

    def editions(self) -> dict[str, dict]:
        """What can be saved to a project: the finished files, once or once per version."""
        done = {k: work for k, row in self.rows.items() if (work := row.result or row.draft)}
        if self.versions > 1:
            return {k: dict(title=self.name(k), files={n.removeprefix(k + "/"): t for n, t in work.files.items()})
                    for k, work in done.items() if work.files}
        files = {n: t for work in done.values() for n, t in work.files.items()}
        return {"": dict(title=self.title, files=files)} if files else {}

    def untested(self) -> bool:
        return bool(self.tests and not self.checks and self.editions())

    def tested(self) -> str:
        """One sentence for the chat that manages this run."""
        states = {result["status"] for result in self.checks.values()}
        if not states:
            return ""
        if states == {"passed"}:
            return "The project's tests passed on a copy. "
        if states <= {"passed", "existing"}:
            return "On a copy, the only failing tests also failed before. "
        return "The project's tests did not all give a clear pass: read tests in swarm_status and tell the operator. "

    def owners(self, notes: str) -> list[str]:
        """The parts whose files a failing test names. When it names none, every part that is not only documents."""
        parts = {k: row.result.files for k, row in self.rows.items() if row.result and row.result.files}
        def named(name):
            return re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w-])", notes)

        return ([k for k, files in parts.items() if any(map(named, files))]
                or [k for k, files in parts.items() if any(not name.endswith(checks.DOCS) for name in files)] or list(parts))

    def call_again(self, key) -> bool:
        """Repeat a local call once when the model failed. The operator should not have to press a button for that."""
        row = self.rows.get(key)
        if key in self.retried or (row and row.spec.delegate):
            return False
        failed = row.state if row else ""
        if row:
            row.state = RESUME[failed]  # so that remaining() counts the repeat
        if self.used + self.remaining() > self.budget:
            if row:
                row.state = failed
            return False
        self.retried.append(key)
        if row:
            row.error = row.kind = ""
        self.record("retrying", key)
        return True

    def context_for(self, key) -> dict[str, str]:
        """The project files one worker sees: those the plan names and those it changes."""
        spec = self.rows[key].spec
        owned = {n.removeprefix(key + "/") if self.versions > 1 else n for n in spec.files}
        return {n: text for n, text in self.base.items() if not spec.reads or n in owned or n in spec.reads}

    def peers(self) -> dict[str, Row]:
        return {k: row for k, row in self.rows.items() if self.peer_checks and not row.spec.needs}

    def findings_for(self, key):
        return {k: r.draft.finding.model_dump() for k, r in self.peers().items()
                if k != key and r.draft and r.draft.finding}

    def ready(self) -> list[str]:
        """Only the optional independent draft round has a barrier."""
        peers = self.peers()
        waiting = [k for k, row in peers.items() if row.state == "waiting"]
        checks = []
        if waiting and all(r.draft for r in peers.values()):
            # Reuse Rooms' fixed cast and pass policy without opening a chat.
            replies = [dict(author=k, ok=True, reply=r.draft.finding.claim if r.draft.finding else "")
                       for k, r in peers.items()]
            speakers = plan_round(list(peers), [replies], max_rounds=2).speakers
            for k in waiting:
                if k in speakers and self.findings_for(k):
                    checks.append(k)
                else:
                    row = peers[k]
                    row.state = "done"
                    row.result = Delivery(summary=row.draft.summary, files=row.draft.files)
        exchanges = [k for k, row in self.rows.items() if row.state == "resume" or
                     row.state == "repair" or (row.state == "asking" and self.rows[row.spec.ask].state == "done")]
        return checks + exchanges + [k for k, row in self.rows.items() if row.state == "pending"
                         and all(self.rows[d].state == "done" for d in row.spec.needs)]

    def remaining(self):
        """Minimum future reservations to complete the current plan, including review."""
        peers = self.peers()
        required = 1 + sum({"pending": 1, "failed": 1, "repair": 2, "repairing": 1}.get(row.state, 0)
                           for row in self.rows.values())
        for row in self.rows.values():
            if row.spec.ask:
                required += {"pending": 2, "running": 2, "asking": 2, "answering": 1, "resume": 1, "repair": 2, "repairing": 2}.get(row.state, 0)
        if len(peers) > 1:
            required += sum(r.state not in {"done", "checking"} for r in peers.values())
        return required

    def amend(self, change: Change) -> set[str]:
        """Return the work to revoke. Caller applies this to a private copy."""
        if self.owner and self.state not in ACTIVE:
            raise Conflict(f"Return to {self.owner} to request another delivery")
        if change.revision != self.revision:
            raise Conflict("Plan changed. Refresh before editing.")
        if self.state == "cancelled":
            raise Conflict("Cancelled swarm")
        if change.action == "cancel" and self.state == "done":
            raise Conflict("This swarm already finished. Its accepted result stays available.")
        key = change.target
        failed = {k for k, row in self.rows.items() if row.state == "failed"} | set(self.failed_assignments)
        if change.action == "retry" and self.state == "blocked" and not change.prompt:
            targets = {key} if key else failed
            if any(self.rows[k].kind in CONTENT or k in self.failed_assignments for k in targets & failed):
                raise Conflict("Trying again with the same instructions will not help. Add a note that says what to change.")
        if change.action == "accept":
            if self.state != "blocked" or not self.rows or any(row.state != "done" for row in self.rows.values()):
                raise Conflict("Only a finished draft that the reviewer sent back can be accepted as it is")
            self.revision += 1
            self.state, self.accepted_by, self.problem = "done", "operator", {}
            self.failed_assignments = []
            self.record("accepted")
            return set()
        if change.action == "extend":
            return self.extend(change.budget)
        if change.budget and change.budget > self.budget:
            self.budget = change.budget  # the operator allowed more attempts along with this change
        if change.tests:
            parts = [k for k in self.problem.get("parts", ()) if k in self.rows]
            if change.action != "retry" or not parts or not set(change.tests) <= set(self.problem.get("tests", ())):
                raise Conflict("Only the failing test files offered for this swarm can be handed over")
            spec = self.rows[parts[0]].spec
            self.rows[parts[0]].spec = Assignment.model_validate({**spec.model_dump(), "files": [*spec.files, *change.tests]})
        self.revision += 1
        self.problem, self.redone, self.accepted_by, self.fixes, self.retried = {}, False, "", 0, []
        feedback, self.summary, self.verdict = self.summary, "", ""
        if change.action == "cancel":
            self.state = "cancelled"
            for row in self.rows.values():
                if row.state in BUSY or row.state in {"pending", "waiting", "asking", "resume", "repair"}:
                    row.state = "cancelled"
            self.record("cancelled")
            return {PLAN, REVIEW, *self.rows}
        if self.used >= self.budget:
            raise Conflict("Dispatch budget exhausted")
        if not self.rows and not (change.action == "retry" and self.state == "blocked" and not key):
            raise Conflict("No plan yet. Wait for planning or retry failed planning.")
        prior_peers = self.peers()
        if change.action == "add":
            if not change.task or change.task.id in self.rows:
                raise Conflict("Provide a new assignment with a unique id")
            key = change.task.id
            self.rows[key] = Row(spec=change.task)
        elif change.action == "review":
            if key or self.state != "blocked" or not all(row.state == "done" for row in self.rows.values()):
                raise Conflict("Review again requires a blocked run with complete submissions")
        elif change.action == "retry" and not key:
            if self.state != "blocked":
                raise Conflict("Only blocked runs need retry")
            if self.rows and all(row.state == "done" for row in self.rows.values()) and not self.failed_assignments:
                raise Conflict("Choose the part to change, or check the unchanged results again")
            if change.prompt:
                for k in failed & self.rows.keys():
                    self.direct(k, change.prompt)
        elif key not in self.rows:
            raise Conflict("Select an assignment")
        elif change.action == "replace":
            if not change.task or change.task.id != key:
                raise Conflict("Keep the assignment ID when editing its specification")
            row = self.rows[key]
            # The old attempt answered a different assignment. Its error and reply no longer apply.
            row.spec, row.error, row.rejected = change.task, "", None
        elif change.action == "steer":
            if not change.prompt:
                raise Conflict("Give the worker an instruction")
            self.direct(key, change.prompt)
        elif change.action == "retry" and change.prompt:
            self.direct(key, change.prompt)
        elif change.action == "remove":
            del self.rows[key]
        if self.rows or change.action == "remove":
            Plan(tasks=[row.spec for row in self.rows.values()]).validate_contacts(self.peer_checks)
        affected = {key} if key else {k for k, row in self.rows.items() if row.state == "failed"}
        if change.action == "retry" and not key:
            affected.update(self.failed_assignments)
        affected = self.redo(affected, feedback, prior_peers)
        self.record(change.action, key or "", **({"note": change.prompt} if change.prompt else {}))
        return affected | {REVIEW}

    def direct(self, key, note):
        spec = self.rows[key].spec
        self.rows[key].spec = Assignment.model_validate({
            **spec.model_dump(), "prompt": spec.prompt + "\nOperator update: " + note,
        })
        self.record("directed", key, note=note)

    def extend(self, budget) -> set[str]:
        """Allow more attempts and continue where the run stopped. Finished work stays."""
        if self.state != "blocked" or self.problem.get("kind") != "attempts":
            raise Conflict("This swarm has not run out of attempts")
        if not budget or budget <= self.budget:
            raise Conflict(f"Allow more than {self.budget} attempts")
        self.revision += 1
        self.budget, self.problem = budget, {}
        self.record("extended", budget=budget)
        peers = self.peers()
        for key, row in self.rows.items():
            if row.state != "failed" or row.spec.delegate:
                continue  # external work needs its own confirmed retry
            if row.kind not in CONTENT:
                row.reset(independent=key in peers)
                continue
            # Continue the correction or repair that the limit interrupted.
            repair = row.correcting and not row.repaired
            row.state, row.feedback, row.error, row.correcting = "repair" if repair else "pending", row.error, "", True
        affected = set()
        if self.failed_assignments:
            self.redone = True
            affected = self.redo(set(self.failed_assignments), self.summary, self.peers())
        self.state = "running"
        if self.used + (self.remaining() if self.rows else 3) > self.budget:
            raise Conflict(f"Allow at least {self.used + (self.remaining() if self.rows else 3)} attempts to finish")
        return affected | {REVIEW}

    def redo(self, affected: set[str], feedback: str, prior_peers) -> set[str]:
        """Reset assignments and everything built on them. Returns the work to revoke."""
        rejected = set(self.failed_assignments)
        self.failed_assignments = []
        self.checks = {}
        peers = self.peers()
        preserved = set()
        if affected.intersection(prior_peers.keys() | peers.keys()):
            # Preserve independent drafts. A peer's check or a dependent may
            # already have used revoked evidence, even without a needs edge.
            for k, row in peers.items():
                if k not in affected and row.draft:
                    row.state, row.result, row.check_note, row.error = "waiting", None, "", ""
                    preserved.add(k)
            affected.update(preserved)
        while more := {k for k, row in self.rows.items() if row.spec.ask in affected or affected.intersection(row.spec.needs)} - affected:
            affected.update(more)
        for k in (affected - preserved) & self.rows.keys():
            self.rows[k].reset(feedback, independent=self.peer_checks and k not in rejected)
        if self.used + (self.remaining() if self.rows else 3) > self.budget:
            raise Conflict("Insufficient dispatches left for this edit and review. Start a new swarm.")
        self.state = "running"
        return affected


def room_message(author, target, text):
    """The private, addressed turn is the entire visible room for this delivery."""
    message = AIMessage(content=text, additional_kwargs={"room": {"from": author, "to": target}})
    window, _ = catchup_window([message], target, **catchup_caps(sdk.config()))
    if not window:
        raise ValueError("Question or reply exceeds the room catch-up limit")
    return window


def worker_input(run: Run, key: str):
    row = run.rows[key]
    task = row.spec
    template = {
        "summary": "Brief delivery note" if task.files else "Your entire prose answer here",
        "files": {name: "Full file content here" for name in task.files},
    }
    data = dict(goal=run.goal, assignment=task.model_dump(), feedback=row.feedback,
                prerequisites={k: run.rows[k].result.model_dump() for k in task.needs},
                previous=row.previous.model_dump() if row.previous else None, output_template=template)
    if run.base:
        data["project_files"] = run.context_for(key)
    if run.versions > 1:
        data["version_folder"] = key + "/"
    if row.rejected and row.state != "answering":
        data["rejected_reply"] = row.rejected.model_dump()
    if row.state == "answering":
        recipient = run.rows[task.ask]
        return dict(goal=run.goal, assignment=recipient.spec.model_dump(), previous=recipient.result.model_dump(),
                    feedback=row.feedback if row.correcting else "", room=room_message(key, task.ask, row.question), output_template={"answer": "Short reply"}), Answer
    if row.state == "revising":
        data["room"] = room_message(task.ask, key, row.reply)
    elif task.ask:
        template["question"] = f"@{task.ask} your question or null"
        return data, QuestionDraft
    if row.state == "checking":
        data.update(previous=row.draft.model_dump(exclude={"finding"}), peer_findings=run.findings_for(key))
        template["check_note"] = "How the evidence was checked and what changed"
        return data, Checked
    if key in run.peers():
        template["finding"] = {"claim": "One useful fact or constraint", "evidence": "Source or calculation"}
        return data, Draft
    return data, Delivery


def kept_reply(result):
    """The worker's own refused reply, unless it is too big to be worth sending back."""
    if isinstance(result, Delivery) and result.size <= 2 * FILE_LIMIT:
        return Delivery(summary=result.summary, files=result.files)
    return None


async def dispatch(run: Run, key: str, external, agents=()):
    """Run every phase through the same ledger, tool fence and usage accounting."""
    if key == PLAN:
        limit = min(12, run.budget - run.used - 1)
        if run.peer_checks:
            limit = max(1, limit // 2)
        data, contract = dict(goal=run.goal, max_tasks=limit), Plan
        if run.versions > 1:
            data.update(max_tasks=run.versions, versions=run.versions)
        if agents and not run.peer_checks:
            data["agents"] = agents
        if run.plan_error:
            data["validation_error"] = run.plan_error
        role, label = "swarm-planner", "plan"
    elif key == REVIEW:
        data = dict(goal=run.goal, review_instructions=run.review_instructions, assignments=[
            dict(task=r.spec.model_dump(), submission=r.result.model_dump(), check_note=r.check_note,
                 finding=r.draft.finding.model_dump() if r.draft and r.draft.finding else None,
                 file_lengths={name: len(body) for name, body in r.result.files.items()})
            for r in run.rows.values()
        ])
        if run.checks:
            data["tests"] = {name: {k: v for k, v in result.items() if k != "output"} | {"output": result["output"][-3000:]}
                             for name, result in run.checks.items()}
        if run.review_error:
            data["validation_error"] = run.review_error
        if run.versions > 1:
            data["versions"] = run.versions
        contract, role, label = Verdict, "swarm-reviewer", "review"
    elif run.rows[key].state == "repairing":
        row = run.rows[key]
        data = dict(goal=run.goal, assignment=row.spec.model_dump(), problem=row.feedback, max_parts=run.split_limit(key),
                    last_sizes={name: len(body) for name, body in row.rejected.files.items()} if row.rejected else {},
                    other_assignments=[r.spec.model_dump(include={"id", "title", "prompt", "files", "needs"})
                                       for k, r in run.rows.items() if k != key])
        contract, role, label = Repair, "swarm-repair", f"{key} / repair"
    else:
        data, contract = worker_input(run, key)
        row = run.rows[key]
        phase = PHASES[row.state]
        role, label = "swarm-worker", f"{key} / {phase} {row.attempt}"
    if run.base and key in (PLAN, REVIEW):
        data["project_files"] = run.base
    model = run.worker_model
    if key in (PLAN, REVIEW) or contract is Repair:
        model = run.lead_model or model_field_primary(getattr(sdk.config(), "model_name", ""))
    with sdk.run_scope(run_id=run.id, session_id=run.id), sdk.llm_priority("bulk"):
        if key in run.rows and run.rows[key].spec.delegate:
            text = await external(WORKER + "\n" + payload(**data))
        else:
            text = await sdk.run_subagent(
                role, payload(**data), description=f"{run.id} / r{run.revision} / {label}", turn_model=model,
                extra_tools=[], check_prompt_tools=False, session_id=run.id, task_id=run.attempt(key)["task_id"],
            )
    result = None
    try:
        result = decode(text, contract)
        if isinstance(result, Delivery):
            result.check(run.rows[key].spec)
        if isinstance(result, Plan):
            offered = [a["id"] for a in data.get("agents", ())]
            if wrong := [t.delegate for t in result.tasks if t.delegate and t.delegate not in offered]:
                raise ValueError(f"{wrong[0]} is not available. Use only these agents, or none: {offered}")
            if run.peer_checks or run.versions > 1:
                for spec in result.tasks:
                    spec.ask = None  # optional, and not possible in these runs
            result.validate_contacts(run.peer_checks)
        if isinstance(result, Plan) and run.versions > 1:
            result.validate_versions(run.versions)
        if isinstance(result, Verdict):
            if set(result.failed_assignments) - run.rows.keys() or (result.accepted and result.failed_assignments):
                raise ValueError(f"failed_assignments must be empty when accepted, or use only these IDs: {list(run.rows)}")
            if not result.accepted and not result.failed_assignments:
                result.failed_assignments = list(run.rows)
    except ValueError as exc:
        if key in run.rows and run.rows[key].spec.delegate:
            raise
        kind = getattr(exc, "kind", "unreadable")
        problem = str(exc) if result is not None else f"The reply was not in the expected format ({error_message(exc)[:200]})"
        raise InvalidReply(problem[:600], kind, kept_reply(result)) from exc
    # Only the planned recipient can be asked. A question to anyone else is dropped: it is optional, the draft stands.
    if isinstance(result, QuestionDraft) and result.question:
        address, question = parse_mention(result.question) or ("", result.question)
        result.question = question if address in ("", run.rows[key].spec.ask) and not question.startswith("@") else None
    return result


class Records:
    """Keep active runs in memory. Read closed submissions only when requested."""

    def __init__(self, root: Path):
        self.root = root
        self.active: dict[str, Run] = {}
        self.index: dict[str, dict] = {}
        self.next_sweep = 0.0

    def _read(self, path):
        data = json.loads(path.read_bytes())
        if not isinstance(data, dict):
            raise ValueError("Invalid run record")
        run = Run.model_validate(data.get("run", data))  # original flat checkpoints
        if run.id != path.stem:
            raise ValueError("Mismatched run id")
        if run.rows:
            Plan(tasks=[row.spec for row in run.rows.values()]).validate_contacts(run.peer_checks)
        return run

    def __getitem__(self, rid):
        if rid in self.active:
            return self.active[rid]
        if rid not in self.index:
            raise KeyError(rid)
        try:
            return self._read(self.root / f"{rid}.json")
        except (ValueError, OSError) as exc:
            raise KeyError(rid) from exc

    def get(self, rid):
        try:
            return self[rid]
        except KeyError:
            return None

    def save(self, run):
        brief = run.brief()
        if not run.owner or run.state not in ACTIVE:
            # One atomic JSON document. A bounded first line indexes the record
            # without parsing the assignments or their file bodies at startup.
            text = '{"brief":' + json.dumps(brief) + ',\n"run":' + run.model_dump_json() + '}'
            atomic_write(self.root / f"{run.id}.json", text, mode=0o600)
        self.index[run.id] = brief
        if run.state in ACTIVE:
            self.active[run.id] = run
        else:
            self.active.pop(run.id, None)

    def restore(self):
        for path in self.root.glob("sw-*.json"):
            try:
                with path.open("rb") as stream:
                    header = stream.readline(8192)
                if header.startswith(b'{"brief":') and header.endswith(b',\n'):
                    brief = json.loads(header.removeprefix(b'{"brief":')[:-2])
                    if not isinstance(brief.get("updated"), (int, float)) or not {"owner", "revision"} <= brief.keys():
                        raise ValueError("Invalid run index")
                    if brief["id"] != path.stem:
                        raise ValueError("Mismatched run id")
                    if brief["state"] not in ACTIVE:
                        self.index[path.stem] = brief
                        continue
                run = self._read(path)
                self.save(run)
            except (OSError, KeyError, ValueError, TypeError, AttributeError):
                log.error("Cannot load swarm record %s", path.name)
        self.expire()

    def expire(self):
        now = time.time()
        if now < self.next_sweep:
            return
        self.next_sweep = now + 3600
        for rid, brief in list(self.index.items()):
            if rid in self.active or brief["updated"] >= now - 30 * 86400:
                continue
            try:
                (self.root / f"{rid}.json").unlink(missing_ok=True)
                del self.index[rid]
            except OSError:
                log.warning("Cannot expire swarm %s", rid)

    def briefs(self):
        self.expire()
        return sorted(self.index.values(), key=lambda item: -item["updated"])


class Swarms:
    def __init__(self, root: Path, config):
        self.config = config
        self.runs = Records(root)
        self.jobs: dict[tuple[str, str], asyncio.Task] = {}
        self.waiters: dict[str, asyncio.Future[Run]] = {}
        self.exports: dict[str, asyncio.Task] = {}
        self.saving: set[str] = set()
        # Named after this instance, so a sweep never touches another server's copies.
        self.tester = checks.Tester(Path(tempfile.gettempdir()).resolve() / f"protoagent-tests-{hashlib.sha256(str(root).encode()).hexdigest()[:12]}")
        self.online = False
        self._key = b""

    def _save(self, run):
        # The parent owns recovery for a plugin call. Only its immutable receipt
        # belongs on disk here. Standalone calls checkpoint every reservation.
        self.runs.save(run)
        if run.state not in ACTIVE:
            waiter = self.waiters.pop(run.id, None)
            if waiter is not None and not waiter.done():
                waiter.set_result(run)
            if run.chat and not run.owner and not run.accepted_by and run.state in {"done", "blocked"}:
                self._report(run)

    def _report(self, run):
        """Wake the chat that manages this run. Each stop reports once, even across restarts."""
        name = f"{run.title or run.goal[:80]!r} ({run.id}, revision {run.revision})"
        if run.state == "done":
            news = f"Swarm {name} finished and its reviewer accepted the result. {run.tested()}Read it with swarm_status, " \
                   "open the files that matter, then tell the operator what they got and anything they should know."
            if run.project and run.editions():
                news += f" It was made for project {run.project!r}. If the operator asked for the change there, put it in place " \
                        "with swarm_save, check it, and tell them they can undo it."
        else:
            news = f"Swarm {name} stopped and needs a decision ({run.problem.get('kind')}): {run.problem.get('message', '')[:600]}\n" \
                   "Look at it with swarm_status. If the operator's request already answers it, continue with swarm_change. " \
                   "Otherwise ask the operator one plain question."
        key = f"swarm-{run.id}-{run.revision}-{run.used}-{run.state}"
        try:
            if run.chat in (sdk.deleted_chat_sessions([run.chat]) or ()):
                return
            sent = sdk.run_in_session(run.chat, news, job_id=key, enqueue_key=key, home_copy=False)
            if not sent["ok"]:
                log.warning("Swarm %s could not report to its chat: %s", run.id, sent["message"])
        except Exception:  # noqa: BLE001 - a report must never break the run it describes
            log.exception("Swarm %s could not report to its chat", run.id)

    async def start(self):
        if self.online:
            return
        self.online = True
        await asyncio.to_thread(self.tester.sweep)
        self.runs.restore()
        for run in list(self.runs.active.values()):
            recovering = set()
            for key, row in run.rows.items():
                if row.spec.delegate and row.state == "running":
                    attempt = run.attempt(key)
                    if attempt.get("peer_task_id"):
                        recovering.add(key)
                    else:
                        row.state = "failed"
                        row.error = "Interrupted external call. Verify the outcome before authorizing another attempt."
                else:
                    row.state = RESUME.get(row.state, row.state)
            run.revoke({PLAN, REVIEW, *run.rows} - recovering, "interrupted")
            run.record("recovered")
            self._pump(run, collect=recovering)

    async def stop(self):
        jobs = list(self.jobs.values())
        for rid in list(self.waiters):
            waiter = self.waiters.pop(rid)
            if not waiter.done():
                waiter.set_exception(Unavailable("Swarm service interrupted"))
            self._cancel(rid)
        self.online = False
        self.jobs.clear()
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, *self.exports.values(), return_exceptions=True)

    def _require_capacity(self):
        self.runs.expire()
        if not self.online or len(self.runs.active) >= 8:
            raise Unavailable("Swarm service unavailable or at capacity")

    def tests_for(self, project: str, config=None) -> dict:
        """The project's test command, whether the operator approved it, and whether commands may run at all."""
        config = config or sdk.config()
        entry = next((p for p in project_files.projects(config) if p["name"] == project), None)
        allowed = bool(entry and getattr(config, "filesystem_allow_run", False))
        approved = self._approvals().get(entry["path"], "") if entry else ""
        return dict(allowed=allowed, approved=bool(approved), command=approved or (checks.suggest(Path(entry["path"])) if entry else ""))

    def _approvals(self) -> dict[str, str]:
        try:
            saved = json.loads((self.runs.root / "test-commands.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return saved if isinstance(saved, dict) else {}

    def approve_tests(self, project: str, command: str) -> None:
        """The operator agreed to run this command for this project from now on."""
        path = next(p["path"] for p in project_files.projects(sdk.config()) if p["name"] == project)
        atomic_write(self.runs.root / "test-commands.json", json.dumps(self._approvals() | {path: command}), mode=0o600)

    def _allows(self, target: str) -> bool:
        allowed = (self.config() or {}).get("allowed_delegates", ["*"])
        return isinstance(allowed, list) and ("*" in allowed or target in allowed)

    def agents(self) -> list[dict]:
        """The other agents a part can go to: set up in Delegates and allowed here."""
        roster = sdk.service("delegates.roster")
        found = [dict(id=f"{d['type']}:{d['name']}", description=(d.get("description") or "")[:300])
                 for d in (roster() if roster else []) if d["type"] in ("acp", "a2a")]
        return [a for a in found if self._allows(a["id"]) and re.fullmatch(DELEGATE, a["id"])]

    def _authorize(self, run):
        for row in run.rows.values():
            if row.spec.delegate and run.owner:
                raise Conflict("A swarm that belongs to another task can't hand parts to other agents")
            if row.spec.delegate and not self._allows(row.spec.delegate):
                raise Conflict(f"{row.spec.delegate} is not allowed. Check swarms.allowed_delegates in your configuration")

    async def begin(self, request: Request, *, granted: bool = False, **options) -> Run:
        """Copy the chosen project files, then start. Later edits to the project don't reach the workers.
        ``granted`` says that the caller already has the operator's yes to ``request.tests``."""
        base = {}
        if request.context:
            base = await asyncio.to_thread(project_files.read_files, request.project, request.context,
                                           limit=CONTEXT_LIMIT, config=sdk.config())
        elif request.project and request.project not in {p["name"] for p in project_files.projects(sdk.config())}:
            raise ValueError(f"Unknown project {request.project!r}")
        known = await asyncio.to_thread(self.tests_for, request.project) if request.project and not options.get("owner") else {}
        approved = known.get("command", "") if known.get("approved") else ""
        if not known.get("allowed"):
            request.tests = ""  # a board task has its own checks
        elif request.tests is None:
            request.tests = approved
        elif request.tests not in ("", approved) and not granted:
            raise Conflict("The operator has to approve this test command first")
        if request.tests and base:
            # Workers follow the tests better when they can see them, and can update one that the goal makes wrong.
            def with_tests():
                config = sdk.config()
                listed = project_files.list_files(request.project, limit=CONTEXT_LIMIT, config=config)
                names = checks.related_tests(listed, base, min(30_000, CONTEXT_LIMIT - sum(map(len, base.values()))))
                return project_files.read_files(request.project, names, limit=CONTEXT_LIMIT, config=config) if names else {}

            try:
                base |= await asyncio.to_thread(with_tests)
            except project_files.ProjectFilesError as exc:
                log.info("Swarm starts without the project's test files: %s", exc)
        return self.create(request, base=base, **options)

    def create(self, request: Request, *, owner: str = "", chat: str = "", review_instructions: str = "", base=None) -> Run:
        self._require_capacity()
        if owner and any(r.owner == owner for r in self.runs.active.values()):
            raise Conflict(f"Already executing {owner}")
        run = Run(owner=owner, chat=chat, review_instructions=review_instructions, base=base or {},
                  **request.model_dump(exclude={"tasks", "context"}))
        if request.tasks:
            run.install(Plan(tasks=request.tasks))
            self._authorize(run)
        run.record("created")
        self._pump(run)
        return run

    def _cancel(self, rid):
        run = self.runs[rid]
        if run.state in ACTIVE:
            self.change(rid, Change(action="cancel", revision=run.revision))

    async def execute(self, goal: str, *, owner: str, review_instructions: str = "", **options) -> dict:
        """Await one delivery for a parent task. Pass its stable owner and optional
        Request fields. Only the reviewer sees review_instructions.
        Returns {ok, id, revision, summary, files} or {ok: false,
        error, id?}. Cancelling the caller revokes all in-flight assignments.
        """
        if not isinstance(owner, str) or not owner.strip() or len(owner) > 200:
            return {"ok": False, "error": "Supply a task owner of 1–200 characters"}
        if sdk.in_background_slot():
            return {"ok": False, "error": "Cannot await a swarm inside a background slot"}
        owner = owner.strip()
        if any(r.owner == owner for r in self.runs.active.values()):
            return {"ok": False, "error": f"Already executing {owner}"}
        try:
            run = await self.begin(Request(goal=goal, **options), owner=owner, review_instructions=review_instructions)
        except Unavailable as exc:
            return {"ok": False, "retryable": True, "error": str(exc)}
        except ValueError as exc:
            return {"ok": False, "error": error_message(exc)}
        waiter = self.waiters[run.id] = asyncio.get_running_loop().create_future()
        try:
            result = await waiter
        except Unavailable as exc:
            return {"ok": False, "id": run.id, "retryable": True, "error": str(exc)}
        except asyncio.CancelledError:
            self._cancel(run.id)
            raise
        if result.state != "done":
            return {"ok": False, "id": result.id, "error": result.summary or result.state}
        files = {name: body for row in result.rows.values() for name, body in row.result.files.items()}
        return dict(ok=True, id=result.id, revision=result.revision, summary=result.summary,
                    files=list(files), file_contents=files)

    def change(self, run_id: str, change: Change, *, chat: str = "") -> Run:
        if not self.online:
            raise Conflict("Swarm service stopped")
        if run_id in self.exports or run_id in self.saving:
            raise Conflict("Wait for the files to finish saving")
        prior = self.runs[run_id]
        run = prior.model_copy(deep=True)
        if run.state not in ACTIVE and change.action != "cancel":
            self._require_capacity()
        revoked = run.amend(change)
        if run.versions > 1 and change.action in {"add", "replace", "remove"}:
            Plan(tasks=[row.spec for row in run.rows.values()]).validate_versions(len(run.rows))
        run.chat = chat or run.chat
        if change.action != "cancel":
            self._authorize(run)
            repeats = []
            for key in sorted(revoked | run.rows.keys() - prior.rows.keys()):
                if key not in run.rows or not run.rows[key].spec.delegate or key not in prior.sent:
                    continue
                if (row := prior.rows.get(key)) and row.spec.delegate:
                    if row.state in BUSY:
                        raise Conflict("Wait for the external call or cancel the run")
                    if change.action == "retry" and row.collect and row.state == "failed":
                        run.rows[key].collect = row.collect
                        continue
                task_id = prior.sent[key]
                peer = next((e.get("peer_task_id") for e in prior.events if e.get("task_id") == task_id), None)
                repeats.append(dict(target=key, task_id=task_id, peer_task_id=peer))
            if repeats and {item["task_id"] for item in repeats} != set(change.confirm_attempts):
                raise ConfirmRepeat(repeats)
        self._pump(run, revoked)
        return run

    def topology(self, run_id=""):
        """Expose only plan identity and attempt state. Timing and costs belong to the ledger."""
        result = {"runs": [r["id"] for r in self.runs.briefs()]}
        if run := self.runs.get(run_id):
            result.update(id=run.id, revision=run.revision, state=run.state,
                          tasks={k: dict(needs=row.spec.needs, state=row.state) for k, row in run.rows.items()},
                          attempts=[{k: v for k, v in e.items() if k not in {"error", "kind"}} for e in run.events if "task_id" in e])
        return result

    def work(self):
        # No contents from a private submission enter the host's shared working state.
        return [{"id": r["id"], "title": "Swarm", "state": r["state"], "hint": f"revision {r['revision']}"}
                for r in self.runs.briefs() if not r["owner"] and (r["state"] in ACTIVE or r["state"] == "blocked")][:12]

    def _pump(self, run: Run, revoked=(), collect=()):
        """Reserve only eligible work, then commit before launching or revoking calls."""
        run.revoke(revoked, "cancelled" if run.state == "cancelled" else "superseded")
        launch, testing = [], False
        if REVIEW in revoked:
            revoked = {*revoked, TEST}
        if run.state not in {"cancelled", "done"}:  # an accepted draft is already done
            run.state = "running"
            busy = sum(row.state in BUSY for row in run.rows.values())
            ready = run.ready()
            if not run.rows:
                run.state, launch = "planning", [PLAN]
            elif all(row.state == "done" for row in run.rows.values()) and run.untested():
                run.state, testing = "testing", True
                run.record("testing")
            elif all(row.state == "done" for row in run.rows.values()):
                run.state, launch = "reviewing", [REVIEW]
            else:
                launch = ready[:max(0, run.concurrency - busy)]
            launch = launch[:run.budget - run.used]
            if not launch and not busy and not testing:
                failed = {key: row for key, row in run.rows.items() if row.error}
                run.summary = "\n".join(f"{run.name(key)}: {row.error}" for key, row in failed.items())
                # A run can also stop with attempts left over but too few to repair, redo and review.
                if run.used >= run.budget or any(row.kind in CONTENT and not row.repaired for row in failed.values()
                                                 if not row.spec.delegate and run.used + run.remaining() + 1 > run.budget):
                    run.summary = "\n".join(filter(None, ["Out of attempts", run.summary]))
                    run.block("attempts", failed, "The swarm used the attempts it was allowed.")
                else:
                    content = any(row.kind in CONTENT for row in failed.values())
                    run.block("direction" if content else "temporary", failed, run.summary)
        for key in launch:
            if row := run.rows.get(key):
                row.state = START[row.state]
                row.started, row.ended = time.time(), None
                row.attempt += row.state != "repairing"
            run.used += 1
            phase = PHASES[row.state] if row else key[1:]
            run.record("checking" if phase == "check" else "started", key,
                       task_id=f"{run.id}:{run.used}", phase=phase, state="running",
                       worker=row.spec.ask if phase == "answer" else key)
            if row and row.spec.delegate:
                run.sent[key] = f"{run.id}:{run.used}"
            if row and row.collect:
                run.attempt(key)["peer_task_id"] = row.collect
        self._save(run)
        for key in revoked:
            if job := self.jobs.pop((run.id, key), None):
                job.cancel()
        for key in [*launch, *collect]:
            # Detached work must not inherit the spawning tool's context or cancellation.
            self.jobs[run.id, key] = asyncio.create_task(self._call(run, key), context=contextvars.Context())
        if testing:
            self.jobs[run.id, TEST] = asyncio.create_task(self._test(run), context=contextvars.Context())

    async def _test(self, snapshot: Run):
        """Run the project's tests on a copy. New failures go back to the workers before anyone reviews."""
        config, found = sdk.config(), {}
        try:
            root = Path(next(p["path"] for p in project_files.projects(config) if p["name"] == snapshot.project))
            if not getattr(config, "filesystem_allow_run", False):
                raise checks.NotTested("Running commands is turned off for this agent")
            limit = (self.config() or {}).get("test_timeout_s", 600)
            if type(limit) not in (float, int) or not 0 < limit <= 7200:
                raise checks.NotTested("Set test_timeout_s above zero and at most 7200 seconds")
            for version, edition in snapshot.editions().items():
                found[version] = await self.tester.run(
                    root, edition["files"], snapshot.tests, timeout=limit,
                    passthrough=getattr(config, "filesystem_run_command_env_passthrough", None) or ())
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001 - a problem with the tests says nothing about the work
            if not isinstance(exc, checks.NotTested):
                log.exception("Swarm %s could not run the project's tests", snapshot.id)
            reason = "The project is no longer available" if isinstance(exc, StopIteration) else str(exc)[:300] or type(exc).__name__
            found = {version: dict(command=snapshot.tests, status="skipped", note=reason, failing=[], existing=0, output="", edited=[])
                     for version in snapshot.editions()}
        if self.jobs.get((snapshot.id, TEST)) is not asyncio.current_task():
            return
        del self.jobs[snapshot.id, TEST]
        run = self.runs[snapshot.id].model_copy(deep=True)
        run.checks = found
        bad = {version: result for version, result in found.items() if result["status"] == "failed"}
        run.record("tested", failed=len(bad))
        if not bad:
            self._pump(run)
            return
        try:
            await self._send_back(run.model_copy(deep=True), found, bad, config)
        except Exception:  # noqa: BLE001 - this task is the only thing that moves the run on
            log.exception("Swarm %s could not send its failing tests back", run.id)
            if self.runs[run.id].revision == run.revision and self.runs[run.id].state == "testing":
                self._pump(run)  # the reviewer sees the failures and can send the work back

    async def _send_back(self, run: Run, found: dict, bad: dict, config):
        """Give new test failures to the parts they name, or stop when the workers had their tries."""
        async with asyncio.timeout(READ_FAILURES_S):
            notes = "\n\n".join(await asyncio.gather(*(asyncio.to_thread(self._explain, run, result, config) for result in bad.values())))
        parts = [version for version in bad if version] or run.owners(notes)
        if self.runs[run.id].revision != run.revision or self.runs[run.id].state != "testing":
            return  # the operator changed the plan while the failing tests were being read
        if run.fixes < MAX_FIXES and not any(row.spec.delegate for row in run.rows.values()):
            trial = run.model_copy(deep=True)
            trial.fixes += 1
            trial.failed_assignments = parts
            try:
                revoked = trial.redo(set(parts), notes, trial.peers())
            except Conflict:
                run.failed_assignments, run.summary = parts, notes
                run.block("attempts", parts, notes)
                self._save(run)
                return
            names = [name for result in bad.values() for name in result["failing"]]
            trial.record("redoing", parts=sorted(parts), tests=True, note=", ".join(names[:5]) or "The test command failed")
            self._pump(trial, revoked | {REVIEW})
        elif len(bad) < len(found):
            self._pump(run)  # another version passed. The reviewer compares them with these results
        else:
            run.failed_assignments, run.summary = parts, notes
            run.block("tests", parts, notes)
            if run.versions < 2:
                owned = {name for row in run.rows.values() for name in row.spec.files}
                room = 8 - len(run.rows[parts[0]].spec.files)
                run.problem["tests"] = [n for n in run.base if checks.is_test(n) and n in notes and n not in owned][:max(0, room)]
            self._save(run)

    def _explain(self, run, result, config) -> str:
        """What a worker needs to fix a failing test it has never seen."""
        output = checks.trouble(result["output"])
        said = "\n".join([*result["failing"], output])
        mine = {name for edition in run.editions().values() for name in edition["files"]}
        source = ""
        for name in dict.fromkeys(re.findall(r"[\w@./-]+\.\w{1,4}\b", said)):
            name = name.removeprefix("./")
            if not checks.TEST_FILE.search(name) or name in mine or "node_modules/" in name or len(source) > 12_000:
                continue
            try:
                source += f"\n\n--- {name}\n{project_files.read_files(run.project, [name], limit=12_000, config=config)[name]}"
            except Exception as exc:  # noqa: BLE001 - the source only helps. The output is what they need
                log.warning("Swarm %s could not read the failing test %s (%s: %s)", run.id, name, type(exc).__name__, exc)
        return (f"The project's own tests fail with these files in place. They ran as: {result['command']}\n"
                f"New failures: {', '.join(result['failing'][:20]) or 'not named, see the output'}\n"
                "Fix the cause in your files. Change a test only if the goal makes what it checks out of date. If your files are not the cause, return them unchanged.\n"
                f"Output:\n{output[-5000:]}" + (f"\n\nTest files, to read only:{source[:16_000]}" if source else ""))

    async def _call(self, snapshot: Run, key: str):
        slot = snapshot.id, key
        error = kind = ""
        value = reply = None
        invalid = timed_out = False

        async def external(prompt):
            self._authorize(snapshot)
            send = sdk.service("delegates.assignment")
            if not send:
                raise Conflict("Enable Delegates to use external assignments")
            attempt = snapshot.attempt(key)

            def record(task_id, message_id):
                if slot not in self.jobs:
                    return
                current = self.runs[snapshot.id].model_copy(deep=True)
                if current.attempt(key)["task_id"] != attempt["task_id"]:
                    return
                current.attempt(key).update(peer_task_id=task_id, peer_message_id=message_id)
                self._save(current)

            return await send(snapshot.rows[key].spec.delegate, prompt, task_id=attempt["task_id"],
                              record=record, collect=attempt.get("peer_task_id", ""))

        try:
            agents = self.agents() if key == PLAN and not snapshot.owner else ()
            timeout = 420 if key in snapshot.rows else 240  # a worker may read several slow pages
            if key in snapshot.rows and snapshot.rows[key].spec.delegate:
                timeout = (self.config() or {}).get("delegate_timeout_s", 240)
                if type(timeout) not in (float, int) or not 0 < timeout <= 3600:
                    raise ValueError("Set delegate_timeout_s above zero and at most 3600 seconds")
            value = await sdk.run_background_step(lambda: dispatch(snapshot, key, external, agents), timeout=timeout)
        except asyncio.CancelledError:
            return
        except InvalidReply as exc:
            invalid, error, kind, reply = True, str(exc), exc.kind, exc.reply
        except ValidationError as exc:
            invalid = key in (PLAN, REVIEW)
            error = f"Invalid {key} response at {error_message(exc)[:240]}"
        except (ValueError, TimeoutError) as exc:
            timed_out = isinstance(exc, TimeoutError)
            kind = "timeout" if timed_out else "setup"
            error = str(exc)[:300] or "Model request timed out"
        except Exception as exc:
            kind = "model"
            error = f"{type(exc).__name__} during dispatch. Check background execution, model access and server logs."
            log.warning("Swarm %s task %s failed (%s: %s)", snapshot.id, key, type(exc).__name__, str(exc)[:300])
        if self.jobs.get(slot) is not asyncio.current_task():
            return
        del self.jobs[slot]
        # Disjoint work can commit across changes. Always merge into the latest revision.
        run = self.runs[snapshot.id].model_copy(deep=True)
        if isinstance(value, Delivery) and key in run.rows:
            # Siblings may have finished since this call started.
            work = [r.result or r.draft for k, r in run.rows.items() if k != key]
            others = sum(w.size for w in work if w)
            if value.size + others > RUN_LIMIT:
                kind, error = "too_long", str(too_long(value.size, max(1, RUN_LIMIT - others)))
                invalid, reply = not run.rows[key].spec.delegate, kept_reply(value)
        if key == PLAN and not error and value.dispatches(run.peer_checks) > run.budget - run.used:
            for spec in value.tasks:
                spec.ask = None  # a question is optional. The work comes first
        if key == PLAN and not error and value.dispatches(run.peer_checks) > run.budget - run.used:
            kind, error = "attempts", "The plan needs more attempts than this swarm is allowed."
        run.attempt(key)["state"] = "failed" if error else "finished"
        if error:
            # A retry clears the row. Keep why this attempt failed.
            run.attempt(key).update(error=error, kind=kind)
        run.record("failed" if error else "finished", key)
        if kind == "model" and run.call_again(key):
            self._pump(run)
            return
        # A malformed plan or review gets one more try with the validation error.
        slot_error = {PLAN: "plan_error", REVIEW: "review_error"}.get(key)
        if slot_error and invalid and not getattr(run, slot_error) and run.used < run.budget:
            setattr(run, slot_error, error)
            run.record("correcting", key)
            self._pump(run)
            return
        if error and slot_error:
            setattr(run, slot_error, "")
            run.summary = error
            run.block("attempts" if kind == "attempts" or run.used >= run.budget else "temporary" if key == REVIEW else "planning", [], error)
            self._save(run)
            return
        if key == PLAN:
            run.plan_error = ""
            run.install(value)
        elif key == REVIEW:
            run.review_error = ""
            run.summary, run.verdict = value.summary, value.verdict
            run.failed_assignments = [k for k in value.failed_assignments if k in run.rows]
            run.attempt(key)["state"] = "done" if value.accepted else "blocked"
            if value.accepted:
                run.failed_assignments, run.state = [], "done"
                run.record("done")
            elif again := self._redo_once(run):
                self._pump(*again)
                return
            else:
                parts = run.failed_assignments
                short = parts and not run.redone and not any(row.spec.delegate for row in run.rows.values())
                run.block("attempts" if short else "direction", parts, run.verdict or run.summary[:400])
            self._save(run)
            return
        elif isinstance(value, Repair) or run.rows[key].state == "repairing":
            row = run.rows[key]
            if error and not invalid:
                # An outage says nothing about the work. Keep the reason it needs repair for the next attempt.
                row.state, row.error, row.kind, row.ended = "failed", error, kind, time.time()
                self._pump(run)
                return
            try:
                if not isinstance(value, Repair):
                    raise ValueError(error)
                trial = run.model_copy(deep=True)
                trial.repair(key, value)
                run = trial
            except ValueError as exc:
                log.info("Swarm %s could not repair %s (%s)", run.id, key, exc)
                row.state, row.error, row.repaired = "failed", row.feedback, True
        else:
            row = run.rows[key]
            row.ended = time.time()
            # Only a timeout leaves a result worth collecting. Any other failure must reach
            # the resend confirmation on the next retry, not the same dead handle.
            row.collect = run.attempt(key).get("peer_task_id", "") if timed_out else ""
            if error:
                row.kind = kind
            if invalid:
                row.rejected = reply or row.rejected
            if invalid and not row.correcting and run.used + run.remaining() < run.budget:
                row.state, row.correcting = RESUME[row.state], True
                row.feedback = (row.feedback + "\n" + error).strip()
                run.record("correcting", key, kind=kind)
            elif invalid and row.state == "checking":
                # The independent draft was already valid. Tell the reviewer it went unchecked.
                row.state, row.result = "done", Delivery(summary=row.draft.summary, files=row.draft.files)
                row.check_note = "No peer check. The worker could not return a valid checked version."
                row.feedback, row.kind, row.rejected = "", "", None
            elif invalid and row.state == "running" and not row.repaired and run.used + run.remaining() + 2 <= run.budget:
                row.state, row.feedback = "repair", error
                run.record("repairing", key, kind=kind)
            elif error:
                row.state, row.error = "failed", error
            elif isinstance(value, QuestionDraft) and value.question:
                row.previous = Delivery(summary=value.summary, files=value.files)
                row.message_id, row.question = run.attempt(key)["task_id"], value.question
                row.state = "asking"
                # The recipient answers next. Its input and its one correction are its own.
                row.feedback, row.correcting, row.kind, row.rejected = "", False, "", None
                run.record("asked", key, recipient=row.spec.ask, message_id=row.message_id)
            elif isinstance(value, Answer):
                row.reply, row.state = value.answer, "resume"
                row.feedback, row.correcting, row.kind, row.rejected = "", False, "", None
                run.record("answered", key, recipient=row.spec.ask, message_id=row.message_id)
            elif isinstance(value, Draft):
                row.state, row.draft = "waiting", value
                row.previous, row.feedback, row.kind, row.rejected = None, "", "", None
                if value.finding:
                    run.record("shared", key)
            else:
                same = row.previous if row.state == "running" and row.previous and value.files and value.files == row.previous.files else None
                # Redone and unchanged: "I changed nothing" would hide what the part is.
                row.state, row.result = "done", Delivery(summary=(same or value).summary, files=value.files)
                row.previous, row.feedback, row.kind, row.rejected = None, "", "", None
                if isinstance(value, Checked):
                    row.check_note = value.check_note
        self._pump(run)

    def _redo_once(self, run):
        """The reviewer's first rejection goes straight back to the named workers."""
        parts = set(run.failed_assignments)
        if not parts or run.redone or any(run.rows[k].spec.delegate for k in run.rows):
            return None
        trial = run.model_copy(deep=True)
        trial.redone = True
        try:
            revoked = trial.redo(parts, trial.summary, trial.peers())
        except Conflict:
            return None  # not enough attempts left
        trial.record("redoing", parts=sorted(parts), note=trial.verdict or trial.summary[:400])
        return trial, revoked | {REVIEW}

    async def publish(self, run_id: str, revision: int):
        """One local artifact version per accepted revision, even on concurrent requests."""
        run = self.runs[run_id]
        if not self.online or run.revision != revision or run.state != "done":
            raise Conflict("Refresh and select a reviewed result")
        if revision in run.artifacts:
            return run.artifacts[revision]
        if run_id not in self.exports:
            job = asyncio.create_task(self._publish(run))
            self.exports[run_id] = job
            job.add_done_callback(lambda _: self.exports.pop(run_id, None))
        return await asyncio.shield(self.exports[run_id])

    async def _publish(self, run):
        save = sdk.service("artifact.save_file")
        if not save:
            raise Conflict("Enable Artifact or download the ZIP directly")

        def write():
            with tempfile.TemporaryDirectory(dir=self.runs.root) as temp:
                path = Path(temp) / f"{run.id}-r{run.revision}.zip"
                path.write_bytes(self.archive(run.id, run.revision))
                previous = run.artifacts.get(max(run.artifacts, default=0), {})
                return save(str(path), title=f"Swarm {run.id}", plugin_id="swarms",
                            artifact_id=previous.get("id", ""), create_if_missing=True)

        receipt = await asyncio.to_thread(write)
        if not receipt["ok"]:
            raise Conflict(receipt["message"])
        latest = run.model_copy(deep=True)
        latest.artifacts[run.revision] = {k: receipt[k] for k in ("id", "version")}
        latest.record("published")
        self._save(latest)
        return latest.artifacts[run.revision]

    def savable(self, run_id: str, revision: int, version: str = "", *, chat: bool = False) -> dict:
        """The editions a save would write. Raises before anything is touched if it can't."""
        run = self.runs[run_id]
        if not self.online or run.revision != revision or run.state != "done":
            raise Conflict("Refresh and select a finished result")
        editions = run.editions()
        if not editions:
            raise Conflict("This swarm wrote an answer, not files")
        if version and version not in editions:
            raise Conflict(f"Choose one of these versions: {', '.join(editions)}")
        if run_id in self.saving or run_id in self.exports:
            raise Conflict("Wait for the files to finish saving")
        if version:
            return {version: editions[version]}
        if len(editions) > 1 and not chat:
            raise Conflict("Choose one version")
        return editions

    async def save(self, run_id: str, revision: int, *, project: str, folder: str = "", version: str = "",
                   replace: bool = False, state=None, approve=None) -> dict:
        """Put an accepted result into a project. In a chat turn, ``state`` makes it part of that
        turn's undo, and every version becomes a variation the operator can flip between."""
        editions = self.savable(run_id, revision, version, chat=state is not None)
        run = self.runs[run_id]
        config = sdk.config()
        if len(editions) > 1 and not (code_pane_enabled(config) and turn_key(state)):
            choices = ", ".join(f"{key} ({item['title']})" for key, item in editions.items())
            raise Conflict("Comparing versions in the project needs the Code pane. Ask the operator which one to save, "
                           f"then pass its ID as version: {choices}")
        if len(editions) > MAX_VARIANTS:
            raise Conflict(f"Choose one version. At most {MAX_VARIANTS} can be compared")
        folder = "/".join(part for part in folder.replace("\\", "/").split("/") if part not in ("", "."))
        at = (folder + "/") if folder else ""
        # Text this run may replace: what it started from, and anything it wrote or could have written.
        known: dict[str, set] = {}
        if project == run.project:
            known = {name: {project_files.digest(text)} for name, text in run.base.items()}
        for item in run.editions().values():
            for name, text in item["files"].items():
                known.setdefault(at + name, {None}).add(project_files.digest(text))
        for save in run.saves:
            if save["project"] == project:
                for name, value in save["files"].items():
                    known.setdefault(name, {None}).add(value)
        turn = f"save-{uuid.uuid4().hex[:12]}"
        journal = state if state is not None else project_files.journal_state(f"swarm-{run_id}", turn)
        session, turn = turn_key(journal) or ("", turn)

        def write():
            written = {"created": set(), "changed": set(), "unchanged": set()}
            labels = []
            for i, item in enumerate(editions.values()):
                files = {at + name: text for name, text in item["files"].items()}
                done = project_files.write_files(journal, project, files, known=known, replace=replace, config=config,
                                                 approve=None if i else approve)
                for kind, names in done.items():
                    written[kind].update(names)
                if len(editions) > 1:
                    save_variant(*turn_key(journal), label=item["title"], agent=True)
                    labels.append(item["title"])
            created = written["created"]
            changed = written["changed"] - created
            return dict(created=sorted(created), changed=sorted(changed),
                        unchanged=sorted(written["unchanged"] - created - changed), versions=labels)

        self.saving.add(run_id)
        try:
            receipt = await asyncio.to_thread(write)
        except (VariantError, VariantConflict) as exc:
            raise Conflict(f"The files are in the project, but the versions could not be compared: {exc}. Save one version instead.") from exc
        finally:
            self.saving.discard(run_id)
        # The host may have changed the run's record while the files were written.
        latest = self.runs[run_id].model_copy(deep=True)
        last = list(editions.values())[-1]["files"]
        save = dict(at=time.time(), revision=revision, project=project, folder=folder, version=version, turn=turn,
                    session=session, chat=state is not None, versions=receipt["versions"],
                    files={at + name: project_files.digest(text) for name, text in last.items()})
        latest.saves = [*latest.saves, save][-20:]
        latest.record("saved")
        self.runs.save(latest)
        return receipt | {"project": project, "folder": folder, "turn": turn}

    def preview_key(self, run_id: str) -> str:
        """Unguessable and stable across restarts, so an open preview keeps working."""
        if not self._key:
            path = self.runs.root / ".preview-key"
            if not path.exists():
                atomic_write(path, secrets.token_hex(32), mode=0o600)
            self._key = path.read_bytes()
        return hmac.new(self._key, run_id.encode(), "sha256").hexdigest()[:32]

    def page(self, run_id: str, revision: int, key: str, name: str) -> str:
        """One finished text file for the sandboxed preview."""
        if not hmac.compare_digest(key.encode(), self.preview_key(run_id).encode()):
            raise KeyError(run_id)
        run = self.runs[run_id]
        if run.revision != revision:
            raise KeyError(name)
        if not name:
            return ""
        files = self.files(run)
        if name in files:
            return files[name]
        # A page can lean on project files the swarm read but did not change.
        return run.base[name.partition("/")[2] if run.versions > 1 else name]

    @staticmethod
    def files(run) -> dict[str, str]:
        return {n: text for row in run.rows.values() if (work := row.result or row.draft) for n, text in work.files.items()}

    def archive(self, run_id: str, revision: int | None = None, *, unreviewed: bool = False) -> bytes:
        run = self.runs[run_id]
        if revision is not None and revision != run.revision:
            raise Conflict("Refresh before downloading another revision")
        if run.state != "done" and not unreviewed:
            raise Conflict("Only accepted results can be downloaded")
        finished = {k: work for k, row in run.rows.items() if (work := row.result or row.draft)}
        if not finished:
            raise Conflict("No worker has finished yet")
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for work in finished.values():
                for name, text in work.files.items():
                    bundle.writestr(name, text)
            if not bundle.namelist():
                answers = "\n\n".join(f"## {run.name(k)}\n\n{work.summary}" for k, work in finished.items())
                bundle.writestr("answer.md", run.summary if run.state == "done" and not run.accepted_by else answers)
        return stream.getvalue()
