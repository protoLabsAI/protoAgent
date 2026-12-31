"""Observable Swarms behavior with the model boundary replaced."""

import asyncio
import io
import json
import sys
import threading
import traceback
import zipfile
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from background import BackgroundManager, BackgroundStore
from graph import sdk
from graph.plugins.registry import PluginRegistry
from plugins import swarms
from plugins.swarms.plan import Delivery, decode

# Checkpoints and artifact saves exercise the real filesystem across restarts.
pytestmark = pytest.mark.platform_sensitive
RUNS = "/api/plugins/swarms/runs"


def task(name, **kwargs):
    return dict(id=name, prompt="Create " + name, **kwargs)


@pytest.fixture
async def swarm(tmp_path, monkeypatch):
    h = SimpleNamespace(calls=[], accepted=True, plan=[task("one"), task("two")])

    async def worker(name, prompt, **kwargs):
        # The host wraps every role's reply, so every role's parser must accept it.
        return f"[{name} completed: item]\n\n" + await reply(name, prompt)

    async def reply(name, prompt):
        data = json.loads(prompt)
        if name == "swarm-planner":
            return json.dumps(dict(tasks=h.plan))
        if name == "swarm-reviewer":
            h.review = data
            if getattr(h, "bad_review", False) and "validation_error" not in data:
                return "malformed"
            return json.dumps(dict(accepted=h.accepted, summary="Reviewed", failed_assignments=[] if h.accepted else getattr(h, "failed", [])))
        if name == "swarm-repair":
            h.repairs.append(data)
            return json.dumps(h.fix(data))
        h.calls.append(data)
        if "room" in data:
            return json.dumps(await h.room(data))
        result = await h.check(data) if "peer_findings" in data else await h.respond(data["assignment"])
        return json.dumps(result)

    async def respond(item):
        return {"summary": item["prompt"], "files": {p: item["prompt"] for p in item["files"]}}

    def fix(data):
        spec = data["assignment"]
        return dict(note="Narrowed the scope.", parts=[dict(prompt="Smaller: " + spec["prompt"], files=spec["files"])])

    h.respond, h.fix, h.repairs = respond, fix, []
    monkeypatch.setattr(sdk, "plugin_store", lambda **_: tmp_path)
    monkeypatch.setattr(sdk, "run_subagent", worker)
    h.manager = BackgroundManager(agent_name="test", invoke_url="http://localhost:0",
                                  store=BackgroundStore(str(tmp_path / "jobs.db")), max_concurrency=2)
    monkeypatch.setattr(sdk.STATE, "background_mgr", h.manager)

    async def boot():
        reg = PluginRegistry("swarms", tmp_path)
        h.config = reg.config
        swarms.register(reg)
        h.execute = reg.services["swarms.execute"]
        h.topology = reg.services["swarms.topology"]
        h.work = reg.work_providers["swarms:swarms"]
        app = FastAPI()
        for route in reg.routers:
            app.include_router(**route)
        h.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        h.tools = {t.name: t for t in reg.tools}
        await reg.surfaces[0]["start"]()
        h.stop = reg.surfaces[0]["stop"]
        h.surface = reg.surfaces[0]
        h.reload = boot

    async def restart():
        await h.stop()
        await h.client.aclose()
        await boot()

    async def start(**body):
        res = await h.client.post(RUNS, json={"goal": "Demo", **body})
        h.url = RUNS + "/" + res.raise_for_status().json()["id"]

    async def wait(state):
        try:
            async with asyncio.timeout(30):  # only a hang gets here, also on a slow Windows runner
                while (run := (await h.client.get(h.url)).json())["state"] != state:
                    await asyncio.sleep(0)
                return run
        except TimeoutError:
            # Seen only in CI, now and then: a step that never comes back. Show what everything waits on.
            stacks = io.StringIO()
            for job in asyncio.all_tasks():
                job.print_stack(file=stacks)
            for frame in sys._current_frames().values():
                stacks.write("\nThread:\n" + "".join(traceback.format_stack(frame)))
            print(stacks.getvalue())
            pytest.fail(f"Still {run['state']}, not {state}: {run['problem']} {run['events'][-4:]}")

    async def change(action, revision=1, **kw):
        return await h.client.post(h.url + "/change", json=dict(action=action, revision=revision, **kw))

    h.restart, h.start, h.wait, h.change = restart, start, wait, change
    await boot()
    try:
        yield h
    finally:
        await h.stop()
        await h.client.aclose()


async def test_parent_owns_one_delivery_and_steering_is_live_only(swarm):
    h = swarm
    owner = "project_board:bd-42"
    started = asyncio.Event()
    work = h.respond

    async def respond(item):
        if "hat" not in item["prompt"]:
            started.set()
            await asyncio.Event().wait()
        return await work(item)

    h.respond = respond
    delivery = asyncio.create_task(h.execute(
        "Kit", owner=owner, tasks=[task("kit", files=["kit.md"])], review_instructions="Report ledger"
    ))
    await asyncio.wait_for(started.wait(), 2)
    assert not (await h.execute("Kit", owner=owner))["ok"]
    [run] = (await h.client.get(RUNS)).json()["runs"]
    assert run["owner"] == owner and not h.work()
    h.url = RUNS + "/" + run["id"]
    assert (await h.change("steer", target="kit", prompt="Add a hat")).is_success
    result = await asyncio.wait_for(delivery, 2)
    assert result == dict(ok=True, id=run["id"], revision=2, summary="Reviewed", files=["kit.md"],
                          file_contents={"kit.md": "Create kit\nOperator update: Add a hat"})
    assert h.review["review_instructions"] == "Report ledger"
    assert "Report ledger" not in json.dumps(h.calls)
    await h.restart()
    assert (await h.change("retry", 2, target="kit")).status_code == 409
    assert (await h.client.get(h.url + "/files")).is_success


async def test_parent_cancel_and_failures_return_control_without_detached_retries(swarm):
    h = swarm
    owner = "example:42"
    started = asyncio.Event()

    async def wait(item):
        started.set()
        await asyncio.Event().wait()

    work, h.respond = h.respond, wait
    delivery = asyncio.create_task(h.execute("Kit", owner=owner))
    await asyncio.wait_for(started.wait(), 2)
    delivery.cancel()
    with pytest.raises(asyncio.CancelledError):
        await delivery
    await h.restart()
    [run] = (await h.client.get(RUNS)).json()["runs"]
    assert run["state"] == "cancelled"
    attempts = h.topology(run["id"])["attempts"]
    assert {a["state"] for a in attempts if a["phase"] == "draft"} == {"cancelled"}
    h.respond = work
    failure = await h.execute("Kit", owner=owner, tasks=[task("kit", requires=["missing"])])
    assert not failure["ok"] and "Missing required text" in failure["error"]
    assert not h.work()


async def test_ready_work_advances_independently_and_live_edits_survive_restart(swarm):
    h = swarm
    slow, ready = asyncio.Event(), asyncio.Event()
    work = h.respond

    async def respond(item):
        if item["id"] == "slow":
            slow.set()
            await asyncio.Event().wait()
        if item["id"] == "search":
            ready.set()
        return await work(item)

    h.respond = respond
    h.plan = [task("slow"), task("data"), task("search", needs=["data"])]
    await h.start(concurrency=2)
    await asyncio.wait_for(asyncio.gather(slow.wait(), ready.wait()), 2)
    assert h.calls[-1]["prerequisites"]["data"]["summary"] == "Create data"
    assert (await h.change("add", task=task("icon", files=["art/icon.svg"]))).is_success
    assert (await h.change("cancel")).status_code == 409  # stale page
    h.respond = work
    await h.restart()
    run = await h.wait("done")
    assert run["rows"]["slow"]["attempt"] == 2
    history = h.topology(run["id"])["attempts"]
    assert [a["state"] for a in history if a["target"] == "slow"] == ["interrupted", "finished"]
    assert run["rows"]["search"]["attempt"] == 1
    attempts = {k: row["attempt"] for k, row in run["rows"].items()}
    with zipfile.ZipFile(io.BytesIO((await h.client.get(h.url + "/files")).content)) as archive:
        assert archive.read("art/icon.svg") == b"Create icon"
    assert (await h.change("steer", 2, target="data", prompt="Use dark mode")).is_success
    run = await h.wait("done")
    assert {k for k, row in run["rows"].items() if row["attempt"] != attempts[k]} == {"search", "data"}
    assert h.calls[-2]["previous"]["summary"] == "Create data"
    assert "dark mode" in h.calls[-1]["prerequisites"]["data"]["summary"]


async def test_revoked_worker_cannot_overwrite_replacement(swarm):
    h = swarm
    entered, late = asyncio.Event(), asyncio.Event()

    async def respond(item):
        if "new" in item["prompt"]:
            return {"summary": "new"}
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await late.wait()
            return {"summary": "obsolete"}

    h.respond = respond
    await h.start(tasks=[task("first")])
    await asyncio.wait_for(entered.wait(), 2)
    assert (await h.change("steer", target="first", prompt="new")).is_success
    await h.wait("done")
    late.set()
    await asyncio.sleep(0)
    run = await h.wait("done")
    assert run["rows"]["first"]["result"]["summary"] == "new"
    old, new, _ = h.topology(run["id"])["attempts"]
    assert (old["state"], new["state"]) == ("superseded", "finished")
    assert old["task_id"] != new["task_id"]


async def test_required_check_blocks_only_dependents_and_rejected_review_blocks_download(swarm):
    h = swarm
    await h.start(tasks=[task("a", requires=["must"]), task("b", needs=["a"]), task("c")])
    blocked = await h.wait("blocked")
    rows = blocked["rows"]
    assert [rows[k]["state"] for k in "abc"] == ["failed", "pending", "done"]
    # One draft, one correction, the lead's rewrite and its correction. Then it needs a person.
    assert blocked["problem"]["kind"] == "direction" and blocked["problem"]["parts"] == ["a"]
    assert (rows["a"]["attempt"], rows["c"]["attempt"], len(h.repairs)) == (4, 1, 1)
    h.accepted, h.failed = False, ["a"]
    assert (await h.change("steer", target="a", prompt="must")).is_success
    blocked = await h.wait("blocked")
    assert blocked["summary"] == "Reviewed" and blocked["problem"]["kind"] == "direction"
    # The rejection was already sent back once. Repeating it unchanged is refused.
    assert [blocked["rows"][k]["attempt"] for k in "abc"] == [6, 2, 1]
    assert "Add a note" in (await h.change("retry", 2)).json()["detail"]
    assert (await h.client.get(h.url + "/files")).status_code == 409
    h.accepted = True
    assert (await h.change("retry", 2, prompt="Shorter")).is_success
    done = await h.wait("done")
    assert "Operator update: Shorter" in done["rows"]["a"]["spec"]["prompt"]
    assert [done["rows"][k]["attempt"] for k in "abc"] == [7, 3, 1]
    assert h.calls[-2]["feedback"] == "Reviewed"


