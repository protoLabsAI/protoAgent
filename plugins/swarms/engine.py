"""A single event-loop owner per instance. Only model calls yield.

Persist reservations before dispatch. A reply can only commit while it still
owns the slot, even if the model ignored cancellation. A restart reissues
unfinished text generation only. No worker writes to the user's project.
"""

from __future__ import annotations

import asyncio
import contextvars
import io
import logging
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

from langchain_core.messages import AIMessage
from pydantic import BaseModel, Field, ValidationError

from graph import sdk
from graph.config import model_field_primary
from graph.mention_op import catchup_caps, catchup_window
from graph.mentions import parse_mention
from graph.room_rounds import plan_round
from infra.paths import atomic_write

from .plan import Answer, Assignment, Change, Checked, Delivery, Draft, Plan, QuestionDraft, Request, RunOptions, Verdict, WORKER, decode, error_message, payload

log = logging.getLogger("protoagent.plugins.swarms")
ACTIVE = {"planning", "running", "reviewing"}
PLAN, REVIEW = "@plan", "@review"
RESUME = {"running": "pending", "checking": "waiting", "answering": "asking", "revising": "resume"}
BUSY = set(RESUME)
PHASES = {"checking": "check", "answering": "answer", "revising": "revise", "running": "draft"}


class Conflict(ValueError):
    """A valid command incompatible with the current revision or lifecycle."""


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
    attempt: int = 0
    started: float | None = None
    ended: float | None = None

    def reset(self, feedback="", *, independent=False):
        if independent:
            # A prior check and collective feedback can contain other workers' findings.
            self.previous, self.feedback = None, ""
        else:
            self.previous = self.result or self.previous
            self.feedback = self.error or feedback or self.feedback
        self.draft, self.check_note = None, ""
        self.question = self.reply = self.message_id = ""
        self.state, self.result, self.error = "pending", None, ""
        self.started = self.ended = None


class Run(RunOptions):
    id: str = Field(default_factory=lambda: "sw-" + uuid.uuid4().hex[:16])
    owner: str = ""
    review_instructions: str = Field(default="", exclude=True)
    used: int = 0
    revision: int = 1
    state: str = "running"
    rows: dict[str, Row] = Field(default_factory=dict)
    summary: str = ""
    artifacts: dict[int, dict] = Field(default_factory=dict)
    events: list[dict] = Field(default_factory=list)
    updated: float = Field(default_factory=time.time)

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
                    peer_checks=self.peer_checks,
                    updated=self.updated, total=len(self.rows),
                    done=sum(row.state == "done" for row in self.rows.values()))

    def install(self, plan: Plan):
        self.rows = {spec.id: Row(spec=spec) for spec in plan.tasks}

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
                     (row.state == "asking" and self.rows[row.spec.ask].state == "done")]
        return checks + exchanges + [k for k, row in self.rows.items() if row.state == "pending"
                         and all(self.rows[d].state == "done" for d in row.spec.needs)]

    def amend(self, change: Change) -> set[str]:
        """Return the work to revoke. Caller applies this to a private copy."""
        if self.owner and self.state not in ACTIVE:
            raise Conflict(f"Return to {self.owner} to request another delivery")
        if change.revision != self.revision:
            raise Conflict("Plan changed. Refresh before editing.")
        if self.state == "cancelled":
            raise Conflict("Cancelled swarm")
        self.revision += 1
        feedback, self.summary = self.summary, ""
        key = change.target
        if change.action == "cancel":
            self.state = "cancelled"
            for row in self.rows.values():
                if row.state in BUSY or row.state in {"pending", "waiting", "asking", "resume"}:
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
        elif change.action == "retry" and not key:
            if self.state != "blocked":
                raise Conflict("Only blocked runs need retry")
        elif key not in self.rows:
            raise Conflict("Select an assignment")
        elif change.action == "replace":
            if not change.task or change.task.id != key:
                raise Conflict("Keep the assignment ID when editing its specification")
            self.rows[key].spec = change.task
        elif change.action == "steer":
            if not change.prompt:
                raise Conflict("Give the worker an instruction")
            spec = self.rows[key].spec
            self.rows[key].spec = Assignment.model_validate({
                **spec.model_dump(), "prompt": spec.prompt + "\nOperator update: " + change.prompt,
            })
        elif change.action == "remove":
            del self.rows[key]
        if self.rows or change.action == "remove":
            Plan(tasks=[row.spec for row in self.rows.values()]).validate_contacts(self.peer_checks)
        affected = {key} if key else {k for k, row in self.rows.items() if row.state == "failed"}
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
            self.rows[k].reset(feedback, independent=self.peer_checks)
        required = 1 + sum(row.state in {"pending", "failed"} for row in self.rows.values())
        for row in self.rows.values():
            if row.spec.ask:
                required += {"pending": 2, "running": 2, "asking": 2, "answering": 1, "resume": 1}.get(row.state, 0)
        if len(peers) > 1:
            required += sum(r.state not in {"done", "checking"} for r in peers.values())
        if self.used + (required if self.rows else 3) > self.budget:
            raise Conflict("Insufficient dispatches left for this edit and review. Start a new swarm.")
        self.state = "running"
        self.record(change.action, key or "")
        return affected | {REVIEW}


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
    if row.state == "answering":
        recipient = run.rows[task.ask]
        return dict(goal=run.goal, assignment=recipient.spec.model_dump(), previous=recipient.result.model_dump(),
                    room=room_message(key, task.ask, row.question), output_template={"answer": "Short reply"}), Answer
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


