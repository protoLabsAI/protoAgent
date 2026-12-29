"""Tests for the orgchart plugin — roster assembly, the cached crawl, and the view contract."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess

import httpx
import pytest

from graph.plugins.testkit import FakeRegistry
from plugins.orgchart import register
from plugins.orgchart import topology as topo


@pytest.fixture(autouse=True)
def _fresh_caches(monkeypatch):
    # The topology overlays delegation rows from ``STATE.ledger_store``. A test that booted
    # the agent earlier on this xdist worker leaves a real ledger there, and anything that
    # delegated since (a background ``researcher`` job) then draws as extra ``subagent:*``
    # nodes — node counts and crawl caps here drift with test order (seen on #3939's CI).
    # Start every test with no ledger; a test of the work overlay sets its own.
    from runtime.state import STATE

    monkeypatch.setattr(STATE, "ledger_store", None, raising=False)
    topo.reset()
    yield
    topo.reset()


# ── register() wiring ────────────────────────────────────────────────────────


def test_register_mounts_page_and_data_routers():
    reg = FakeRegistry(plugin_id="orgchart")
    register(reg)
    prefixes = {p for (p, _r) in reg.routers}
    assert prefixes == {"/plugins/orgchart", "/api/plugins/orgchart"}
    paths = {r.path for (_p, router) in reg.routers for r in router.routes}
    assert {"/view", "/topology", "/swarms"} <= paths


async def test_swarm_filter_uses_the_current_optional_service(monkeypatch):
    import httpx
    from fastapi import FastAPI

    from graph import sdk
    from plugins.orgchart.view import build_data_router

    app = FastAPI()
    app.include_router(build_data_router(dict))
    services = {}
    monkeypatch.setattr(sdk, "service", services.get)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/swarms")).json() == {"runs": []}
        services["swarms.topology"] = lambda rid: {"id": rid}
        assert (await client.get("/swarms?run_id=sw-a")).json() == {"id": "sw-a"}


def test_view_page_is_self_contained_and_kit_backed():
    from plugins.orgchart.view import view_page

    page = view_page()
    # Authored as three files, served as ONE document: a split-out sub-resource would need
    # public_paths (the artifact plugin's documented fleet-wide 401 incident).
    assert "__ORGCHART_CSS__" not in page and "__ORGCHART_JS__" not in page
    assert "plugin-kit.js" in page and "initPluginView" in page
    assert '<script src="/plugins/' not in page and '<link rel="stylesheet" href="/plugins/' not in page
    assert "/api/plugins/orgchart/topology" in page
    # Live: it follows the ledger's in-flight edges on the bus, with a catch-up endpoint.
    assert '"delegation.#"' in page and "/api/ledger/live" in page


def test_action_buttons_use_the_ds_plugin_kit_classes():
    """protoContent#551 (card 5): ACTION buttons must be the DS button. This view is plain
    HTML backed by the kit's CSS, so Refresh and the drawer's Close carry `pl-btn` classes —
    the ds_audit hand-rolled-control rule flags a raw styled <button>, not these."""
    from plugins.orgchart.view import view_page

    page = view_page()
    assert '<button class="pl-btn pl-btn--sm pl-btn--ghost" type="button" id="refresh"' in page
    assert 'title="Drop caches and re-crawl the fleet"' in page
    assert (
        '<button class="pl-btn pl-btn--ghost pl-btn--icon pl-btn--sm" type="button" id="d-close" aria-label="Close"'
        in page
    )
    # The script binds both controls by id.
    assert '$("refresh")' in page and '$("d-close")' in page


# ── helpers ──────────────────────────────────────────────────────────────────


def test_norm_strips_a2a_suffix_and_slashes():
    assert topo._norm("http://x:7870/a2a/") == "http://x:7870"
    assert topo._norm("http://x:7870/") == "http://x:7870"
    assert topo._norm("") == ""


def test_short_strips_label_and_caps():
    assert topo._short("Roxy — Ecosystem PM over three repos. More text.") == "Ecosystem PM over three repos"
    assert len(topo._short("x" * 100)) <= 34


def test_targets_scope_and_token_resolution(monkeypatch):
    monkeypatch.setenv("PEER_TOK", "sekrit")
    monkeypatch.delenv("UNSET_TOK", raising=False)
    dels = [
        {"type": "a2a", "name": "a", "url": "http://a:1/a2a", "auth": {"token": "inline"}, "scope": "host"},
        {"type": "a2a", "name": "b", "url": "http://b:1", "auth": {"credentialsEnv": "PEER_TOK"}},
        # both fields: the stored/overlaid token wins — the SAME order dispatch
        # (delegates base._secret) uses, so the chart authenticates the way delegate_to would
        {"type": "a2a", "name": "both", "url": "http://e:1", "auth": {"credentialsEnv": "PEER_TOK", "token": "stored"}},
        # no stored value, env var named but unset: resolves to nothing (matches dispatch)
        {"type": "a2a", "name": "unset", "url": "http://f:1", "auth": {"credentialsEnv": "UNSET_TOK"}},
        {"type": "a2a", "name": "redacted", "url": "http://c:1"},  # peer-reported: no auth
        {"type": "a2a", "name": "nourl"},
    ]
    edges = topo._targets(dels, owner="http://self:1")
    assert [(e["name"], e["token"], e["scope"]) for e in edges] == [
        ("a", "inline", "host"),
        ("b", "sekrit", None),
        ("both", "stored", None),
        ("unset", "", None),
        ("redacted", "", None),
    ]


# ── acp / model leaves (#3325) ───────────────────────────────────────────────


def test_acp_is_owner_scoped_and_model_merges_by_endpoint():
    """A coder is a subprocess on ITS owner's box, so the same name on two agents is two
    nodes. A model endpoint is shared infrastructure, so the same url+model is one."""
    dels = [
        {"type": "acp", "name": "coder", "command": "proto", "workdir": "/w"},
        {"type": "openai", "name": "brain", "url": "https://gw.example/v1/", "model": "big"},
    ]
    mine = topo._targets(dels, owner="http://self:1")
    theirs = topo._targets(dels, owner="http://peer:1")
    assert mine[0]["id"] == "acp:http://self:1#coder" != theirs[0]["id"]
    assert mine[1]["id"] == theirs[1]["id"] == "model:gw.example/v1/big"
    assert (mine[0]["kind"], mine[1]["kind"]) == ("coder", "model")
    # A /v1 path must survive: _norm's trailing-/a2a strip is an A2A convention.
    assert mine[1]["endpoint"] == "https://gw.example/v1"


def test_incomplete_acp_and_model_entries_are_skipped():
    assert topo._targets([{"type": "acp", "name": "c"}], owner="o") == []  # no command
    assert topo._targets([{"type": "openai", "name": "m", "url": "u"}], owner="o") == []  # no model


def test_leaf_types_are_gated_by_config():
    dels = [
        {"type": "acp", "name": "coder", "command": "proto", "workdir": "/w"},
        {"type": "openai", "name": "brain", "url": "https://gw/v1", "model": "big"},
    ]
    assert len(topo._targets(dels, owner="o")) == 2  # both default on
    off = {"include_acp": False, "include_model_endpoints": False}
    assert topo._targets(dels, owner="o", cfg=off) == []
    only_acp = topo._targets(dels, owner="o", cfg={"include_model_endpoints": False})
    assert [t["kind"] for t in only_acp] == ["coder"]


def test_secret_bearing_fields_never_reach_the_payload(monkeypatch):
    """`_roster()` returns entries with secrets OVERLAID, so a node built from the raw
    dict would ship the api key to the browser. Every display field is copied by name."""
    calls: list[str] = []
    _wire(
        monkeypatch,
        calls,
        roster=[
            {"type": "openai", "name": "brain", "url": "https://gw/v1", "model": "big", "api_key": "sk-LEAK"},
            {"type": "acp", "name": "coder", "command": "proto", "workdir": "/w", "env": {"TOKEN": "sh-LEAK"}},
            {"type": "a2a", "name": "alpha", "url": ALPHA, "auth": {"token": "tok-alpha"}},
        ],
    )
    import json

    blob = json.dumps(asyncio.run(topo.get_topology({})))
    assert "LEAK" not in blob and "tok-alpha" not in blob


def test_leaves_are_never_probed_or_crawled(monkeypatch):
    """A coder has no listener and a model endpoint's /models is the delegates prober's
    job — a page refresh must not spawn a subprocess or bill a gateway."""
    calls: list[str] = []
    _wire(
        monkeypatch,
        calls,
        roster=[
            {"type": "acp", "name": "coder", "command": "proto", "workdir": "/w"},
            {"type": "openai", "name": "brain", "url": "https://gw/v1", "model": "big"},
        ],
    )
    data = asyncio.run(topo.get_topology({}))
    assert calls == []  # no card, no /healthz, no /models, no /api/delegates
    assert {n["kind"] for n in data["nodes"]} == {"self", "coder", "model"}
    assert data["include"] == {"acp": True, "model": True}


def test_leaf_liveness_is_the_owners_probe_result(monkeypatch):
    """Ours comes from the delegates health snapshot by NAME; a peer's comes from the
    `health` its own /api/delegates reports. No result at all is `up: None` — "unknown",
    which is not the claim "down"."""
    calls: list[str] = []
    _wire(
        monkeypatch,
        calls,
        roster=[
            {"type": "acp", "name": "coder", "command": "proto", "workdir": "/w"},
            {"type": "acp", "name": "ghost", "command": "nope", "workdir": "/w"},
            {"type": "openai", "name": "brain", "url": "https://gw/v1", "model": "big"},
        ],
        health={"coder": {"ok": True, "latency_ms": 12, "checked_at": 99.0}},
    )
    nodes = {n["id"]: n for n in asyncio.run(topo.get_topology({}))["nodes"]}
    SELF = "http://self:7870"
    assert nodes[f"acp:{SELF}#coder"]["up"] is True
    assert nodes[f"acp:{SELF}#coder"]["latency_ms"] == 12
    assert nodes[f"acp:{SELF}#ghost"]["up"] is None  # never probed ≠ down
    assert nodes["model:gw/v1/big"]["up"] is None


def test_peer_reported_health_carries_the_error_for_its_leaves(monkeypatch):
    """A peer's coder is invisible to our prober, so its reported health is the only
    source — and WHY it is red is actionable and otherwise unrecoverable from here."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.host == "alpha":
            if request.url.path == "/.well-known/agent-card.json":
                return httpx.Response(200, json={"name": "Alpha"})
            if request.url.path == "/api/delegates":
                return httpx.Response(
                    200,
                    json={
                        "delegates": [
                            {
                                "type": "acp",
                                "name": "coder",
                                "command": "claude",
                                "workdir": "/repo",
                                "health": {"ok": False, "error": "binary not on PATH: 'claude'"},
                            }
                        ]
                    },
                )
        raise httpx.ConnectError("down")

    monkeypatch.setattr(topo, "_make_client", lambda cfg: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(
        topo, "_roster", lambda: [{"type": "a2a", "name": "alpha", "url": ALPHA, "auth": {"token": "t"}}]
    )
    # OUR prober also knows a `coder` — a different process. It must not badge the peer's.
    monkeypatch.setattr(topo, "_health", lambda: {"coder": {"ok": True, "latency_ms": 5}})
    monkeypatch.setattr(topo, "_fleet_remotes", lambda: [])
    monkeypatch.setattr(topo, "_self_identity", lambda: ("ava", "http://self:7870", "org head"))

    nodes = {n["id"]: n for n in asyncio.run(topo.get_topology({}))["nodes"]}
    peer_coder = nodes[f"acp:{ALPHA}#coder"]
    assert peer_coder["up"] is False and "not on PATH" in peer_coder["error"]
    assert peer_coder.get("latency_ms") is None  # our snapshot never leaked across


def test_a_peers_health_never_overrides_our_own_probe_of_an_agent(monkeypatch):
    """A peer's `/api/delegates` reports health for its a2a delegates too. Trusting it
    would paint a node GREEN that this agent cannot reach — the one claim the chart must
    never make. Only leaves, which nothing here can probe, take a peer's word."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.host == "alpha":
            if request.url.path == "/.well-known/agent-card.json":
                return httpx.Response(200, json={"name": "Alpha"})
            if request.url.path == "/api/delegates":
                # alpha reaches beta fine; we cannot (the handler refuses beta below).
                return httpx.Response(
                    200,
                    json={
                        "delegates": [
                            {"type": "a2a", "name": "beta", "url": BETA, "health": {"ok": True, "latency_ms": 3}}
                        ]
                    },
                )
        raise httpx.ConnectError("down")

    monkeypatch.setattr(topo, "_make_client", lambda cfg: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(
        topo, "_roster", lambda: [{"type": "a2a", "name": "alpha", "url": ALPHA, "auth": {"token": "t"}}]
    )
    monkeypatch.setattr(topo, "_health", lambda: {})
    monkeypatch.setattr(topo, "_fleet_remotes", lambda: [])
    monkeypatch.setattr(topo, "_self_identity", lambda: ("ava", "http://self:7870", "org head"))

    nodes = {n["id"]: n for n in asyncio.run(topo.get_topology({}))["nodes"]}
    assert nodes[BETA]["up"] is False  # unreachable from HERE, whatever alpha thinks
    assert nodes[BETA].get("latency_ms") is None


# ── the crawl ────────────────────────────────────────────────────────────────

ALPHA = "http://alpha:7870"
BETA = "http://beta:7870"
GAMMA = "http://gamma:7870"


def _wire(monkeypatch, calls, roster=None, health=None, remotes=None):
    """Point topology at a fake fleet: alpha up (with one delegate of its own), beta
    dead, gamma a leaf. Records every request URL in ``calls``."""

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        host, path = request.url.host, request.url.path
        if host == "alpha":
            if path == "/.well-known/agent-card.json":
                return httpx.Response(
                    200, json={"name": "Alpha", "version": "1.2", "description": "Alpha — planner. Etc."}
                )
            if path == "/api/delegates":
                assert request.headers.get("Authorization") == "Bearer tok-alpha"
                return httpx.Response(
                    200,
                    json={
                        "delegates": [{"type": "a2a", "name": "gamma", "url": GAMMA + "/a2a", "description": "leaf"}]
                    },
                )
        if host == "gamma" and path == "/.well-known/agent-card.json":
            return httpx.Response(200, json={"name": "Gamma"})
        raise httpx.ConnectError("down")

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(topo, "_make_client", lambda cfg: httpx.AsyncClient(transport=transport))
    monkeypatch.setattr(
        topo,
        "_roster",
        lambda: (
            roster
            if roster is not None
            else [
                {
                    "type": "a2a",
                    "name": "alpha",
                    "url": ALPHA + "/a2a",
                    "auth": {"token": "tok-alpha"},
                    "scope": "host",
                },
                {"type": "a2a", "name": "beta", "url": BETA, "description": "beta — QA agent. Etc."},
            ]
        ),
    )
    monkeypatch.setattr(topo, "_health", lambda: health or {})
    monkeypatch.setattr(topo, "_fleet_remotes", lambda: remotes or [])
    monkeypatch.setattr(topo, "_self_identity", lambda: ("ava", "http://self:7870", "org head"))


def test_crawl_walks_tokened_peers_and_marks_dead_ones(monkeypatch):
    calls: list[str] = []
    _wire(monkeypatch, calls)
    data = asyncio.run(topo.get_topology({}))
    nodes = {n["id"]: n for n in data["nodes"]}
    assert set(nodes) == {"http://self:7870", ALPHA, BETA, GAMMA}
    assert nodes[ALPHA]["up"] and nodes[ALPHA]["name"] == "Alpha" and nodes[ALPHA]["role"] == "planner"
    assert not nodes[BETA]["up"] and nodes[BETA]["role"] == "QA agent"
    assert nodes[GAMMA]["up"]  # discovered through alpha, probed, but not crawled (no token)
    edge_set = {(e["from"], e["to"]) for e in data["edges"]}
    assert edge_set == {("http://self:7870", ALPHA), ("http://self:7870", BETA), (ALPHA, GAMMA)}
    host_edge = next(e for e in data["edges"] if e["to"] == ALPHA)
    assert host_edge.get("scope") == "host"  # fleet-shared entries keep their layer
    assert data["stale"] is False and data["count"] == 4
    assert not any("gamma" in u and "delegates" in u for u in calls)  # tokenless → leaf


def test_snapshot_serves_from_cache_within_ttl(monkeypatch):
    calls: list[str] = []
    _wire(monkeypatch, calls)
    asyncio.run(topo.get_topology({}))
    n = len(calls)
    again = asyncio.run(topo.get_topology({}))
    assert len(calls) == n  # zero network within the TTL
    assert again["stale"] is False


def test_stale_snapshot_returns_immediately_and_revalidates(monkeypatch):
    calls: list[str] = []
    _wire(monkeypatch, calls)

    async def main():
        first = await topo.get_topology({})
        topo._snap["expires"] = 0.0  # age the snapshot out
        stale = await topo.get_topology({})
        assert stale["stale"] is True  # served instantly, from the old crawl
        assert stale["count"] == first["count"]
        await topo._refresh_task  # background single-flight rebuild
        fresh = await topo.get_topology({})
        assert fresh["stale"] is False

    asyncio.run(main())


def test_dead_peer_is_negatively_cached(monkeypatch):
    calls: list[str] = []
    _wire(monkeypatch, calls)

    async def main():
        await topo.get_topology({})
        beta_probes = len([u for u in calls if "beta" in u])
        topo._snap["expires"] = 0.0
        await topo.get_topology({})
        await topo._refresh_task
        # the re-crawl reused the negative card-cache entry instead of re-timing-out
        assert len([u for u in calls if "beta" in u]) == beta_probes

    asyncio.run(main())


def test_force_refresh_drops_all_caches(monkeypatch):
    calls: list[str] = []
    _wire(monkeypatch, calls)

    async def main():
        await topo.get_topology({})
        n = len(calls)
        forced = await topo.get_topology({}, force=True)
        assert len(calls) > n  # caches dropped → real re-crawl
        assert forced["stale"] is False

    asyncio.run(main())


def test_health_snapshot_supplies_liveness_without_reprobing(monkeypatch):
    calls: list[str] = []
    _wire(monkeypatch, calls, health={"beta": {"ok": True, "latency_ms": 42, "checked_at": 123.0}})
    data = asyncio.run(topo.get_topology({}))
    beta = next(n for n in data["nodes"] if n["id"] == BETA)
    # the card probe failed (beta answers nothing) but the prober's snapshot vouches
    assert beta["up"] and beta["latency_ms"] == 42 and beta["checked_at"] == 123.0


def test_fleet_members_join_with_member_edges_and_tokens(monkeypatch):
    calls: list[str] = []
    _wire(
        monkeypatch,
        calls,
        roster=[],
        remotes=[{"id": "alpha", "name": "alpha", "url": ALPHA, "token": "tok-alpha"}],
    )
    data = asyncio.run(topo.get_topology({}))
    edge = next(e for e in data["edges"] if e["to"] == ALPHA)
    assert edge["kind"] == "member"  # supervised, not delegated-to
    # the stored member token still widened the crawl to alpha's own delegates
    assert {(e["from"], e["to"]) for e in data["edges"]} >= {(ALPHA, GAMMA)}


def test_delegate_through_the_hub_proxy_is_the_fleet_member_not_a_twin(monkeypatch):
    """The "Add as delegate" button on a paired remote writes the hub-proxy URL (ADR 0113 D4). That
    delegate and the member are one agent: one node, a delegate edge, crawled with the
    member's stored token."""
    calls: list[str] = []
    health = {"alpha": {"ok": True, "latency_ms": 7, "checked_at": 1.0}}
    _wire(
        monkeypatch,
        calls,
        roster=[{"type": "a2a", "name": "alpha", "url": "http://127.0.0.1:7870/agents/alpha-b8bb/a2a"}],
        health=health,
        remotes=[{"id": "alpha-b8bb", "name": "alpha", "url": ALPHA, "token": "tok-alpha"}],
    )
    data = asyncio.run(topo.get_topology({}))
    nodes = {n["id"]: n for n in data["nodes"]}
    assert set(nodes) == {"http://self:7870", ALPHA, GAMMA}
    assert nodes[ALPHA]["latency_ms"] == 7  # our prober's health still applies by name
    edges = [(e["from"], e["to"], e["kind"]) for e in data["edges"]]
    assert ("http://self:7870", ALPHA, "delegate") in edges
    assert not any(k == "member" for _, _, k in edges)
    assert (ALPHA, GAMMA, "delegate") in edges  # crawled with the member's token


def test_a_direct_delegate_outranks_a_proxied_one_for_the_same_members_health(monkeypatch):
    calls: list[str] = []
    _wire(
        monkeypatch,
        calls,
        # the proxied entry FIRST, so roster order can't be what picks the winner
        roster=[
            {"type": "a2a", "name": "alpha-proxy", "url": "http://127.0.0.1:7870/agents/alpha-b8bb"},
            {"type": "a2a", "name": "alpha-direct", "url": ALPHA, "auth": {"token": "tok-alpha"}},
        ],
        health={
            "alpha-proxy": {"ok": False, "latency_ms": 999, "error": "x"},
            "alpha-direct": {"ok": True, "latency_ms": 1},
        },
        remotes=[{"id": "alpha-b8bb", "name": "alpha", "url": ALPHA, "token": "tok-alpha"}],
    )
    data = asyncio.run(topo.get_topology({}))
    alpha = [n for n in data["nodes"] if n["id"] == ALPHA]
    assert len(alpha) == 1 and alpha[0]["latency_ms"] == 1 and "error" not in alpha[0]


def _wire_local_peer(monkeypatch, peer: str, peer_delegates: list[dict]):
    """This agent delegates to one tokened peer at ``peer``, which reports
    ``peer_delegates``; alpha is a paired remote of this hub."""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(peer) and request.url.path == "/api/delegates":
            return httpx.Response(200, json={"delegates": peer_delegates})
        if request.url.path == "/.well-known/agent-card.json":
            return httpx.Response(200, json={"name": request.url.host})
        raise httpx.ConnectError("down")

    monkeypatch.setattr(topo, "_make_client", lambda cfg: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(topo, "_roster", lambda: [{"type": "a2a", "name": "peer", "url": peer, "auth": {"token": "t"}}])
    monkeypatch.setattr(topo, "_health", lambda: {})
    monkeypatch.setattr(
        topo, "_fleet_remotes", lambda: [{"id": "alpha-b8bb", "name": "alpha", "url": ALPHA, "token": "tok-alpha"}]
    )
    monkeypatch.setattr(topo, "_self_identity", lambda: ("hub", "http://127.0.0.1:7870", "org head"))


def test_a_local_peers_proxied_delegate_is_the_member_too(monkeypatch):
    peer = "http://127.0.0.1:7881"  # a local fleet member on the hub's box
    _wire_local_peer(
        monkeypatch, peer, [{"type": "a2a", "name": "alpha", "url": "http://127.0.0.1:7870/agents/alpha-b8bb/a2a"}]
    )
    data = asyncio.run(topo.get_topology({}))
    ids = {n["id"] for n in data["nodes"]}
    assert "http://127.0.0.1:7870/agents/alpha-b8bb" not in ids
    assert (peer, ALPHA) in {(e["from"], e["to"]) for e in data["edges"]}


def test_a_remote_peers_loopback_url_is_its_own_box_not_ours(monkeypatch):
    peer = "http://peer:7870"  # another machine: its 127.0.0.1 is itself
    proxied = "http://127.0.0.1:7870/agents/alpha-b8bb"
    _wire_local_peer(monkeypatch, peer, [{"type": "a2a", "name": "x", "url": proxied + "/a2a"}])
    data = asyncio.run(topo.get_topology({}))
    assert (peer, proxied) in {(e["from"], e["to"]) for e in data["edges"]}


def test_hub_proxy_rid_only_matches_loopback_agent_paths():
    assert topo._hub_proxy_rid("http://[::1]:7870/agents/v") == "v"
    assert topo._hub_proxy_rid("http://127.0.0.1:7870/agents/vera-b8bb") == "vera-b8bb"
    assert topo._hub_proxy_rid("http://localhost:7870/agents/x") == "x"
    assert topo._hub_proxy_rid("http://100.64.1.2:7870/agents/x") == ""
    assert topo._hub_proxy_rid("http://127.0.0.1:7870/agents/x/sub") == ""
    assert topo._hub_proxy_rid("http://127.0.0.1:7870") == ""


def test_fleet_members_can_be_excluded(monkeypatch):
    calls: list[str] = []
    _wire(monkeypatch, calls, roster=[], remotes=[{"id": "alpha", "url": ALPHA, "token": "t"}])
    data = asyncio.run(topo.get_topology({"include_fleet_members": False}))
    assert [n["kind"] for n in data["nodes"]] == ["self"]


def test_max_nodes_caps_the_crawl(monkeypatch):
    calls: list[str] = []
    roster = [{"type": "a2a", "name": f"n{i}", "url": f"http://n{i}:1"} for i in range(10)]
    _wire(monkeypatch, calls, roster=roster)
    data = asyncio.run(topo.get_topology({"max_nodes": 4}))
    assert data["count"] == 4


def test_leaves_do_not_starve_the_agent_graph_under_max_nodes(monkeypatch):
    """Leaves spend the same node budget as agents, so roster ORDER could decide whether
    the chart shows the delegation graph at all. Agents are taken first within a layer."""
    calls: list[str] = []
    _wire(
        monkeypatch,
        calls,
        roster=[
            {"type": "acp", "name": "c1", "command": "proto", "workdir": "/w"},
            {"type": "acp", "name": "c2", "command": "proto", "workdir": "/w"},
            {"type": "acp", "name": "c3", "command": "proto", "workdir": "/w"},
            {"type": "a2a", "name": "alpha", "url": ALPHA, "auth": {"token": "tok-alpha"}},
        ],
    )
    # self + 2 more: the peer must be one of them, whatever order the roster listed.
    nodes = {n["id"]: n for n in asyncio.run(topo.get_topology({"max_nodes": 3}))["nodes"]}
    assert ALPHA in nodes, "a peer lost its slot to coders listed ahead of it"
    assert len(nodes) == 3


# ── live work across the fleet ───────────────────────────────────────────────


def _wire_fleet(monkeypatch, calls):
    """alpha (tokened, readable) reports live work, a ledger and its aggregates; beta is
    dead. Every ledger read must carry alpha's bearer — the crawl's own, never a new one."""

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        host, path = request.url.host, request.url.path
        if host == "alpha":
            if path == "/.well-known/agent-card.json":
                return httpx.Response(200, json={"name": "Alpha"})
            assert request.headers.get("Authorization") == "Bearer tok-alpha"
            if path == "/api/delegates":
                return httpx.Response(200, json={"delegates": [{"type": "acp", "name": "coder", "command": "claude"}]})
            if path == "/api/ledger/live":
                return httpx.Response(
                    200,
                    json={
                        "edges": [
                            {"id": "e1", "to_kind": "acp", "to_name": "coder", "what": "fix it", "started_at": 1.0}
                        ]
                    },
                )
            if path == "/api/ledger":
                return httpx.Response(
                    200, json={"edges": [{"edge_id": 9, "to_kind": "acp", "to_name": "coder", "outcome": "ok"}]}
                )
            if path == "/api/ledger/edges":
                return httpx.Response(
                    200, json={"edges": [{"to_kind": "acp", "to_name": "coder", "dispatches": 4, "ok": 4}]}
                )
        raise httpx.ConnectError("down")

    monkeypatch.setattr(topo, "_make_client", lambda cfg: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(
        topo,
        "_roster",
        lambda: [
            {"type": "a2a", "name": "alpha", "url": ALPHA + "/a2a", "auth": {"token": "tok-alpha"}},
            {"type": "a2a", "name": "beta", "url": BETA},
        ],
    )
    monkeypatch.setattr(topo, "_health", lambda: {})
    monkeypatch.setattr(topo, "_fleet_remotes", lambda: [])
    monkeypatch.setattr(topo, "_self_identity", lambda: ("ava", "http://self:7870", "org head"))
    monkeypatch.setattr(topo, "_ledger_edges", lambda: [])


def test_live_fans_in_each_readable_peers_work_tagged_with_its_owner(monkeypatch):
    from graph import ledger

    calls: list[str] = []
    _wire_fleet(monkeypatch, calls)
    monkeypatch.setattr(ledger, "live_edges", lambda: [{"id": "mine", "to_kind": "subagent", "to_name": "researcher"}])
    data = asyncio.run(topo.get_live({}))
    owners = {e["id"]: e["owner"] for e in data["edges"]}
    assert owners == {"mine": "http://self:7870", "e1": ALPHA}
    assert data["peers"] == 1  # beta is dead and tokenless: never asked
    assert not any("beta" in u and "/api/ledger" in u for u in calls)


def test_a_peers_coder_wears_the_peers_record_and_its_history_is_readable(monkeypatch):
    calls: list[str] = []
    _wire_fleet(monkeypatch, calls)
    data = asyncio.run(topo.get_topology({}))
    coder = next(n for n in data["nodes"] if n["id"] == f"acp:{ALPHA}#coder")
    assert coder["work"]["dispatches"] == 4
    hist = asyncio.run(topo.get_history({}, ALPHA + "/a2a"))
    assert hist["readable"] is True and hist["edges"][0]["edge_id"] == 9
    # A drawer asks for one target's rows, and the filter reaches the peer.
    asyncio.run(topo.get_history({}, ALPHA, to_kind="acp", to_name="coder"))
    assert any("/api/ledger?" in u and "to_kind=acp" in u and "to_name=coder" in u for u in calls)
    # A node the crawl couldn't read has no history to give — and no token is invented.
    assert asyncio.run(topo.get_history({}, BETA)) == {"owner": BETA, "edges": [], "readable": False}


def test_a_peers_live_edges_are_whitelisted_and_typed():
    """A peer's payload is untrusted input to every console that renders it: unknown keys
    are dropped and numbers are numbers — a string `started_at` can't smuggle markup."""
    dirty = {
        "id": "e1",
        "to_kind": "acp",
        "to_name": "coder",
        "started_at": '"><img src=x onerror=alert(1)>',
        "evil": "<script>",
        "progress": {
            "tool_count": "<b>9</b>",
            "plan": [{"content": "x", "status": "pending", "x": 1}],
            "current_tool": {"name": "Edit", "kind": "edit", "locations": [{"path": "a.py", "line": "<i>"}]},
        },
    }
    e = topo._clean_live(dirty, "http://peer")
    assert "evil" not in e and e["owner"] == "http://peer"
    assert isinstance(e["started_at"], float)
    assert e["progress"]["tool_count"] == 0 and e["progress"]["plan"] == [{"content": "x", "status": "pending"}]
    assert e["progress"]["current_tool"]["locations"] == [{"path": "a.py"}]
    assert topo._clean_live({"to_name": "no id"}, "http://peer") is None


def test_a_missed_live_read_is_retried_within_seconds(monkeypatch):
    """One slow answer from a busy member must not blank its work for half a minute —
    the topology's 30 s negative cache is for crawling, not for watching."""
    assert topo._LIVE_NEG_TTL <= 5 < topo._NEG_TTL


# ── local members: crawled with the fleet service token, like dispatch ──────────────


def _local_member_wire(monkeypatch, roster, seen):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("authorization", "")))
        if request.url.path == "/.well-known/agent-card.json":
            return httpx.Response(200, json={"name": "projectManager"})
        if request.url.path == "/api/delegates":
            if request.headers.get("authorization") != "Bearer fleet-tok":
                return httpx.Response(401)
            return httpx.Response(200, json={"delegates": [{"type": "acp", "name": "codex", "command": "codex-acp"}]})
        raise httpx.ConnectError("down")

    monkeypatch.setattr(topo, "_make_client", lambda cfg: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(topo, "_roster", lambda: roster)
    monkeypatch.setattr(topo, "_health", lambda: {})
    monkeypatch.setattr(topo, "_fleet_remotes", lambda: [])
    monkeypatch.setattr(topo, "_fleet_token", lambda: "fleet-tok")
    monkeypatch.setattr(topo, "_self_identity", lambda: ("protoagent", "http://127.0.0.1:7870", "org head"))


def test_a_tokenless_local_member_is_crawled_with_the_fleet_token(monkeypatch):
    # The hub's "Add as delegate" row for a local member has no auth: dispatch presents the
    # fleet service token (ADR 0089 D4). The crawl didn't, so projectManager's coders never drew.
    seen: list = []
    pm = "http://127.0.0.1:7875"
    _local_member_wire(monkeypatch, [{"type": "a2a", "name": "projectManager", "url": pm + "/a2a"}], seen)
    topo_ = asyncio.run(topo.get_topology({}))
    nodes = {n["id"]: n for n in topo_["nodes"]}
    assert f"acp:{pm}#codex" in nodes
    assert {"from": pm, "to": f"acp:{pm}#codex", "kind": "delegate"} in topo_["edges"]


def test_the_fleet_token_never_leaves_the_box(monkeypatch):
    seen: list = []
    _local_member_wire(monkeypatch, [{"type": "a2a", "name": "far", "url": "http://10.0.0.9:7870/a2a"}], seen)
    asyncio.run(topo.get_topology({}))
    assert seen and all("fleet-tok" not in auth for _url, auth in seen)
    assert not any(url.endswith("/api/delegates") for url, _auth in seen)  # tokenless off-box peer: not crawled


def test_empty_overlay_can_actually_hide():
    """The empty-state overlay sets ``display: grid``, which beats the ``hidden`` attribute —
    so once shown (every node type filtered off) it stayed over the graph until a refresh."""
    from pathlib import Path

    view = Path(__file__).resolve().parents[1] / "plugins" / "orgchart" / "view"
    css = (view / "orgchart.css").read_text()
    js = (view / "orgchart.js").read_text()
    assert ".empty[hidden] { display: none; }" in css
    # Hiding it also drops the stale text, and a filter-emptied chart says so.
    assert '$("empty").innerHTML = !empty ? ""' in js
    assert "Everything is filtered out" in js


def test_empty_state_is_a_top_strip_not_a_centered_overlay():
    """The self node always sits at the canvas center, so a full-canvas centered empty
    message printed over its name and role. It is a top-anchored strip instead, still
    click-through for panning except its Show all button."""
    import re

    _js, css, _html = _view_files()
    rule = re.search(r"^\.empty \{([^}]*)\}", css, re.M)
    assert rule, "the .empty rule is missing"
    body = rule.group(1)
    assert "place-content: center" not in body and "inset: 0" not in body
    assert "top: 10px" in body and "left: 50%" in body and "translateX(-50%)" in body
    assert "display: flex" in body and "flex-wrap: wrap" in body
    assert "pointer-events: none" in body
    assert "var(--bg-raised)" in body and "var(--border)" in body
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(", body)
    assert ".empty button { pointer-events: auto;" in css
    assert ".empty[hidden] { display: none; }" in css


def test_leaves_group_under_their_owner_and_fold_but_work_never_hides():
    # Josh 10-25: one shared leaf column fanned every agent's coders into one stack; with
    # projectManager's eight coders crawled it became unreadable. The view lays out a tree
    # (each agent's leaves beside it) and folds an agent's leaves into one chip.
    from pathlib import Path

    js = (Path(topo.__file__).parent / "view" / "orgchart.js").read_text()
    assert "function treeParents(g)" in js and "function fold(g)" in js
    # buildGraph → (Active filter) → fold is the pipeline; fold still runs on the graph.
    assert "const g = buildGraph();" in js and "GRAPH = fold(g);" in js
    # Working, just-finished and selected leaves stay out of the fold.
    assert "for (const f of g.flows) { active.add(f.to); active.add(f.from); }" in js
    assert "if (SEL) active.add(SEL);" in js
    # The operator's unfold choice is remembered; a feed click still reaches a folded leaf.
    assert 'const OPEN_KEY = "orgchart.unfolded";' in js
    assert "GRAPH.folded?.has(n.id)" in js
    # A drawer's history is read filtered by target, not picked out of the newest rows.
    assert 'const q = "to_kind=" + encodeURIComponent(kind) + "&to_name=" + encodeURIComponent(name)' in js
    # ...and the drawer opens on it: render (which unfolds the selection) runs before the
    # drawer looks the node up, or a folded leaf isn't in GRAPH and the drawer closes again.
    opener = js[js.index("function openDrawer(id)") :]
    assert opener.index("render();") < opener.index("renderDrawer();")


def test_the_canvas_zooms_and_pans_like_a_map():
    # Josh 10-25: with the tree laid out, a big fleet must be navigable, not scrolled.
    from pathlib import Path

    view = Path(topo.__file__).parent / "view"
    js, css, html = ((view / f).read_text() for f in ("orgchart.js", "orgchart.css", "orgchart.html"))
    assert "const CAM = { x: 0, y: 0, k: 1, user: false };" in js
    assert "CAM.user ? applyCam() : fitCam();" in js  # a poll never yanks a view the operator moved
    reveal = js[js.index("function revealNode(id)") :]
    assert reveal.index("CAM.user = true;") < reveal.index("applyCam();")  # nor one a reveal moved
    assert 'svg.addEventListener("focusin"' in js  # tabbing to an off-canvas node brings it into view
    assert 'c.addEventListener("wheel"' in js and "zoomAt(Math.exp(-e.deltaY * px * rate), ...at(e));" in js
    assert 'c.addEventListener("gesturechange"' in js  # the desktop webview's pinch
    assert 'c.addEventListener("click", (e) => { if (dragged)' in js  # the click ending a pan isn't a card click
    assert 'id="zoom-in"' in html and 'id="zoom-out"' in html and 'id="zoom-fit"' in html
    assert "touch-action: none; user-select: none; -webkit-user-select: none;" in css  # a pan never selects text


# ── Active / All mode (#4517) ─────────────────────────────────────────────────


def _view_files():
    from pathlib import Path

    view = Path(topo.__file__).parent / "view"
    return (view / "orgchart.js").read_text(), (view / "orgchart.css").read_text(), (view / "orgchart.html").read_text()


def test_mode_switch_is_an_aria_pressed_segmented_control_defaulting_active():
    """#4517: a header Active/All switch, Active the default. A segmented button pair with
    aria-pressed, bound by id, so a keyboard user hears which mode is on."""
    js, css, html = _view_files()
    # The control: two buttons, Active pressed by default.
    assert '<div class="seg" id="mode"' in html
    assert '<button class="seg-btn" type="button" data-mode="active" aria-pressed="true">Active</button>' in html
    assert '<button class="seg-btn" type="button" data-mode="all" aria-pressed="false">All</button>' in html
    # Default is Active; stored value "all" is the only thing that flips it.
    assert 'return localStorage.getItem(MODE_KEY) === "all" ? "all" : "active";' in js
    assert "let MODE = modeStore.get();" in js
    # aria-pressed tracks MODE, and clicking a segment switches.
    assert 'b.setAttribute("aria-pressed", String(b.dataset.mode === MODE));' in js
    assert '$("mode").addEventListener("click"' in js
    # Styled with existing tokens (no raw hex beyond the shared shadow mix).
    assert ".seg {" in css and '.seg-btn[aria-pressed="true"]' in css
    assert "var(--bg-raised)" in css


def test_mode_persists_in_localstorage_under_a_guarded_key():
    """The choice survives a reload via localStorage `orgchart.mode`, every access wrapped
    in try/catch like HIDE_KEY/OPEN_KEY — a locked-down storage must not throw the view down."""
    js, _css, _html = _view_files()
    assert 'const MODE_KEY = "orgchart.mode";' in js
    # get() and set() both catch.
    mode_store = js[js.index("const modeStore = {") : js.index("let MODE = modeStore.get();")]
    assert mode_store.count("try {") == 2 and mode_store.count("catch") == 2
    assert "localStorage.setItem(MODE_KEY, v)" in mode_store


def test_the_a_key_toggles_mode_but_not_while_typing():
    """`a` flips modes, and — sharing the zoom keys' guard — is ignored in an input,
    textarea, select or contenteditable (and under a modifier)."""
    js, _css, _html = _view_files()
    assert 'const toggleMode = () => setMode(MODE === "active" ? "all" : "active");' in js
    assert 'else if (e.key === "a" || e.key === "A") toggleMode();' in js
    # The handler the `a` branch lives in bails on an editable target / modifier first.
    handler = js[js.rindex('if (e.key === "+"') - 400 : js.index('else if (e.key === "a"')]
    assert "input, textarea, select, [contenteditable]" in handler
    assert "e.metaKey || e.ctrlKey || e.altKey" in handler


def test_switching_mode_hands_the_camera_back_and_refits():
    """A mode change reframes the whole chart, so the camera is released (CAM.user=false)
    and re-fit — not left wherever the operator last panned."""
    js, _css, _html = _view_files()
    set_mode = js[js.index("function setMode(m)") : js.index("const toggleMode")]
    assert 'if ((m !== "active" && m !== "all") || m === MODE) return;' in set_mode  # guarded + no-op on same
    assert "modeStore.set(MODE);" in set_mode  # persisted
    assert "CAM.user = false;" in set_mode
    assert set_mode.index("CAM.user = false;") < set_mode.index("fitCam();")


def test_active_filter_runs_before_fold_with_the_documented_keep_rules():
    """The one filter pass sits between buildGraph() and fold(), only in Active, and keeps:
    self, flow endpoints, last-run-within-5-min, the selection, and the treeParents path to
    self. Edges to dropped nodes are removed."""
    js, _css, _html = _view_files()
    assert "function activeFilter(g)" in js
    # Wired into render in the right place and only when Active.
    render = js[js.index("function render()") : js.index("function activeEmpty()")]
    assert "const g = buildGraph();" in render
    assert 'if (MODE === "active") activeFilter(g);' in render
    assert render.index("activeFilter(g)") < render.index("GRAPH = fold(g);")
    # The keep set: self, both ends of every flow, the selection, and recent work.
    flt = js[js.index("function activeFilter(g)") : js.index("const isLeaf =")]
    assert "const parent = treeParents(g);" in flt
    assert "seed(SELF);" in flt
    assert "for (const f of g.flows) { seed(f.from); seed(f.to); }" in flt
    assert "if (SEL && g.nodes.has(SEL)) seed(SEL);" in flt
    assert "const cutoff = now() - ACTIVE_MS / 1000;" in flt
    assert "Date.parse(n.work.last_at)" in flt
    # seed() walks a kept node up its spanning-tree parents to self — a peer keeps its slot.
    assert "c = parent.has(c) ? parent.get(c) : null;" in flt
    # Dropped nodes, then any edge touching one, then orphaned flows.
    assert "if (!keep.has(id)) g.nodes.delete(id);" in flt
    assert "if (!g.nodes.has(e.from) || !g.nodes.has(e.to)) g.edges.delete(k);" in flt
    # The 5-minute window is a fixed constant.
    assert "const ACTIVE_MS = 5 * 60 * 1000;" in js


def test_active_combines_with_the_kind_filters_and_leaves_all_mode_whole():
    """Kind filtering happens inside buildGraph (HIDDEN), so the Active pass runs on an
    already-kind-filtered graph — they combine. All mode never calls the filter."""
    js, _css, _html = _view_files()
    # HIDDEN is applied in buildGraph (unchanged), the Active pass after it.
    assert 'if (n.kind !== "self" && HIDDEN.has(n.kind)) continue;' in js
    # All mode: activeFilter is gated on MODE === "active", so All is the original graph.
    assert 'if (MODE === "active") activeFilter(g);' in js


def test_header_shows_n_of_m_shown_and_clicking_show_all_switches():
    """Active's stats lead with "N of M shown · show all"; the whole thing is a button that
    switches to All. The counts are drawn-of-total, measured around the filter pass."""
    js, _css, _html = _view_files()
    assert 'if (MODE === "active" && TOTAL)' in js
    assert 'id="show-all"' in js and 'of ${TOTAL} shown · <span class="link">show all</span>' in js
    assert '$("stats").addEventListener("click", (e) => { if (e.target.closest("#show-all")) setMode("all"); });' in js
    # SHOWN/TOTAL are the non-self node counts before and after the filter.
    render = js[js.index("function render()") : js.index("GRAPH = fold(g);")]
    assert "TOTAL = nonSelf();" in render and "SHOWN = nonSelf();" in render
    assert render.index("TOTAL = nonSelf();") < render.index("activeFilter(g)") < render.index("SHOWN = nonSelf();")


def test_a_leaving_node_fades_and_a_returning_one_cancels_the_fade():
    """A node leaving the drawn set fades (CSS opacity) then is removed; if it re-enters
    mid-fade the fade is cancelled rather than the node blinking."""
    js, css, _html = _view_files()
    assert "GRAPH.nodes.has(id) ? cancelLeave(h) : leaveNode(id, h);" in js
    leave = js[js.index("function leaveNode(id, h)") : js.index("function cancelLeave(h)")]
    assert 'h.g.classList.add("leaving");' in leave
    assert "if (REDUCED) { h.g.remove(); NODE_EL.delete(id); return; }" in leave  # reduced-motion snaps
    cancel = js[js.index("function cancelLeave(h)") :][:300]
    assert "clearTimeout(h.leaveT);" in cancel and 'h.g.classList.remove("leaving");' in cancel
    assert ".node.leaving { opacity: 0; pointer-events: none; }" in css
    assert "transition: opacity" in css


def test_active_empty_state_names_the_last_handoff_with_a_show_all_button():
    """Idle-but-populated Active says "Nothing working right now", names the last handoff
    from RECENT, and offers Show all. No history at all still says "Nothing delegated yet",
    and the filtered-out message is untouched. The empty overlay can still hide."""
    js, css, _html = _view_files()
    # The ternary the hide-test pins is preserved, with the Active branch inserted.
    assert '$("empty").innerHTML = !empty ? ""' in js
    assert 'MODE === "active" && RECENT.length' in js
    assert "? activeEmpty()" in js
    empty = js[js.index("function activeEmpty()") : js.index("function activeEmpty()") + 700]
    assert "<strong>Nothing working right now</strong>" in empty
    assert "const r = RECENT.find((x) => x.to_name);" in empty
    assert "`Last: ${esc(r.to_name)} ${verb}" in empty
    assert 'id="empty-show-all"' in empty
    # The no-history and filtered-out messages survive unchanged.
    assert "Nothing delegated yet" in js and "Everything is filtered out" in js
    # The overlay ignores pointer events, but its button must not.
    assert ".empty button { pointer-events: auto;" in css
    assert (
        '$("empty").addEventListener("click", (e) => { if (e.target.closest("#empty-show-all")) setMode("all"); });'
        in js
    )


def test_active_mode_never_folds_what_it_kept():
    """Active keeps leaves that ran in the past five minutes; folding them back into a chip
    (or drawing a chip that tucks nothing) would hide the work the mode exists to show."""
    js, _css, _html = _view_files()
    fold = js[js.index("function fold(g) {") : js.index("function foldLabel(n)")]
    assert 'if (MODE === "active") return g;' in fold
    assert fold.index("g.folded = new Map();") < fold.index('if (MODE === "active") return g;')


def test_closing_the_drawer_never_focuses_a_node_that_is_leaving():
    """A node kept only by the selection leaves when the drawer closes: focus goes to the
    mode switch, and a fading node drops out of the tab order (and back in if it returns)."""
    js, _css, _html = _view_files()
    close = js[js.index("function closeDrawer() {") : js.index('$("d-close").addEventListener')]
    assert "if (GRAPH?.nodes.has(was)) NODE_EL.get(was)?.g.focus({ preventScroll: true });" in close
    assert 'document.querySelector("#mode [aria-pressed=\\"true\\"]")?.focus();' in close
    leave = js[js.index("function leaveNode(id, h) {") : js.index("function render() {")]
    assert 'h.g.setAttribute("tabindex", "-1");' in leave and 'h.g.setAttribute("tabindex", "0");' in leave


def test_live_bus_rides_the_ds_kit_subscribe_helper_not_raw_postmessage():
    """#4805: the view follows the delegation bus through the DS plugin-kit's `kit.subscribe`
    helper — which owns topic qualification, the `since` high-water mark and own-publish echo
    filtering — instead of a hand-rolled `protoagent:subscribe` postMessage plus a
    `protoagent:event` message listener. The only postMessage left is the run-open request,
    which is NOT bus traffic (and a sibling test pins it)."""
    js, _css, _html = _view_files()
    # Subscribes via the kit, to the delegation topic, kept alive in the background.
    assert 'kit.subscribe(["delegation.#", "delegation.*"], (ev) => onEvent(ev.name, ev.data), { background: true });' in js
    # No hand-rolled bus frame remains — neither the subscribe post nor the event listener —
    # and the discarded manual seq high-water mark is gone (the kit tracks it now).
    assert "protoagent:subscribe" not in js
    assert "protoagent:event" not in js
    assert "lastSeq" not in js
    # The sole surviving postMessage is the run-open request (not bus traffic).
    assert js.count("parent.postMessage(") == 1
    assert 'parent.postMessage({ type: "protoagent:run:open", run_id: String(id) }, "*")' in js


def test_view_run_asks_the_console_for_our_own_runs_only():
    """#4726: the drawer's history rows and live cards offer "View run", which asks the console
    to open its run inspector over the plugin bridge. A peer's run lives in the peer's ledger
    (and its live edges are whitelisted without a run id), so only our own rows carry it."""
    js, css, _html = _view_files()
    assert 'parent.postMessage({ type: "protoagent:run:open", run_id: String(id) }, "*")' in js
    # History: our ledger's rows only, by their run id or (the route resolves it) edge uuid.
    assert "hist.map((r) => histRow(r, owner === SELF))" in js
    assert 'own ? runButton(r.run_id || r.edge_uuid) : ""' in js
    # Live cards: our own in-flight edges only.
    assert "if (!e.owner || e.owner === SELF) parts.push(runButton(e.run_id || e.id));" in js
    # The button is the DS kit's, bound once on the drawer body (it is re-rendered via innerHTML).
    assert 'class="pl-btn pl-btn--sm pl-btn--ghost run-open"' in js
    assert '$("d-body").addEventListener("click"' in js
    assert ".run-open" in css


@pytest.mark.platform_sensitive
@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_a_failed_swarm_fetch_never_holds_back_the_fleet():
    """The swarm scope is optional: run the view's own poll body with that fetch failing."""
    js, css, _html = _view_files()
    poll_scope = js[js.index("let scopeStale = false;") : js.index('$("swarm").addEventListener("change"')]
    line = next(x for x in js.splitlines() if "Promise.all([loadLive(), " in x and "loadRecent" not in x)
    script = (
        """
let scope = null, SEL = null, broken = true;
const log = [];
const loadLive = async () => log.push("live"), render = () => log.push("render");
const renderFeed = () => {}, renderDrawer = () => {}, setLive = (s) => log.push(s);
const showError = (m) => log.push("error:" + m);
async function loadScope() { if (broken) throw new Error("gone"); }
"""
        + poll_scope
        + "const tick = async () => {\n" + line + "\ncatch { setLive('off'); } };\n"
        + """
(async () => {
  await tick();                 // fleet view: silent
  scope = {}; await tick();     // a selected swarm says it is stale
  broken = false; await tick(); // and recovers
  console.log(JSON.stringify(log));
})();
"""
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    log = json.loads(out.stdout)
    assert log.count("render") == 3 and "off" not in log
    assert [x for x in log if x.startswith("error:")] == ["error:Couldn't refresh this swarm: gone", "error:"]
    assert ".dot.superseded {" in css