@pytest.mark.parametrize("tasks", [
    [task("a", ask="b"), task("b", ask="a")],
    [task("a", ask="b", needs=["b"]), task("b")],
    [task("a", needs=["missing"])], [task("a"), task("a")],
    [task("a", needs=["b"]), task("b", needs=["a"])],
    [task("a", files=["../x"])], [task("a", files=["a", "A/test.md"])],
    [task("a", files=["one"]), task("b", files=["ONE"])],
])
async def test_reject_unrunnable_or_unsafe_plan(swarm, tasks):
    res = await swarm.client.post(RUNS, json=dict(goal="Demo", tasks=tasks))
    assert res.status_code == 422
    assert (await swarm.client.get(RUNS)).json()["runs"] == []


async def test_budget_survives_retry_and_cancel_is_terminal(swarm):
    h = swarm
    h.accepted = False
    await h.start(tasks=[task("one")], budget=3)
    await h.wait("blocked")
    assert (await h.change("retry")).status_code == 409
    assert (await h.change("review")).is_success
    assert (await h.wait("blocked"))["used"] == 3
    assert len(h.calls) == 1
    assert (await h.change("retry", 2)).status_code == 409
    assert (await h.change("cancel", 2)).is_success
    await h.restart()
    assert (await h.wait("cancelled"))["used"] == 3


async def test_incognito_and_delegated_turns_cannot_spawn_through_chat(swarm):
    start = swarm.tools["swarm_start"]
    for state in [None, {"operator_chat_turn": True, "incognito": True},
                  {"operator_chat_turn": True, "subagent_fence": "child"}]:
        assert "regular chat" in await start.ainvoke({"goal": "g", "state": state})
    assert (await swarm.client.get(RUNS)).json()["runs"] == []
    result = await start.ainvoke({"goal": "g", "state": {"operator_chat_turn": True}})
    assert json.loads(result)["state"] == "planning"


async def test_editing_contract_validates_before_replacing_accepted_results(swarm):
    h = swarm
    await h.start(tasks=[task("doc"), task("page", needs=["doc"])], budget=5)
    await h.wait("done")
    cyclic = await h.change("replace", target="doc", task=task("doc", needs=["page"]))
    assert cyclic.status_code == 422
    assert (await h.change("retry", target="doc")).status_code == 409
    assert (await h.wait("done"))["revision"] == 1
    changed = await h.change("replace", target="page", task=task("page", files=["page.md"]))
    assert changed.is_success
    assert (await h.wait("done"))["rows"]["page"]["result"]["files"] == {"page.md": "Create page"}


async def test_independent_drafts_then_one_evidence_check_before_downstream(swarm):
    h = swarm
    finding = {"claim": "Total 7", "evidence": "Counting 3 red plus 4 blue gives 7."}

    async def draft(item):
        if item["id"] == "count":
            return {"summary": "Unshared draft", "finding": finding}
        return {"summary": "Six" if item["id"] == "audit" else "Combined"}

    async def check(data):
        assert data["peer_findings"] == {"count": finding}
        assert "Unshared draft" not in json.dumps(data)
        assert data["previous"]["summary"] == "Six"
        return {"summary": "Seven", "check_note": "Counted back from 7 minus 4."}

    h.respond, h.check = draft, check
    tasks = [task("count"), task("audit"), task("combine", needs=["audit"])]
    assert (await h.client.post(RUNS, json=dict(goal="Count", peer_checks=True, tasks=tasks, budget=5))).status_code == 422
    await h.start(tasks=tasks, peer_checks=True, concurrency=1, budget=6)
    run = await h.wait("done")
    assert run["used"] == 5
    assert [x["assignment"]["id"] for x in h.calls] == ["count", "audit", "audit", "combine"]
    assert h.calls[-1]["prerequisites"]["audit"]["summary"] == "Seven"
    assert run["rows"]["audit"]["check_note"] == "Counted back from 7 minus 4."


async def test_steered_evidence_replaces_live_check_and_survives_restart(swarm):
    h = swarm
    checking = asyncio.Event()

    async def draft(item):
        if item["id"] == "fact":
            return {"summary": "A", "finding": {"claim": item["prompt"], "evidence": "Input"}}
        return {"summary": "B"}

    async def check(data):
        checking.set()
        if "revised" not in data["peer_findings"]["fact"]["claim"]:
            await asyncio.Event().wait()
        return {"summary": "Updated", "check_note": "Rechecked revised input."}

    h.respond, h.check = draft, check
    await h.start(tasks=[task("fact"), task("reader")], peer_checks=True)
    await asyncio.wait_for(checking.wait(), 2)
    await h.restart()
    assert (await h.change("steer", target="fact", prompt="revised")).is_success
    run = await h.wait("done")
    assert run["rows"]["reader"]["result"]["summary"] == "Updated"
    assert sum(x["assignment"]["id"] == "reader" and "peer_findings" not in x for x in h.calls) == 1


async def test_silent_peers_do_not_spend_a_check_or_start_chat_jobs(swarm):
    await swarm.start(peer_checks=True)
    run = await swarm.wait("done")
    assert run["used"] == 4
    assert not swarm.manager.store.list()


async def test_topology_is_private_and_joins_only_the_selected_run(swarm):
    h = swarm
    await h.start(tasks=[task("first")])
    first = await h.wait("done")
    await h.start(tasks=[task("second"), task("third", needs=["second"])])
    run = await h.wait("done")
    chart = h.topology(run["id"])
    assert set(chart.pop("runs")) == {first["id"], run["id"]}
    assert chart["tasks"]["third"]["needs"] == ["second"]
    assert [e["target"] for e in chart["attempts"]] == ["second", "third", "@review"]
    assert len({e["task_id"] for e in chart["attempts"]}) == 3
    assert first["id"] not in str(chart) and "Create second" not in str(chart)


async def test_one_addressed_exchange_is_bounded_and_revised_with_its_source(swarm):
    h = swarm

    async def draft(item):
        if item["id"] == "writer":
            return dict(summary="Private draft", question="@source How many seats?")
        return dict(summary=item["prompt"])

    async def room(data):
        if "answer" in data["output_template"]:
            assert data["room"] == [["writer", "How many seats?"]]
            assert "Private draft" not in str(data)
            return dict(answer="25")
        assert data["room"] == [["source", "25"]]
        return dict(summary="25 seats")

    h.respond, h.room = draft, room
    await h.start(tasks=[task("writer", ask="source"), task("source")], budget=10)
    run = await h.wait("done")
    assert run["used"] == 5 and run["rows"]["writer"]["result"]["summary"] == "25 seats"
    assert (await h.change("steer", target="source", prompt="Check again")).is_success
    assert (await h.change("steer", target="source", prompt="Repeat")).status_code == 409
    revised = await h.wait("done")
    assert revised["used"] == 10
    assert revised["rows"]["writer"]["message_id"] != run["rows"]["writer"]["message_id"]
    await h.restart()
    assert (await h.wait("done"))["used"] == 10


async def test_chat_can_let_workers_ask_and_a_replacement_keeps_it(swarm):
    h = swarm
    tasks = [task("writer", ask="source"), task("source")]
    conflict = await h.client.post(RUNS, json=dict(goal="test", tasks=tasks, peer_checks=True))
    assert conflict.status_code == 422
    await h.start(tasks=tasks)
    run = await h.wait("done")
    context = dict(run_id=run["id"], state={"operator_chat_turn": True})
    change = h.tools["swarm_change"]
    edit = dict(**context, revision=1, action="replace")
    circle = await change.ainvoke(dict(**edit, target="source", task=task("source", ask="writer")))
    assert "Cyclic" in circle
    reply = await change.ainvoke(dict(**edit, target="writer", task=task("writer")))
    assert json.loads(reply)["revision"] == 2
    status = lambda: h.tools["swarm_status"].ainvoke(context)  # noqa: E731
    assert json.loads(await status())["assignments"][0]["ask"] == "source"
    await h.wait("done")
    edit["revision"] = 2
    assert json.loads(await change.ainvoke(dict(**edit, target="writer", task=task("writer", ask=None))))["revision"] == 3
    assert json.loads(await status())["assignments"][0]["ask"] is None


async def test_oversized_room_message_is_blocked_before_forwarding(swarm, monkeypatch):
    async def draft(item):
        return dict(summary="draft", **({"question": "@b long question"} if item["ask"] else {}))

    monkeypatch.setattr(sdk, "config", lambda: SimpleNamespace(room_catchup_max_chars=4))
    swarm.respond = draft
    await swarm.start(tasks=[task("a", ask="b"), task("b")])
    assert "catch-up limit" in (await swarm.wait("blocked"))["summary"]
    assert len(swarm.calls) == 2


async def test_the_lead_can_plan_a_question_and_a_stray_one_is_dropped(swarm):
    h = swarm
    h.plan = [task("first", ask="second"), task("second"), task("third")]
    asked = []

    async def draft(item):
        return dict(summary="draft", **({"question": h.question} if item["ask"] else {}))

    async def room(data):
        asked.append(data["room"])
        return dict(answer="42") if "answer" in data["output_template"] else dict(summary="final")

    h.respond, h.room = draft, room
    for question, heard in {"@second how many?": 2, "how many?": 2, "@third hello": 0, "@nobody hello": 0}.items():
        h.question = question
        asked.clear()
        await h.start()
        run = await h.wait("done")
        assert len(asked) == heard, question
        assert run["rows"]["first"]["question"] == ("how many?" if heard else "")


async def test_questions_give_way_when_attempts_are_short(swarm):
    h = swarm
    h.plan = [task("first", ask="second"), task("second")]
    await h.start(budget=4)
    run = await h.wait("done")
    assert run["used"] == 4 and run["rows"]["first"]["spec"]["ask"] is None


async def test_every_configured_agent_can_help_unless_the_list_is_narrowed(swarm, monkeypatch):
    h = swarm
    sent = []

    async def send(target, prompt, **kwargs):
        sent.append(target)
        return '{"summary":"Checked by hand"}'

    roster = [dict(name="reader", type="acp", description="Reads the repo"), dict(name="desk", type="a2a", description=""),
              dict(name="chat", type="openai", description="Not an agent")]
    monkeypatch.setattr(sdk, "service", {"delegates.assignment": send, "delegates.roster": lambda: roster}.get)
    places = lambda: h.client.get("/api/plugins/swarms/projects")  # noqa: E731
    assert [a["id"] for a in (await places()).json()["agents"]] == ["acp:reader", "a2a:desk"]
    h.plan = [task("look", delegate="acp:reader"), task("write", needs=["look"])]
    await h.start()
    run = await h.wait("done")
    assert sent == ["acp:reader"] and run["rows"]["look"]["result"]["summary"] == "Checked by hand"
    # A task that belongs to a board card stays with its own workers.
    assert not (await h.execute("kit", owner="board:1"))["ok"] and sent == ["acp:reader"]
    h.config["allowed_delegates"] = ["a2a:desk"]
    assert [a["id"] for a in (await places()).json()["agents"]] == ["a2a:desk"]
    await h.start()
    assert "acp:reader is not available" in (await h.wait("blocked"))["summary"]
    assert (await h.client.post(RUNS, json=dict(goal="g", tasks=h.plan))).status_code == 409


