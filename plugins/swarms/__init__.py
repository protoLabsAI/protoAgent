"""One execution service for plugin tasks, operator chat and the console."""

import asyncio
import mimetypes
import re
from contextlib import contextmanager
from pathlib import Path
from weakref import WeakValueDictionary
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response
from langchain_core.tools import tool
from langgraph.prebuilt import InjectedState
from pydantic import Field, StringConstraints

from graph import sdk
from graph.subagents.config import SubagentConfig
from tools import project_files
from tools.session import _origin_session_from as origin_session_from

from .engine import ConfirmRepeat, Conflict, Swarms
from .plan import CONTEXT_LIMIT, Contract, PLANNER, REPAIR, REVIEWER, WORKER, Change, Request, error_message, payload


# A previewed app is model-written code. The sandbox gives it an opaque origin: no console
# storage, no cookies and no readable responses from this server. Like any website it may load
# public resources. WebKit never matches 'self' in a sandbox, so its own files need the schemes.
APP_HEADERS = {
    "Content-Security-Policy": "sandbox allow-scripts allow-forms allow-modals allow-downloads allow-pointer-lock allow-popups; "
                               "default-src http: https: data: blob: 'unsafe-inline' 'unsafe-eval'; object-src 'none'; frame-ancestors 'self'",
    "Access-Control-Allow-Origin": "*", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
}
STORAGE = "__preview-storage.js"


def _access(state):
    # Scheduled, waiting, watch and connected-agent turns manage swarms like any other turn.
    # Records persist, so incognito chats cannot.
    return isinstance(state, dict) and not state.get("subagent_fence") and not state.get("incognito")


def _with_storage(html, name):
    """Load the in-memory storage before the page's own scripts."""
    tag = f'<script src="{"../" * name.count("/")}{STORAGE}"></script>'
    for mark in (r"<head(\s[^>]*)?>", r"<html(\s[^>]*)?>", r"<!doctype[^>]*>"):
        if found := re.search(mark, html, re.IGNORECASE):
            return html[:found.end()] + tag + html[found.end():]
    return tag + html


def _ask_to_test(service, project, command, state) -> tuple[str, str]:
    """(the command this run may use, what to tell the agent). Asks the operator about a command they have not approved.
    Nothing here has side effects before the question: an answered card runs the tool again from the top."""
    from graph.middleware.request_context import caller_may_approve
    from langgraph.types import interrupt
    from tools.fs_tools import _approved, _bypass_requested

    known, config = service.tests_for(project), sdk.config()
    wanted = command or known["command"]
    if command == "off" or not project or not (wanted or known["allowed"]):
        return "", ""
    if not known["allowed"]:
        return "", "Tests will not run: running commands is turned off for this agent."
    if not wanted:
        return "", "No test command was found for this project. Pass tests if it has one."
    if known["approved"] and wanted == known["command"]:
        return wanted, f"The project's tests will run on a copy: {wanted}"
    if not getattr(config, "filesystem_run_requires_approval", True) or (
            getattr(config, "filesystem_bypass_allowed", True) and _bypass_requested()):
        return wanted, f"The project's tests will run on a copy: {wanted}"
    if state.get("operator_chat_turn") is not True or not caller_may_approve():
        return "", f"Tests will not run: the operator has not approved {wanted!r} for this project. They can do that in a chat or in Swarms."
    if _approved(interrupt({
        "kind": "approval", "title": "Run this project's tests in swarms?", "project": project,
        "description": f"Swarms run this command on a temporary copy of {project}, with the files they wrote. Your yes also covers "
                       "later swarms in this project. It runs code the workers wrote as your user, and it is not a sealed sandbox.",
        "detail": wanted,
        "session_allow": False,  # a yes is already remembered, and must not turn off approval for the rest of the chat
    })):
        service.approve_tests(project, wanted)
        return wanted, f"The project's tests will run on a copy: {wanted}"
    return "", "The operator chose not to run the tests. Do not ask again."


