"""Fleet supervisor (ADR 0042 slice 1) — start/stop/status over workspaces."""

from __future__ import annotations

import socket
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from graph.workspaces import manager
from infra.proc import kill_tree

from graph.fleet import supervisor

pytestmark = pytest.mark.platform_sensitive

_REAL_PORT_LISTENING = supervisor._port_listening


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    alive: set[int] = set()
    monkeypatch.setattr(supervisor, "_alive", lambda pid: int(pid) in alive if pid else False)

    class FakeProc:
        returncode = None

        def __init__(self, *a, **k):
            self.pid = 99001
            alive.add(99001)

        def poll(self):  # boot watch: still running
            return None

    monkeypatch.setattr(supervisor.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(supervisor, "_is_our_agent", lambda pid: True)
    # Fake spawns never bind a port — short-circuit the boot watch to "it's up".
    monkeypatch.setattr(supervisor, "_port_listening", lambda port, timeout=0.25: True)

    def fake_kill(pid, *, force):  # any tree signal "kills" the fake process
        alive.discard(int(pid))

    monkeypatch.setattr(supervisor, "signal_tree", fake_kill)
    return alive


@pytest.fixture(autouse=True)
def _short_port_release_grace(monkeypatch):
    """Keep the restart grace (#4479) short: a held port (a test's squatter, or a live agent
    on one of the hardcoded test ports) must not cost the real 10 s per start()."""
    monkeypatch.setattr(supervisor, "_PORT_RELEASE_GRACE_SECONDS", 0.3)
    monkeypatch.setattr(supervisor, "_PORT_RELEASE_POLL_SECONDS", 0.02)


def test_start_status_stop(fleet):
    manager.create("alpha", port=7890)

    r = supervisor.start("alpha")
    assert r["running"] and r["pid"] == 99001 and r["port"] == 7890 and not r["already"]
    assert supervisor.is_running("alpha")

    st = {s["name"]: s for s in supervisor.status()}
    assert st["alpha"]["running"] and st["alpha"]["port"] == 7890

    assert supervisor.start("alpha")["already"]  # idempotent

    supervisor.stop("alpha")
    assert not supervisor.is_running("alpha")
    # The host self-registers as an always-running entry (ADR 0042); only peers stop.
    assert not any(s["running"] for s in supervisor.status() if not s.get("host"))


def test_start_unknown_workspace_errors(fleet):
    with pytest.raises(supervisor.FleetError):
        supervisor.start("ghost")


def test_stop_not_running_errors(fleet):
    manager.create("beta")
    with pytest.raises(supervisor.FleetError):
        supervisor.stop("beta")  # never started


def test_keep_n_warm_evicts_lru(tmp_path, monkeypatch):
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    alive: set[int] = set()
    seq = {"n": 5000}
    monkeypatch.setattr(supervisor, "_alive", lambda pid: int(pid) in alive if pid else False)

    class FakeProc:
        returncode = None

        def __init__(self, *a, **k):
            seq["n"] += 1
            self.pid = seq["n"]
            alive.add(self.pid)

        def poll(self):  # boot watch: still running
            return None

    monkeypatch.setattr(supervisor.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(supervisor, "_is_our_agent", lambda pid: True)
    monkeypatch.setattr(supervisor, "_port_listening", lambda port, timeout=0.25: True)
    monkeypatch.setattr(supervisor, "signal_tree", lambda pid, *, force: alive.discard(int(pid)))

    ids = {}
    for nm in ("a", "b", "c"):  # a started first → least-recently-active
        ids[nm] = manager.create(nm)["id"]
        supervisor.start(nm)  # display name resolves to the id

    # Pure LRU (grace 0) still evicts immediately — the pre-S4 contract, kept.
    monkeypatch.setenv("PROTOAGENT_FLEET_WARM_GRACE", "0")
    evicted = supervisor.enforce_warm_cap(keep=2, protect="c")  # protect by name too
    assert evicted == [ids["a"]]  # LRU evicted (state keys = ids), protected one kept
    assert not supervisor.is_running("a")
    assert supervisor.is_running("b") and supervisor.is_running("c")


def test_warm_grace_default_spares_recently_active(tmp_path, monkeypatch):
    """Swap & Resume S4: the default grace (300s) spares agents touched within the
    window — a rapid A→B→A switch can no longer evict A mid-turn. Explicit 0
    restores pure LRU (asserted above)."""
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    alive: set[int] = set()
    seq = {"n": 6000}
    monkeypatch.setattr(supervisor, "_alive", lambda pid: int(pid) in alive if pid else False)

    class FakeProc:
        returncode = None

        def __init__(self, *a, **k):
            seq["n"] += 1
            self.pid = seq["n"]
            alive.add(self.pid)

        def poll(self):
            return None

    monkeypatch.setattr(supervisor.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(supervisor, "_is_our_agent", lambda pid: True)
    monkeypatch.setattr(supervisor, "_port_listening", lambda port, timeout=0.25: True)
    monkeypatch.setattr(supervisor, "signal_tree", lambda pid, *, force: alive.discard(int(pid)))

    for nm in ("a", "b", "c"):
        manager.create(nm)
        supervisor.start(nm)  # start() touches last_active — all three are recent

    evicted = supervisor.enforce_warm_cap(keep=2, protect="c")
    assert evicted == []  # everyone inside the default grace window survives
    assert supervisor.is_running("a") and supervisor.is_running("b") and supervisor.is_running("c")
    assert supervisor.enforce_warm_cap(keep=0) == []  # 0 = unlimited, no-op


# ── fleet roster order (ADR 0042 hub control-plane) ───────────────────────────
# A persisted, id-based, hub-scoped display order for the fleet list. status() applies it
# while reconciling every currently-known member; set_roster_order() validates a complete
# permutation under the state lock and never mutates saved order on a rejected payload.


def _roster_env(tmp_path, monkeypatch):
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    supervisor._probe_cache.clear()


def _host_id() -> str:
    return next(s for s in supervisor.status() if s.get("host"))["id"]


def test_set_and_apply_roster_order(tmp_path, monkeypatch):
    """A complete permutation of the current member ids (host + local + remote) is
    persisted, and subsequent status() reads return members in exactly that order."""
    _roster_env(tmp_path, monkeypatch)
    a = manager.create("alpha")["id"]
    b = manager.create("bravo")["id"]
    r = supervisor.add_remote("rem", "http://100.64.0.5:7870")["id"]
    host = _host_id()

    saved = supervisor.set_roster_order([r, b, host, a])
    assert saved == [r, b, host, a]
    assert [s["id"] for s in supervisor.status()] == [r, b, host, a]


def test_roster_order_survives_restart(tmp_path, monkeypatch):
    """The saved order lives on disk (roster.json), so a fresh read (a hub restart)
    reconstructs it and status() returns members in it."""
    _roster_env(tmp_path, monkeypatch)
    a = manager.create("alpha")["id"]
    b = manager.create("bravo")["id"]
    host = _host_id()
    supervisor.set_roster_order([b, a, host])

    # A restart is just a fresh read of the file — nothing is cached in-process.
    assert supervisor._roster_path().exists()
    assert supervisor.get_roster_order() == [b, a, host]
    assert [s["id"] for s in supervisor.status()] == [b, a, host]


def test_roster_reconciles_added_and_removed_members(tmp_path, monkeypatch):
    """After an order is saved: a member added later is included exactly once, after the
    ordered members, in discovery order; a member removed later just drops out. Every
    current member appears exactly once and the saved relative order is retained
    (local / remote / host reconciliation)."""
    _roster_env(tmp_path, monkeypatch)
    a = manager.create("alpha")["id"]
    b = manager.create("bravo")["id"]
    host = _host_id()
    supervisor.set_roster_order([b, host, a])

    # A local agent added AFTER the save: not in the saved order → appended last.
    d = manager.create("delta")["id"]
    ids = [s["id"] for s in supervisor.status()]
    assert ids == [b, host, a, d]  # saved trio kept, new member last
    assert len(ids) == len(set(ids))

    # A remote added later reconciles the same way (remotes follow locals in discovery order).
    r = supervisor.add_remote("rem", "http://100.64.0.6:7870")["id"]
    assert [s["id"] for s in supervisor.status()] == [b, host, a, d, r]

    # Removing a member that WAS ordered drops it — no duplicate, saved order preserved.
    manager.remove(a, purge=True)
    ids = [s["id"] for s in supervisor.status()]
    assert ids == [b, host, d, r] and len(ids) == len(set(ids))


def test_set_roster_order_rejects_invalid_without_mutating(tmp_path, monkeypatch):
    """Duplicate / unknown / missing / malformed submissions are each rejected with a
    FleetError, and the previously-saved order is left untouched on every rejection."""
    _roster_env(tmp_path, monkeypatch)
    a = manager.create("alpha")["id"]
    b = manager.create("bravo")["id"]
    host = _host_id()

    good = supervisor.set_roster_order([a, b, host])
    assert supervisor.get_roster_order() == good

    with pytest.raises(supervisor.FleetError):
        supervisor.set_roster_order([a, a, host])  # duplicate id
    with pytest.raises(supervisor.FleetError):
        supervisor.set_roster_order([a, b, host, "ghost-9999"])  # unknown id
    with pytest.raises(supervisor.FleetError):
        supervisor.set_roster_order([a, b])  # missing the host → incomplete
    with pytest.raises(supervisor.FleetError):
        supervisor.set_roster_order([a, b, ""])  # blank id
    with pytest.raises(supervisor.FleetError):
        supervisor.set_roster_order([a, b, 123])  # non-string id
    with pytest.raises(supervisor.FleetError):
        supervisor.set_roster_order("not-a-list")  # malformed payload

    # Saved order is UNCHANGED after every rejection.
    assert supervisor.get_roster_order() == good
    assert [s["id"] for s in supervisor.status()] == good


def test_roster_order_unset_keeps_default_order(tmp_path, monkeypatch):
    """With no order saved, status() returns the default host-first discovery order —
    the pre-feature contract is unchanged when the roster is never touched."""
    _roster_env(tmp_path, monkeypatch)
    manager.create("alpha")
    manager.create("bravo")
    assert supervisor.get_roster_order() == []
    rows = supervisor.status()
    assert rows[0]["host"] is True  # host still first by default


def test_status_survives_non_utf8_roster_json(tmp_path, monkeypatch):
    """Regression: invalid UTF-8 in roster.json raised ``UnicodeDecodeError`` out of
    ``read_text()`` — which ``_load_roster_order`` did NOT catch (only OSError /
    JSONDecodeError), so ``status()`` and GET /api/fleet 500'd on a byte-corrupt file
    instead of falling back to unsaved order. It must now degrade to discovery order."""
    _roster_env(tmp_path, monkeypatch)
    manager.create("alpha")
    root = manager.workspaces_root()
    root.mkdir(parents=True, exist_ok=True)
    (root / "roster.json").write_bytes(b"\xff\xfe not valid utf-8 \x80\x81")

    assert supervisor.get_roster_order() == []  # loader tolerates the bad bytes
    rows = supervisor.status()  # must NOT raise
    assert rows[0]["host"] is True  # falls back to host-first discovery order
    assert "alpha" in {r["name"] for r in rows}


def test_load_roster_order_tolerates_corrupt_and_wrong_shape(tmp_path, monkeypatch):
    """Corrupt JSON, a wrong-shaped ``order``, and non-string / blank entries all degrade
    safely; both the ``{"order": [...]}`` and bare-list forms are accepted."""
    import json

    _roster_env(tmp_path, monkeypatch)
    root = manager.workspaces_root()
    root.mkdir(parents=True, exist_ok=True)
    rp = root / "roster.json"

    rp.write_text("{ not json")  # corrupt JSON
    assert supervisor.get_roster_order() == []

    rp.write_text(json.dumps({"order": "nope"}))  # order is not a list
    assert supervisor.get_roster_order() == []

    rp.write_text(json.dumps({"order": ["x", 1, "", "y"]}))  # non-str / blank filtered out
    assert supervisor.get_roster_order() == ["x", "y"]

    rp.write_text(json.dumps(["a", "b"]))  # bare-list form is accepted too
    assert supervisor.get_roster_order() == ["a", "b"]


# ── remote fleet members (ADR 0042 §I) ────────────────────────────────────────
def test_remote_member_lifecycle(tmp_path, monkeypatch):
    from runtime.state import STATE

    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(STATE, "active_port", None, raising=False)  # no bound hub → direct a2a
    rec = supervisor.add_remote("ava", "http://100.101.189.45:7871/", token="sek")
    assert rec["name"] == "ava" and rec["id"].startswith("ava-")
    assert rec["url"] == "http://100.101.189.45:7871"  # trailing slash trimmed
    assert "token" not in rec  # never returned

    # proxy-side lookup DOES carry the token
    assert supervisor.remote_for_slug(rec["id"])["token"] == "sek"

    with pytest.raises(supervisor.FleetError):
        supervisor.add_remote("ava", "http://other:1")  # name taken
    with pytest.raises(supervisor.FleetError):
        supervisor.add_remote("ava2", "http://100.101.189.45:7871")  # url taken
    with pytest.raises(supervisor.FleetError):
        supervisor.add_remote("bad", "ftp://nope")  # not http(s)
    with pytest.raises(supervisor.FleetError):
        supervisor.add_remote("host", "http://h:1")  # reserved slug
    # SSRF guard (#871): cloud-metadata / link-local is blocked even though private
    # LAN/tailnet remotes (like ava above) are allowed.
    with pytest.raises(supervisor.FleetError):
        supervisor.add_remote("meta", "http://169.254.169.254/latest/meta-data/")

    # status(): remote rides along with the cached probe (no probe yet → stopped)
    entry = next(a for a in supervisor.status() if a.get("remote"))
    assert entry["name"] == "ava" and entry["running"] is False
    assert entry["a2a"] == "http://100.101.189.45:7871/a2a" and entry["pid"] is None
    assert entry["version"] == ""  # no probe yet — version unknown
    assert "token" not in entry  # the bearer NEVER leaves the registry via status()

    supervisor._probe_cache[rec["id"]] = (True, supervisor.time.monotonic())
    assert next(a for a in supervisor.status() if a.get("remote"))["running"] is True

    out = supervisor.remove_remote("ava")  # by name (id works too)
    assert out["removed"] == ["remote"] and supervisor.list_remotes() == []


def test_remote_a2a_routes_through_the_hub_proxy(tmp_path, monkeypatch):
    """ADR 0113 D4: a remote's advertised ``a2a`` — what "Add as delegate" wires — is the
    hub's own loopback proxy, so a tokenless delegate presents the fleet token and the hub
    swaps in the remote's stored bearer. The remote's real URL stays in ``url``."""
    from runtime.state import STATE

    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(STATE, "active_port", 7870, raising=False)
    rec = supervisor.add_remote("ava", "http://100.101.189.45:7871", token="sek")

    entry = next(a for a in supervisor.status() if a.get("remote"))
    assert entry["a2a"] == f"http://127.0.0.1:7870/agents/{rec['id']}/a2a"
    assert entry["url"] == "http://100.101.189.45:7871"  # the real address is still reported
    assert "sek" not in repr(entry)  # routing through the hub never surfaces the bearer
    host = next(a for a in supervisor.status() if a.get("host"))
    assert host["a2a"] == "http://127.0.0.1:7870/a2a"  # the host's own endpoint is unchanged


def test_remote_a2a_falls_back_to_direct_url_without_a_hub_port(tmp_path, monkeypatch):
    """No bound port (a CLI read, a test): advertise the direct ``<url>/a2a`` rather than
    nothing — it needs its own token, but it is a real address."""
    from runtime.state import STATE

    monkeypatch.setattr(STATE, "active_port", None, raising=False)
    assert supervisor._remote_a2a("ava-1", "http://h:1", None) == "http://h:1/a2a"
    assert supervisor._remote_a2a("ava-1", "", 7870) is None  # no url → nothing to route to
    assert supervisor._remote_a2a("a b", "http://h:1", 7870) == "http://127.0.0.1:7870/agents/a%20b/a2a"


def test_remote_name_collides_with_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    manager.create("alpha")
    with pytest.raises(supervisor.FleetError):
        supervisor.add_remote("alpha", "http://h:1")


def test_update_remote_edits_url_token_name_in_place(tmp_path, monkeypatch):
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    rec = supervisor.add_remote("ava", "http://100.64.0.9:7870", token="old")
    rid = rec["id"]

    # Only-provided-fields change; the id (slug + data scope) is stable.
    out = supervisor.update_remote(rid, url="http://100.64.0.9:7999", token="new", name="ava2")
    assert out["id"] == rid and out["name"] == "ava2" and out["url"] == "http://100.64.0.9:7999"
    assert "token" not in out  # sanitized — the bearer never leaves via the API
    stored = supervisor.remote_for_slug(rid)  # proxy-side lookup DOES carry it
    assert stored["token"] == "new" and stored["url"] == "http://100.64.0.9:7999"

    # token=None keeps the stored bearer (a same-origin url edit included); token="" clears it.
    supervisor.update_remote(rid, url="http://100.64.0.9:7999/")  # no token kwarg, same origin
    assert supervisor.remote_for_slug(rid)["token"] == "new"
    supervisor.update_remote(rid, token="")
    assert supervisor.remote_for_slug(rid)["token"] == ""
    # …but a url on a NEW origin never inherits the token the old host issued (ADR 0113).
    supervisor.update_remote(rid, token="again")
    out = supervisor.update_remote(rid, url="http://100.64.0.9:8001")
    assert out["token_cleared"] is True and supervisor.remote_for_slug(rid)["token"] == ""


def test_update_remote_rejects_bad_url_collision_and_unknown(tmp_path, monkeypatch):
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    a = supervisor.add_remote("ava", "http://100.64.0.9:7870")
    supervisor.add_remote("bo", "http://100.64.0.10:7870")

    with pytest.raises(supervisor.FleetError):
        supervisor.update_remote(a["id"], url="ftp://nope")  # not http(s)
    with pytest.raises(supervisor.FleetError):
        supervisor.update_remote(a["id"], url="http://169.254.169.254/")  # SSRF egress guard
    with pytest.raises(supervisor.FleetError):
        supervisor.update_remote(a["id"], url="http://100.64.0.10:7870")  # bo's url — collision
    with pytest.raises(supervisor.FleetError):
        supervisor.update_remote("ghost", token="x")  # no such remote
    # Editing to its OWN current url is fine (the collision check excludes self).
    assert supervisor.update_remote(a["id"], url="http://100.64.0.9:7870")["url"] == "http://100.64.0.9:7870"


def test_refresh_remote_probes_ttl(tmp_path, monkeypatch):
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    supervisor._probe_cache.clear()
    rec = supervisor.add_remote("ava", "http://h:9")
    calls = {"n": 0}

    class FakeResp:
        status_code = 200

        def json(self):
            return {"name": "ava", "version": "0.9.9"}

    def fake_get(url, timeout, **kw):
        calls["n"] += 1
        return FakeResp()

    import httpx

    monkeypatch.setattr(httpx, "get", fake_get)
    supervisor.refresh_remote_probes()
    supervisor.refresh_remote_probes()  # within TTL — no second call
    assert calls["n"] == 1
    assert supervisor._probe_cache[rec["id"]][0] is True


def test_probe_captures_remote_version(tmp_path, monkeypatch):
    """Hub↔remote version handshake: the probe lifts ``version`` off the remote's A2A
    card, persists it on the registry record (survives a hub restart), and status()
    surfaces it — while the stored bearer token still never leaves via status()."""
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    supervisor._probe_cache.clear()
    rec = supervisor.add_remote("ava", "http://100.64.0.9:9", token="sek")

    class FakeResp:
        status_code = 200

        def json(self):
            return {"name": "ava", "version": "0.30.0"}

    import httpx

    monkeypatch.setattr(httpx, "get", lambda url, timeout, **kw: FakeResp())
    supervisor.refresh_remote_probes()

    entry = next(a for a in supervisor.status() if a.get("remote"))
    assert entry["version"] == "0.30.0" and entry["running"] is True
    assert "token" not in entry
    # persisted on the record (token intact for the proxy)
    stored = supervisor.remote_for_slug(rec["id"])
    assert stored["version"] == "0.30.0" and stored["token"] == "sek"
    # …and the hub's own version rides on the host entry, so the console can compare.
    host = next(a for a in supervisor.status() if a.get("host"))
    assert host["version"]


def test_probe_ttl_is_three_seconds():
    """The reachability cache TTL is aligned to the 3s console poll (remote-member
    health robustness) so a just-downed remote isn't shown 'running' for ~10s."""
    assert supervisor._PROBE_TTL == 3.0


def test_probe_remote_reachable_returns_version(tmp_path, monkeypatch):
    """probe_remote() probes ONE member immediately (TTL-bypass) and returns
    (reachable, version) — what the register route surfaces so the console can warn
    up front. It refreshes the cache and persists the probed version."""
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    supervisor._probe_cache.clear()
    rec = supervisor.add_remote("ava", "http://100.64.0.9:9", token="sek")

    class FakeResp:
        status_code = 200

        def json(self):
            return {"name": "ava", "version": "0.31.0"}

    import httpx

    monkeypatch.setattr(httpx, "get", lambda url, timeout, **kw: FakeResp())
    reachable, version = supervisor.probe_remote(rec["id"])
    assert reachable is True and version == "0.31.0"
    assert supervisor._probe_cache[rec["id"]][0] is True
    # persisted on the record (token left intact for the proxy)
    stored = supervisor.remote_for_slug(rec["id"])
    assert stored["version"] == "0.31.0" and stored["token"] == "sek"
    # by NAME resolves too
    assert supervisor.probe_remote("ava")[0] is True


def test_probe_remote_unreachable_is_false(tmp_path, monkeypatch):
    """An unreachable peer probes reachable:false (no version) — registration is NOT
    rejected for it (deferred registration is intentional)."""
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    supervisor._probe_cache.clear()
    rec = supervisor.add_remote("ghosty", "http://h:9")

    import httpx

    def boom(url, timeout, **kw):
        raise httpx.HTTPError("connection refused")

    monkeypatch.setattr(httpx, "get", boom)
    reachable, version = supervisor.probe_remote(rec["id"])
    assert reachable is False and version == ""
    assert supervisor._probe_cache[rec["id"]][0] is False


def test_probe_remote_unknown_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    with pytest.raises(supervisor.FleetError):
        supervisor.probe_remote("nope")


def test_probe_card_without_version_keeps_last_known(tmp_path, monkeypatch):
    """A card with no/blank version (or unparseable JSON) must not clobber the
    last-known value — last-good wins until the remote reports something new."""
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    supervisor._probe_cache.clear()
    rec = supervisor.add_remote("ava", "http://h:9")
    supervisor._record_remote_version(rec["id"], "0.28.0")

    class NoVersionResp:
        status_code = 200

        def json(self):
            raise ValueError("not json")

    import httpx

    monkeypatch.setattr(httpx, "get", lambda url, timeout, **kw: NoVersionResp())
    supervisor.refresh_remote_probes()
    assert supervisor.remote_for_slug(rec["id"])["version"] == "0.28.0"
    assert next(a for a in supervisor.status() if a.get("remote"))["version"] == "0.28.0"


def test_remotes_lock_serializes_concurrent_adds(tmp_path, monkeypatch):
    """remotes.json RMW is FileLock-guarded (sibling of the fleet.json lock): two
    concurrent add_remote calls — e.g. two route handlers — must both land. The
    widened load→save window (sleep) loses one of them if the lock is ever dropped."""
    import threading

    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    orig_load = supervisor._load_remotes

    def slow_load():
        d = orig_load()
        supervisor.time.sleep(0.05)  # widen the read→write window
        return d

    monkeypatch.setattr(supervisor, "_load_remotes", slow_load)
    errs: list[Exception] = []

    def add(name, port):
        try:
            supervisor.add_remote(name, f"http://h:{port}")
        except Exception as e:  # noqa: BLE001 — surfaced below
            errs.append(e)

    threads = [threading.Thread(target=add, args=(n, p)) for n, p in (("r-one", 1), ("r-two", 2))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errs
    assert {r["name"] for r in supervisor.list_remotes()} == {"r-one", "r-two"}


# ── spin-down on host exit (version-coherence Axis 1) ─────────────────────────
def _multi_fleet(tmp_path, monkeypatch):
    """Fleet with INCREMENTING fake pids (distinct members) + a recording kill.
    Returns (alive set, killed list of (pid, force))."""
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    alive: set[int] = set()
    seq = {"n": 6000}
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(supervisor, "_alive", lambda pid: int(pid) in alive if pid else False)

    class FakeProc:
        returncode = None

        def __init__(self, *a, **k):
            seq["n"] += 1
            self.pid = seq["n"]
            alive.add(self.pid)

        def poll(self):  # boot watch: still running
            return None

    monkeypatch.setattr(supervisor.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(supervisor, "_is_our_agent", lambda pid: True)
    monkeypatch.setattr(supervisor, "_port_listening", lambda port, timeout=0.25: True)

    def fake_kill(pid, *, force):
        killed.append((int(pid), force))
        alive.discard(int(pid))  # the fake dies on its first (graceful) tree signal

    monkeypatch.setattr(supervisor, "signal_tree", fake_kill)
    return alive, killed


def test_shutdown_all_stops_every_member(tmp_path, monkeypatch):
    alive, _ = _multi_fleet(tmp_path, monkeypatch)
    for nm in ("a", "b", "c"):
        manager.create(nm)
        supervisor.start(nm)
    assert len(alive) == 3

    stopped = supervisor.shutdown_all(timeout=1.0)

    assert len(stopped) == 3
    assert not alive  # every member signalled dead
    # registry reaped — nothing running but the always-present host entry
    assert not any(s["running"] for s in supervisor.status() if not s.get("host"))


def test_shutdown_all_opt_out_keeps_members(tmp_path, monkeypatch):
    alive, killed = _multi_fleet(tmp_path, monkeypatch)
    monkeypatch.setenv("PROTOAGENT_FLEET_KEEP_MEMBERS_ON_EXIT", "1")
    manager.create("a")
    supervisor.start("a")

    assert supervisor.shutdown_all(timeout=1.0) == []  # opt-out → no-op
    assert len(alive) == 1 and not killed  # member untouched
    assert supervisor.is_running("a")


def test_shutdown_all_no_members_is_noop(tmp_path, monkeypatch):
    _multi_fleet(tmp_path, monkeypatch)  # mocks wired, nothing started
    # Empty registry — also the member-scope case (a member's own fleet.json is empty).
    assert supervisor.shutdown_all(timeout=1.0) == []


def test_shutdown_all_sigkills_straggler(tmp_path, monkeypatch):
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    alive: set[int] = set()
    seq = {"n": 7000}
    sigs: list[tuple[int, bool]] = []
    monkeypatch.setattr(supervisor, "_alive", lambda pid: int(pid) in alive if pid else False)

    class FakeProc:
        returncode = None

        def __init__(self, *a, **k):
            seq["n"] += 1
            self.pid = seq["n"]
            alive.add(self.pid)

        def poll(self):  # boot watch: still running
            return None

    monkeypatch.setattr(supervisor.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(supervisor, "_is_our_agent", lambda pid: True)
    monkeypatch.setattr(supervisor, "_port_listening", lambda port, timeout=0.25: True)

    stubborn: set[int] = set()

    def kill(pid, *, force):  # a stubborn member ignores the graceful ask; dies only on force
        sigs.append((int(pid), force))
        if force or int(pid) not in stubborn:
            alive.discard(int(pid))

    monkeypatch.setattr(supervisor, "signal_tree", kill)
    for nm in ("a", "b"):
        manager.create(nm)
        supervisor.start(nm)
    pid_a, pid_b = sorted(alive)
    stubborn.add(pid_a)

    assert len(supervisor.shutdown_all(timeout=0.2)) == 2  # both members reported stopped
    assert not alive  # the straggler was hard-killed after the bounded wait
    # Every member is asked gracefully (concurrently) before ANY hard kill, and only the
    # straggler is forced — the cooperative member is never SIGKILLed.
    assert sorted(sigs[:2]) == [(pid_a, False), (pid_b, False)]
    assert sigs[2:] == [(pid_a, True)]


# ── first-boot-after-update reconcile (version-coherence P2) ──────────────────
def test_start_stamps_spawner_version(fleet):
    from infra.paths import package_version

    manager.create("alpha", port=7890)
    supervisor.start("alpha")
    rec = next(iter(supervisor._load_state().values()))
    assert rec["version"] == package_version()
    entry = next(a for a in supervisor.status() if a["name"] == "alpha")
    assert entry["version"] == package_version()


def test_version_skew_warning_flags_and_clears(tmp_path, monkeypatch):
    """A live member spawned by an older binary is flagged; restarting it (so the
    current binary respawns it) clears the warning — no hub restart needed."""
    import infra.paths as paths_mod

    _multi_fleet(tmp_path, monkeypatch)
    monkeypatch.setattr(paths_mod, "package_version", lambda: "0.1.0")
    manager.create("a")
    supervisor.start("a")  # spawned at 0.1.0
    assert supervisor.version_skew_warning() is None  # versions match

    # "App update": this process now runs 0.2.0; the member still runs 0.1.0.
    monkeypatch.setattr(paths_mod, "package_version", lambda: "0.2.0")
    warn = supervisor.version_skew_warning()
    assert warn and "a (v0.1.0)" in warn and "0.2.0" in warn

    supervisor.stop("a")
    supervisor.start("a")  # respawned by the "new" binary
    assert supervisor.version_skew_warning() is None


def test_version_skew_flags_prestamp_records_as_unknown(tmp_path, monkeypatch):
    """A record written before version stamping existed can't be told apart from a
    stale one — flag it as unknown rather than assuming it's current."""
    _multi_fleet(tmp_path, monkeypatch)
    manager.create("a")
    supervisor.start("a")
    with supervisor._state_lock():
        state = supervisor._load_state()
        next(iter(state.values())).pop("version", None)
        supervisor._save_state(state)
    warn = supervisor.version_skew_warning()
    assert warn and "version unknown" in warn


# ── autostart roster (ADR 0072 slice) ────────────────────────────────────────
# A container recreate / host restart kills the detached member processes; the hub
# (re)starts every configured `fleet.autostart` member on boot so the declared crew
# comes back up instead of staying down until re-activated by hand.


class _Cfg:
    def __init__(self, roster):
        self.fleet_autostart = roster


def test_autostart_members_reads_config_then_env(monkeypatch):
    # Live config wins.
    monkeypatch.setattr(supervisor, "_live_config", lambda: _Cfg(["cindi", "matt"]))
    assert supervisor.autostart_members() == ["cindi", "matt"]

    # A comma-separated string (hand-edited YAML) is normalised, blanks dropped.
    monkeypatch.setattr(supervisor, "_live_config", lambda: _Cfg(" a , , b "))
    assert supervisor.autostart_members() == ["a", "b"]

    # No config → the PROTOAGENT_FLEET_AUTOSTART env fallback (comma-separated).
    monkeypatch.setattr(supervisor, "_live_config", lambda: None)
    monkeypatch.setenv("PROTOAGENT_FLEET_AUTOSTART", "x, y ,")
    assert supervisor.autostart_members() == ["x", "y"]

    # Nothing configured → empty (the common case; boot hook no-ops).
    monkeypatch.delenv("PROTOAGENT_FLEET_AUTOSTART", raising=False)
    assert supervisor.autostart_members() == []


def test_start_autostart_members_starts_declared(fleet, monkeypatch):
    manager.create("cindi", port=7891)
    manager.create("matt", port=7892)
    monkeypatch.setattr(supervisor, "autostart_members", lambda: ["cindi", "matt"])

    started = supervisor.start_autostart_members()
    assert set(started) == {"cindi", "matt"}
    assert supervisor.is_running("cindi") and supervisor.is_running("matt")


def test_start_autostart_skips_running_and_missing(fleet, monkeypatch):
    manager.create("cindi", port=7891)
    manager.create("matt", port=7892)
    supervisor.start("cindi")  # already up → must be skipped, not double-spawned
    # "ghost" has no workspace → skipped with a warning, never raises.
    monkeypatch.setattr(supervisor, "autostart_members", lambda: ["cindi", "ghost", "matt"])

    started = supervisor.start_autostart_members()
    assert started == ["matt"]  # only the down, existing member is (re)started
    assert supervisor.is_running("matt")


def test_start_autostart_no_roster_is_noop(fleet, monkeypatch):
    monkeypatch.setattr(supervisor, "autostart_members", lambda: [])
    assert supervisor.start_autostart_members() == []


def test_start_autostart_is_hub_only_even_with_inherited_env(fleet, monkeypatch):
    # A member inherits the hub's PROTOAGENT_FLEET_AUTOSTART, so the roster is non-empty
    # inside a member too. Acting on it would scan the member's own (empty) workspaces root
    # and warn "no workspace <id> — skipping" for every id. It must bail before that.
    manager.create("cindi", port=7891)
    monkeypatch.setattr(supervisor, "autostart_members", lambda: ["cindi", "matt"])
    monkeypatch.setattr(supervisor.manager, "is_workspace_member", lambda: True)

    assert supervisor.start_autostart_members() == []
    assert not supervisor.is_running("cindi")  # nothing spawned inside a member


def _fake_slow_start(monkeypatch, *, delay=0.2):
    """A stand-in start() that tracks how many boots overlap."""
    import threading as _th

    lock, live, peak, order = _th.Lock(), [0], [0], []

    def _start(ident, **_kw):
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
            order.append(ident)
        time.sleep(delay)
        with lock:
            live[0] -= 1
        return {}

    monkeypatch.setattr(supervisor, "start", _start)
    monkeypatch.setattr(supervisor, "is_running", lambda _i: False)
    monkeypatch.setattr(supervisor.manager, "_find", lambda _i: {"id": _i})
    return peak, order


def test_start_autostart_boots_a_few_at_a_time(fleet, monkeypatch):
    # Serial boots made an 8-member hub take about a minute; all at once spikes the host.
    roster = [f"m{i}" for i in range(7)]
    monkeypatch.setattr(supervisor, "autostart_members", lambda: roster)
    peak, _order = _fake_slow_start(monkeypatch)

    began = time.monotonic()
    started = supervisor.start_autostart_members(concurrency=3)
    elapsed = time.monotonic() - began

    assert started == roster  # roster order, whatever order the boots finished in
    assert peak[0] == 3
    assert elapsed < 7 * 0.2  # overlapped, not serial


def test_start_autostart_launches_nothing_after_stop(fleet, monkeypatch):
    import threading as _th

    monkeypatch.setattr(supervisor, "autostart_members", lambda: ["a", "b", "c", "d"])
    _peak, order = _fake_slow_start(monkeypatch, delay=0.3)
    stop = _th.Event()
    _th.Timer(0.1, stop.set).start()  # the hub begins shutting down mid-roster

    started = supervisor.start_autostart_members(stop=stop, concurrency=1)

    assert started == ["a"] == order  # the in-flight boot finishes; nothing new launches


def test_start_spawns_nothing_once_the_hub_is_stopping(fleet):
    # Checked under the fleet.json lock shutdown_all takes, so a start can't land after it.
    import threading as _th

    manager.create("cindi", port=7891)
    stop = _th.Event()
    stop.set()
    assert supervisor.start("cindi", stop=stop)["cancelled"] is True
    assert not supervisor.is_running("cindi")


def test_reconcile_on_boot_stamps_and_returns_previous(tmp_path, monkeypatch):
    import infra.paths as paths_mod

    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(paths_mod, "package_version", lambda: "0.1.0")
    assert supervisor.reconcile_on_boot() == ""  # first boot — no stamp yet
    assert supervisor._version_stamp_path().read_text().strip() == "0.1.0"
    assert supervisor.reconcile_on_boot() == "0.1.0"  # same version, stamp stable

    monkeypatch.setattr(paths_mod, "package_version", lambda: "0.2.0")
    assert supervisor.reconcile_on_boot() == "0.1.0"  # the update is visible once…
    assert supervisor._version_stamp_path().read_text().strip() == "0.2.0"  # …then re-stamped


# ── boot-failure feedback (#1565 fallout) ─────────────────────────────────────
# A member that dies at boot used to report `running: true` (the pid existed for a
# moment) and just show up dead on the next poll — the reason lived only in
# agent.log, which nothing surfaced. start() now watches the fresh spawn and raises
# with the log tail; these run REAL subprocesses (no FakeProc) to prove it.


def _real_spawn_env(tmp_path, monkeypatch, argv):
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(manager, "run_exec", lambda ident, passthrough: ({}, argv))


def test_start_surfaces_boot_death(tmp_path, monkeypatch):
    import sys

    _real_spawn_env(
        tmp_path,
        monkeypatch,
        [sys.executable, "-c", "import sys; sys.stderr.write('kaboom: unrecognized arguments'); sys.exit(3)"],
    )
    ws = manager.create("dies", port=_free_port())  # free port — nothing binds it; the child exits first
    with pytest.raises(supervisor.FleetError) as exc:
        supervisor.start("dies")
    msg = str(exc.value)
    assert "exit code 3" in msg and "kaboom" in msg  # the reason, not a generic failure
    assert not supervisor.is_running("dies")  # the dead entry was reaped, not left as a zombie
    assert (tmp_path / "ws" / ws["id"] / "agent.log").exists()


def test_start_returns_once_port_binds(tmp_path, monkeypatch):
    import sys

    port = _free_port()  # a genuinely free port for the fake member to bind
    child = f"import socket,time\ns=socket.socket(); s.bind(('127.0.0.1',{port})); s.listen(1)\ntime.sleep(30)\n"
    _real_spawn_env(tmp_path, monkeypatch, [sys.executable, "-c", child])
    manager.create("binds", port=port)
    t0 = time.monotonic()
    try:
        rec = supervisor.start("binds")
        assert rec["running"] and not rec["already"]
        assert time.monotonic() - t0 < supervisor._BOOT_WATCH_SECONDS  # early exit on bind, not the full watch
    finally:
        try:
            kill_tree(rec["pid"])
        except (OSError, UnboundLocalError):
            pass


def test_up_reports_boot_death_and_continues(tmp_path, monkeypatch):
    import sys

    _real_spawn_env(tmp_path, monkeypatch, [sys.executable, "-c", "raise SystemExit(2)"])
    manager.create("brokey", port=_free_port())
    rows = supervisor.up(["brokey"])  # must not raise — the row carries the error
    assert rows[0]["name"] == "brokey" and rows[0]["running"] is False
    assert "exit code 2" in rows[0]["error"]


# ── member self-report on the host entry (#1708) ──────────────────────────────
def test_host_entry_member_flag(fleet, monkeypatch):
    """A spawned workspace member self-reports ``member: True`` on its own /api/fleet
    host entry (the console's signal to gate hub-only affordances); a hub/standalone
    host entry doesn't carry the key at all — the payload shape is unchanged for them."""
    host = next(a for a in supervisor.status() if a.get("host"))
    assert "member" not in host  # hub/standalone: no new field

    monkeypatch.setattr(manager, "is_workspace_member", lambda: True)
    host = next(a for a in supervisor.status() if a.get("host"))
    assert host["member"] is True


def _env_capturing_fleet(tmp_path, monkeypatch):
    """Like the ``fleet`` fixture but captures the env passed to Popen, so a test can
    assert what the spawned child inherits."""
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    alive: set[int] = set()
    captured: dict = {}
    monkeypatch.setattr(supervisor, "_alive", lambda pid: int(pid) in alive if pid else False)

    class FakeProc:
        returncode = None

        def __init__(self, *a, **k):
            self.pid = 99001
            alive.add(99001)
            captured["env"] = k.get("env", {})

        def poll(self):
            return None

    monkeypatch.setattr(supervisor.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(supervisor, "_is_our_agent", lambda pid: True)
    monkeypatch.setattr(supervisor, "_port_listening", lambda port, timeout=0.25: True)
    return captured


def test_spawned_member_is_closed_with_fleet_token(tmp_path, monkeypatch):
    """ADR 0089 D5: a hub-spawned member REQUIRES a credential — it no longer runs open on
    loopback (that was the local-process RCE hole). It does NOT inherit the hub's raw inbound
    A2A_AUTH_TOKEN; the fleet service token becomes its bearer (delivered by env, so
    ``workspace new --from`` can't copy it) and is also injected as PROTOAGENT_FLEET_TOKEN. The
    hub proxy, the delegate adapters, and the member's own self-POSTs all present this token,
    so PROTOAGENT_ALLOW_OPEN is unnecessary and dropped."""
    import graph.fleet.service_token as st

    monkeypatch.setattr(st, "resolve_service_token", lambda: "fleet-xyz")
    captured = _env_capturing_fleet(tmp_path, monkeypatch)
    monkeypatch.setenv("A2A_AUTH_TOKEN", "hub-inbound-secret")  # the hub's own inbound token
    monkeypatch.setenv("PROTOAGENT_ALLOW_OPEN", "1")  # hub is open; the member must not inherit it
    manager.create("beta", port=7891)

    supervisor.start("beta")

    env = captured["env"]
    assert env["A2A_AUTH_TOKEN"] == "fleet-xyz"  # the fleet token, NOT the hub's "hub-inbound-secret"
    assert env["PROTOAGENT_FLEET_TOKEN"] == "fleet-xyz"  # also accepted via the _FLEET tier
    assert "PROTOAGENT_ALLOW_OPEN" not in env  # dropped — a credential now gates the surface


def test_spawned_member_does_not_inherit_hub_delegation_key(tmp_path, monkeypatch, delegation_env):
    """Member startup cannot reuse the hub's environment or persisted signing seed."""
    from infra.paths import reset_instance_paths

    captured = _env_capturing_fleet(tmp_path, monkeypatch)
    hub_public_key = delegation_env.public_key_b64()
    hub_root = manager.workspaces_root()
    workspace = manager.create("beta", port=7891)

    supervisor.start("beta")

    env = captured["env"]
    assert env["PROTOAGENT_FLEET_DELEGATION_PUBKEY"] == hub_public_key
    assert env["PROTOAGENT_FLEET_MEMBER_SLUG"] == workspace["id"]
    assert "PROTOAGENT_FLEET_DELEGATION_SEED" not in env
    assert "PROTOAGENT_WORKSPACES_DIR" not in env
    # Resolve paths as the child does, with the actual environment passed to Popen.
    with monkeypatch.context() as child:
        child.setattr(supervisor.os, "environ", env)
        reset_instance_paths()
        try:
            assert manager.workspaces_root() == Path(env["PROTOAGENT_HOME"]) / "workspaces"
            assert manager.workspaces_root() != hub_root
        finally:
            reset_instance_paths()


def test_spawned_member_keeps_explicit_workspace_token(tmp_path, monkeypatch):
    """If the workspace's OWN run_exec env sets A2A_AUTH_TOKEN, that's an explicit per-team
    token and must be preserved (only the INHERITED hub token is stripped)."""
    captured = _env_capturing_fleet(tmp_path, monkeypatch)
    monkeypatch.setenv("A2A_AUTH_TOKEN", "hub-inbound-secret")
    manager.create("gamma", port=7892)

    real_run_exec = manager.run_exec

    def run_exec_with_token(wid, extra):
        env, argv = real_run_exec(wid, extra)
        env["A2A_AUTH_TOKEN"] = "team-own-token"
        return env, argv

    monkeypatch.setattr(supervisor.manager, "run_exec", run_exec_with_token)
    supervisor.start("gamma")

    assert captured["env"].get("A2A_AUTH_TOKEN") == "team-own-token"  # explicit token wins


def test_member_advertises_a2a_tenant_url(tmp_path, monkeypatch):
    """A2A URL-based multi-tenancy: a hub-spawned member's A2A_PUBLIC_URL is the hub's
    public URL + its ``/agents/<id>`` tenant sub-path — so its agent-card interface url
    (``_a2a_card_url`` = ``{A2A_PUBLIC_URL}/a2a``) resolves to the member's own proxied
    route, not the hub root that every member would otherwise collide on."""
    captured = _env_capturing_fleet(tmp_path, monkeypatch)
    monkeypatch.setenv("A2A_PUBLIC_URL", "http://ava:7871")
    manager.create("delta", port=7893)

    r = supervisor.start("delta")

    assert captured["env"]["A2A_PUBLIC_URL"] == f"http://ava:7871/agents/{r['id']}"


def test_member_tenant_url_strips_hub_trailing_slash(tmp_path, monkeypatch):
    """A trailing slash on the hub's public URL doesn't double up in the tenant path."""
    captured = _env_capturing_fleet(tmp_path, monkeypatch)
    monkeypatch.setenv("A2A_PUBLIC_URL", "http://ava:7871/")
    manager.create("eta", port=7896)

    r = supervisor.start("eta")

    assert captured["env"]["A2A_PUBLIC_URL"] == f"http://ava:7871/agents/{r['id']}"


def test_member_tenant_url_noop_without_hub_public_url(tmp_path, monkeypatch):
    """No hub A2A_PUBLIC_URL (local/desktop run) → nothing injected; the member falls back
    to advertising its bound loopback port, which is already per-member."""
    captured = _env_capturing_fleet(tmp_path, monkeypatch)
    monkeypatch.delenv("A2A_PUBLIC_URL", raising=False)
    manager.create("epsilon", port=7894)

    supervisor.start("epsilon")

    assert "A2A_PUBLIC_URL" not in captured["env"]


def test_member_tenant_url_respects_explicit_workspace_override(tmp_path, monkeypatch):
    """If the workspace's own run_exec env sets A2A_PUBLIC_URL, that explicit value is kept
    (only the INHERITED hub root is rewritten to the tenant path)."""
    captured = _env_capturing_fleet(tmp_path, monkeypatch)
    monkeypatch.setenv("A2A_PUBLIC_URL", "http://ava:7871")
    manager.create("zeta", port=7895)

    real_run_exec = manager.run_exec

    def run_exec_with_url(wid, extra):
        env, argv = real_run_exec(wid, extra)
        env["A2A_PUBLIC_URL"] = "http://custom:9999/base"
        return env, argv

    monkeypatch.setattr(supervisor.manager, "run_exec", run_exec_with_url)
    supervisor.start("zeta")

    assert captured["env"]["A2A_PUBLIC_URL"] == "http://custom:9999/base"  # explicit wins


def test_spawned_member_inherits_br_bin(tmp_path, monkeypatch):
    """The desktop shell hands the bundled beads-rust path to the sidecar as BR_BIN
    (#3236); a hub-spawned member must inherit it through the ``{**os.environ, **env}``
    merge — that's what makes EVERY desktop member's project_board resolve the same
    distributed binary (br.source "env") instead of each starting its own auto-fetch."""
    captured = _env_capturing_fleet(tmp_path, monkeypatch)
    monkeypatch.setenv("BR_BIN", "/Applications/protoAgent.app/Contents/MacOS/br")
    manager.create("kappa", port=7899)

    supervisor.start("kappa")

    assert captured["env"]["BR_BIN"] == "/Applications/protoAgent.app/Contents/MacOS/br"


def test_spawned_member_gets_own_agent_name(tmp_path, monkeypatch):
    """A hub-spawned member must NOT inherit the hub's AGENT_NAME — else it runs under the
    hub's name in every AGENT_NAME-namespaced subsystem (metrics prefix, trace tags,
    scheduler storage, ``<AGENT_NAME>_API_KEY`` lookups). It gets its own workspace name."""
    captured = _env_capturing_fleet(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENT_NAME", "jon")
    manager.create("theta", port=7897)

    supervisor.start("theta")

    assert captured["env"]["AGENT_NAME"] == "theta"


def test_spawned_member_agent_name_respects_explicit_workspace_override(tmp_path, monkeypatch):
    """If the workspace's own run_exec env sets AGENT_NAME, that explicit value is kept
    (mirrors the A2A_AUTH_TOKEN / A2A_PUBLIC_URL override rule)."""
    captured = _env_capturing_fleet(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENT_NAME", "jon")
    manager.create("iota", port=7898)

    real_run_exec = manager.run_exec

    def run_exec_with_name(wid, extra):
        env, argv = real_run_exec(wid, extra)
        env["AGENT_NAME"] = "custom-name"
        return env, argv

    monkeypatch.setattr(supervisor.manager, "run_exec", run_exec_with_name)
    supervisor.start("iota")

    assert captured["env"]["AGENT_NAME"] == "custom-name"  # explicit wins


# ── stop() must not claim a stop it didn't achieve (#2286) ────────────────────
def _ps_returning(monkeypatch, command_line: str):
    """Stub `ps -o command= -p <pid>` so _is_our_agent sees a chosen command line."""

    class _Res:
        stdout = command_line

    monkeypatch.setattr(supervisor.subprocess, "run", lambda *a, **k: _Res())


def test_is_our_agent_recognizes_the_frozen_sidecar(monkeypatch):
    """The desktop sidecar is launched as the bare binary (manager._server_argv() under
    `sys.frozen`), so it carries neither `-m server` nor `python`. Missing it made every
    frozen member read as "not ours" — the #2286 root cause."""
    _ps_returning(monkeypatch, "/Applications/protoAgent.app/Contents/MacOS/protoagent-server --port 7875\n")
    assert supervisor._is_our_agent(52868)


def test_is_our_agent_still_recognizes_a_source_checkout(monkeypatch):
    _ps_returning(monkeypatch, "/usr/bin/python3 -m server --port 7871\n")
    assert supervisor._is_our_agent(4242)


def test_is_our_agent_rejects_an_unrelated_process(monkeypatch):
    """The #10 pid-reuse guard must keep rejecting things that aren't ours."""
    _ps_returning(monkeypatch, "/usr/sbin/cupsd -l\n")
    assert not supervisor._is_our_agent(4242)


def test_stop_reports_failure_and_restores_entry_when_process_survives(fleet, monkeypatch):
    """A process that survives SIGTERM *and* SIGKILL must be reported honestly, and its
    registry entry restored — deregistering a live member leaves an orphan that is
    invisible to the hub yet still holding its port (#2286)."""
    manager.create("stubborn", port=7891)
    supervisor.start("stubborn")
    monkeypatch.setattr(supervisor, "signal_tree", lambda pid, *, force: None)  # ignores every signal
    monkeypatch.setattr(supervisor, "_KILL_GRACE", 0.05)

    res = supervisor.stop("stubborn", timeout=0.1)

    assert res["stopped"] is False
    assert "still running" in res["reason"] and "99001" in res["reason"]  # names the pid to kill
    assert supervisor.is_running("stubborn")  # entry restored, not silently dropped


def test_stop_reports_success_when_the_process_actually_exits(fleet):
    manager.create("compliant", port=7892)
    supervisor.start("compliant")

    res = supervisor.stop("compliant")

    assert res["stopped"] is True and "reason" not in res
    assert not supervisor.is_running("compliant")


def test_stop_on_a_recycled_pid_reaps_without_signalling(fleet, monkeypatch):
    """pid reuse (#10): the pid isn't ours, so OUR member is genuinely gone. Reaping is
    correct and `stopped` is true — but the response says no signal was sent."""
    manager.create("recycled", port=7893)
    supervisor.start("recycled")
    monkeypatch.setattr(supervisor, "_is_our_agent", lambda pid: False)
    signalled: list[int] = []
    monkeypatch.setattr(supervisor, "signal_tree", lambda pid, *, force: signalled.append(pid))

    res = supervisor.stop("recycled")

    assert res["stopped"] is True and "no signal sent" in res["note"]
    assert signalled == []


def _write_remotes(tmp_path, payload) -> None:
    """Put a raw remotes.json on disk — the file an operator can hand-edit."""
    import json

    root = manager.workspaces_root()
    root.mkdir(parents=True, exist_ok=True)
    (root / "remotes.json").write_text(json.dumps(payload))


def test_status_reports_a_malformed_remote_instead_of_raising(tmp_path, monkeypatch):
    """A hand-edited remotes.json must not take the whole roster down (#3018).

    ``status()`` is the FIRST read of every console fleet surface — /api/fleet
    and the telemetry rollup both start there — so a KeyError on one record used
    to cost an HTTP 500 carrying every healthy member's data with it. Each class
    of damage a real file can carry is exercised here against the real loader.
    """
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    supervisor._probe_cache.clear()
    _write_remotes(
        tmp_path,
        {
            # No url: the operator deleted the field (or an older schema never
            # wrote one). Reportable — it just can't be dialed.
            "no-url": {"id": "no-url", "name": "ava", "label": "Ava"},
            # No id: recoverable from the registry key, which IS the slug.
            "no-id": {"name": "bo", "url": "http://100.64.0.9:7870"},
            # Not a record at all: nothing to recover, so it's dropped.
            "junk": "not-a-record",
        },
    )

    rows = {a["id"]: a for a in supervisor.status() if a.get("remote")}

    assert set(rows) == {"no-url", "no-id"}  # the junk value is dropped, not fatal
    assert rows["no-url"] == {
        "name": "ava",
        "label": "Ava",
        "id": "no-url",
        "port": None,
        "pid": None,
        "running": False,  # never probed, never reachable — which is the truth
        "bundle": "",
        "remote": True,
        "url": "",
        "version": "",
        "a2a": None,  # no url ⇒ no endpoint to advertise, rather than "/a2a"
        "auth": "none",  # no token stored ⇒ nothing to verify (ADR 0113 D5)
    }
    assert rows["no-id"]["name"] == "bo" and rows["no-id"]["url"] == "http://100.64.0.9:7870"
    # The same records must not blow up the probe sweep either — /api/fleet runs
    # it over every remote BEFORE reading the roster, so a raise there would 500
    # the surface just as surely.
    import httpx

    monkeypatch.setattr(httpx, "get", lambda url, timeout, **kw: (_ for _ in ()).throw(httpx.ConnectError("down")))
    supervisor.refresh_remote_probes()
    assert supervisor._probe_cache["no-url"][0] is False


def test_list_shaped_remotes_file_is_treated_as_empty(tmp_path, monkeypatch):
    """remotes.json holding a JSON LIST parses fine, then breaks every reader on
    the first ``.values()`` — an AttributeError that used to escape ``status()``
    as a 500 (#3018). The registry is an ``{id: record}`` map; a wrong-shaped
    top level is unrecoverable, so it degrades to empty like an unreadable file.
    """
    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    _write_remotes(tmp_path, [{"id": "r1", "url": "http://h:1"}])

    assert supervisor.list_remotes() == []
    rows = supervisor.status()
    assert not any(a.get("remote") for a in rows)
    assert rows[0]["host"] is True  # the host still reports, which is the point
    supervisor.refresh_remote_probes()  # and the probe sweep is a no-op, not a raise


def test_hub_startup_does_not_wait_for_the_fleet():
    """Awaited in the startup hook, autostart held the whole hub until every member had
    bound its port (about a minute for 8). It runs as a task now, app.loaded fires once it
    finishes, and shutdown stops the roster before spinning members down. The hooks are
    nested in app construction, so this checks their parsed bodies."""
    import ast
    import inspect

    import server

    tree = ast.parse(inspect.getsource(server))
    hooks = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)}
    startup, boot, shutdown = hooks["_scheduler_startup"], hooks["_fleet_boot"], hooks["_scheduler_shutdown"]

    def _src(node):
        return ast.get_source_segment(inspect.getsource(server), node) or ""

    assert "start_autostart_members" not in _src(startup)
    assert "create_task(_fleet_boot())" in _src(startup)
    assert "start_autostart_members, stop=_FLEET_BOOT_STOP" in _src(boot)
    assert '"app_loaded"' in _src(boot) and '"app_loaded"' not in _src(startup)
    down = _src(shutdown)
    assert down.index("_FLEET_BOOT_STOP.set()") < down.index("_sup.shutdown_all")
    assert down.index("_FLEET_BOOT_TASK.cancel()") < down.index("_sup.shutdown_all")


def test_member_does_not_inherit_the_hubs_public_console_url(tmp_path, monkeypatch):
    """ADR 0121 D2: the public console URL is per agent. A member inheriting the hub's would
    offer the HUB's hostname as its own pairing address."""
    captured = _env_capturing_fleet(tmp_path, monkeypatch)
    monkeypatch.setenv("PROTOAGENT_PUBLIC_CONSOLE_URL", "https://hub.example.com")
    manager.create("theta", port=7897)

    supervisor.start("theta")

    assert "PROTOAGENT_PUBLIC_CONSOLE_URL" not in captured["env"]


def test_member_keeps_its_own_public_console_url(tmp_path, monkeypatch):
    captured = _env_capturing_fleet(tmp_path, monkeypatch)
    monkeypatch.setenv("PROTOAGENT_PUBLIC_CONSOLE_URL", "https://hub.example.com")
    manager.create("iota", port=7898)
    real_run_exec = manager.run_exec

    def run_exec_with_url(wid, extra):
        env, argv = real_run_exec(wid, extra)
        env["PROTOAGENT_PUBLIC_CONSOLE_URL"] = "https://iota.example.com"
        return env, argv

    monkeypatch.setattr(supervisor.manager, "run_exec", run_exec_with_url)
    supervisor.start("iota")

    assert captured["env"]["PROTOAGENT_PUBLIC_CONSOLE_URL"] == "https://iota.example.com"


def test_start_moves_a_member_off_a_port_another_process_holds(fleet):
    """killteamCoach recorded :7871; a dev server already held it. start() spawned onto the
    taken port, the boot watch read the dev server's socket as "up", and the child died at
    bind. Now start() moves the member to a free port before spawning."""
    with socket.socket() as squatter:
        squatter.bind(("127.0.0.1", 0))
        squatter.listen()
        held = squatter.getsockname()[1]
        manager.create("alpha", port=held)

        r = supervisor.start("alpha")

    assert r["running"] and r["port_moved_from"] == held and r["port"] != held
    assert manager._find("alpha")["port"] == r["port"]  # recorded, so the next start uses it


def _squat(port: int | None = None) -> socket.socket:
    s = socket.socket()
    s.bind(("127.0.0.1", port or 0))
    s.listen()
    return s


def test_start_waits_for_its_own_old_process_to_release_the_port(fleet, monkeypatch):
    """#4479: a plain stop -> start moved projectManager :7875 -> :7872 because the member's
    own old tree still held :7875 when start() probed it, and it was free seconds later.
    A port that frees within the grace keeps the member where it was. Real socket."""
    import threading

    monkeypatch.setattr(supervisor, "_PORT_RELEASE_GRACE_SECONDS", 5.0)
    squatter = _squat()
    held = squatter.getsockname()[1]
    manager.create("alpha", port=held)
    timer = threading.Timer(0.3, squatter.close)  # the old process lets go a moment later
    timer.start()
    try:
        t0 = time.monotonic()
        r = supervisor.start("alpha")
        waited = time.monotonic() - t0
    finally:
        timer.cancel()
        squatter.close()

    assert r["running"] and r["port"] == held and "port_moved_from" not in r
    assert manager._find("alpha")["port"] == held
    assert 0.2 < waited < 4.0  # waited for the release, returned early once it came


def _time_wait_port() -> int:
    """A port with no listener but a server-side TIME_WAIT connection, what a member that
    served traffic leaves behind when it stops. A plain bind (``_port_is_free``) fails on it."""
    ls = _squat()
    port = ls.getsockname()[1]
    client = socket.create_connection(("127.0.0.1", port))
    served, _ = ls.accept()
    served.close()  # the server closes first, so the TIME_WAIT sits on `port`
    client.recv(1)
    client.close()
    ls.close()
    return port


def test_start_keeps_a_port_left_only_in_time_wait(fleet, monkeypatch):
    """#4479, the live case: projectManager stopped at 01:20:09 (its process finished), and
    the start at 01:20:13 still moved it, because its port was all TIME_WAIT from the hub's
    proxy polling. Nothing listens there, and the member's own SO_REUSEADDR bind succeeds,
    so it keeps its port, without waiting out the grace. Real sockets, real probe."""
    monkeypatch.setattr(supervisor, "_port_listening", _REAL_PORT_LISTENING)
    monkeypatch.setattr(supervisor, "_BOOT_WATCH_SECONDS", 0.2)  # the fake child never binds
    monkeypatch.setattr(supervisor, "_PORT_RELEASE_GRACE_SECONDS", 5.0)
    port = _time_wait_port()
    if manager._port_is_free(port):
        pytest.skip("this platform lets a plain bind reuse a TIME_WAIT port")
    manager.create("alpha", port=port)

    t0 = time.monotonic()
    r = supervisor.start("alpha")

    assert r["port"] == port and "port_moved_from" not in r
    assert time.monotonic() - t0 < 2.0


def test_start_moves_only_after_the_grace_runs_out(fleet):
    """A port still held when the grace ends is genuinely someone else's: move (#4423)."""
    with _squat() as squatter:
        held = squatter.getsockname()[1]
        manager.create("alpha", port=held)
        t0 = time.monotonic()
        r = supervisor.start("alpha")
        waited = time.monotonic() - t0

    assert r["port_moved_from"] == held and r["port"] != held
    assert waited >= supervisor._PORT_RELEASE_GRACE_SECONDS


def test_start_skips_the_grace_when_the_member_is_already_running(fleet, monkeypatch):
    """A running member holds its own port: start() is the no-op, with no wait."""
    port = _free_port()
    manager.create("alpha", port=port)
    supervisor.start("alpha")
    monkeypatch.setattr(supervisor, "_PORT_RELEASE_GRACE_SECONDS", 30.0)
    with _squat(port):  # the member's own listener
        t0 = time.monotonic()
        r = supervisor.start("alpha")
        assert time.monotonic() - t0 < 1.0
    assert r["already"] and r["port"] == port


def test_the_port_grace_holds_neither_the_state_lock_nor_the_event_loop(fleet, monkeypatch):
    """The wait runs before the fleet.json lock (its 5 s timeout would fail other ops) and,
    with start() run via asyncio.to_thread as the routes do, the loop keeps ticking."""
    import asyncio

    monkeypatch.setattr(supervisor, "_PORT_RELEASE_GRACE_SECONDS", 1.0)
    squatter = _squat()
    held = squatter.getsockname()[1]
    manager.create("alpha", port=held)
    lock_free_during_wait: list[bool] = []

    def probe_lock():
        lock = supervisor._state_lock()
        lock.timeout = 0.2
        try:
            with lock:
                lock_free_during_wait.append(True)
        except Exception:
            lock_free_during_wait.append(False)

    async def run() -> tuple[dict, int]:
        ticks = 0
        task = asyncio.create_task(asyncio.to_thread(supervisor.start, "alpha"))
        await asyncio.sleep(0.3)
        await asyncio.to_thread(probe_lock)
        while not task.done():
            ticks += 1
            await asyncio.sleep(0.02)
        return await task, ticks

    try:
        r, ticks = asyncio.run(run())
    finally:
        squatter.close()

    assert lock_free_during_wait == [True]
    assert ticks > 10  # the loop ran throughout the ~1 s wait
    assert r["port_moved_from"] == held


def test_start_keeps_a_free_recorded_port(fleet):
    port = _free_port()
    manager.create("alpha", port=port)

    r = supervisor.start("alpha")

    assert r["port"] == port and "port_moved_from" not in r


# ── agent.log rotation at spawn (#4624) ─────────────────────────────────────────


def test_rotate_log_shifts_generations_when_over_the_cap(tmp_path):
    from graph.fleet.supervisor import _rotate_log

    log = tmp_path / "agent.log"
    log.write_text("x" * 50)
    (tmp_path / "agent.log.1").write_text("gen1")
    (tmp_path / "agent.log.2").write_text("gen2")
    (tmp_path / "agent.log.3").write_text("gen3, dropped")

    assert _rotate_log(log, max_bytes=10, keep=3) is True

    assert not log.exists()
    assert (tmp_path / "agent.log.1").read_text() == "x" * 50
    assert (tmp_path / "agent.log.2").read_text() == "gen1"
    assert (tmp_path / "agent.log.3").read_text() == "gen2"
    assert not (tmp_path / "agent.log.4").exists()


def test_rotate_log_leaves_a_small_or_missing_log_alone(tmp_path):
    from graph.fleet.supervisor import _rotate_log

    log = tmp_path / "agent.log"
    assert _rotate_log(log, max_bytes=10) is False
    log.write_text("short")
    assert _rotate_log(log, max_bytes=10) is False
    assert log.read_text() == "short"
    assert not (tmp_path / "agent.log.1").exists()


def test_rotate_log_never_raises_when_a_rename_fails(tmp_path, monkeypatch):
    from pathlib import Path

    from graph.fleet.supervisor import _rotate_log

    log = tmp_path / "agent.log"
    log.write_text("x" * 50)

    def refuse(self, target):
        raise PermissionError("held by another process")

    monkeypatch.setattr(Path, "replace", refuse)
    assert _rotate_log(log, max_bytes=10) is False
    assert log.read_text() == "x" * 50


# ── exit capture (#5533): the record a later exit quotes its log tail from ────
def test_start_stamps_the_log_offset_and_a_clean_stop_records_no_exit(fleet):
    ws = manager.create("offs", port=_free_port())
    log_path = Path(ws["path"]) / "agent.log"
    log_path.write_text("an earlier run\n")
    supervisor.start("offs")
    rec = supervisor._load_state()[ws["id"]]
    assert rec["log_offset"] == log_path.stat().st_size  # this run starts after the old lines

    supervisor.stop("offs")
    supervisor.status()
    assert supervisor.collect_exits() == []

    # Dying WITHOUT a stop is the exit: only this run's lines are quoted.
    supervisor.start("offs")
    log_path.write_text("an earlier run\nthis run died\n")
    fleet.clear()
    supervisor.status()
    assert [x["log_tail"] for x in supervisor.collect_exits()] == ["this run died"]


def test_health_sweep_keeps_last_ok_at_through_a_failed_probe(tmp_path, monkeypatch):
    """#5868: ``last_ok_at`` is the last PASSED check; a failed sweep moves only ``checked_at``."""
    from types import SimpleNamespace

    monkeypatch.setenv("PROTOAGENT_WORKSPACES_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(supervisor, "_health", {})
    monkeypatch.setattr(supervisor, "_last_sweep", None)
    monkeypatch.setattr(supervisor, "_sweep_threshold", None)
    monkeypatch.setattr(supervisor, "_unclaimed_changes", [])
    monkeypatch.setattr(supervisor, "_probe_cache", {})
    monkeypatch.setattr(supervisor, "_PROBE_TTL", 0)
    monkeypatch.setattr(supervisor, "_alive", lambda pid: pid == 123)
    ws = manager.create("coder", port=7879)
    supervisor._save_state({ws["id"]: {"pid": 123, "port": 7879}})
    remote = supervisor.add_remote("remote", "http://remote:7870")
    healthy = {"ok": True, "age": 0.0}
    # Keep probe and sweep on the same clock. A Windows monotonic tick between
    # them can otherwise backdate the remote check past the preceding sweep.
    now = 100.0
    monkeypatch.setattr(supervisor, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(supervisor, "datetime", SimpleNamespace(now=lambda tz: datetime.fromtimestamp(now, tz)))

    def probe(rec, timeout, **kw):
        supervisor._probe_cache[rec["id"]] = (healthy["ok"], now - healthy["age"])
        return healthy["ok"], ""

    monkeypatch.setattr(supervisor, "_probe_one", probe)

    def records():
        return {h["id"]: h for h in supervisor.member_health()}

    supervisor.health_sweep(3)
    ok = records()
    for mid in (ws["id"], remote["id"]):
        assert ok[mid]["last_ok_at"] is not None
        assert ok[mid]["last_ok_at"] == ok[mid]["checked_at"]

    healthy["ok"] = False
    now += 1
    supervisor.health_sweep(3)
    failed = records()
    for mid in (ws["id"], remote["id"]):
        assert failed[mid]["last_ok_at"] == ok[mid]["last_ok_at"]  # not moved to the failing sweep
        assert failed[mid]["checked_at"] > ok[mid]["checked_at"]
        assert failed[mid]["failures"] == 1 and failed[mid]["state"] == "healthy"  # threshold unchanged

    healthy["ok"] = True
    healthy["age"] = 30.0  # the remote's passing probe finished 30s before this sweep read it
    now += 60
    supervisor.health_sweep(3)
    back = records()
    for mid in (ws["id"], remote["id"]):
        assert back[mid]["last_ok_at"] == back[mid]["checked_at"]
    # last_ok_at is the PROBE's time, not the sweep's: the local probe ran during the sweep,
    # the remote's 30s earlier.
    assert back[ws["id"]]["last_ok_at"] == datetime.fromtimestamp(now, timezone.utc).isoformat()
    assert back[remote["id"]]["last_ok_at"] == datetime.fromtimestamp(now - 30, timezone.utc).isoformat()