async def test_prose_export_refusals_and_edit_lock(swarm, monkeypatch):
    h = swarm
    await h.start(tasks=[task("a")])
    await h.wait("done")
    url = h.url + "/artifact?revision=1"
    services = {}
    monkeypatch.setattr(sdk, "service", services.get)
    assert (await h.client.post(url)).status_code == 409
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()

    def save(path, **options):
        with zipfile.ZipFile(path) as bundle:
            assert bundle.read("answer.md") == b"Reviewed"
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(4)
        return dict(ok=False, message="Blob limit exceeded")

    services["artifact.save_file"] = save
    pending = asyncio.create_task(h.client.post(url))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert (await h.change("steer", target="a", prompt="Change")).status_code == 409
    finally:
        release.set()
    response = await pending
    assert response.status_code == 409 and response.json()["detail"] == "Blob limit exceeded"
    assert (await h.wait("done"))["artifacts"] == {}


async def test_artifact_versions_are_explicit_and_revision_bound(swarm, monkeypatch):
    h = swarm
    await h.start(tasks=[task("a", files=["a.md"])])
    await h.wait("done")
    saved = []

    def save(path, **options):
        with zipfile.ZipFile(path) as bundle:
            saved.append((options["artifact_id"], bundle.read("a.md")))
        assert options["create_if_missing"]
        return dict(ok=True, id="pack", version=len(saved))

    monkeypatch.setattr(sdk, "service", {"artifact.save_file": save}.get)
    publish = h.url + "/artifact?revision="
    await asyncio.gather(*(h.client.post(publish + "1") for _ in range(2)))
    assert saved == [("", b"Create a")]
    await h.change("steer", target="a", prompt="Revise")
    await h.wait("done")
    assert (await h.client.post(publish + "1")).status_code == 409
    assert (await h.client.get(h.url + "/files?revision=1")).status_code == 409
    assert (await h.client.post(publish + "2")).json() == {"id": "pack", "version": 2}
    assert saved[-1][0] == "pack" and b"Revise" in saved[-1][1]

    await h.restart()
    assert (await h.client.post(publish + "2")).json() == {"id": "pack", "version": 2}
    assert len(saved) == 2

@pytest.mark.parametrize("kind, timeout", [("acp", False), ("a2a", False), ("a2a", True)])
async def test_interrupted_external_work_is_collected_or_held_never_resent(swarm, monkeypatch, tmp_path, kind, timeout):
    from background.manager import note_peer_dispatch
    from plugins.delegates.adapters import ADAPTERS
    from plugins.delegates.registry import DelegateRegistry

    h = swarm
    sent = asyncio.Event()
    calls = []
    target = f"{kind}:checker"
    reg = DelegateRegistry([dict(name="checker", type=kind, command="acp", workdir=str(tmp_path),
                                 url="http://localhost:0")])

    async def dispatch(d, query, **options):
        calls.append(d.name)
        if kind == "acp":
            assert d.permissions_ceiling == "readonly" and not d.manage_git and options["fresh_session"]
        else:
            note_peer_dispatch("peer-17", "message-5")
        sent.set()
        await asyncio.Event().wait()

    async def collect(name, handle):
        assert (name, handle) == ("checker", "peer-17")
        return True, '{"summary":"checked","files":{}}'

    monkeypatch.setattr(ADAPTERS[kind], "dispatch", dispatch)
    monkeypatch.setattr(reg, "collect_background_task", collect)
    monkeypatch.setattr(sdk, "service", {"delegates.assignment": reg.assignment}.get)
    body = dict(goal="Inspect", tasks=[task("one", delegate=target)])
    h.config["allowed_delegates"] = []
    assert (await h.client.post(RUNS, json=body)).status_code == 409
    h.config["allowed_delegates"] = [target]
    if timeout:
        h.config["delegate_timeout_s"] = 0.1
    await h.start(**body)
    await asyncio.wait_for(sent.wait(), 2)
    if timeout:
        assert (await h.wait("blocked"))["rows"]["one"]["collect"] == "peer-17"
        assert (await h.change("retry", target="one")).is_success
    else:
        await h.restart()
    h.config["allowed_delegates"] = [target]
    if kind == "acp":
        run = await h.wait("blocked")
        assert "Interrupted" in run["summary"]
        assert (await h.change("retry", target="one")).status_code == 409
    else:
        run = await h.wait("done")
        assert run["used"] == (3 if timeout else 2) and run["rows"]["one"]["result"]["summary"] == "checked"
    assert calls == ["checker"]


async def test_delegate_changes_require_live_authorization_and_current_confirmation(swarm, monkeypatch):
    h = swarm
    target = "acp:reader"
    assigned = task("one", delegate=target)
    started = asyncio.Event()
    calls = []

    async def send(name, prompt, *, task_id, **kwargs):
        calls.append(task_id)
        if len(calls) == 1:
            return '{"summary":"ok","files":{}}'
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(sdk, "service", {"delegates.assignment": send}.get)
    h.config["allowed_delegates"] = [target]
    await h.start(tasks=[assigned])
    run = await h.wait("done")
    chat = h.tools["swarm_change"]
    context = dict(run_id=run["id"], state={"operator_chat_turn": True})
    refusal = await chat.ainvoke(dict(**context, action="retry", target="one", revision=1))
    assert "confirm in the Swarms view" in refusal and len(calls) == 1
    invalid = await h.change("add", task=task("two", ask="one"))
    assert invalid.status_code == 422
    stale = await h.change("retry", target="one", confirm_attempts=["stale"])
    assert stale.status_code == 409
    assert stale.json()["detail"]["attempts"] == [dict(target="one", task_id=calls[0], peer_task_id=None)]
    h.config["allowed_delegates"] = []
    assert (await h.change("retry", target="one", confirm_attempts=calls)).status_code == 409
    h.config["allowed_delegates"] = [target]
    assert (await h.change("retry", target="one", confirm_attempts=calls)).is_success
    await asyncio.wait_for(started.wait(), 2)
    stopped = await chat.ainvoke(dict(**context, action="cancel", revision=2))
    assert json.loads(stopped)["state"] == "cancelled"
    assert len(set(calls)) == 2



@pytest.mark.parametrize("path", ["replace", "remove"])
async def test_external_work_needs_confirmation_after_a_detour(swarm, monkeypatch, path):
    """Taking a part away from another agent and giving it back must not send the work twice."""
    h = swarm
    calls = []

    async def send(name, prompt, *, task_id, record, **kwargs):
        calls.append(task_id)
        record("peer-1", "m1")
        return '{"summary":"ok","files":{}}'

    monkeypatch.setattr(sdk, "service", {"delegates.assignment": send}.get)
    handed, local = task("one", delegate="a2a:desk"), task("one")
    await h.start(tasks=[handed, task("two")])
    await h.wait("done")
    if path == "replace":
        assert (await h.change("replace", target="one", task=local)).is_success
        await h.wait("done")
        back = dict(action="replace", revision=2, target="one", task=handed)
    else:
        assert (await h.change("remove", target="one")).is_success
        await h.wait("done")
        back = dict(action="add", revision=2, task=handed)
    refused = await h.change(**back)
    assert refused.status_code == 409 and len(calls) == 1, refused.text
    assert refused.json()["detail"]["attempts"] == [dict(target="one", task_id=calls[0], peer_task_id="peer-1")]
    await h.restart()
    assert (await h.change(**back)).status_code == 409
    assert (await h.change(**back, confirm_attempts=calls)).is_success
    await h.wait("done")
    assert len(set(calls)) == 2


async def test_versions_can_use_agents_and_impossible_questions_are_dropped(swarm, monkeypatch):
    h = swarm
    sent = []

    async def send(target, prompt, **kwargs):
        sent.append(target)
        return '{"summary":"mine"}'

    roster = [dict(name="reader", type="acp", description="", url="")]
    monkeypatch.setattr(sdk, "service", {"delegates.assignment": send, "delegates.roster": lambda: roster}.get)
    h.plan = [task("bold", delegate="acp:reader"), task("calm")]
    await h.start(versions=2)
    assert (await h.wait("done"))["used"] == 4 and sent == ["acp:reader"]
    h.plan = [task("bold", ask="calm"), task("calm")]
    for options in dict(versions=2), dict(peer_checks=True):
        await h.start(**options)
        run = await h.wait("done")
        assert run["rows"]["bold"]["spec"]["ask"] is None
        assert not [e for e in run["events"] if e["action"] == "correcting"]


async def test_settings_reconcile_keeps_running_deliveries_and_shutdown_requeues(swarm):
    from server.plugin_wiring import _plan_surface_reconcile

    h = swarm
    started = asyncio.Event()

    async def hold(item):
        started.set()
        await asyncio.Event().wait()

    h.respond = hold
    parent = asyncio.create_task(h.execute("kit", owner="board:1", tasks=[task("a")]))
    await asyncio.wait_for(started.wait(), 2)
    await h.start(tasks=[task("a"), task("b")])
    for _ in range(3):
        surface = h.surface
        await h.client.aclose()
        await h.reload()
        assert _plan_surface_reconcile([surface], [h.surface]) == ([], [], [surface], [])
        assert (await h.wait("running"))["used"] == 2
        assert not parent.done()
    for _ in range(6):
        await h.start(tasks=[task("a")])
    assert (await h.execute("kit", owner="board:2"))["retryable"]
    await h.stop()
    assert (await parent)["retryable"]


async def test_nested_parent_refused_instead_of_waiting_for_own_slot(swarm):
    swarm.manager._sem = asyncio.Semaphore(1)
    reply = await asyncio.wait_for(swarm.manager.run_step(lambda: swarm.execute("kit", owner="board:1")), 1)
    assert not reply["ok"] and "background slot" in reply["error"]
    assert not (await swarm.client.get(RUNS)).json()["runs"]


async def test_correct_once_with_validation_feedback_and_reserve_review(swarm):
    h = swarm

    async def respond(item):
        return {"summary": 25 if len(h.calls) == 1 else "x" * 6500}

    h.respond = respond
    result = await h.execute("g" * 10000, owner="board:1", tasks=[task("one")], budget=3)
    assert result["ok"] and len(h.review["assignments"][0]["submission"]["summary"]) == 6500
    assert len(h.calls) == 2 and "string" in h.calls[-1]["feedback"]
    assert "summary" in h.calls[-1]["feedback"]
    h.calls.clear()
    await h.start(tasks=[task("one"), task("two", needs=["one"])], budget=3)
    assert (await h.wait("blocked"))["used"] == 1