async def dispatch(run: Run, key: str, external):
    """Run every phase through the same ledger, tool fence and usage accounting."""
    if key == PLAN:
        limit = min(12, run.budget - run.used - 1)
        if run.peer_checks:
            limit = max(1, limit // 2)
        data, contract = dict(goal=run.goal, max_tasks=limit), Plan
        role, label = "swarm-planner", "plan"
    elif key == REVIEW:
        data = dict(goal=run.goal, review_instructions=run.review_instructions, assignments=[
            dict(task=r.spec.model_dump(), submission=r.result.model_dump(), check_note=r.check_note,
                 finding=r.draft.finding.model_dump() if r.draft and r.draft.finding else None,
                 file_lengths={name: len(body) for name, body in r.result.files.items()})
            for r in run.rows.values()
        ])
        contract, role, label = Verdict, "swarm-reviewer", "review"
    else:
        data, contract = worker_input(run, key)
        row = run.rows[key]
        phase = PHASES[row.state]
        role, label = "swarm-worker", f"{key} / {phase} {row.attempt}"
    model = run.worker_model
    if key in (PLAN, REVIEW):
        model = run.lead_model or model_field_primary(getattr(sdk.config(), "model_name", ""))
    with sdk.run_scope(run_id=run.id, session_id=run.id), sdk.llm_priority("bulk"):
        if key in run.rows and run.rows[key].spec.delegate:
            text = await external(WORKER + "\n" + payload(**data))
        else:
            text = await sdk.run_subagent(
                role, payload(**data), description=f"{run.id} / r{run.revision} / {label}", turn_model=model,
                extra_tools=[], check_prompt_tools=False, session_id=run.id, task_id=run.attempt(key)["task_id"],
            )
    result = decode(text, contract)
    if isinstance(result, Plan) and any(t.ask or t.delegate for t in result.tasks):
        raise ValueError("Only the operator can authorize a room or delegate")
    if isinstance(result, QuestionDraft) and result.question:
        address, question = parse_mention(result.question) or ("", "")
        if address != run.rows[key].spec.ask or not question:
            raise ValueError("Question must address the authorized recipient")
        result.question = question
    if isinstance(result, Delivery):
        result.check(run.rows[key].spec)
    return result


class Swarms:
    def __init__(self, root: Path, config):
        self.config = config
        self.root = root
        self.runs: dict[str, Run] = {}
        self.jobs: dict[tuple[str, str], asyncio.Task] = {}
        self.waiters: dict[str, asyncio.Future[Run]] = {}
        self.exports: dict[str, asyncio.Task] = {}
        self.online = False

    def _save(self, run):
        # The parent owns recovery for a plugin call. Only its immutable receipt
        # belongs on disk here. Standalone calls checkpoint every reservation.
        if not run.owner or run.state not in ACTIVE:
            atomic_write(self.root / f"{run.id}.json", run.model_dump_json(), mode=0o600)
        self.runs[run.id] = run
        if run.state not in ACTIVE:
            waiter = self.waiters.pop(run.id, None)
            if waiter is not None and not waiter.done():
                waiter.set_result(run)

    async def start(self):
        if self.online:
            return
        self.online = True
        for path in self.root.glob("sw-*.json"):
            try:
                run = Run.model_validate_json(path.read_bytes())
                if path.stem != run.id:
                    raise ValueError("Mismatched run id")
                if run.rows:
                    Plan(tasks=[row.spec for row in run.rows.values()]).validate_contacts(run.peer_checks)
                self.runs[run.id] = run
                if run.state in ACTIVE and not run.owner:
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
            except (OSError, ValueError):
                log.error("Cannot load swarm record %s", path.name)

    async def stop(self):
        jobs = list(self.jobs.values())
        for rid in list(self.waiters):
            self._cancel(rid)
        self.online = False
        self.jobs.clear()
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, *self.exports.values(), return_exceptions=True)

    def _require_capacity(self):
        if not self.online or sum(r.state in ACTIVE for r in self.runs.values()) >= 8:
            raise Conflict("Swarm service unavailable or at capacity")

    def _authorize(self, run):
        allowed = (self.config() or {}).get("allowed_delegates", [])
        for row in run.rows.values():
            if row.spec.delegate and (run.owner or not isinstance(allowed, list) or row.spec.delegate not in allowed):
                raise Conflict("Only standalone assignments to explicitly allowed delegates are supported")

    def create(self, request: Request, *, owner: str = "", review_instructions: str = "") -> Run:
        self._require_capacity()
        run = Run(owner=owner, review_instructions=review_instructions, **request.model_dump(exclude={"tasks"}))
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
        owner = owner.strip()
        if any(r.owner == owner and r.state in ACTIVE for r in self.runs.values()):
            return {"ok": False, "error": f"Already executing {owner}"}
        try:
            run = self.create(Request(goal=goal, **options), owner=owner, review_instructions=review_instructions)
        except ValueError as exc:
            return {"ok": False, "error": error_message(exc)}
        waiter = self.waiters[run.id] = asyncio.get_running_loop().create_future()
        try:
            result = await waiter
        except asyncio.CancelledError:
            self._cancel(run.id)
            raise
        if result.state != "done":
            return {"ok": False, "id": result.id, "error": result.summary or result.state}
        return dict(ok=True, id=result.id, revision=result.revision, summary=result.summary,
                    files=[path for row in result.rows.values() for path in row.result.files])

    def change(self, run_id: str, change: Change) -> Run:
        if not self.online:
            raise Conflict("Swarm service stopped")
        if run_id in self.exports:
            raise Conflict("Wait for the artifact to finish saving")
        run = self.runs[run_id].model_copy(deep=True)
        if run.state not in ACTIVE and change.action != "cancel":
            self._require_capacity()
        prior = self.runs[run_id]
        revoked = run.amend(change)
        if change.action != "cancel":
            self._authorize(run)
            for key in revoked & prior.rows.keys():
                row = prior.rows[key]
                if row.spec.delegate and row.attempt and key in run.rows and run.rows[key].spec.delegate:
                    if row.state in BUSY:
                        raise Conflict("Wait for the external call or cancel the run")
                    attempt = prior.attempt(key)["task_id"]
                    if attempt not in change.confirm_attempts:
                        raise Conflict(f"Verify external outcome before repeating {attempt}")
        self._pump(run, revoked)
        return run

    def topology(self, run_id=""):
        """Expose only plan identity and attempt state. Timing and costs belong to the ledger."""
        result = {"runs": [r.id for r in sorted(self.runs.values(), key=lambda r: -r.updated)]}
        if run := self.runs.get(run_id):
            result.update(id=run.id, revision=run.revision, state=run.state,
                          tasks={k: dict(needs=row.spec.needs, state=row.state) for k, row in run.rows.items()},
                          attempts=[dict(e) for e in run.events if "task_id" in e])
        return result

    def work(self):
        # No contents from a private submission enter the host's shared working state.
        return [{"id": r.id, "title": "Swarm", "state": r.state, "hint": f"revision {r.revision}"}
                for r in self.runs.values() if not r.owner and (r.state in ACTIVE or r.state == "blocked")][-12:]

    def _pump(self, run: Run, revoked=(), collect=()):
        """Reserve only eligible work, then commit before launching or revoking calls."""
        run.revoke(revoked, "cancelled" if run.state == "cancelled" else "superseded")
        launch = []
        if run.state != "cancelled":
            run.state = "running"
            busy = sum(row.state in BUSY for row in run.rows.values())
            ready = run.ready()
            if not run.rows:
                run.state, launch = "planning", [PLAN]
            elif all(row.state == "done" for row in run.rows.values()):
                run.state, launch = "reviewing", [REVIEW]
            else:
                launch = ready[:run.concurrency - busy]
            launch = launch[:run.budget - run.used]
            if not launch and not busy:
                run.state = "blocked"
                failed = [f"{key}: {row.error}" for key, row in run.rows.items() if row.error]
                run.summary = "Dispatch budget exhausted" if run.used >= run.budget else "\n".join(failed)
                run.record("blocked")
        for key in launch:
            if row := run.rows.get(key):
                row.state = {"waiting": "checking", "asking": "answering", "resume": "revising"}.get(row.state, "running")
                row.started, row.ended = time.time(), None
                row.attempt += 1
            run.used += 1
            phase = PHASES[row.state] if row else key[1:]
            run.record("checking" if phase == "check" else "started", key,
                       task_id=f"{run.id}:{run.used}", phase=phase, state="running",
                       worker=row.spec.ask if phase == "answer" else key)
        self._save(run)
        for key in revoked:
            if job := self.jobs.pop((run.id, key), None):
                job.cancel()
        for key in [*launch, *collect]:
            # Detached work must not inherit the spawning tool's context or cancellation.
            self.jobs[run.id, key] = asyncio.create_task(self._call(run, key), context=contextvars.Context())

    async def _call(self, snapshot: Run, key: str):
        slot = snapshot.id, key
        error = ""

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
            value = await sdk.run_background_step(lambda: dispatch(snapshot, key, external), timeout=240)
        except asyncio.CancelledError:
            return
        except ValidationError as exc:
            error = f"Invalid {key} response at {error_message(exc)[:240]}"
        except (ValueError, TimeoutError) as exc:
            error = str(exc)[:300] or "Model request timed out"
        except Exception as exc:
            error = f"{type(exc).__name__} during dispatch. Check background execution, model access and server logs."
            log.warning("Swarm %s task %s failed (%s)", snapshot.id, key, type(exc).__name__)
        if self.jobs.get(slot) is not asyncio.current_task():
            return
        del self.jobs[slot]
        # Disjoint work can commit across changes. Always merge into the latest revision.
        run = self.runs[snapshot.id].model_copy(deep=True)
        if key == PLAN and not error and value.dispatches(run.peer_checks) > run.budget - run.used:
            error = "Plan exceeds dispatch budget. Start a new swarm with a larger budget."
        run.attempt(key)["state"] = "failed" if error else "finished"
        run.record("failed" if error else "finished", key)
        if error and key in (PLAN, REVIEW):
            run.state, run.summary = "blocked", error
            self._save(run)
            return
        if key == PLAN:
            run.install(value)
        elif key == REVIEW:
            run.state, run.summary = ("done" if value.accepted else "blocked"), value.summary
            run.attempt(key)["state"] = run.state
            run.record(run.state)
            self._save(run)
            return
        else:
            row = run.rows[key]
            row.ended = time.time()
            if error:
                row.state, row.error = "failed", error
            elif isinstance(value, QuestionDraft) and value.question:
                row.previous = Delivery(summary=value.summary, files=value.files)
                row.message_id, row.question = run.attempt(key)["task_id"], value.question
                row.state = "asking"
                run.record("asked", key, recipient=row.spec.ask, message_id=row.message_id)
            elif isinstance(value, Answer):
                row.reply, row.state = value.answer, "resume"
                run.record("answered", key, recipient=row.spec.ask, message_id=row.message_id)
            elif isinstance(value, Draft):
                row.state, row.draft = "waiting", value
                row.previous, row.feedback = None, ""
                if value.finding:
                    run.record("shared", key)
            else:
                row.state, row.result = "done", Delivery(summary=value.summary, files=value.files)
                row.previous, row.feedback = None, ""
                if isinstance(value, Checked):
                    row.check_note = value.check_note
        self._pump(run)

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
            with tempfile.TemporaryDirectory(dir=self.root) as temp:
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

    def archive(self, run_id: str, revision: int | None = None) -> bytes:
        run = self.runs[run_id]
        if revision is not None and revision != run.revision:
            raise Conflict("Refresh before downloading another revision")
        if run.state != "done":
            raise Conflict("Only accepted results can be downloaded")
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for row in run.rows.values():
                for name, text in row.result.files.items():
                    bundle.writestr(name, text)
            if not bundle.namelist():
                bundle.writestr("answer.md", run.summary)
        return stream.getvalue()
