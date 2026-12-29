"""One execution service for plugin tasks, operator chat and the console."""

from contextlib import contextmanager
from pathlib import Path
from weakref import WeakValueDictionary
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, Response
from langchain_core.tools import tool
from langgraph.prebuilt import InjectedState

from graph import sdk
from graph.subagents.config import SubagentConfig

from .engine import ConfirmRepeat, Conflict, Swarms
from .plan import PLANNER, REPAIR, REVIEWER, WORKER, Change, Request, error_message, payload


def _access(state):
    return (isinstance(state, dict) and state.get("operator_chat_turn") is True
            and not state.get("subagent_fence") and not state.get("incognito"))


def _tools(service):
    denied = "Swarm records are persistent. Use a regular operator chat."

    @tool
    async def swarm_start(goal: str, lead_model: str = "", worker_model: str = "",
                          concurrency: int = 3, budget: int = 24, peer_checks: bool = False, *,
                          state: Annotated[Any, InjectedState] = None) -> str:
        """Start a standalone swarm on explicit request. For work owned by a Project Manager,
        use the board task assigned to "swarm". Workers draft answers or new text files,
        then a reviewer checks the whole. No repo access. Model names are optional qualified
        chat models. Enable peer_checks for one round of independent evidence checks.
        Return the ID immediately. Follow it in Swarms or use swarm_status later."""
        if not _access(state):
            return denied
        try:
            return payload(**service.create(Request(goal=goal, lead_model=lead_model, worker_model=worker_model,
                                                    concurrency=concurrency, budget=budget, peer_checks=peer_checks)).brief())
        except ValueError as exc:
            return error_message(exc)

    @tool
    async def swarm_status(run_id: str, *, state: Annotated[Any, InjectedState] = None) -> str:
        """Inspect a swarm, its revision, assignment IDs, failures and final answer."""
        if not _access(state):
            return denied
        if not (run := service.runs.get(run_id)):
            return "Unknown swarm"
        return payload(**run.brief(), summary=run.summary, failed_assignments=run.failed_assignments, assignments=[
            dict(id=k, prompt=row.spec.prompt[:500], needs=row.spec.needs, ask=row.spec.ask, delegate=row.spec.delegate,
                 files=row.spec.files,
                 state=row.state, error=row.error, check_note=row.check_note,
                 summary=row.result.summary[:500] if row.result else "")
            for k, row in run.rows.items()
        ])

    @tool
    async def swarm_change(run_id: str, revision: int, action: str, target: str = "", prompt: str = "",
                           task: dict | None = None, budget: int = 0, *, state: Annotated[Any, InjectedState] = None) -> str:
        """Change a swarm at the revision returned by swarm_status. Use add with task
        {id,prompt,needs:[],files:[]}, steer with target ID and prompt, replace with target ID
        and a full task of the same ID to change dependencies or checks, remove with target ID,
        review to recheck unchanged results, accept to keep a draft the reviewer sent back, or cancel for the whole swarm.
        Use retry with an optional target after a temporary failure. For any other failure put what to change in prompt.
        If it ran out of attempts, use extend with budget, the new total up to 64. Ask the operator before raising it.
        Steering reruns affected tasks. A swarm repairs rejected work itself before it stops.
        Replacing a task preserves its room permission. Only the operator can change it.
        For runs with external delegates, use chat to cancel and the Swarms view for edits or retries."""
        if not _access(state):
            return denied
        try:
            command = Change(revision=revision, action=action, target=target or None, prompt=prompt or None, task=task,
                             budget=budget or None)
            if command.task:
                row = service.runs[run_id].rows.get(command.target)
                allowed = row.spec.ask if row and command.action == "replace" else None
                if "ask" in command.task.model_fields_set and command.task.ask != allowed:
                    return "Authorize worker communication in the Swarms view."
                command.task.ask = allowed
            if command.action != "cancel" and (
                (command.task and command.task.delegate) or any(row.spec.delegate for row in service.runs[run_id].rows.values())
            ):
                return "Manage delegates in the Swarms view."
            return payload(**service.change(run_id, command).brief())
        except KeyError:
            return "Unknown swarm"
        except ValueError as exc:
            return error_message(exc)

    return [swarm_start, swarm_status, swarm_change]


def _api(service):
    router = APIRouter()

    @contextmanager
    def errors():
        try:
            yield
        except KeyError:
            raise HTTPException(404, "Unknown swarm") from None
        except ConfirmRepeat as exc:
            raise HTTPException(409, dict(message=str(exc), attempts=exc.attempts)) from exc
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, error_message(exc)) from exc

    @router.get("/runs")
    async def runs():
        return {"runs": service.runs.briefs()}

    @router.post("/runs", status_code=202)
    async def start(body: Request):
        with errors():
            return service.create(body)

    @router.get("/runs/{run_id}")
    async def read(run_id: str):
        with errors():
            return service.runs[run_id]

    @router.post("/runs/{run_id}/change")
    async def change(run_id: str, body: Change):
        with errors():
            return service.change(run_id, body)

    @router.post("/runs/{run_id}/artifact")
    async def publish(run_id: str, revision: int):
        with errors():
            return await service.publish(run_id, revision)

    @router.get("/runs/{run_id}/files")
    async def download(run_id: str, revision: int | None = None, unreviewed: bool = False):
        with errors():
            data = service.archive(run_id, revision, unreviewed=unreviewed)
        return Response(data, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{run_id}.zip"'})

    return router


# Settings reloads reuse the plugin module. The host keeps surfaces with
# identical stop handlers alive, so every new route must bind that same owner.
_instances = WeakValueDictionary()


def register(registry):
    root = sdk.plugin_store(plugin_id=registry.plugin_id)
    service = _instances.get(root)
    if service is None or not service.online:
        service = _instances[root] = Swarms(root, registry.live_config)
    else:
        service.config = registry.live_config
    registry.register_service("execute", service.execute, description="Run a swarm for one task and await its reviewed delivery.")
    registry.register_service("topology", service.topology, description="Inspect swarm dependencies and attempt IDs.")
    registry.register_surface(service.start, stop=service.stop, name="swarms")
    for role, prompt, description in (
        ("swarm-worker", WORKER, "Produce an assigned swarm deliverable."),
        ("swarm-planner", PLANNER, "Plan the assignments for one swarm."),
        ("swarm-repair", REPAIR, "Rewrite or split a swarm assignment that failed twice."),
        ("swarm-reviewer", REVIEWER, "Verify the combined swarm delivery."),
    ):
        registry.register_subagent(SubagentConfig(
            name=role, description=description, system_prompt=prompt, tools=[], inherit_read_tools=False,
            max_turns=2, lead_visible=False, allow_skill_emission=False,
        ))
    registry.register_tools(_tools(service))
    registry.register_work_provider("swarms", service.work, label="OPEN SWARMS")
    registry.register_router(_api(service), prefix="/api/plugins/swarms")
    public = APIRouter()

    @public.get("/view")
    async def view():
        return HTMLResponse(Path(__file__).with_name("view.html").read_text(encoding="utf-8"))

    registry.register_router(public)