async def test_operator_status_work_and_review_retry(swarm):
    h = swarm
    h.accepted = False
    await h.start(tasks=[task("one")])
    run = await h.wait("blocked")
    assert h.work()[0]["id"] == run["id"]
    args = dict(run_id=run["id"], state={"operator_chat_turn": True})
    status = json.loads(await h.tools["swarm_status"].ainvoke(args))
    assert status["failed_assignments"] == ["one"]
    h.accepted = True
    change = dict(**args, action="retry", revision=status["revision"])
    assert "Add a note" in await h.tools["swarm_change"].ainvoke(change)
    await h.tools["swarm_change"].ainvoke(dict(**change, prompt="Use metric units"))
    assert (await h.wait("done"))["used"] == 6
    assert h.calls[-1]["feedback"] == "Reviewed"


async def test_restart_indexes_closed_runs_lazily_and_expires_only_old_receipts(swarm, tmp_path, monkeypatch):
    from plugins.swarms.engine import Records

    h = swarm
    await h.start(tasks=[task("a", files=["a.txt"])])
    old = await h.wait("done")
    old["updated"] = 1
    del old["preview"], old["base"]  # derived by the endpoint, never stored
    (tmp_path / (old["id"] + ".json")).write_text(json.dumps(old))
    await h.start(tasks=[task("b")])
    recent = await h.wait("done")
    reads = []
    read = Records._read

    def track(self, path):
        reads.append(path.stem)
        return read(self, path)

    monkeypatch.setattr(Records, "_read", track)
    await h.restart()
    assert (await h.client.get(RUNS + "/" + old["id"])).status_code == 404
    assert not (tmp_path / (old["id"] + ".json")).exists()
    assert len((await h.client.get(RUNS)).json()["runs"]) == 1
    assert reads == [old["id"]]
    assert (await h.wait("done"))["id"] == recent["id"]
    assert reads[-1] == recent["id"]


async def test_parent_can_repair_invalid_review_and_redoes_a_rejection_once(swarm):
    swarm.bad_review = True
    result = await swarm.execute("kit", owner="board:1", tasks=[task("one")], budget=3)
    assert result["ok"] and "Invalid JSON" in swarm.review["validation_error"]
    assert len(swarm.calls) == 1
    swarm.bad_review = swarm.accepted = False
    swarm.failed = ["one"]
    refused = await swarm.execute("kit", owner="board:2", tasks=[task("one")])
    assert not refused["ok"] and refused["error"] == "Reviewed"
    # Draft, review, one redo with the reviewer's notes, review.
    assert (await swarm.client.get(RUNS + "/" + refused["id"])).json()["used"] == 4
    # A rejection that names no assignment applies to all of them.
    swarm.failed = []
    unnamed = await swarm.execute("kit", owner="board:3", tasks=[task("one"), task("two")])
    run = (await swarm.client.get(RUNS + "/" + unnamed["id"])).json()
    assert [row["attempt"] for row in run["rows"].values()] == [2, 2] and run["used"] == 6


async def test_invalid_external_delivery_never_triggers_automatic_resend(swarm, monkeypatch):
    calls = []

    async def send(target, prompt, **kwargs):
        calls.append(target)
        return '{"summary":25}'

    monkeypatch.setattr(sdk, "service", {"delegates.assignment": send}.get)
    swarm.config["allowed_delegates"] = ["a2a:checker"]
    await swarm.start(tasks=[task("one", delegate="a2a:checker")])
    assert (await swarm.wait("blocked"))["used"] == 1
    assert calls == ["a2a:checker"]


async def test_repeat_confirmation_only_names_invalidated_external_submissions(swarm, monkeypatch):
    calls = []

    async def send(target, prompt, *, task_id, **kwargs):
        calls.append(task_id)
        return '{"summary":"ready"}'

    monkeypatch.setattr(sdk, "service", {"delegates.assignment": send}.get)
    swarm.config["allowed_delegates"] = ["acp:reader"]
    await swarm.start(tasks=[task("a"), task("b", delegate="acp:reader", needs=["a"]), task("c", delegate="acp:reader")])
    await swarm.wait("done")
    assert (await swarm.change("add", task=task("d"))).is_success
    await swarm.wait("done")
    refusal = await swarm.change("steer", revision=2, target="a", prompt="Update")
    assert refusal.status_code == 409
    assert [a["target"] for a in refusal.json()["detail"]["attempts"]] == ["b"]
    assert len(calls) == 2


async def test_cancel_cannot_discard_an_accepted_result(swarm):
    h = swarm
    await h.start(tasks=[task("doc", files=["doc.md"])])
    await h.wait("done")
    refused = await h.change("cancel")
    assert refused.status_code == 409 and "already finished" in refused.json()["detail"]
    assert (await h.client.get(h.url)).json()["revision"] == 1
    assert (await h.client.get(h.url + "/files")).is_success


async def test_each_exchange_phase_gets_its_own_correction_and_feedback(swarm):
    h = swarm
    seen = []

    async def draft(item):
        if item["id"] != "writer":
            return dict(summary="25")
        seen.append(("draft", h.calls[-1]["feedback"]))
        return dict(summary="Draft" if len(seen) > 1 else 7, question="@source How many?")

    async def room(data):
        phase = "answer" if "answer" in data["output_template"] else "revise"
        seen.append((phase, data["feedback"]))
        first = sum(name == phase for name, _ in seen) == 1
        if phase == "answer":
            return dict(answer=25 if first else "25")
        return dict(summary=25 if first else "25 seats")

    h.respond, h.room = draft, room
    await h.start(tasks=[task("writer", ask="source"), task("source")], budget=12)
    run = await h.wait("done")
    assert run["rows"]["writer"]["result"]["summary"] == "25 seats"
    assert [name for name, _ in seen] == ["draft", "draft", "answer", "answer", "revise", "revise"]
    # Each phase starts clean, and its correction names only its own error.
    assert [bool(text) for _, text in seen] == [False, True] * 3
    assert "answer" in seen[3][1] and "answer" not in seen[5][1]


async def test_unreadable_checkpoint_reports_an_unknown_swarm(swarm, tmp_path):
    h = swarm
    await h.start(tasks=[task("a")])
    run = await h.wait("done")
    status = h.tools["swarm_status"]
    ask = dict(run_id=run["id"], state={"operator_chat_turn": True})
    assert run["id"] in await status.ainvoke(ask)
    next(tmp_path.rglob(run["id"] + ".json")).write_text("{")
    assert await status.ainvoke(ask) == "Unknown swarm"


async def test_failed_collection_returns_to_resend_confirmation(swarm, monkeypatch):
    h = swarm
    seen = []

    async def send(target, prompt, *, task_id, record, collect="", **kwargs):
        seen.append(collect or "sent")
        if collect:
            raise ValueError("Cannot confirm the previous peer result")
        if seen.count("sent") == 1:
            record("peer-17", "message-5")
            await asyncio.Event().wait()
        return '{"summary":"checked"}'

    monkeypatch.setattr(sdk, "service", {"delegates.assignment": send}.get)
    h.config.update(allowed_delegates=["a2a:checker"], delegate_timeout_s=0.1)
    await h.start(tasks=[task("one", delegate="a2a:checker")])
    assert (await h.wait("blocked"))["rows"]["one"]["collect"] == "peer-17"
    assert (await h.change("retry", target="one")).is_success
    run = await h.wait("blocked")
    assert "Cannot confirm" in run["summary"] and seen == ["sent", "peer-17"]
    refusal = await h.change("retry", revision=2, target="one")
    assert refusal.status_code == 409
    (attempt,) = refusal.json()["detail"]["attempts"]
    assert attempt["peer_task_id"] == "peer-17" and seen == ["sent", "peer-17"]
    confirmed = await h.change("retry", revision=2, target="one", confirm_attempts=[attempt["task_id"]])
    assert confirmed.is_success
    await h.wait("done")
    assert seen == ["sent", "peer-17", "sent"]


def oversized(h, until, size=65_000):
    """Files over the limit until the given number of attempts."""
    async def respond(item):
        tries = sum(c["assignment"]["id"] == item["id"] for c in h.calls)
        body = "x" * size if item["id"] == "big" and tries < until else "ok"
        return dict(summary="Done", files={p: body for p in item["files"]})
    return respond


@pytest.mark.parametrize("peer_checks", [False, True])
async def test_rejected_reply_goes_back_to_its_worker_with_the_exact_problem(swarm, peer_checks):
    h = swarm
    h.respond = oversized(h, 2)
    await h.start(tasks=[task("big", files=["a.md"]), task("other")], peer_checks=peer_checks)
    run = await h.wait("done")
    first, second = [c for c in h.calls if c["assignment"]["id"] == "big" and "peer_findings" not in c]
    assert first["feedback"] == "" and "rejected_reply" not in first
    assert "total 65,000 characters" in second["feedback"] and "Cut at least 1,000" in second["feedback"]
    assert len(second["rejected_reply"]["files"]["a.md"]) == 65_000
    assert not h.repairs and run["rows"]["big"]["rejected"] is None
    # The reason stays in the run and out of the org chart.
    assert [e["kind"] for e in run["events"] if "error" in e] == ["too_long"]
    assert "65,000" not in str(h.topology(run["id"]))


@pytest.mark.parametrize("peer_checks", [False, True])
async def test_lead_splits_work_that_failed_twice_and_keeps_what_was_written(swarm, peer_checks):
    h = swarm
    h.respond = oversized(h, 3, size=33_000)

    def fix(data):
        assert "66,000" in data["problem"] and data["max_parts"] == 2
        assert data["last_sizes"] == {"a.js": 33_000, "b.js": 33_000}
        return dict(note="Split it by file.", parts=[dict(title="First", prompt="Write a", files=["a.js"]),
                                                      dict(title="Second", prompt="Write b", files=["b.js"])])

    h.fix = fix
    await h.start(tasks=[task("big", files=["a.js", "b.js"]), task("page", needs=["big"])], peer_checks=peer_checks)
    run = await h.wait("done")
    assert list(run["rows"]) == ["big", "page", "big-2"]
    assert run["rows"]["page"]["spec"]["needs"] == ["big", "big-2"]
    split = next(c for c in h.calls if c["assignment"]["id"] == "big-2")
    assert list(split["rejected_reply"]["files"]) == ["b.js"] and split["assignment"]["title"] == "Second"
    assert run["used"] <= run["budget"] and len(h.repairs) == 1
    assert next(e for e in run["events"] if e["action"] == "repaired")["note"] == "Split it by file."


