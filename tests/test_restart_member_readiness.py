"""Restart when idle waits for busy fleet members and names them (#5941): restart_readiness()
reads each running local member's /api/restart/readiness. Members are faked at the HTTP
boundary (httpx.get); the hub fleet registry at the supervisor seams the check reads."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from graph.fleet import service_token, supervisor
from graph.workspaces import manager
from operator_api import runtime_routes
from runtime.state import STATE

_TOKEN = "fleet-service-token"

_WORKSPACES = [
    {"id": "jobCoach-2e97", "name": "jobCoach", "label": "Job Coach", "port": 7873},
    {"id": "designSystem-9062", "name": "designSystem", "port": 7874},
    {"id": "managingEditor-c042", "name": "managingEditor", "label": "Managing Editor", "port": 7880},
]


@pytest.fixture
def hub(monkeypatch):
    """An idle hub with a fleet registry the test fills in. Returns (state, calls, answers):
    ``state`` is the fleet.json dict, ``answers`` maps a member port to what its readiness
    endpoint answers (a dict → JSON 200, an int → that status, an exception → raised), and
    ``calls`` records every readiness GET as (url, headers, timeout)."""
    monkeypatch.delenv("PROTOAGENT_FLEET_KEEP_MEMBERS_ON_EXIT", raising=False)
    monkeypatch.setattr(STATE, "uvicorn_server", object())
    monkeypatch.setattr(STATE, "background_mgr", None)
    monkeypatch.setattr(STATE, "restart_requested", False)
    state: dict = {}
    calls: list = []
    answers: dict = {}
    dead_pids: set = set()
    monkeypatch.setattr(supervisor, "_load_state", lambda: {k: dict(v) for k, v in state.items()})
    monkeypatch.setattr(supervisor, "_alive", lambda pid: bool(pid) and pid not in dead_pids)
    monkeypatch.setattr(supervisor, "_is_our_agent", lambda pid: True)
    monkeypatch.setattr(manager, "list_workspaces", lambda: [dict(w) for w in _WORKSPACES])
    monkeypatch.setattr(service_token, "resolve_service_token", lambda: _TOKEN)

    def fake_get(url, *, headers=None, timeout=None, **_kw):
        calls.append((url, headers, timeout))
        port = int(url.split(":")[2].split("/")[0])
        answer = answers.get(port, {"idle": True, "busy": []})
        if callable(answer):
            answer = answer()
        if isinstance(answer, BaseException):
            raise answer
        request = httpx.Request("GET", url)
        if isinstance(answer, int):
            return httpx.Response(answer, request=request, text="nope")
        if isinstance(answer, str):
            return httpx.Response(200, request=request, text=answer)
        return httpx.Response(200, request=request, json=answer)

    monkeypatch.setattr(httpx, "get", fake_get)
    return SimpleNamespace(state=state, calls=calls, answers=answers, dead_pids=dead_pids)


def _run(hub, key: str, pid: int, port: int) -> None:
    hub.state[key] = {"pid": pid, "port": port, "id": key}


def test_busy_member_is_named_by_label(hub):
    _run(hub, "jobCoach-2e97", 101, 7873)
    hub.answers[7873] = {"idle": False, "busy": ["a chat turn is running"]}

    result = runtime_routes.restart_readiness()

    assert result["idle"] is False
    assert result["busy"] == ["Job Coach is busy"]
    url, headers, timeout = hub.calls[0]
    assert url == "http://127.0.0.1:7873/api/restart/readiness"
    assert headers == {"authorization": f"Bearer {_TOKEN}"}
    assert timeout <= 1.0


@pytest.mark.parametrize(
    "answer",
    [httpx.ReadTimeout("slow"), httpx.ConnectError("refused"), 500, 401, "not json", {"busy": []}],
    ids=["timeout", "connect-error", "server-error", "unauthorized", "bad-json", "no-idle-key"],
)
def test_unreadable_member_is_could_not_be_checked(hub, answer):
    _run(hub, "jobCoach-2e97", 101, 7873)
    hub.answers[7873] = answer

    result = runtime_routes.restart_readiness()

    assert result["idle"] is False
    assert result["busy"] == ["Job Coach could not be checked"]


def test_all_members_idle_is_the_same_as_today(hub):
    baseline = runtime_routes.restart_readiness()
    _run(hub, "jobCoach-2e97", 101, 7873)
    _run(hub, "managingEditor-c042", 103, 7880)

    result = runtime_routes.restart_readiness()

    assert len(hub.calls) == 2
    assert {k: v for k, v in result.items() if k != "boot_id"} == {
        k: v for k, v in baseline.items() if k != "boot_id"
    }
    assert result["idle"] is True and result["busy"] == []


def test_stopped_members_are_not_queried(hub):
    _run(hub, "jobCoach-2e97", 101, 7873)
    hub.dead_pids.add(101)
    hub.answers[7873] = {"idle": False}  # would be busy if it were read

    result = runtime_routes.restart_readiness()

    assert hub.calls == []
    assert result["idle"] is True and result["busy"] == []


def test_remote_members_are_not_queried(hub, monkeypatch):
    # Remotes live in the remotes registry, never in fleet.json; a hub restart leaves them up.
    monkeypatch.setattr(
        supervisor,
        "_load_remotes",
        lambda: {"r1": {"id": "r1", "name": "Far Away", "url": "https://far.example", "token": "t"}},
    )

    result = runtime_routes.restart_readiness()

    assert hub.calls == []
    assert result["idle"] is True and result["busy"] == []


def test_keep_members_on_exit_queries_no_member(hub, monkeypatch):
    monkeypatch.setenv("PROTOAGENT_FLEET_KEEP_MEMBERS_ON_EXIT", "1")
    _run(hub, "jobCoach-2e97", 101, 7873)
    hub.answers[7873] = {"idle": False}

    result = runtime_routes.restart_readiness()

    assert hub.calls == []
    assert result["idle"] is True and result["busy"] == []


def test_inside_a_member_the_check_is_a_no_op(monkeypatch):
    """A member's own fleet registry is empty (the hub owns fleet.json), so its readiness
    never reaches out to anyone — the real _load_state against the isolated test home."""
    monkeypatch.delenv("PROTOAGENT_FLEET_KEEP_MEMBERS_ON_EXIT", raising=False)
    monkeypatch.setattr(STATE, "background_mgr", None)
    assert supervisor._load_state() == {}

    def no_http(*_a, **_kw):
        raise AssertionError("a member must not query fleet members")

    monkeypatch.setattr(httpx, "get", no_http)

    assert runtime_routes._fleet_members_busy() == []
    assert runtime_routes.restart_readiness()["idle"] is True


def test_members_are_read_concurrently(hub):
    """Every member's read must be in flight at once (a serial loop would cost one timeout
    per member). A barrier only releases when all reads are waiting on it together."""
    for i, ws in enumerate(_WORKSPACES):
        _run(hub, ws["id"], 200 + i, ws["port"])
    barrier = threading.Barrier(len(_WORKSPACES), timeout=5)

    def together():
        barrier.wait()
        return {"idle": True}

    for ws in _WORKSPACES:
        hub.answers[ws["port"]] = together

    result = runtime_routes.restart_readiness()

    assert len(hub.calls) == len(_WORKSPACES)
    assert result["busy"] == [] and result["idle"] is True


def test_mixed_members_list_each_busy_one(hub):
    _run(hub, "jobCoach-2e97", 101, 7873)
    _run(hub, "designSystem-9062", 102, 7874)  # no label → falls back to its name
    _run(hub, "managingEditor-c042", 103, 7880)
    hub.answers[7873] = {"idle": False}
    hub.answers[7874] = {"idle": False}
    hub.answers[7880] = httpx.ReadTimeout("slow")

    busy = runtime_routes.restart_readiness()["busy"]

    assert sorted(busy) == [
        "Job Coach is busy",
        "Managing Editor could not be checked",
        "designSystem is busy",
    ]


def test_routes_name_the_busy_member_and_when_idle_restart_409s(hub, monkeypatch):
    from observability.audit import audit_logger

    monkeypatch.setattr(audit_logger, "log", lambda **_kw: None)
    _run(hub, "jobCoach-2e97", 101, 7873)
    hub.answers[7873] = {"idle": False}
    app = FastAPI()
    runtime_routes.register_runtime_control_routes(app)

    client = TestClient(app)
    data = client.get("/api/restart/readiness").json()
    assert data["idle"] is False and data["busy"] == ["Job Coach is busy"]

    response = client.post("/api/restart", json={"when_idle": True, "reason": "settings"})

    assert response.status_code == 409
    assert "Job Coach is busy" in response.json()["detail"]
    assert STATE.restart_requested is False


def test_wait_then_arm_does_not_arm_while_a_member_is_busy(hub, monkeypatch):
    from unittest.mock import Mock

    _run(hub, "jobCoach-2e97", 101, 7873)
    hub.answers[7873] = {"idle": False}
    exited = Mock(return_value=True)
    monkeypatch.setattr(runtime_routes, "request_server_exit", exited)
    monkeypatch.setattr(STATE, "uvicorn_server", SimpleNamespace(should_exit=False))
    sleeps: list = []

    async def sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(runtime_routes.asyncio, "sleep", sleep)

    assert asyncio.run(runtime_routes._wait_then_arm(3)) is False
    assert sleeps == [1, 1, 1] and len(hub.calls) == 3
    assert STATE.restart_requested is False
    exited.assert_not_called()

    # The member finishes its reply → the next wait arms and exits.
    hub.answers[7873] = {"idle": True}
    assert asyncio.run(runtime_routes._wait_then_arm(3)) is True
    assert STATE.restart_requested is True
    exited.assert_called_once()


def test_schedule_restart_reads_no_member_on_the_event_loop(hub, monkeypatch):
    """schedule_restart runs synchronously inside the async self_restart tool, so it must not
    make the member HTTP reads itself — only the off-loop _wait_then_arm poll does."""
    from observability.audit import audit_logger

    monkeypatch.setattr(audit_logger, "log", lambda **_kw: None)
    _run(hub, "jobCoach-2e97", 101, 7873)
    hub.answers[7873] = {"idle": False}
    created: list = []

    def capture(coro):
        created.append(coro)
        coro.close()  # never driven here; the poll itself is covered above

    monkeypatch.setattr(runtime_routes.asyncio, "create_task", capture)

    result = runtime_routes.schedule_restart("plugin updated", actor="agent")

    assert result["scheduled"] is True
    assert hub.calls == []  # no member read happened synchronously
    assert len(created) == 1