def _tools(service):
    denied = "Swarm records are persistent. Use a regular chat."

    @tool
    async def swarm_start(goal: str, lead_model: str = "", worker_model: str = "",
                          concurrency: int = 3, budget: int = 24, peer_checks: bool = False,
                          project: str = "", context: list[str] | None = None, versions: int = 1, tests: str = "", *,
                          state: Annotated[Any, InjectedState] = None) -> str:
        """Start a standalone swarm when the operator or a scheduled job asks for one. For work owned by a Project Manager,
        use the board task assigned to "swarm". It suits any work that splits into parts: writing, comparing options,
        exploring ideas, analysing given material, planning or building. Workers draft answers or new text files, then a
        reviewer checks the whole. They can search the web and read pages, and nothing else: put what only you can see, such as this chat, in goal. Model names are optional qualified chat models.
        To change an existing project, pass project and in context the files or folders workers must read
        (up to 96,000 characters). They get a copy and nothing else, so include every file they should change
        or match. Nothing reaches the project until swarm_save.
        With a project, its tests run on a copy before the review, and workers fix what they broke. tests is found for you.
        Pass it only to name another command, or "off" for work that tests can't judge, such as text.
        For alternatives to choose from, such as three takes on a page, set versions to 2-4. Enable peer_checks for one round of independent evidence checks.
        Returns at once. This chat is woken when the swarm finishes or needs a decision, so end your turn
        instead of waiting or polling. The operator can follow it and open the result in Swarms."""
        if not _access(state):
            return denied
        try:
            command, note = _ask_to_test(service, project, tests.strip(), state)
            run = await service.begin(
                Request(goal=goal, lead_model=lead_model, worker_model=worker_model, concurrency=concurrency, budget=budget,
                        peer_checks=peer_checks, project=project, context=context or [], versions=versions, tests=command),
                chat=origin_session_from(state), granted=True)
            return payload(**run.brief(), **({"tests": note} if note else {}))
        except ValueError as exc:
            return error_message(exc)

    @tool
    async def swarm_status(run_id: str = "", file: str = "", offset: int = 0, *,
                           state: Annotated[Any, InjectedState] = None) -> str:
        """Inspect a swarm, its revision, assignment IDs, failures, file names and final answer.
        Omit run_id to list recent swarms. Pass file to read one finished file, or an assignment ID to read
        its full answer, up to 20,000 characters from offset."""
        if not _access(state):
            return denied
        if not run_id:
            return payload(swarms=service.runs.briefs()[:20])
        if not (run := service.runs.get(run_id)):
            return "Unknown swarm"
        if file:
            finished = {k: work for k, row in run.rows.items() if (work := row.result or row.draft)}
            texts = {k: work.summary for k, work in finished.items()} | {n: t for work in finished.values() for n, t in work.files.items()}
            if file not in texts:
                return payload(error="Not finished or unknown", available=list(texts))
            offset = max(0, offset)
            return payload(file=file, total=len(texts[file]), offset=offset, text=texts[file][offset:offset + 20_000])
        return payload(**run.brief(), project=run.project, versions=run.versions,
                       saved=[{k: s[k] for k in ("project", "folder", "version", "revision")} for s in run.saves],
                       tests={k: r | {"output": r["output"][-2000:]} for k, r in run.checks.items()},
                       verdict=run.verdict, summary=run.summary, stopped=run.problem, failed_assignments=run.failed_assignments, assignments=[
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
        A task may set ask to one other task's ID, so its worker can ask that worker one question, or delegate to
        another configured agent such as "acp:reader", but not both in one swarm. Replacing a task keeps either unless you set it.
        Repeating a part that went to another agent needs the operator to confirm it in the Swarms view."""
        if not _access(state):
            return denied
        try:
            command = Change(revision=revision, action=action, target=target or None, prompt=prompt or None, task=task,
                             budget=budget or None)
            if command.task:
                row = service.runs[run_id].rows.get(command.target)
                for name in {"ask", "delegate"} - command.task.model_fields_set if row and action == "replace" else ():
                    setattr(command.task, name, getattr(row.spec, name))
            return payload(**service.change(run_id, command, chat=origin_session_from(state)).brief())
        except KeyError:
            return "Unknown swarm"
        except ConfirmRepeat as exc:
            return f"{exc}. Ask the operator to check what it did and confirm in the Swarms view."
        except ValueError as exc:
            return error_message(exc)

    @tool
    async def swarm_save(run_id: str, project: str = "", folder: str = "", version: str = "", *,
                         state: Annotated[Any, InjectedState] = None) -> str:
        """Put a finished swarm's files into a managed project, in place of writing them out yourself. Omit project to use
        the one the swarm was started from. folder is relative to the project. A swarm not started from a project gets
        its own new folder unless you name one, and "." means the project itself. The operator can undo it like any other
        edit of this turn. If the swarm made several versions, omit version to load them all as variations the operator
        can flip between, or pass one version's ID to save only that. Nothing is written if a file changed since the
        swarm read it. Then read both versions, merge them with edit_file and keep the operator's changes."""
        if not _access(state):
            return denied
        try:
            run = service.runs[run_id]
            target = project or run.project
            if not target:
                return payload(error="Name a project", projects=[p["name"] for p in project_files.projects(sdk.config()) if p["write"]])
            if not folder and target != run.project:
                folder = slug(run.title or run.goal)
            done = await service.save(run_id, run.revision, project=target, folder=folder, version=version, state=state,
                                      approve=project_files.approval_gate(target, sdk.config()))
            return payload(**done)
        except KeyError:
            return "Unknown swarm"
        except project_files.FilesChanged as exc:
            return payload(error=str(exc), changed=exc.paths, note="Nothing was written.")
        except ValueError as exc:
            return error_message(exc)

    return [swarm_start, swarm_status, swarm_change, swarm_save]


class Save(Contract):
    revision: int
    project: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    path: str = Field(default="", max_length=1000)  # a new project's folder
    folder: str = Field(default="", max_length=400)
    version: str = ""
    replace: bool = False


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:48].strip("-") or "swarm"


def public(run):
    """The record for the console. It names the project files a run read, without their contents."""
    return run.model_dump(mode="json", exclude={"base"}) | {"base": list(run.base)}


def _api(service):
    router = APIRouter()

    @contextmanager
    def errors():
        try:
            yield
        except KeyError:
            raise HTTPException(404, "Unknown swarm") from None
        except project_files.FilesChanged as exc:
            raise HTTPException(409, dict(message=str(exc), changed=exc.paths)) from exc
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
            if body.tests and body.project:
                known = await asyncio.to_thread(service.tests_for, body.project)
                if not known["allowed"]:
                    raise Conflict("Running commands is turned off for this agent, so the tests can't run")
                run = await service.begin(body, granted=True)
                service.approve_tests(body.project, run.tests)  # the operator typed or confirmed it in the form
                return public(run)
            return public(await service.begin(body))

    @router.get("/runs/{run_id}")
    async def read(run_id: str):
        with errors():
            run = service.runs[run_id]
            return public(run) | {"preview": f"app/{run.id}/{run.revision}/{service.preview_key(run.id)}/"}

    @router.post("/runs/{run_id}/change")
    async def change(run_id: str, body: Change):
        with errors():
            return public(service.change(run_id, body))

    @router.get("/projects")
    async def projects():
        config = sdk.config()
        def listed():
            return [p | {"tests": service.tests_for(p["name"], config)} for p in project_files.projects(config)]

        return {"projects": await asyncio.to_thread(listed), "root": project_files.suggested_root(config),
                "agents": service.agents()}

    @router.get("/projects/files")
    async def listing(project: str):
        with errors():
            return {"files": await asyncio.to_thread(project_files.list_files, project, limit=CONTEXT_LIMIT, config=sdk.config()),
                    "limit": CONTEXT_LIMIT}

    @router.post("/runs/{run_id}/save")
    async def save(run_id: str, body: Save):
        with errors():
            made = None
            if body.path:
                service.savable(run_id, body.revision, body.version)  # a refused save leaves no project behind
                made = await project_files.create_project(body.path, body.project, sdk.config())
            return await service.save(run_id, body.revision, project=body.project, folder=body.folder, version=body.version,
                                      replace=body.replace) | {"made": made}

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
    # The operator's own tool and web settings still decide whether these exist and what they may reach.
    # With all of them off, an empty list keeps the worker text-only instead of failing it.
    config = sdk.config()
    off = {*(getattr(config, "tools_disabled", None) or ()), *(getattr(config, "tools_hidden", None) or ())}
    web = [name for name in ("web_search", "fetch_url", "current_time") if name not in off]
    for role, prompt, description in (
        ("swarm-worker", WORKER, "Produce an assigned swarm deliverable."),
        ("swarm-planner", PLANNER, "Plan the assignments for one swarm."),
        ("swarm-repair", REPAIR, "Rewrite or split a swarm assignment that failed twice."),
        ("swarm-reviewer", REVIEWER, "Verify the combined swarm delivery."),
    ):
        registry.register_subagent(SubagentConfig(
            name=role, description=description, system_prompt=prompt, tools=web if role == "swarm-worker" else [], inherit_read_tools=False,
            max_turns=12 if role == "swarm-worker" else 2, lead_visible=False, allow_skill_emission=False,
        ))
    registry.register_tools(_tools(service))
    registry.register_work_provider("swarms", service.work, label="OPEN SWARMS")
    registry.register_router(_api(service), prefix="/api/plugins/swarms")
    public = APIRouter()

    @public.get("/view")
    async def view():
        return HTMLResponse(Path(__file__).with_name("view.html").read_text(encoding="utf-8"))

    @public.get("/highlight.js")
    async def highlighter():
        return FileResponse(Path(__file__).with_name("vendor") / "highlight.js", media_type="text/javascript")

    @public.get("/app/{run_id}/{revision}/{key}/{name:path}")
    async def app(run_id: str, revision: int, key: str, name: str):
        try:
            if name == STORAGE:
                service.page(run_id, revision, key, "")
                body = Path(__file__).with_name("vendor").joinpath("preview-storage.js").read_text(encoding="utf-8")
            else:
                body = service.page(run_id, revision, key, name)
        except KeyError:
            raise HTTPException(404, "Not found") from None
        kind = mimetypes.guess_type(name)[0] or "text/plain"
        if kind == "text/html":
            body = _with_storage(body, name)
        return Response(body, media_type=kind, headers=APP_HEADERS)

    registry.register_router(public)