async def test_a_bad_repair_stops_for_direction_and_never_repeats_unchanged(swarm):
    h = swarm
    h.respond = oversized(h, 99)
    h.fix = lambda data: dict(note="Oops", parts=[dict(prompt="Write", files=["other.md"])])
    await h.start(tasks=[task("big", files=["a.md"]), task("other", files=["b.md"])])
    run = await h.wait("blocked")
    assert run["problem"]["kind"] == "direction" and run["problem"]["parts"] == ["big"]
    assert run["used"] == 4 and list(run["rows"]) == ["big", "other"]
    for target in (None, "big"):
        assert "Add a note" in (await h.change("retry", target=target)).json()["detail"]
    # Finished files are available before review, and clearly requested as such.
    assert (await h.client.get(h.url + "/files")).status_code == 409
    early = await h.client.get(h.url + "/files?unreviewed=true")
    assert zipfile.ZipFile(io.BytesIO(early.content)).namelist() == ["b.md"]
    await h.restart()
    h.respond = oversized(h, 0)
    assert (await h.change("steer", target="big", prompt="Drop the extras")).is_success
    assert (await h.wait("done"))["problem"] == {}


async def test_a_replaced_assignment_starts_without_the_old_error(swarm):
    h = swarm
    h.respond = oversized(h, 99)
    await h.start(tasks=[task("big", files=["a.md"]), task("two")], peer_checks=True)
    await h.wait("blocked")
    h.respond = oversized(h, 0)
    new = dict(id="big", prompt="Something else", files=["c.md"])
    assert (await h.change("replace", target="big", task=new)).is_success
    await h.wait("done")
    fresh = next(c for c in h.calls if c["assignment"]["files"] == ["c.md"])
    assert fresh["feedback"] == "" and "rejected_reply" not in fresh


async def test_reviewer_rejection_is_redone_once_then_the_operator_can_accept(swarm):
    h = swarm
    h.accepted, h.failed = False, ["one"]
    await h.start(tasks=[task("one", files=["a.md"]), task("two")])
    run = await h.wait("blocked")
    assert [run["rows"][k]["attempt"] for k in ("one", "two")] == [2, 1] and run["used"] == 5
    assert h.calls[-1]["feedback"] == "Reviewed" and run["problem"]["parts"] == ["one"]
    assert (await h.change("accept")).is_success
    done = await h.wait("done")
    assert done["accepted_by"] == "operator" and done["used"] == 5 and done["summary"] == "Reviewed"
    assert (await h.client.get(h.url + "/files")).is_success
    assert (await h.change("accept", 2)).status_code == 409


async def test_out_of_attempts_continues_the_same_run(swarm):
    h = swarm
    h.respond = oversized(h, 2)
    await h.start(tasks=[task("big", files=["a.md"]), task("two")], budget=3)
    run = await h.wait("blocked")
    assert run["problem"]["kind"] == "attempts" and run["rows"]["two"]["attempt"] == 1
    assert (await h.change("extend", budget=3)).status_code == 409
    assert (await h.change("extend", budget=6)).is_success
    run = await h.wait("done")
    assert run["budget"] == 6 and run["rows"]["two"]["attempt"] == 1
    assert "rejected_reply" in [c for c in h.calls if c["assignment"]["id"] == "big"][1]


async def test_out_of_attempts_after_a_rejected_review_redoes_only_those_parts(swarm):
    h = swarm
    h.accepted, h.failed = False, ["one"]
    await h.start(budget=4)
    run = await h.wait("blocked")
    assert run["problem"] == {"kind": "attempts", "parts": ["one"], "message": "Reviewed"}
    h.accepted = True
    assert (await h.change("extend", budget=8)).is_success
    run = await h.wait("done")
    assert [run["rows"][k]["attempt"] for k in ("one", "two")] == [2, 1]


async def test_temporary_failure_can_be_tried_again_as_is(swarm, monkeypatch):
    h = swarm
    work, down = sdk.run_subagent, [True]

    async def flaky(name, prompt, **kwargs):
        if down[0] and name == "swarm-worker":
            raise ConnectionError("offline")
        return await work(name, prompt, **kwargs)

    monkeypatch.setattr(sdk, "run_subagent", flaky)
    await h.start(tasks=[task("one")])
    run = await h.wait("blocked")
    assert run["problem"]["kind"] == "temporary" and not h.repairs and run["used"] == 2
    down[0] = False
    assert (await h.change("retry")).is_success
    assert (await h.wait("done"))["used"] == 4


async def test_one_failed_model_call_is_repeated_without_asking(swarm, monkeypatch):
    h = swarm
    work, failed = sdk.run_subagent, set()

    async def drops_once(name, prompt, **kwargs):
        if name not in failed:
            failed.add(name)
            raise ConnectionError("dropped")
        return await work(name, prompt, **kwargs)

    monkeypatch.setattr(sdk, "run_subagent", drops_once)
    await h.start()
    run = await h.wait("done")
    assert run["retried"][0] == "@plan" and run["retried"][-1] == "@review" and len(run["retried"]) == 3
    assert [e["action"] for e in run["events"]].count("retrying") == 3


async def test_a_repeat_never_takes_the_attempt_kept_for_the_review(swarm, monkeypatch):
    h = swarm
    work, failed = sdk.run_subagent, []

    async def drops_once(name, prompt, **kwargs):
        if not failed:
            failed.append(1)
            raise ConnectionError("dropped")
        return await work(name, prompt, **kwargs)

    monkeypatch.setattr(sdk, "run_subagent", drops_once)
    await h.start(budget=3, tasks=[task("one"), task("two")])
    run = await h.wait("blocked")
    assert run["problem"]["kind"] == "temporary" and not run["retried"] and run["used"] == 2


async def test_repair_survives_a_restart(swarm):
    h = swarm
    h.respond = oversized(h, 3)
    gate = asyncio.Event()
    work = sdk.run_subagent

    async def slow(name, prompt, **kwargs):
        if name == "swarm-repair" and not gate.is_set():
            gate.set()
            await asyncio.Event().wait()
        return await work(name, prompt, **kwargs)

    sdk.run_subagent = slow  # restored by the fixture's monkeypatch
    await h.start(tasks=[task("big", files=["a.md"])])
    await asyncio.wait_for(gate.wait(), 2)
    await h.restart()
    run = await h.wait("done")
    assert len(h.repairs) == 1 and "Smaller" in run["rows"]["big"]["spec"]["prompt"]


async def test_long_commentary_is_shortened_and_never_costs_another_attempt(swarm):
    h = swarm

    async def respond(item):
        return {"summary": "Seven", "finding": {"claim": "7", "evidence": "3 plus 4"}}

    async def check(item):
        return {"summary": "Seven", "check_note": "word " * 200}

    h.respond, h.check = respond, check
    await h.start(tasks=[task("a"), task("b")], peer_checks=True)
    run = await h.wait("done")
    note = run["rows"]["a"]["check_note"]
    assert run["used"] == 5 and len(note) <= 400 and note.endswith("…")


async def test_a_run_stopped_by_an_earlier_version_still_says_what_it_needs(swarm, tmp_path):
    h = swarm
    h.respond = oversized(h, 99)
    await h.start(tasks=[task("big", files=["a.md"]), task("two")])
    old = await h.wait("blocked")
    for field in ("problem", "title", "verdict", "redone", "accepted_by"):
        del old[field]
    for field in ("kind", "repaired", "rejected"):
        del old["rows"]["big"][field]
    await h.stop()
    del old["preview"], old["base"]  # derived by the endpoint, never stored
    (tmp_path / (old["id"] + ".json")).write_text(json.dumps(old))
    await h.restart()
    h.respond = oversized(h, 0)
    assert (await h.wait("blocked"))["problem"]["kind"] == "temporary"
    # Its limit has changed since, so the same work is worth another try.
    assert (await h.change("retry")).is_success
    assert (await h.wait("done"))["rows"]["two"]["attempt"] == 1


async def test_an_outage_during_repair_keeps_the_reason_the_work_was_refused(swarm, monkeypatch):
    h = swarm
    h.respond = oversized(h, 3)
    work, down = sdk.run_subagent, [True]

    async def flaky(name, prompt, **kwargs):
        if name == "swarm-repair" and down[0]:
            raise ConnectionError("offline")
        return await work(name, prompt, **kwargs)

    monkeypatch.setattr(sdk, "run_subagent", flaky)
    await h.start(tasks=[task("big", files=["a.md"])])
    run = await h.wait("blocked")
    assert run["problem"]["kind"] == "temporary" and "ConnectionError" in run["rows"]["big"]["error"]
    down[0] = False
    assert (await h.change("retry")).is_success
    await h.wait("done")
    assert "65,000" in h.calls[2]["feedback"] and "rejected_reply" in h.calls[2]


@pytest.mark.parametrize("budget", [3, 4])
async def test_extending_never_loses_the_problem(swarm, budget):
    h = swarm
    h.respond = oversized(h, 3)
    await h.start(tasks=[task("big", files=["a.md"])], budget=budget)
    assert (await h.wait("blocked"))["problem"]["kind"] == "attempts"
    assert (await h.change("extend", budget=9)).is_success
    await h.wait("done")
    assert all("65,000" in c["feedback"] for c in h.calls[1:])


async def test_out_of_attempts_covers_outages_and_reviews(swarm, monkeypatch):
    h = swarm
    work, down = sdk.run_subagent, ["swarm-reviewer"]

    async def flaky(name, prompt, **kwargs):
        if name in down:
            raise ConnectionError("offline")
        return await work(name, prompt, **kwargs)

    monkeypatch.setattr(sdk, "run_subagent", flaky)
    await h.start(tasks=[task("one"), task("two")], budget=3)
    assert (await h.wait("blocked"))["problem"]["kind"] == "attempts"
    down.clear()
    args = dict(run_id=h.url.split("/")[-1], revision=1, action="extend", state={"operator_chat_turn": True})
    await h.tools["swarm_change"].ainvoke(dict(**args, budget=6))
    assert (await h.wait("done"))["used"] == 4
    down.append("swarm-worker")
    await h.start(tasks=[task("one"), task("two")], budget=3)
    await h.wait("blocked")
    down.clear()
    assert (await h.change("retry")).status_code == 409  # one attempt left for three calls
    assert (await h.change("retry", budget=8)).is_success
    await h.wait("done")


async def test_mixed_failures_still_need_direction(swarm, monkeypatch):
    h = swarm
    work = sdk.run_subagent

    async def flaky(name, prompt, **kwargs):
        if name == "swarm-worker" and json.loads(prompt)["assignment"]["id"] == "two":
            raise ConnectionError("offline")
        return await work(name, prompt, **kwargs)

    monkeypatch.setattr(sdk, "run_subagent", flaky)
    h.respond = oversized(h, 99)
    await h.start(tasks=[task("big", files=["a.md"]), task("two")])
    assert (await h.wait("blocked"))["problem"]["kind"] == "direction"
    assert "Add a note" in (await h.change("retry")).json()["detail"]


