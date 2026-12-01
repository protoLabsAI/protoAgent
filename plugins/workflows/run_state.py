"""Workflow run-state persistence — one JSON file per run (the audit trail).

Every ``_execute`` invocation gets a UUID ``run_id`` and a ``WorkflowRunStore``
that persists the run as ``{runs_dir}/{run_id}.json`` (default runs dir:
``{instance_store}/workflows/.runs/`` — dot-prefixed so the recipe registry's
``*.yaml`` scan never confuses run state with recipes). The file is rewritten
(atomically) on start, after every completed step, and on finish, so run state
survives a server restart and a crash mid-run leaves an honest partial record.

Persistence is **best-effort by design**: a disk hiccup must never fail a
workflow that would otherwise complete, so the mutators swallow ``OSError`` and
keep the run going (state is held in memory and re-written on the next call).

``pending_step`` names the step a ``paused`` run is parked on, awaiting operator
approval (a ``gate: human`` step) — ``None`` for running/terminal runs. ``pause()``
sets it; the run then stays durably resumable (recipe, inputs, completed outputs
are all on the record).

The record also carries what the Studio's live run timeline needs (the run is the
console's polling target while it executes, not just a post-mortem):

* ``steps`` — the recipe's step graph at start time (id / subagent / depends_on /
  gate plus source fields), so inspection survives recipe edits or deletion.
* ``step_meta`` — per-step lifecycle: ``status`` (running / done / failed / cancelled),
  ``started_at`` / ``finished_at``, and ``seconds`` (the engine's RUNNING time,
  folded in at finish).
* ``output`` / ``failed`` / ``degraded`` — the final envelope, persisted at
  ``finish()`` so history inspection doesn't need the caller's return value.
* ``step_structured_outputs`` — optional named values from declared step outputs,
  persisted from the engine envelope on completion or pause.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from infra.paths import atomic_write

log = logging.getLogger(__name__)

STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"
STATUS_PAUSED = "paused"
STATUS_SEEDED = "seeded"  # a step this run did not dispatch: its output was handed in (#3571)
# The run was stopped from outside — its turn ended (a CancelTask, the stall guard) or the
# server shut it down — rather than failing on its own (#3957). Steps still in flight at
# that moment are marked cancelled too, not left "running" on a terminal record.
STATUS_CANCELLED = "cancelled"

TERMINAL = (STATUS_DONE, STATUS_FAILED, STATUS_CANCELLED)

# A ``running`` record nothing has written to for this long belongs to a process that is
# gone: every step dispatch and completion rewrites the record, and nothing resumes a
# ``running`` run after a restart. ``prune()`` reclassifies it as failed (#5411).
STALE_RUNNING_S = 7 * 24 * 3600
INTERRUPTED_ERROR = (
    "interrupted: the process ended while this run was running and it was never resumed"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


_seq_counter: int = 0


def _next_seq() -> int:
    """Monotonic write sequence — the tie-breaker for same-tick ``updated_at``
    values in ``recent()``/``paused()``. Coarse wall clocks (Windows) can stamp
    two writes with an identical ISO timestamp; higher seq = written later.
    Module-global so two stores in one process still get strictly-increasing
    values (#2883)."""
    global _seq_counter
    _seq_counter += 1
    return _seq_counter


def _age_seconds(state: dict, now: datetime) -> float | None:
    """Seconds since the record was last written (``None`` when it carries no readable
    timestamp — an unknown age is never treated as stale)."""
    for key in ("updated_at", "created_at"):
        try:
            stamp = datetime.fromisoformat(state.get(key))
        except (TypeError, ValueError):
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return (now - stamp).total_seconds()
    return None


def _step_snapshot(steps: list[dict] | None) -> list[dict]:
    """Capture graph and authoring source without consulting a live recipe."""
    out = []
    for s in steps or []:
        if not isinstance(s, dict):
            continue
        snap = {
            "id": str(s.get("id", "")),
            "subagent": str(s.get("subagent", "")),
            "depends_on": [str(d) for d in (s.get("depends_on") or [])],
        }
        if s.get("gate") == "human":
            snap["gate"] = "human"
        for key in ("kind", "prompt", "code", "inputs", "tool", "args", "expr", "outputs", "when", "ui"):
            if key in s:
                snap[key] = copy.deepcopy(s[key])
        out.append(snap)
    return out


def _empty_receipt(run_id: str | None, step_id: str, execution_id: str | None, status: str) -> dict:
    return {
        "run_id": run_id,
        "step_id": step_id,
        "execution_id": execution_id,
        "capture_status": status,
        "capture_supported": False,
        "entries": [],
        "dropped_count": 0,
        "partial_count": 0,
        "pending_count": 0,
        "truncated_fields_count": 0,
    }


def _legacy_receipts(state: dict) -> dict:
    ids = dict.fromkeys([s["id"] for s in state.get("steps", [])] + list(state.get("step_outputs", {})))
    return {
        "schema_version": 1,
        "source": "native_audit",
        "execution_id": None,
        "steps": {sid: _empty_receipt(state.get("run_id"), sid, None, "unsupported") for sid in ids},
        "previous_executions": [],
        "dropped_execution_count": 0,
    }


def _receipt_fields(envelope: dict) -> dict:
    return {
        "tool_receipts": copy.deepcopy(envelope),
        "tool_calls": {sid: copy.deepcopy(receipt["entries"]) for sid, receipt in envelope["steps"].items()},
    }


class WorkflowRunStore:
    """Persists one workflow run's state; scoped to a runs dir, stateful per run.

    ``start()`` mints the run_id and creates the file; ``step_started()`` /
    ``step_done()`` / ``finish()`` mutate the *current* run (one store instance per
    execution — ``_execute`` constructs a fresh one per invocation, so there's no
    cross-run clobbering). ``load()`` / ``list_runs()`` / ``recent()`` read any run
    from disk.
    """

    def __init__(self, runs_dir: Path | str):
        self._dir = Path(runs_dir)
        self._state: dict[str, Any] | None = None

    @property
    def run_id(self) -> str | None:
        """The current run's id (``None`` before ``start()``)."""
        return self._state["run_id"] if self._state else None

    def path(self, run_id: str) -> Path:
        return self._dir / f"{run_id}.json"

    def start(self, recipe_name: str, inputs: dict | None = None, steps: list[dict] | None = None) -> str:
        """Create the run record (status ``running``) and return its run_id."""
        now = _now()
        self._state = {
            "run_id": str(uuid.uuid4()),
            "recipe_name": recipe_name,
            "inputs": dict(inputs or {}),
            "steps": _step_snapshot(steps),
            "step_outputs": {},
            "step_meta": {},
            "status": STATUS_RUNNING,
            "pending_step": None,
            "created_at": now,
            "updated_at": now,
        }
        self._write()
        return self._state["run_id"]

    def begin_receipts(self, steps: list[dict]) -> None:
        """Start a physical segment, retaining at most eight earlier segments."""
        if self._state is None:
            return
        old = self._state.get("tool_receipts")
        history = copy.deepcopy(old.get("previous_executions", [])) if old else []
        dropped = old.get("dropped_execution_count", 0) if old else 0
        if old:
            history.append(
                {
                    k: copy.deepcopy(v)
                    for k, v in old.items()
                    if k not in ("previous_executions", "dropped_execution_count")
                }
            )
        dropped += max(0, len(history) - 8)
        execution_id = str(uuid.uuid4())
        envelope = {
            "schema_version": 1,
            "source": "native_audit",
            "execution_id": execution_id,
            "steps": {s["id"]: _empty_receipt(self.run_id, s["id"], execution_id, "not_executed") for s in steps},
            "previous_executions": history[-8:],
            "dropped_execution_count": dropped,
        }
        old_context = self._state.get("review_context", {})
        previous = copy.deepcopy(old_context.get("previous_executions", []))
        if old_context:
            previous.append({k: copy.deepcopy(v) for k, v in old_context.items()
                             if k not in ("previous_executions", "dropped_execution_count")})
        contexts = {}
        for step in steps:
            sid = step["id"]
            prior = old_context.get("steps", {}).get(sid, {})
            origin = prior.get("origin", self._state.get("seed_origins", {}).get(sid, "unknown"))
            if prior.get("status") in ("observed", "unknown") and prior.get("execution_id"):
                origin = {k: prior[k] for k in ("run_id", "step_id", "execution_id")}
            seeded = sid in self._state["step_outputs"]
            contexts[sid] = {
                "schema_version": 1, "run_id": self.run_id, "step_id": sid,
                "execution_id": execution_id, "status": "not_executed",
                "workflow_state": "seeded" if seeded else "resumed" if old_context else "fresh",
                "origin": origin if seeded else "unknown",
                "conversation": "unknown", "parent_history": "unknown",
                "inputs": "unknown", "instruction_sources": "unknown", "tool_restrictions": "unknown",
            }
        self._state["review_context"] = {
            "schema_version": 1, "execution_id": execution_id, "steps": contexts,
            "previous_executions": previous[-8:],
            "dropped_execution_count": old_context.get("dropped_execution_count", 0) + max(0, len(previous) - 8),
        }
        self._state.update(_receipt_fields(envelope))
        self._state["updated_at"] = _now()
        self._write()

    def step_review_context(self, step_id: str, snapshot: dict) -> None:
        """Persist construction evidence immediately, before the subagent runs."""
        if self._state is None:
            return
        self._state["review_context"]["steps"][step_id].update(copy.deepcopy(snapshot))
        self._state["updated_at"] = _now()
        self._write()

    def step_receipts(self, step_id: str, snapshot: dict) -> None:
        """Persist only SDK bounded/redacted evidence, including on interruption."""
        if self._state is None:
            return
        envelope = self._state["tool_receipts"]
        receipt = copy.deepcopy(snapshot)
        receipt.update(
            run_id=self.run_id,
            step_id=step_id,
            execution_id=envelope["execution_id"],
            capture_supported=snapshot["capture_status"] != "unsupported",
            truncated_fields_count=sum(e.get("dropped_fields", 0) for e in snapshot["entries"]),
        )
        for entry in receipt["entries"]:
            entry.update(run_id=self.run_id, step_id=step_id, workflow_execution_id=envelope["execution_id"])
        envelope["steps"][step_id] = receipt
        self._state.update(_receipt_fields(envelope))
        self._state["updated_at"] = _now()
        self._write()

    def receipt_fields(self) -> dict:
        """Detached public result fields, also retained on paused/terminal records."""
        if self._state is None:
            return {}
        fields = _receipt_fields(self._state.get("tool_receipts") or _legacy_receipts(self._state))
        fields["review_context"] = copy.deepcopy(self._state.get("review_context", {"schema_version": 1, "status": "unknown"}))
        return fields

    def seed(self, outputs: dict[str, str], *, source_run_id: str | None = None) -> None:
        """Record steps whose outputs were handed in by the caller (#3571): they are on
        the record as ``seeded``, never ``running``/``done``, so a partial re-run reads
        as what it is — the seeded steps' outputs are what the dispatched ones saw."""
        if self._state is None or not outputs:
            return
        # A source is explicit, never discovered by matching text or session IDs.
        # Only refer to it when its persisted output agrees with the supplied seed.
        try:
            source_key = str(uuid.UUID(source_run_id)) if source_run_id else None
        except (ValueError, AttributeError):
            source_key = None
        source = self.load(source_key) if source_key else None
        origins = self._state.setdefault("seed_origins", {})
        for step_id, output in outputs.items():
            origins[step_id] = "unknown"
            if source and source.get("step_outputs", {}).get(step_id) == output:
                structured = source.get("step_structured_outputs", {})
                if step_id in structured:
                    self._state.setdefault("step_structured_outputs", {})[step_id] = copy.deepcopy(structured[step_id])
                prior = source.get("review_context", {}).get("steps", {}).get(step_id, {})
                if prior.get("status") in ("observed", "unknown") and prior.get("execution_id"):
                    origins[step_id] = {k: prior[k] for k in ("run_id", "step_id", "execution_id")}
                elif prior.get("status") == "not_executed":
                    origins[step_id] = copy.deepcopy(prior.get("origin", "unknown"))
            self._state["step_outputs"][step_id] = output
            self._state["step_meta"][step_id] = {"status": STATUS_SEEDED}
        self._state["updated_at"] = _now()
        self._write()

    def step_started(self, step_id: str, *, prompt: str | None = None) -> None:
        """Mark a step dispatched — the live timeline's ``running`` state.

        ``prompt`` is the RENDERED text the subagent was handed; its length and digest
        go on the record (not the text — it can be large). That is what answers "did
        the block reach the model?" when a subagent claims its input was absent."""
        if self._state is None:
            return
        meta: dict[str, Any] = {"status": STATUS_RUNNING, "started_at": _now()}
        if prompt is not None:
            meta["prompt_chars"] = len(prompt)
            meta["prompt_sha256"] = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        self._state["step_meta"][step_id] = meta
        self._state["updated_at"] = _now()
        self._write()

    def step_done(self, step_id: str, output: str, *, failed: bool = False) -> None:
        """Record a completed step's output (for failed steps: the error text)."""
        if self._state is None:
            return
        self._state["step_outputs"][step_id] = output
        meta = self._state["step_meta"].setdefault(step_id, {})
        meta["status"] = STATUS_FAILED if failed else STATUS_DONE
        meta["finished_at"] = _now()
        self._state["updated_at"] = _now()
        self._write()

    def record_engine_steps(self, result: dict) -> None:
        """Persist engine-only results too, including skipped branches before a pause."""
        if self._state is None:
            return
        self._state["skipped"] = list(result.get("skipped") or [])
        for sid, values in (result.get("outputs") or {}).items():
            structured = self._state.setdefault("step_structured_outputs", {})
            # Seeds retain the source run's values, even if the recipe changed.
            if sid in structured and self._state["step_meta"].get(sid, {}).get("status") == STATUS_SEEDED:
                continue
            structured[sid] = copy.deepcopy(values)
        for sid, output in (result.get("steps") or {}).items():
            self._state["step_outputs"][sid] = output
            meta = self._state["step_meta"].setdefault(sid, {})
            if sid in self._state["skipped"]:
                meta["status"] = STATUS_SKIPPED
            elif sid in (result.get("failed") or []):
                meta["status"] = STATUS_FAILED
            else:
                meta.setdefault("status", STATUS_DONE)
            if meta["status"] != STATUS_SEEDED:
                meta.setdefault("finished_at", _now())
        self._state["updated_at"] = _now()
        self._write()

    def finish(self, status: str, result: dict | None = None, *, error: str = "") -> None:
        """Mark the run terminal (``done`` / ``failed`` / ``cancelled``), folding in the
        engine's final envelope when given: final ``output``, typed ``outputs``, ``failed`` / ``degraded`` ids
        (their step_meta flips to failed), and per-step ``timings`` → ``seconds``. Steps
        still in flight when a run is cancelled or fails end with it. ``error`` is why a
        run that never returned an envelope failed (a stalled turn, #3940)."""
        if self._state is None:
            return
        self._state["status"] = status
        if error:
            self._state["error"] = error
        if status in (STATUS_CANCELLED, STATUS_FAILED):
            for meta in (self._state.get("step_meta") or {}).values():
                if meta.get("status") == STATUS_RUNNING:
                    meta["status"] = status
                    meta["finished_at"] = _now()
        if result:
            self.record_engine_steps(result)
            self._state["output"] = str(result.get("output", ""))
            self._state["failed"] = list(result.get("failed") or [])
            self._state["degraded"] = list(result.get("degraded") or [])
            # Declared typed step outputs ({step_id: {name: value}}), so GET /runs/{id}
            # serves them for a terminal run alongside the raw step_outputs.
            self._state["outputs"] = dict(result.get("outputs") or {})
            for sid in self._state["failed"]:
                self._state["step_meta"].setdefault(sid, {})["status"] = STATUS_FAILED
            for sid, secs in (result.get("timings") or {}).items():
                self._state["step_meta"].setdefault(sid, {})["seconds"] = secs
        self._state["updated_at"] = _now()
        self._write()

    def pause(self, pending_step: str, step_outputs: dict[str, str] | None = None) -> str | None:
        """Park the run at ``pending_step`` (status ``paused``) awaiting operator
        approval, recording any completed step outputs. Non-terminal — the run stays
        resumable. Returns the run_id (``None`` before ``start()``)."""
        if self._state is None:
            return None
        if step_outputs:
            self._state["step_outputs"].update(step_outputs)
        self._state["status"] = STATUS_PAUSED
        self._state["pending_step"] = pending_step
        self._state["updated_at"] = _now()
        self._write()
        return self._state["run_id"]

    def resume(self, run_id: str) -> dict[str, Any] | None:
        """Re-attach this store to an on-disk run and flip it back to ``running``
        (the F3 resume path: a paused run is being continued). Loads the persisted
        state into ``self._state`` — so subsequent ``step_done`` / ``finish`` /
        ``pause`` mutate the SAME record — clears ``pending_step``, and returns the
        loaded state. ``None`` if the run is absent/corrupt (nothing to resume)."""
        state = self.load(run_id)
        if state is None:
            return None
        state["status"] = STATUS_RUNNING
        state["pending_step"] = None
        state["updated_at"] = _now()
        # Records from before the timeline fields existed must still resume cleanly.
        state.setdefault("steps", [])
        state.setdefault("step_meta", {})
        self._state = state
        self._write()
        return state

    def load(self, run_id: str) -> dict[str, Any] | None:
        """Read a run's persisted state from disk (``None`` if absent/corrupt)."""
        try:
            data = json.loads(self.path(run_id).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        data.update(_receipt_fields(data.get("tool_receipts") or _legacy_receipts(data)))
        data.setdefault("review_context", {"schema_version": 1, "status": "unknown"})
        return data

    def list_runs(self) -> list[str]:
        """Run ids present on disk (unordered beyond filename sort)."""
        if not self._dir.is_dir():
            return []
        return sorted(p.stem for p in self._dir.glob("*.json"))

    def paused(self) -> list[dict[str, Any]]:
        """Every ``paused`` run on disk (full state dicts), newest-updated first —
        the operator's "Pending Gates" queue. Corrupt/absent files are skipped.
        Same-tick ``updated_at`` ties break on the write seq (newest write first)."""
        runs = [state for rid in self.list_runs() if (state := self.load(rid)) and state.get("status") == STATUS_PAUSED]
        runs.sort(key=lambda s: (s.get("updated_at") or "", s.get("seq", 0)), reverse=True)
        return runs

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        """Run summaries (every status), newest-updated first — the Studio's history
        list. Summaries only: outputs stay behind ``load(run_id)``. Same-tick
        ``updated_at`` ties break on the write seq (newest write first)."""
        runs = [state for rid in self.list_runs() if (state := self.load(rid))]
        runs.sort(key=lambda s: (s.get("updated_at") or "", s.get("seq", 0)), reverse=True)
        out = []
        for s in runs[: max(0, limit)]:
            meta = s.get("step_meta") or {}
            out.append(
                {
                    "run_id": s.get("run_id"),
                    "recipe_name": s.get("recipe_name"),
                    "status": s.get("status"),
                    "pending_step": s.get("pending_step"),
                    "created_at": s.get("created_at"),
                    "updated_at": s.get("updated_at"),
                    "steps_total": len(s.get("steps") or []) or len(s.get("step_outputs") or {}),
                    "steps_done": sum(1 for m in meta.values() if m.get("status") == STATUS_DONE)
                    or len(s.get("step_outputs") or {}),
                    "failed": list(s.get("failed") or []),
                }
            )
        return out

    def prune(self, keep: int = 200, *, stale_running_s: float = STALE_RUNNING_S) -> int:
        """Delete the oldest TERMINAL runs beyond ``keep`` (paused/running records are
        never pruned — they're resumable state, not history). Returns the count removed.
        Called on each run start so ``.runs/`` stops growing unboundedly.

        A ``running`` record not written for ``stale_running_s`` was cut off by a dead
        process and will never be resumed, so it is first rewritten as ``failed`` with an
        interrupted marker and then counts as terminal (#5411). ``paused`` records wait on
        an operator and are left alone at any age, as is a ``running`` record written
        within the threshold. Never raises: an unreadable or unwritable record is skipped."""
        if keep <= 0:
            return 0
        now = datetime.now(timezone.utc)
        terminal = []
        for rid in self.list_runs():
            state = self.load(rid)
            if state is None:
                log.warning("[workflows] prune skipped unreadable run record %s", rid)
                continue
            try:
                if self._is_stale_running(rid, state, now, stale_running_s) and not self._mark_interrupted(rid, state):
                    continue
                if state.get("status") in TERMINAL:
                    terminal.append((state.get("updated_at") or "", rid))
            except Exception as exc:  # noqa: BLE001 — a malformed record must not fail a run start
                log.warning("[workflows] prune skipped run record %s: %s", rid, exc)
        if len(terminal) <= keep:
            return 0
        terminal.sort()  # oldest first
        removed = 0
        for _, rid in terminal[: len(terminal) - keep]:
            try:
                self.path(rid).unlink()
                removed += 1
            except OSError:
                pass
        return removed

    def _is_stale_running(self, rid: str, state: dict, now: datetime, stale_running_s: float) -> bool:
        if state.get("status") != STATUS_RUNNING or rid == self.run_id:
            return False
        age = _age_seconds(state, now)
        return age is not None and age > stale_running_s

    def _mark_interrupted(self, rid: str, state: dict) -> bool:
        """Rewrite a stale ``running`` record as failed-because-interrupted; steps still
        marked in flight end with it, as in ``finish()``. False if the write failed (the
        record on disk is then still ``running`` and is retried on the next prune)."""
        stamp = _now()
        state["status"] = STATUS_FAILED
        state["interrupted"] = True
        state["error"] = INTERRUPTED_ERROR
        state["pending_step"] = None
        for meta in (state.get("step_meta") or {}).values():
            if isinstance(meta, dict) and meta.get("status") == STATUS_RUNNING:
                meta["status"] = STATUS_FAILED
                meta["finished_at"] = stamp
        state["updated_at"] = stamp
        return self._persist(rid, state)

    def _write(self) -> None:
        self._persist(self._state["run_id"], self._state)

    def _persist(self, run_id: str, state: dict[str, Any]) -> bool:
        state["seq"] = _next_seq()
        try:
            atomic_write(self.path(run_id), json.dumps(state, ensure_ascii=False, indent=2))
        except OSError as exc:
            log.warning("[workflows] run-state write failed for %s: %s", run_id, exc)
            return False
        return True