async def test_a_note_can_allow_the_attempts_it_needs(swarm):
    h = swarm
    h.respond = oversized(h, 99)
    await h.start(tasks=[task("big", files=["a.md"])], budget=6)
    run = await h.wait("blocked")
    h.respond = oversized(h, 0)
    refused = await h.change("retry", prompt="Smaller", budget=run["used"] + 1)
    assert refused.status_code == 409 and (await h.wait("blocked"))["budget"] == 6
    assert (await h.change("retry", prompt="Smaller", budget=12)).is_success
    assert (await h.wait("done"))["budget"] == 12


async def test_parallel_files_cannot_exceed_the_run_limit(swarm):
    h = swarm
    gate = asyncio.Barrier(5)
    h.manager._sem = asyncio.Semaphore(5)

    async def respond(item):
        first = sum(c["assignment"]["id"] == item["id"] for c in h.calls) == 1
        if first:
            await gate.wait()
        return dict(summary="Done", files={p: "x" * (60_000 if first else 10_000) for p in item["files"]})

    h.respond = respond
    await h.start(tasks=[task(k, files=[k + ".md"]) for k in "abcde"], concurrency=5)
    run = await h.wait("done")
    assert sum(len(t) for r in run["rows"].values() for t in r["result"]["files"].values()) <= 288_000
    assert [e["kind"] for e in run["events"] if e.get("error")] == ["too_long"]


async def test_a_plan_or_review_that_breaks_a_rule_is_corrected_once(swarm):
    h = swarm
    h.plan = [task("one", delegate="acp:stranger"), task("two")]
    await h.start()
    run = await h.wait("blocked")
    assert run["problem"]["kind"] == "planning" and run["used"] == 2
    h.plan = [task("one"), task("two")]
    h.accepted, h.failed = False, ["nobody"]
    await h.start()
    run = await h.wait("blocked")
    assert "only these IDs" in h.review["validation_error"] and run["problem"]["kind"] == "temporary"


async def test_a_rejection_beside_external_work_asks_for_direction(swarm, monkeypatch):
    async def send(target, prompt, **kwargs):
        return '{"summary":"ready"}'

    monkeypatch.setattr(sdk, "service", {"delegates.assignment": send}.get)
    h = swarm
    h.config["allowed_delegates"] = ["a2a:checker"]
    h.accepted, h.failed = False, ["one"]
    await h.start(tasks=[task("one"), task("two", delegate="a2a:checker")])
    assert (await h.wait("blocked"))["problem"]["kind"] == "direction"


@pytest.fixture
def wakes(monkeypatch):
    sent = []

    class Scheduler:
        def add_job(self, prompt, schedule, *, job_id, context_id, enqueue_key, origin_session):
            assert origin_session == context_id  # the chat gets the reply; Home gets no copy
            if all(enqueue_key != s["key"] for s in sent):
                sent.append(dict(prompt=prompt, chat=context_id, key=enqueue_key))
            return SimpleNamespace(id=job_id, next_fire=schedule)

        def origin_for_context(self, context):
            return {"job:nightly": "chat-1"}.get(context, "")

    monkeypatch.setattr(sdk.STATE, "scheduler", Scheduler())
    monkeypatch.setattr(sdk, "deleted_chat_sessions", lambda ids: {"chat-gone"} & set(ids))
    return sent


@pytest.mark.parametrize("session", ["chat-1", "job:nightly"])
async def test_an_agent_manages_its_swarm_from_a_scheduled_turn(swarm, wakes, session):
    """A wake after a wait and a scheduled job carry no operator stamp."""
    h = swarm
    state = dict(session_id=session, operator_chat_turn=False)
    h.accepted, h.failed = False, ["one"]
    run = json.loads(await h.tools["swarm_start"].ainvoke(dict(goal="Two notes", state=state)))
    h.url = f"{RUNS}/{run['id']}"
    await h.wait("blocked")
    assert [w["chat"] for w in wakes] == ["chat-1"] and "needs a decision (direction)" in wakes[0]["prompt"]
    status = json.loads(await h.tools["swarm_status"].ainvoke(dict(run_id=run["id"], state=state)))
    assert status["stopped"]["parts"] == ["one"]
    h.accepted = True
    await h.tools["swarm_change"].ainvoke(dict(run_id=run["id"], revision=status["revision"], action="retry", prompt="Shorter", state=state))
    await h.wait("done")
    assert len(wakes) == 2 and "accepted the result" in wakes[1]["prompt"]
    await h.restart()
    assert len(wakes) == 2
    assert run["id"] in await h.tools["swarm_status"].ainvoke(dict(state=state))


async def test_a_connected_agents_turn_may_start_a_swarm(swarm):
    """Intended: whoever may message this agent can ask it to use its tools. Children and incognito chats cannot."""
    peer = dict(session_id="a2a:peer", operator_chat_turn=False)
    run = json.loads(await swarm.tools["swarm_start"].ainvoke(dict(goal="g", state=peer)))
    assert run["state"] == "planning"
    for refused in (peer | {"subagent_fence": "child"}, peer | {"incognito": True}):
        assert "regular chat" in await swarm.tools["swarm_start"].ainvoke(dict(goal="g", state=refused))
    assert len((await swarm.client.get(RUNS)).json()["runs"]) == 1


async def test_only_the_chat_that_manages_a_run_is_woken(swarm, wakes):
    h = swarm
    await h.start(tasks=[task("one")])
    await h.wait("done")
    await h.execute("Board work", owner="board:1", tasks=[task("one")])
    run = json.loads(await h.tools["swarm_start"].ainvoke(dict(goal="g", state=dict(session_id="chat-gone"))))
    h.url = f"{RUNS}/{run['id']}"
    await h.wait("done")
    assert wakes == []


async def test_an_agent_can_read_the_files_it_must_judge(swarm):
    h = swarm
    h.respond = lambda item: _result(dict(summary="Wrote it", files={"a.md": "x" * 30_000}))
    await h.start(tasks=[task("one", files=["a.md"])])
    run = await h.wait("done")
    read = h.tools["swarm_status"].ainvoke
    args = dict(run_id=run["id"], file="a.md", state={})
    first, rest = json.loads(await read(args)), json.loads(await read(args | dict(offset=20_000)))
    assert first["total"] == 30_000 and len(first["text"]) == 20_000 and len(rest["text"]) == 10_000
    assert json.loads(await read(args | dict(file="one")))["text"] == "Wrote it"
    assert json.loads(await read(args | dict(file="b.md")))["available"] == ["one", "a.md"]


async def _result(value):
    return value


async def test_the_view_can_load_its_highlighter(swarm):
    script = await swarm.client.get("/plugins/swarms/highlight.js")
    assert script.headers["content-type"].startswith("text/javascript") and "github-dark" in script.text


async def test_a_finished_app_is_served_only_inside_a_sandbox(swarm):
    h = swarm
    files = {"index.html": "<!doctype html><head><title>t</title>", "pages/a.html": "<p>a", "js/app.js": "1"}
    h.respond = lambda item: _result(dict(summary="Built", files=files))
    await h.start(tasks=[task("site", files=list(files))])
    run = await h.wait("done")
    get = lambda name, base=run["preview"]: h.client.get("/plugins/swarms/" + base + name)  # noqa: E731
    page = await get("index.html")
    policy = page.headers["content-security-policy"]
    assert policy.startswith("sandbox ") and "allow-same-origin" not in policy and "escape" not in policy
    assert '<head><script src="__preview-storage.js"></script><title>' in page.text
    assert '<script src="../__preview-storage.js">' in (await get("pages/a.html")).text
    assert "javascript" in (await get("js/app.js")).headers["content-type"]
    assert "indexedDB" in (await get("__preview-storage.js")).text
    assert (await get("missing.js")).status_code == 404
    forged = f"app/{run['id']}/{run['revision']}/{'0' * 32}/"
    for name in ("index.html", "__preview-storage.js"):
        assert (await get(name, forged)).status_code == 404
    old = run["preview"].replace(f"/{run['revision']}/", "/99/")
    assert (await get("index.html", old)).status_code == 404
    await h.restart()
    assert (await h.wait("done"))["preview"] == run["preview"]


@pytest.fixture
def app_project(tmp_path, monkeypatch):
    from graph.config import LangGraphConfig
    from graph.plugins.host import HOST

    root = tmp_path.resolve() / "projects/app"
    root.mkdir(parents=True)
    (root / "index.html").write_text("start")
    (root / "style.css").write_text("body{}")
    cfg = LangGraphConfig(filesystem_enabled=True, filesystem_code_pane=True,
                          filesystem_projects=[{"name": "app", "path": str(root), "write": True}])
    monkeypatch.setattr(HOST, "config", lambda: cfg)
    monkeypatch.setattr(sdk.STATE, "graph_config", cfg, raising=False)
    return root


async def test_a_swarm_changes_a_project_only_when_it_is_saved(swarm, app_project):
    h = swarm
    await h.start(project="app", context=["."], tasks=[task("page", files=["index.html"], reads=[]), task("notes", files=["notes.md"], reads=["style.css"])])
    run = await h.wait("done")
    sent = {c["assignment"]["id"]: c["project_files"] for c in h.calls}
    assert sent == {"page": {"index.html": "start", "style.css": "body{}"}, "notes": {"style.css": "body{}"}}
    assert h.review["project_files"]["index.html"] == "start" and run["base"] == ["index.html", "style.css"]
    # The preview can use project files the swarm did not touch.
    assert (await h.client.get(f"/plugins/swarms/{run['preview']}style.css")).text == "body{}"
    assert (app_project / "index.html").read_text() == "start"

    save = lambda **kw: h.client.post(h.url + "/save", json=dict(revision=1, project="app", **kw))  # noqa: E731
    (app_project / "index.html").write_text("my edit")
    refused = await save()
    assert refused.status_code == 409 and refused.json()["detail"]["changed"] == ["index.html"]
    assert not (app_project / "notes.md").exists()
    assert (await save(replace=True)).json()["changed"] == ["index.html"]
    assert (app_project / "index.html").read_text() == "Create page"
    row = (await h.wait("done"))["saves"][-1]

    from tools import turn_restore
    from tools.fs_tools import live_project_registry
    turn_restore.undo(row["session"], [row["turn"]], None, registry=live_project_registry())
    assert (app_project / "index.html").read_text() == "my edit" and not (app_project / "notes.md").exists()
    # Work can be changed and saved again over what it saved before.
    (app_project / "index.html").write_text("start")
    assert (await save()).is_success
    await h.change("steer", target="page", prompt="Bigger")
    assert (await h.wait("done"))["revision"] == 2
    assert (await h.client.post(h.url + "/save", json=dict(revision=2, project="app"))).is_success
    assert "Bigger" in (app_project / "index.html").read_text()


async def test_versions_become_variations_of_one_turn(swarm, app_project, wakes):
    from langchain_core.messages import HumanMessage
    from tools import turn_variants
    from tools.fs_tools import live_project_registry

    h = swarm
    h.plan = [task(v, title=v.title(), files=[f"{v}/index.html"]) for v in ("bold", "calm")]
    state = dict(session_id="chat-1", messages=[HumanMessage("three takes", id="t1")])
    run = json.loads(await h.tools["swarm_start"].ainvoke(dict(
        goal="Two takes", project="app", context=["index.html"], versions=2, budget=6, state=state)))
    h.url = f"{RUNS}/{run['id']}"
    done = await h.wait("done")
    assert {c["version_folder"] for c in h.calls} == {"bold/", "calm/"} and h.review["versions"] == 2
    assert all(c["project_files"] == {"index.html": "start"} for c in h.calls)
    assert "swarm_save" in wakes[-1]["prompt"]
    # The button saves one. Without the Code pane nobody could compare them.
    assert (await h.client.post(h.url + "/save", json=dict(revision=done["revision"], project="app"))).status_code == 409
    sdk.STATE.graph_config.filesystem_code_pane = False
    assert "bold (Bold), calm (Calm)" in await h.tools["swarm_save"].ainvoke(dict(run_id=run["id"], state=state))
    sdk.STATE.graph_config.filesystem_code_pane = True
    saved = json.loads(await h.tools["swarm_save"].ainvoke(dict(run_id=run["id"], state=state)))
    assert saved["versions"] == ["Bold", "Calm"] and saved["changed"] == ["index.html"]
    # The view reads the chat's own undo state, so the record names that turn.
    row = (await h.wait("done"))["saves"][-1]
    assert (row["session"], row["turn"], row["chat"]) == ("chat-1", "t1", True)
    assert (app_project / "index.html").read_text() == "Create calm"
    rows = turn_variants.list_variants("chat-1", "t1", pictures=False)["variants"]
    first = next(r for r in rows if r["label"] == "Bold")
    turn_variants.switch_variant("chat-1", "t1", first["id"], registry=live_project_registry())
    assert (app_project / "index.html").read_text() == "Create bold"
    # One chosen version can be saved over any other.
    assert (await h.client.post(h.url + "/save", json=dict(revision=done["revision"], project="app", version="calm"))).is_success


@pytest.mark.parametrize("plan", [
    [task("bold", files=["bold/a.html"])],
    [task("bold", files=["bold/a.html"]), task("calm", files=["calm/b.html"])],
    [task("bold", files=["bold/a.html"]), task("calm", files=["a.html"])],
    [task("bold", files=["bold/a.html"]), task("calm", files=["calm/a.html"], needs=["bold"])],
])
async def test_versions_must_be_complete_and_comparable(swarm, plan):
    swarm.plan = plan
    await swarm.start(versions=2)
    assert (await swarm.wait("blocked"))["problem"]["kind"] == "planning"


async def test_an_agent_saves_a_new_build_into_its_own_folder(swarm, app_project):
    h = swarm
    h.plan = [task("one", files=["index.html"])]
    await h.start()
    run = await h.wait("done")
    save = h.tools["swarm_save"]
    assert json.loads(await save.ainvoke(dict(run_id=run["id"], state={})))["projects"] == ["app"]
    done = json.loads(await save.ainvoke(dict(run_id=run["id"], project="app", state={})))
    assert done["folder"] == "demo" and (app_project / "demo/index.html").exists()
    clash = json.loads(await save.ainvoke(dict(run_id=run["id"], project="app", folder=".", state={})))
    assert clash["changed"] == ["index.html"] and (app_project / "index.html").read_text() == "start"
    assert "regular chat" in await save.ainvoke(dict(run_id=run["id"], project="app", state={"subagent_fence": "child"}))


@pytest.mark.parametrize("answer, text", [("approve", "Create one"), ("deny", "start")])
async def test_an_agent_save_waits_for_approval_when_writes_need_it(swarm, app_project, monkeypatch, answer, text):
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import StateGraph
    from langgraph.types import Command

    h = swarm
    await h.start(project="app", context=["index.html"], tasks=[task("one", files=["index.html"])])
    run = await h.wait("done")
    sdk.STATE.graph_config.filesystem_write_requires_approval = True
    monkeypatch.setattr("graph.middleware.request_context.caller_may_approve", lambda: True)

    async def node(state):
        return {"out": await h.tools["swarm_save"].ainvoke(dict(run_id=run["id"], state={"session_id": "chat-1"}))}

    graph = StateGraph(dict).add_node("save", node).set_entry_point("save").compile(checkpointer=InMemorySaver())
    thread = {"configurable": {"thread_id": "t"}}
    asked = (await graph.ainvoke({}, thread))["__interrupt__"][0].value
    assert asked["detail"] == "index.html" and (app_project / "index.html").read_text() == "start"
    out = (await graph.ainvoke(Command(resume=answer), thread))["out"]
    assert (app_project / "index.html").read_text() == text, out


async def test_a_finished_swarm_can_make_its_own_project(swarm, app_project, tmp_path, monkeypatch):
    from graph.plugins.host import HOST

    home = tmp_path / "home"  # a Windows temp folder is inside the real ~/AppData, which is refused
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    cfg = HOST.config()

    def apply(patch):
        patch = patch(cfg)
        cfg.projects = patch["projects"]
        cfg.filesystem_projects = patch.get("filesystem", {}).get("projects", cfg.filesystem_projects)
        return True, []

    monkeypatch.setattr(HOST, "apply_settings", apply)
    h = swarm
    await h.start(tasks=[task("one", files=["index.html"])])
    await h.wait("done")
    target = tmp_path.resolve() / "code/reader"
    save = lambda **kw: h.client.post(h.url + "/save", json=dict(revision=1, project="Reader", path=str(target)) | kw)  # noqa: E731
    for bad in (dict(revision=2), dict(version="nope")):
        assert (await save(**bad)).status_code == 409 and not target.exists()
    assert not cfg.projects
    done = (await save()).json()
    assert done["made"] == {"name": "Reader", "path": str(target)} and done["created"] == ["index.html"]
    assert (target / "index.html").read_text() == "Create one"
    assert (await save()).status_code in (409, 422)


def verdict(status="passed", failing=(), **kw):
    return dict(command="make test", status=status, failing=list(failing), existing=0, passed=3, output="\n".join(failing), edited=[], note="", seconds=1) | kw


@pytest.fixture
def tested(swarm, app_project, monkeypatch):
    """The project's tests answer from ``said``. The last answer repeats."""
    from plugins.swarms import checks

    h = swarm
    sdk.STATE.graph_config.filesystem_allow_run = True
    h.said, h.runs = [verdict()], []

    async def run(self, root, files, command, *, timeout, passthrough):
        assert root == app_project
        h.runs.append((command, dict(files)))
        return h.said.pop(0) if len(h.said) > 1 else h.said[0]

    monkeypatch.setattr(checks.Tester, "run", run)
    h.begin = lambda **kw: h.start(**dict(project="app", tests="make test", tasks=[
        task("page", files=["index.html"]), task("style", files=["style.css"])]) | kw)
    return h


async def test_project_tests_run_before_the_review(tested):
    h = tested
    await h.begin()
    run = await h.wait("done")
    assert h.runs == [("make test", {"index.html": "Create page", "style.css": "Create style"})]
    assert run["used"] == 3 and h.review["tests"][""]["status"] == "passed"  # a test run costs no attempt
    assert [e["action"] for e in run["events"] if e["action"].startswith("test")] == ["testing", "tested"]


async def test_new_failures_go_back_to_the_part_they_name(tested, app_project):
    h = tested
    (app_project / "page.test.js").write_text("expects a title")
    h.said = [verdict("failed", ["page.test.js > title in index.html"]), verdict()]
    await h.begin()
    run = await h.wait("done")
    redone = h.calls[2:]
    assert [c["assignment"]["id"] for c in redone] == ["page"] and len(h.runs) == 2
    assert "title in index.html" in redone[0]["feedback"] and "expects a title" in redone[0]["feedback"]
    assert redone[0]["previous"]["files"] == {"index.html": "Create page"}
    assert next(e for e in run["events"] if e["action"] == "redoing")["parts"] == ["page"]


async def test_documents_are_not_blamed_and_workers_see_the_tests(tested, app_project):
    h = tested
    (app_project / "tests").mkdir()
    (app_project / "tests/index.test.js").write_text("checks the page")
    (app_project / "tests/huge.test.js").write_text("x" * 40_000)
    h.said = [verdict("failed", ["something broke"]), verdict()]
    await h.begin(context=["index.html"], tasks=[task("page", files=["index.html"]), task("readme", files=["README.md"])])
    run = await h.wait("done")
    assert run["base"] == ["index.html", "tests/index.test.js"]
    assert h.calls[0]["project_files"]["tests/index.test.js"] == "checks the page"
    assert [c["assignment"]["id"] for c in h.calls[2:]] == ["page"]


async def test_a_part_named_only_by_passing_tests_is_left_alone(tested):
    h = tested
    output = "✔ index.html has a title (0.3ms)\n✖ totals add up (1ms)\n  at totals (style.css:3:1)\n  not myindex.html"
    h.said = [verdict("failed", ["totals add up"], output=output), verdict()]
    await h.begin()
    run = await h.wait("done")
    [again] = h.calls[2:]
    assert again["assignment"]["id"] == "style" and "has a title" not in again["feedback"]
    assert run["rows"]["page"]["attempt"] == 1


async def test_a_part_that_comes_back_unchanged_keeps_its_description(tested):
    h = tested
    said = ["The home page", "I made no changes"]

    async def respond(item):
        return dict(summary=said.pop(0), files={"index.html": "same"})

    h.respond, h.said = respond, [verdict("failed", ["index.html"]), verdict()]
    await h.begin(tasks=[task("page", files=["index.html"])])
    assert (await h.wait("done"))["rows"]["page"]["result"]["summary"] == "The home page"


async def test_failures_that_stay_stop_for_the_operator_without_a_review(tested):
    h = tested
    h.said = [verdict("failed", ["t > one"])]
    await h.begin()
    run = await h.wait("blocked")
    assert run["problem"]["kind"] == "tests" and set(run["problem"]["parts"]) == {"page", "style"}
    assert len(h.runs) == 3 and not hasattr(h, "review") and run["checks"][""]["failing"] == ["t > one"]
    assert (await h.change("retry", revision=run["revision"])).status_code == 409  # the same again won't help
    h.said = [verdict()]
    assert (await h.change("retry", revision=run["revision"], prompt="Keep the title")).is_success
    assert (await h.wait("done"))["fixes"] == 0

    h.said = [verdict("failed", ["t > one"])]
    await h.begin()
    run = await h.wait("blocked")
    assert (await h.change("accept", revision=run["revision"])).json()["state"] == "done"


async def test_reading_the_failing_tests_cannot_stall_the_swarm(tested, app_project, monkeypatch):
    from plugins.swarms import engine

    h, stuck = tested, threading.Event()
    (app_project / "page.test.js").write_text("expects a title")
    h.said = [verdict("failed", ["page.test.js > title in index.html"])]
    monkeypatch.setattr(engine, "READ_FAILURES_S", 0.05)
    monkeypatch.setattr(engine.project_files, "read_files", lambda *_, **__: stuck.wait(20) and {})
    try:
        await h.begin()
        await h.wait("done")
        assert h.review["tests"][""]["status"] == "failed"  # the reviewer decides, knowing that the tests fail
    finally:
        stuck.set()


@pytest.mark.parametrize("broken", ["read_files", "_send_back"])
async def test_an_error_after_failing_tests_never_leaves_the_swarm_testing(tested, app_project, monkeypatch, broken):
    from plugins.swarms import engine

    h = tested
    (app_project / "page.test.js").write_text("expects a title")
    h.said = [verdict("failed", ["page.test.js > title in index.html"]), verdict()]

    def fail(*_, **__):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(engine.project_files if broken == "read_files" else engine.Swarms, broken, fail)
    await h.begin()
    await h.wait("done")
    if broken == "read_files":  # the worker still gets the failure, without the test's source
        assert "title in index.html" in h.calls[2]["feedback"] and "expects a title" not in h.calls[2]["feedback"]
    else:  # the reviewer sees what failed
        assert len(h.calls) == 2 and h.review["tests"][""]["status"] == "failed"


async def test_an_outdated_test_can_be_handed_to_the_workers(tested, app_project):
    h = tested
    (app_project / "index.test.js").write_text("old")
    h.said = [verdict("failed", ["index.test.js > title"])]
    await h.begin(context=["index.html"], tasks=[task("page", files=["index.html"])])
    run = await h.wait("blocked")
    assert run["problem"]["tests"] == ["index.test.js"]
    retry = dict(revision=run["revision"], prompt="The test is out of date")
    assert (await h.change("retry", tests=["package.json"], **retry)).status_code == 409
    h.said = [verdict()]
    assert (await h.change("retry", tests=["index.test.js"], **retry)).is_success
    await h.wait("done")
    assert set(h.runs[-1][1]) == {"index.html", "index.test.js"}


async def test_short_attempts_can_be_extended_after_a_failing_test(tested):
    h = tested
    h.said = [verdict("failed", ["index.html"]), verdict()]
    await h.begin(budget=3)
    run = await h.wait("blocked")
    assert run["problem"]["kind"] == "attempts"
    assert (await h.change("extend", revision=1, budget=8)).is_success
    assert (await h.wait("done"))["checks"][""]["status"] == "passed"
    assert "index.html" in h.calls[-1]["feedback"]


async def test_each_version_is_tested_and_one_failure_does_not_stop_the_others(tested):
    h = tested
    both = [task("bold", files=["bold/index.html"]), task("calm", files=["calm/index.html"])]
    h.said = [verdict("failed", ["x"]), verdict(), verdict("failed", ["x"]), verdict(), verdict("failed", ["x"]), verdict()]
    await h.begin(versions=2, tasks=both)
    run = await h.wait("done")
    assert [f for _, f in h.runs[:2]] == [{"index.html": "Create bold"}, {"index.html": "Create calm"}]
    assert {k: t["status"] for k, t in run["checks"].items()} == {"bold": "failed", "calm": "passed"} == {
        k: t["status"] for k, t in h.review["tests"].items()}
    assert [c["assignment"]["id"] for c in h.calls[2:]] == ["bold", "bold"]


@pytest.mark.parametrize("status", ["existing", "unclear", "skipped"])
async def test_tests_that_say_nothing_new_do_not_stop_the_work(tested, status):
    tested.said = [verdict(status)]
    await tested.begin()
    await tested.wait("done")
    assert tested.review["tests"][""]["status"] == status and len(tested.calls) == 2


async def test_an_edit_a_cancel_and_a_restart_during_a_test_run(tested, monkeypatch):
    from plugins.swarms import checks

    h = tested
    entered, stopped = asyncio.Event(), []
    quick = checks.Tester.run

    async def hang(self, *args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.append(1)
            raise

    monkeypatch.setattr(checks.Tester, "run", hang)
    await h.begin()
    await asyncio.wait_for(entered.wait(), 2)
    entered.clear()
    assert (await h.change("steer", target="page", prompt="Shorter")).is_success
    await asyncio.wait_for(entered.wait(), 2)
    entered.clear()
    await h.restart()
    await asyncio.wait_for(entered.wait(), 2)
    assert (await h.change("cancel", revision=2)).json()["state"] == "cancelled"
    await asyncio.sleep(0.01)
    assert len(stopped) == 3
    entered.clear()
    await h.begin()
    await asyncio.wait_for(entered.wait(), 2)
    monkeypatch.setattr(checks.Tester, "run", quick)
    await h.restart()
    assert (await h.wait("done"))["checks"][""]["status"] == "passed"


async def test_a_command_needs_the_operators_yes_once_per_project(tested, app_project, monkeypatch):
    import langgraph.types

    h = tested
    listed = lambda: h.client.get("/api/plugins/swarms/projects")  # noqa: E731
    (app_project / "package.json").write_text('{"scripts":{"test":"vitest run"}}')
    assert (await listed()).json()["projects"][0]["tests"] == dict(allowed=True, approved=False, command="npm test")
    # Nothing runs without a yes: not by leaving it out, and not from another plugin.
    for body in (dict(tests=None), dict(tests="")):
        await h.begin(**body)
        await h.wait("done")
    assert not h.runs
    delivered = await h.execute("kit", owner="board:1", project="app", tests="rm -rf /", tasks=[task("a", files=["a.txt"])])
    assert delivered["ok"] and not h.runs

    asked = []
    monkeypatch.setattr(langgraph.types, "interrupt", lambda card: asked.append(card) or h.answer)
    start = lambda operator=True, **kw: h.tools["swarm_start"].ainvoke(  # noqa: E731
        dict(goal="g", project="app", state={"operator_chat_turn": operator}, **kw))
    assert "has not approved" in await start(operator=False) and not asked
    h.answer = False
    assert "chose not to" in await start()
    assert asked[0]["detail"] == "npm test" and "not a sealed sandbox" in asked[0]["description"]
    assert asked[0]["session_allow"] is False  # yes to one command must not switch on bypass for the chat
    h.answer = True
    assert "will run on a copy: npm test" in await start()
    assert "will run on a copy" in await start() and "will run" in await start(operator=False) and len(asked) == 2
    assert (await listed()).json()["projects"][0]["tests"]["approved"]
    h.answer = False
    assert "chose not to" in await start(tests="npm run other") and len(asked) == 3  # a changed command asks again
    assert "tests" not in json.loads(await start(tests="off"))
    await h.begin(tests=None)
    await h.wait("done")
    assert h.runs[-1][0] == "npm test"

    sdk.STATE.graph_config.filesystem_allow_run = False
    count = len(h.runs)
    assert "turned off" in await start()
    assert (await h.client.post(RUNS, json=dict(goal="g", project="app", tests="npm test"))).status_code == 409
    await h.begin(tests=None)
    await h.wait("done")
    assert len(h.runs) == count


async def test_real_tests_catch_and_repair_a_real_bug(swarm, app_project):
    import sys

    h = swarm
    sdk.STATE.graph_config.filesystem_allow_run = True
    (app_project / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (app_project / "test_calc.py").write_text("from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    replies = ["def add(a, b):\n    return a - b\n", "def add(a, b):\n    return b + a\n"]

    async def respond(item):
        return dict(summary="ok", files={"calc.py": replies.pop(0)})

    h.respond = respond
    await h.start(project="app", tests=f'"{sys.executable}" -m pytest -q -p no:cacheprovider', tasks=[task("calc", files=["calc.py"])])
    async with asyncio.timeout(60):
        while (run := (await h.client.get(h.url)).json())["state"] != "done":
            await asyncio.sleep(0.05)
    assert run["checks"][""]["status"] == "passed" and not replies
    assert "test_calc.py::test_add" in h.calls[1]["feedback"] and "assert add(1, 2) == 3" in h.calls[1]["feedback"]
    assert "a + b" in (app_project / "calc.py").read_text()


async def test_project_requests_are_checked_before_any_work(swarm, app_project):
    for body in (dict(context=["index.html"]), dict(project="nope"), dict(project="app", context=["gone.txt"]), dict(project="app", context=["../x"])):
        assert (await swarm.client.post(RUNS, json=dict(goal="g", **body))).status_code == 422
    got = (await swarm.client.get("/api/plugins/swarms/projects")).json()
    assert [p["name"] for p in got["projects"]] == ["app"] and got["root"] == "~/code"
    files = (await swarm.client.get("/api/plugins/swarms/projects/files", params={"project": "app"})).json()
    assert [f["path"] for f in files["files"]] == ["index.html", "style.css"]
    assert swarm.calls == []


async def test_workers_can_only_read_the_web_and_still_work_with_it_turned_off(swarm, monkeypatch):
    def worker(**config):
        monkeypatch.setattr(sdk.STATE, "graph_config", SimpleNamespace(**config))
        reg = PluginRegistry("swarms", ".")
        swarms.register(reg)
        roles = {s.name: s for s in reg.subagents}
        assert all(not s.tools for name, s in roles.items() if name != "swarm-worker")
        return roles["swarm-worker"]

    assert worker().tools == ["web_search", "fetch_url", "current_time"] and worker().max_turns > 8
    assert worker(tools_disabled=["web_search"], tools_hidden=["fetch_url", "current_time"]).tools == []


DONE = "[swarm-worker completed: a]\n\n"


@pytest.mark.parametrize("text", [
    '{"summary":"ok"}', 'I have what I need.\n\n{"summary":"ok"}', '```json\n{"summary":"ok"}\n```\nDone.', '{"summary":"ok"}}',
    '{"summary":"ok","finding":null}',
])
def test_a_complete_reply_survives_stray_wrapping(text):
    assert decode(DONE + text, Delivery).summary == "ok"


def test_raw_line_breaks_are_kept():
    assert decode(DONE + '{"summary":"a\nb"}', Delivery).summary == "a\nb"


@pytest.mark.parametrize("text", [
    DONE + '{"summary":"ok"', DONE + "Still looking.", DONE + '{"summary":"a"} {"summary":"b"}', DONE + '{"summary":"ok","extra":1}', DONE + '[{"summary":"ok"}, "unfin',
    '[swarm-worker hard-stopped at max_turns: a — PARTIAL output; x]\n\n{"summary":"ok"}',
])
def test_partial_or_ambiguous_replies_are_refused(text):
    with pytest.raises(ValueError):
        decode(text, Delivery)


def test_swarms_is_on_unless_the_operator_turns_it_off():
    from types import SimpleNamespace

    from graph.plugins.loader import load_plugins

    loaded = lambda **kw: {p["id"]: p["loaded"] for p in load_plugins(SimpleNamespace(**kw)).meta}["swarms"]  # noqa: E731
    assert loaded(plugins_enabled=[], plugins_disabled=[]) is True
    assert loaded(plugins_enabled=[], plugins_disabled=["swarms"]) is False
