"""Tests for the delegate CRUD store + REST API (ADR 0025, PR2)."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import plugins.delegates.api as api
from plugins.delegates import store

pytestmark = pytest.mark.platform_sensitive


@pytest.fixture
def fake_io(monkeypatch):
    """In-memory config doc + secrets, swapped in for graph.config_io."""
    st = {"doc": {}, "secrets": {}}
    import graph.config_io as cio

    monkeypatch.setattr(cio, "load_yaml_doc", lambda *a, **k: st["doc"])
    monkeypatch.setattr(cio, "save_yaml_doc", lambda doc, *a, **k: st.update(doc=doc))
    monkeypatch.setattr(cio, "load_secrets", lambda: st["secrets"])

    def _save_secrets(upd):
        for sec, vals in (upd or {}).items():
            st["secrets"].setdefault(sec, {}).update(vals)

    monkeypatch.setattr(cio, "save_secrets", _save_secrets)
    return st


# ── store ─────────────────────────────────────────────────────────────────────


def test_upsert_routes_secret_to_overlay_and_strips_config(fake_io):
    store.upsert_delegate(
        {"name": "helm", "type": "a2a", "url": "https://h/a2a", "auth": {"scheme": "bearer", "token": "SEKRET"}}
    )
    stored = fake_io["doc"]["delegates"][0]
    assert stored["auth"] == {"scheme": "bearer"}  # token stripped from config
    assert "SEKRET" not in str(stored)
    assert fake_io["secrets"]["delegate_secrets"]["helm.auth.token"] == "SEKRET"


def test_merged_delegates_overlays_secret(fake_io):
    store.upsert_delegate({"name": "opus", "type": "openai", "url": "https://g/v1", "model": "m", "api_key": "K"})
    assert "K" not in str(fake_io["doc"]["delegates"])  # not in tracked config
    merged = store.merged_delegates()
    assert merged[0]["api_key"] == "K"  # overlaid back at load


def test_upsert_replaces_by_name_and_delete(fake_io):
    store.upsert_delegate({"name": "p", "type": "acp", "command": "proto", "workdir": "/tmp"})
    store.upsert_delegate({"name": "p", "type": "acp", "command": "proto2", "workdir": "/tmp"})
    assert len(fake_io["doc"]["delegates"]) == 1
    assert fake_io["doc"]["delegates"][0]["command"] == "proto2"
    store.delete_delegate("p")
    assert fake_io["doc"]["delegates"] == []


# ── API ───────────────────────────────────────────────────────────────────────


@pytest.fixture
def client(fake_io, monkeypatch):
    async def _noreload():
        return True, "reloaded"

    monkeypatch.setattr(api, "_reload", _noreload)
    app = FastAPI()
    app.include_router(api.build_router())
    return TestClient(app)


def test_delegate_types_endpoint(client):
    r = client.get("/api/delegate-types")
    assert r.status_code == 200
    assert {t["type"] for t in r.json()["types"]} == {"a2a", "openai", "acp"}


def test_create_list_update_delete_flow(client, fake_io):
    # create
    r = client.post(
        "/api/delegates", json={"name": "opus", "type": "openai", "url": "https://g/v1", "model": "m", "api_key": "K"}
    )
    assert r.status_code == 200 and r.json()["ok"] is True
    names = [d["name"] for d in r.json()["delegates"]]
    assert names == ["opus"]
    # secret routed, not echoed
    body = r.json()["delegates"][0]
    assert "K" not in str(body) and body["has_secret"] is True
    assert fake_io["secrets"]["delegate_secrets"]["opus.api_key"] == "K"

    # duplicate → 409
    assert (
        client.post(
            "/api/delegates", json={"name": "opus", "type": "openai", "url": "https://g/v1", "model": "m"}
        ).status_code
        == 409
    )

    # list
    assert [d["name"] for d in client.get("/api/delegates").json()["delegates"]] == ["opus"]

    # update missing → 404
    assert (
        client.put("/api/delegates/nope", json={"type": "openai", "url": "https://g/v1", "model": "m"}).status_code
        == 404
    )
    # update ok
    r = client.put("/api/delegates/opus", json={"type": "openai", "url": "https://g/v1", "model": "m2"})
    assert r.status_code == 200
    assert client.get("/api/delegates").json()["delegates"][0]["model"] == "m2"

    # delete
    assert client.request("DELETE", "/api/delegates/opus").status_code == 200
    assert client.get("/api/delegates").json()["delegates"] == []


def test_create_invalid_returns_400(client):
    assert client.post("/api/delegates", json={"name": "x", "type": "nope"}).status_code == 400
    assert (
        client.post("/api/delegates", json={"name": "y", "type": "openai", "url": "https://g/v1"}).status_code == 400
    )  # no model


@pytest.mark.parametrize("outcome", [
    "model", "no_model", "rpc_error", "timeout", "handshake_error",
    "refusal", "cancelled", "max_tokens", "background_pending", "empty", "empty_no_reason",
])
def test_test_endpoint_acp_prompt_round_trip(client, monkeypatch, tmp_path, outcome):
    import asyncio
    import sys
    from unittest.mock import AsyncMock

    from plugins.coding_agent.acp_client import AcpClient, AcpError

    calls = []

    async def handshake(self):
        calls.append("handshake")
        if outcome == "handshake_error":
            raise AcpError("agent exited")
        self._protocol_version = 1

    async def prompt(self, text, *, timeout, fresh_session):
        calls.append("prompt")
        assert text == "Reply with OK."
        assert timeout == 60 and fresh_session is True
        assert self.session_id_path is None and self.record_runs is False
        assert self.env == {"ANTHROPIC_MODEL": "claude-opus-5-5"}
        assert self.env_remove == ["HOST_SECRET"]
        assert self.env_passthrough == ["CUSTOM_AUTH"]
        if outcome == "timeout":
            raise asyncio.TimeoutError
        if outcome == "rpc_error":
            # Use the real wire-error handler, including its remediation formatter.
            future = asyncio.get_running_loop().create_future()
            self._pending[1] = future
            await self._handle({"id": 1, "error": {
                "code": -32603, "message": "Internal error",
                "data": "Claude Code 2.1.179 does not support this model; version 2.1.280 or newer is required.",
            }})
            await future
        self._model_id = "claude-opus-5-5" if outcome == "model" else None
        self.last_stop_reason = (
            outcome if outcome in {"refusal", "cancelled", "max_tokens", "background_pending"}
            else None if outcome in {"no_model", "empty_no_reason"} else "end_turn"
        )
        if outcome in {"empty", "empty_no_reason"}:
            return " \n\t"
        return "OK"

    close = AsyncMock()
    monkeypatch.setattr(AcpClient, "handshake", handshake)
    monkeypatch.setattr(AcpClient, "prompt", prompt)
    monkeypatch.setattr(AcpClient, "close", close)
    r = client.post("/api/delegates/test", json={
        "name": "t", "type": "acp", "command": sys.executable, "workdir": str(tmp_path),
        "env": {"ANTHROPIC_MODEL": "claude-opus-5-5"},
        "env_remove": ["HOST_SECRET"], "env_passthrough": ["CUSTOM_AUTH"],
    })
    assert r.status_code == 200
    body = r.json()
    assert calls == (["handshake"] if outcome == "handshake_error" else ["handshake", "prompt"])
    close.assert_awaited_once()
    if outcome in {"model", "no_model"}:
        assert body["ok"] is True and "prompt round-trip passed" in body["detail"]
        assert ("claude-opus-5-5" in body["detail"]) == (outcome == "model")
    else:
        assert body["ok"] is False
        if outcome == "rpc_error":
            assert "does not support this model" in body["error"]
            assert "claude update` won't help" in body["error"]
            assert "CLAUDE_CODE_EXECUTABLE" in body["error"]
        elif outcome == "timeout":
            assert body["error"] == "ACP prompt round-trip timed out after 60 seconds."
        elif outcome == "handshake_error":
            assert "handshake failed" in body["error"]
        elif outcome in {"empty", "empty_no_reason"}:
            assert "prompt round-trip failed" in body["error"]
            assert "produced no text" in body["error"]
        else:
            assert body["error"] == f"ACP prompt round-trip failed: {outcome}"


async def test_acp_health_probe_never_prompts(monkeypatch, tmp_path):
    import sys
    from unittest.mock import AsyncMock

    from plugins.coding_agent.acp_client import AcpClient

    prompt = AsyncMock()
    monkeypatch.setattr(AcpClient, "handshake", AsyncMock())
    monkeypatch.setattr(AcpClient, "prompt", prompt)
    monkeypatch.setattr(AcpClient, "close", AsyncMock())
    adapter = api.ADAPTERS["acp"]
    d = adapter.parse({"name": "t", "type": "acp", "command": sys.executable, "workdir": str(tmp_path)})
    assert (await adapter.probe(d))["ok"] is True
    prompt.assert_not_awaited()


def test_test_endpoint_unknown_type_400(client):
    assert client.post("/api/delegates/test", json={"type": "nope"}).status_code == 400


def test_list_includes_health_snapshot(client, monkeypatch):
    import plugins.delegates.health as H

    client.post("/api/delegates", json={"name": "opus", "type": "openai", "url": "https://g/v1", "model": "m"})
    monkeypatch.setattr(H, "health_snapshot", lambda: {"opus": {"ok": True, "latency_ms": 12, "detail": "ok"}})
    body = client.get("/api/delegates").json()["delegates"][0]
    assert body["health"]["ok"] is True and body["health"]["latency_ms"] == 12


def test_test_endpoint_probes_saved_delegate_by_name(client, monkeypatch, tmp_path):
    # The per-row Test button sends only {name, type}; the endpoint must probe the
    # STORED config (command/workdir), not fail on the missing fields.
    import sys
    from unittest.mock import AsyncMock

    from plugins.coding_agent.acp_client import AcpClient

    async def _ok(self):
        self._protocol_version = 1

    async def _noop(self):
        pass

    monkeypatch.setattr(AcpClient, "handshake", _ok)
    monkeypatch.setattr(AcpClient, "close", _noop)
    monkeypatch.setattr(AcpClient, "prompt", AsyncMock(return_value="OK"))
    client.post(
        "/api/delegates",
        json={"name": "proto", "type": "acp", "command": sys.executable, "workdir": str(tmp_path)},
    )
    r = client.post("/api/delegates/test", json={"name": "proto", "type": "acp"})
    assert r.status_code == 200 and r.json()["ok"] is True


def test_public_view_redacts_secrets_including_nested_env():
    raw = {
        "name": "proto",
        "type": "acp",
        "command": "proto",
        "workdir": "/tmp",
        "env": {"HOME": "/h", "OPENAI_BASE_URL": "https://g/v1", "OPENAI_API_KEY": "sk-LEAK"},
    }
    view = api._public_view(raw)
    assert "sk-LEAK" not in str(view)  # nested env secret redacted
    assert view["env"]["OPENAI_API_KEY"] == "***"
    assert view["env"]["HOME"] == "/h"  # non-secret env preserved


def test_public_view_drops_top_level_secrets():
    raw = {"name": "o", "type": "openai", "url": "https://g/v1", "model": "m", "api_key": "sk-X"}
    view = api._public_view(raw)
    assert "sk-X" not in str(view) and "api_key" not in view
    raw2 = {"name": "h", "type": "a2a", "url": "https://h/a2a", "auth": {"scheme": "bearer", "token": "SEKRET-TOKEN"}}
    view2 = api._public_view(raw2)
    assert "SEKRET-TOKEN" not in str(view2) and view2["auth"] == {"scheme": "bearer"}


def test_public_view_serializes_env_remove_without_redacting_names():
    # env_remove holds env VAR NAMES, not secrets (#2117 acceptance #5) — they serialize
    # through the public view intact, while secret-named `env` VALUES are still redacted.
    raw = {
        "name": "coder",
        "type": "acp",
        "command": "proto",
        "workdir": "/tmp",
        "env_remove": ["PROTOAGENT_", "A2A_AUTH_TOKEN"],
        "env": {"HOME": "/h", "OPENAI_API_KEY": "sk-LEAK"},
    }
    view = api._public_view(raw)
    assert view["env_remove"] == ["PROTOAGENT_", "A2A_AUTH_TOKEN"]  # names pass through, not "***"
    assert view["env"]["OPENAI_API_KEY"] == "***"  # secret env value still redacted
    assert "sk-LEAK" not in str(view)


# ── per-delegate env editor + secret tier (#2114) ─────────────────────────────


def test_every_adapter_type_exposes_the_env_editor_field(client):
    # The env editor is available on ALL adapter types (a2a/openai/acp), so operators can
    # author env-carrying delegates from the console form for any type.
    for t in client.get("/api/delegate-types").json()["types"]:
        kinds = {f["kind"] for f in t["fields"]}
        assert "envmap" in kinds, f"{t['type']} is missing the env editor field"


def test_upsert_routes_marked_env_secret_and_keeps_empty_reference(fake_io):
    store.upsert_delegate(
        {
            "name": "coder",
            "type": "acp",
            "command": "claude-agent-acp",
            "workdir": "/repo",
            "env": {"ANTHROPIC_BASE_URL": "https://gw/v1", "ANTHROPIC_AUTH_TOKEN": "sk-secret"},
            "env_secret": ["ANTHROPIC_AUTH_TOKEN"],
        }
    )
    stored = fake_io["doc"]["delegates"][0]
    assert stored["env"]["ANTHROPIC_BASE_URL"] == "https://gw/v1"  # non-secret pair intact
    assert stored["env"]["ANTHROPIC_AUTH_TOKEN"] == ""  # empty reference in tracked config
    assert "sk-secret" not in str(stored)
    assert "env_secret" not in stored  # form-only marker never persisted
    assert fake_io["secrets"]["delegate_secrets"]["coder.env.ANTHROPIC_AUTH_TOKEN"] == "sk-secret"


def test_upsert_routes_explicitly_marked_secret_with_innocuous_name(fake_io):
    # A var whose NAME doesn't look secret-bearing still routes to secrets.yaml when the
    # operator toggled the row secret (the explicit-marker path).
    store.upsert_delegate(
        {
            "name": "coder",
            "type": "acp",
            "command": "c",
            "workdir": "/repo",
            "env": {"GATEWAY_ID": "g-123"},
            "env_secret": ["GATEWAY_ID"],
        }
    )
    stored = fake_io["doc"]["delegates"][0]
    assert stored["env"]["GATEWAY_ID"] == ""
    assert fake_io["secrets"]["delegate_secrets"]["coder.env.GATEWAY_ID"] == "g-123"


def test_upsert_auto_routes_secret_named_env_without_a_marker(fake_io):
    # A secret-NAMED env value (OPENAI_API_KEY) is routed even without the toggle, so a
    # credential never lands in tracked config by accident.
    store.upsert_delegate(
        {"name": "coder", "type": "acp", "command": "c", "workdir": "/repo", "env": {"OPENAI_API_KEY": "sk-LEAK"}}
    )
    stored = fake_io["doc"]["delegates"][0]
    assert stored["env"]["OPENAI_API_KEY"] == ""
    assert "sk-LEAK" not in str(stored)
    assert fake_io["secrets"]["delegate_secrets"]["coder.env.OPENAI_API_KEY"] == "sk-LEAK"


def test_merged_delegates_overlays_env_secret_back(fake_io):
    store.upsert_delegate(
        {
            "name": "coder",
            "type": "acp",
            "command": "c",
            "workdir": "/repo",
            "env": {"ANTHROPIC_BASE_URL": "https://gw/v1", "ANTHROPIC_AUTH_TOKEN": "sk-secret"},
            "env_secret": ["ANTHROPIC_AUTH_TOKEN"],
        }
    )
    assert "sk-secret" not in str(fake_io["doc"]["delegates"])  # not in tracked config
    merged = store.merged_delegates()[0]
    assert merged["env"]["ANTHROPIC_AUTH_TOKEN"] == "sk-secret"  # real value overlaid at load
    assert merged["env"]["ANTHROPIC_BASE_URL"] == "https://gw/v1"


def test_upsert_no_env_leaves_config_and_secrets_untouched(fake_io):
    # Acceptance #4: an adapter with no env configured stores no `env` key and creates no
    # secrets.yaml entry.
    store.upsert_delegate({"name": "p", "type": "acp", "command": "proto", "workdir": "/tmp"})
    stored = fake_io["doc"]["delegates"][0]
    assert "env" not in stored
    assert fake_io["secrets"].get("delegate_secrets", {}) == {}


def test_upsert_persists_env_remove_as_a_list(fake_io):
    store.upsert_delegate(
        {
            "name": "coder",
            "type": "acp",
            "command": "c",
            "workdir": "/repo",
            "env_remove": ["PROTOAGENT_", "A2A_AUTH_TOKEN"],
        }
    )
    assert fake_io["doc"]["delegates"][0]["env_remove"] == ["PROTOAGENT_", "A2A_AUTH_TOKEN"]


def test_a2a_and_openai_adapters_carry_env(fake_io):
    # a2a/openai don't dispatch env themselves, but the field round-trips through config so
    # forks/plugins that DO consume it can be authored from the console.
    from plugins.delegates.adapters import ADAPTERS

    store.upsert_delegate(
        {"name": "peer", "type": "a2a", "url": "https://p/a2a", "env": {"HTTP_PROXY": "http://proxy:8080"}}
    )
    stored = fake_io["doc"]["delegates"][0]
    assert stored["env"] == {"HTTP_PROXY": "http://proxy:8080"}
    d = ADAPTERS["a2a"].parse(store.merged_delegates()[0])
    assert d.env == {"HTTP_PROXY": "http://proxy:8080"}


def test_public_view_masks_env_secret_by_overlay_and_flags_it(fake_io):
    # A secret env value comes back as a stored empty reference; the view masks it (even
    # with an innocuous name) using the overlay and sets has_env_secrets.
    fake_io["secrets"]["delegate_secrets"] = {"coder.env.GATEWAY_ID": "g-123"}
    raw = {
        "name": "coder",
        "type": "acp",
        "command": "c",
        "workdir": "/repo",
        "env": {"GATEWAY_ID": "", "PLAIN": "v"},
    }
    view = api._public_view(raw)
    assert view["env"]["GATEWAY_ID"] == "***"  # masked via the overlay, not the name
    assert view["env"]["PLAIN"] == "v"
    assert view["has_env_secrets"] is True
    assert "g-123" not in str(view)


def test_create_with_env_secret_routes_masks_and_merges(client, fake_io):
    # End-to-end acceptance #1/#2/#3: create a delegate with a non-secret + secret env pair
    # and an env_remove list; the value is routed, masked on read, and merged at load.
    r = client.post(
        "/api/delegates",
        json={
            "name": "coder",
            "type": "acp",
            "command": "claude-agent-acp",
            "workdir": "/repo",
            "env": {"ANTHROPIC_BASE_URL": "https://gw/v1", "ANTHROPIC_AUTH_TOKEN": "sk-secret"},
            "env_secret": ["ANTHROPIC_AUTH_TOKEN"],
            "env_remove": ["PROTOAGENT_"],
        },
    )
    assert r.status_code == 200 and r.json()["ok"] is True
    assert "sk-secret" not in str(r.json())  # value never echoed to the client
    view = next(d for d in r.json()["delegates"] if d["name"] == "coder")
    assert view["env"]["ANTHROPIC_AUTH_TOKEN"] == "***"  # set-but-masked
    assert view["env"]["ANTHROPIC_BASE_URL"] == "https://gw/v1"
    assert view["has_env_secrets"] is True
    assert view["env_remove"] == ["PROTOAGENT_"]
    # secret VALUE in secrets.yaml under the env key; config holds an empty reference.
    assert fake_io["secrets"]["delegate_secrets"]["coder.env.ANTHROPIC_AUTH_TOKEN"] == "sk-secret"
    stored = next(d for d in fake_io["doc"]["delegates"] if d["name"] == "coder")
    assert stored["env"]["ANTHROPIC_AUTH_TOKEN"] == ""
    # what the runtime sees (merged) carries the real secret value.
    assert store.merged_delegates()[0]["env"]["ANTHROPIC_AUTH_TOKEN"] == "sk-secret"


def test_edit_keeps_stored_env_secret_when_row_left_masked(client, fake_io):
    # Acceptance #2 round-trip: on edit, a masked secret row comes back blank; re-saving with
    # the key present + blank keeps the stored value rather than clobbering it.
    client.post(
        "/api/delegates",
        json={
            "name": "coder",
            "type": "acp",
            "command": "c",
            "workdir": "/repo",
            "env": {"ANTHROPIC_AUTH_TOKEN": "sk-secret"},
            "env_secret": ["ANTHROPIC_AUTH_TOKEN"],
        },
    )
    # The form re-sends the masked row as an empty value, still marked secret.
    r = client.put(
        "/api/delegates/coder",
        json={
            "type": "acp",
            "command": "c",
            "workdir": "/repo",
            "env": {"ANTHROPIC_AUTH_TOKEN": ""},
            "env_secret": ["ANTHROPIC_AUTH_TOKEN"],
        },
    )
    assert r.status_code == 200
    assert fake_io["secrets"]["delegate_secrets"]["coder.env.ANTHROPIC_AUTH_TOKEN"] == "sk-secret"
    assert store.merged_delegates()[0]["env"]["ANTHROPIC_AUTH_TOKEN"] == "sk-secret"


def test_removing_a_secret_env_row_prunes_the_stored_value(tmp_path, monkeypatch):
    """QA panel major on #2150: deleting a secret row must delete its stored value —
    an orphaned delegate_secrets entry would re-inject at every spawn forever."""
    import yaml

    from plugins.delegates import store

    sp = tmp_path / "secrets.yaml"
    sp.write_text(
        yaml.safe_dump({"delegate_secrets": {"d1.env.TOKEN": "sk-1", "d1.env.HOST": "h", "d2.env.TOKEN": "sk-2"}})
    )
    monkeypatch.setattr("graph.config_io.secrets_yaml_path", lambda: sp)
    monkeypatch.setattr("graph.config_io.load_secrets", lambda path=None: yaml.safe_load(sp.read_text()) or {})

    store._prune_secrets("d1", {"HOST"})  # TOKEN row removed by the operator
    left = yaml.safe_load(sp.read_text())["delegate_secrets"]
    assert "d1.env.TOKEN" not in left
    assert left["d1.env.HOST"] == "h"  # kept row untouched
    assert left["d2.env.TOKEN"] == "sk-2"  # other delegates untouched

    store._prune_secrets("d1", None, secret_field="token")  # delegate deleted
    left = yaml.safe_load(sp.read_text()).get("delegate_secrets", {})
    assert not any(k.startswith("d1.env.") or k == "d1.token" for k in left)
    assert left["d2.env.TOKEN"] == "sk-2"  # exact value, exact key — neighbor intact


def test_prune_never_swallows_a_dotted_neighbor(tmp_path, monkeypatch):
    """Round-2 pin: deleting 'dev' must NOT touch 'dev.staging' — matching is
    structured on <name>.env. / <name>.<secret_field>, never a bare name prefix."""
    import yaml

    from plugins.delegates import store

    sp = tmp_path / "secrets.yaml"
    sp.write_text(yaml.safe_dump({"delegate_secrets": {"dev.env.K": "a", "dev.token": "t", "dev.staging.env.K": "b"}}))
    monkeypatch.setattr("graph.config_io.secrets_yaml_path", lambda: sp)
    monkeypatch.setattr("graph.config_io.load_secrets", lambda path=None: yaml.safe_load(sp.read_text()) or {})

    store._prune_secrets("dev", None, secret_field="token")
    left = yaml.safe_load(sp.read_text())["delegate_secrets"]
    assert left == {"dev.staging.env.K": "b"}


def test_untoggling_a_secret_prunes_its_stale_stored_value(tmp_path, monkeypatch):
    """Round-2 pin: a var whose secret toggle is turned OFF must lose its stored
    value — otherwise merged_delegates overlays the stale secret over the operator's
    new plaintext at every load."""
    import yaml

    from plugins.delegates import store

    sp = tmp_path / "secrets.yaml"
    sp.write_text(yaml.safe_dump({"delegate_secrets": {"d1.env.MYVAR": "old-secret"}}))
    monkeypatch.setattr("graph.config_io.secrets_yaml_path", lambda: sp)
    monkeypatch.setattr("graph.config_io.load_secrets", lambda path=None: yaml.safe_load(sp.read_text()) or {})

    # MYVAR still exists on the entry but is no longer secret-routed → keep excludes it.
    store._prune_secrets("d1", set())
    assert not (yaml.safe_load(sp.read_text()) or {}).get("delegate_secrets", {})


# ── fleet-shared layer through the routes (ADR 0105) ──────────────────────────


def test_list_carries_scope_and_can_share_and_member_mutations_are_403(client, fake_io, monkeypatch):
    """`scope` rides every row and `can_share` says whether THIS instance may edit the
    host layer; a member editing/deleting a shared entry gets a 403, not a silent
    no-op — and may still register its own (shadowing) entry of the same name."""
    monkeypatch.setattr(
        store,
        "read_host_delegates_raw",
        lambda: [{"name": "cc", "type": "acp", "command": "/x", "workdir": "/w", "scope": "host"}],
    )
    monkeypatch.setattr(store, "can_write_host_layer", lambda: False)
    rows = client.get("/api/delegates").json()
    assert rows["can_share"] is False
    assert [(d["name"], d["scope"]) for d in rows["delegates"]] == [("cc", "host")]
    r = client.put("/api/delegates/cc", json={"type": "acp", "command": "/y", "workdir": "/w"})
    assert r.status_code == 403
    assert client.delete("/api/delegates/cc").status_code == 403
    r = client.post("/api/delegates", json={"name": "cc", "type": "acp", "command": "/mine", "workdir": "/w"})
    assert r.status_code == 200, r.text
    assert [(d["name"], d["scope"]) for d in r.json()["delegates"]] == [("cc", "agent")]


def test_hub_create_with_scope_host_is_refused_as_duplicate_when_name_exists(client, fake_io, monkeypatch):
    monkeypatch.setattr(
        store,
        "read_host_delegates_raw",
        lambda: [{"name": "cc", "type": "acp", "command": "/x", "workdir": "/w", "scope": "host"}],
    )
    assert client.get("/api/delegates").json()["can_share"] is True
    r = client.post("/api/delegates", json={"name": "cc", "type": "acp", "command": "/mine", "workdir": "/w"})
    assert r.status_code == 409


def test_scope_classification_is_normalized_everywhere(client, fake_io, monkeypatch):
    """`scope: "Host"` (case/padding) must classify the same in the route layer as in the
    store — the 409 duplicate check and the persisted layer can't disagree."""
    monkeypatch.setattr(
        store,
        "read_host_delegates_raw",
        lambda: [{"name": "cc", "type": "acp", "command": "/x", "workdir": "/w", "scope": "host"}],
    )
    r = client.post(
        "/api/delegates", json={"name": "cc", "type": "acp", "command": "/y", "workdir": "/w", "scope": " Host "}
    )
    assert r.status_code == 409  # same layer as the existing host entry — a dup, not a shadow


# ── delete/rename refuses when config still names the delegate (#3692) ──────────


def _acp(name):
    return {"name": name, "type": "acp", "command": "proto", "workdir": "/tmp"}


def test_find_delegate_references_covers_every_shape():
    # A bare name, a list, a {rung: name-or-list} ladder, a per-project map, and a
    # delegate fallback list all resolve to their dotted paths; the entry's OWN name
    # is not a reference to itself.
    doc = {
        "project_board": {
            "coder": "fable",
            "coders": {"reasoning": "fable", "opus": ["gpt", "fable"]},
            "projects": {"acme": {"coder": "fable", "coders": "fable"}},
        },
        "delegates": [
            _acp("fable"),  # itself — not a reference
            {**_acp("lead"), "fallbacks": ["fable"]},
        ],
    }
    assert set(store.find_delegate_references("fable", doc)) == {
        "project_board.coder",
        "project_board.coders.reasoning",
        "project_board.coders.opus[1]",
        "project_board.projects.acme.coder",
        "project_board.projects.acme.coders",
        "delegates.lead.fallbacks[0]",
    }
    assert store.find_delegate_references("unused", doc) == []


def test_delete_referenced_by_coders_ladder_is_refused_and_left_in_place(client, fake_io):
    # r1: a delegate the board's coders ladder names on two rungs — 409 naming each path,
    # and the delegate is left in place.
    client.post("/api/delegates", json=_acp("fable"))
    fake_io["doc"]["project_board"] = {"coders": {"reasoning": "fable", "opus": "fable"}}
    r = client.request("DELETE", "/api/delegates/fable")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "project_board.coders.reasoning" in detail and "project_board.coders.opus" in detail
    assert [d["name"] for d in client.get("/api/delegates").json()["delegates"]] == ["fable"]


def test_delete_finds_single_coder_and_per_project_coders_map(client, fake_io):
    # r2: references in project_board.coder and a per-project coders map are also found.
    client.post("/api/delegates", json=_acp("fable"))
    fake_io["doc"]["project_board"] = {
        "coder": "fable",
        "projects": {"acme": {"coders": ["fable", "other"]}},
    }
    r = client.request("DELETE", "/api/delegates/fable")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "project_board.coder" in detail
    assert "project_board.projects.acme.coders[0]" in detail


def test_delete_unreferenced_delegate_works_as_before(client, fake_io):
    # r3: an unreferenced delegate deletes exactly as before.
    client.post("/api/delegates", json=_acp("solo"))
    fake_io["doc"]["project_board"] = {"coder": "someone-else"}
    assert client.request("DELETE", "/api/delegates/solo").status_code == 200
    assert client.get("/api/delegates").json()["delegates"] == []


def test_force_deletes_despite_references(client, fake_io):
    # r4: the explicit force opt-in deletes despite references.
    client.post("/api/delegates", json=_acp("fable"))
    fake_io["doc"]["project_board"] = {"coders": {"reasoning": "fable"}}
    assert client.request("DELETE", "/api/delegates/fable", params={"force": "true"}).status_code == 200
    assert client.get("/api/delegates").json()["delegates"] == []


def test_rename_referenced_delegate_is_refused_the_same_way(client, fake_io):
    # r5: renaming a referenced delegate (name in body differs from the path) is refused
    # the same way and leaves it in place.
    client.post("/api/delegates", json=_acp("fable"))
    fake_io["doc"]["project_board"] = {"coders": {"reasoning": "fable"}}
    r = client.put("/api/delegates/fable", json=_acp("fable2"))
    assert r.status_code == 409
    assert "project_board.coders.reasoning" in r.json()["detail"]
    assert [d["name"] for d in client.get("/api/delegates").json()["delegates"]] == ["fable"]


def test_delete_with_repoint_rewrites_every_reference(client, fake_io):
    # Bonus: repoint_to rewrites every reference to another delegate in the same save.
    client.post("/api/delegates", json=_acp("fable"))
    client.post("/api/delegates", json=_acp("opusx"))
    fake_io["doc"]["project_board"] = {"coders": {"reasoning": "fable", "opus": "fable"}}
    r = client.request("DELETE", "/api/delegates/fable", params={"repoint_to": "opusx"})
    assert r.status_code == 200
    assert [d["name"] for d in r.json()["delegates"]] == ["opusx"]
    assert fake_io["doc"]["project_board"]["coders"] == {"reasoning": "opusx", "opus": "opusx"}


def test_delete_repoint_to_unknown_delegate_is_rejected(client, fake_io):
    # A repoint target must name another configured delegate — a missing one just moves
    # the dangling reference, so it's a 400.
    client.post("/api/delegates", json=_acp("fable"))
    fake_io["doc"]["project_board"] = {"coder": "fable"}
    r = client.request("DELETE", "/api/delegates/fable", params={"repoint_to": "ghost"})
    assert r.status_code == 400
    assert [d["name"] for d in client.get("/api/delegates").json()["delegates"]] == ["fable"]


def test_delete_repoint_refused_by_scope_leaves_references_untouched(client, fake_io, monkeypatch):
    # #3692 review: a host-shared delegate a member can't delete must 403 WITHOUT having
    # already rewritten its config references. The repoint save is deferred until after
    # the removal succeeds, so a refusal leaves both the delegate and every reference
    # exactly as they were — not silently repointed behind a 403.
    monkeypatch.setattr(
        store,
        "read_host_delegates_raw",
        lambda: [{"name": "fable", "type": "acp", "command": "/x", "workdir": "/w", "scope": "host"}],
    )
    monkeypatch.setattr(store, "can_write_host_layer", lambda: False)
    client.post("/api/delegates", json=_acp("opusx"))  # a valid (agent-layer) repoint target
    fake_io["doc"]["project_board"] = {"coders": {"reasoning": "fable", "opus": "fable"}}
    r = client.request("DELETE", "/api/delegates/fable", params={"repoint_to": "opusx"})
    assert r.status_code == 403
    # references NOT rewritten to opusx despite repoint_to — the refusal touched nothing
    assert fake_io["doc"]["project_board"]["coders"] == {"reasoning": "fable", "opus": "fable"}
    # and the host-shared delegate is still on the bench
    assert "fable" in [d["name"] for d in client.get("/api/delegates").json()["delegates"]]


def test_rename_with_force_repoints_references_to_the_new_name(client, fake_io):
    # Bonus: a forced rename doesn't strand references — they follow to the new name.
    client.post("/api/delegates", json=_acp("fable"))
    fake_io["doc"]["project_board"] = {"coders": {"reasoning": "fable"}}
    r = client.put("/api/delegates/fable", params={"force": "true"}, json=_acp("fable2"))
    assert r.status_code == 200
    assert [d["name"] for d in r.json()["delegates"]] == ["fable2"]
    assert fake_io["doc"]["project_board"]["coders"] == {"reasoning": "fable2"}


def test_force_with_repoint_still_rewrites_every_reference(client, fake_io):
    # QA panel (#3736): `force` waives the refusal, it must not drop an explicit
    # `repoint_to` — both together delete AND repoint, never strand the references.
    client.post("/api/delegates", json=_acp("fable"))
    client.post("/api/delegates", json=_acp("opusx"))
    fake_io["doc"]["project_board"] = {"coders": {"reasoning": "fable", "opus": "fable"}}
    r = client.request("DELETE", "/api/delegates/fable", params={"force": "true", "repoint_to": "opusx"})
    assert r.status_code == 200
    assert [d["name"] for d in r.json()["delegates"]] == ["opusx"]
    assert fake_io["doc"]["project_board"]["coders"] == {"reasoning": "opusx", "opus": "opusx"}


def test_force_with_unknown_repoint_target_is_still_rejected(client, fake_io):
    client.post("/api/delegates", json=_acp("fable"))
    fake_io["doc"]["project_board"] = {"coder": "fable"}
    r = client.request("DELETE", "/api/delegates/fable", params={"force": "true", "repoint_to": "ghost"})
    assert r.status_code == 400
    assert [d["name"] for d in client.get("/api/delegates").json()["delegates"]] == ["fable"]
    assert fake_io["doc"]["project_board"] == {"coder": "fable"}


def test_rename_with_repoint_to_sends_references_to_the_third_delegate(client, fake_io):
    # A rename's `repoint_to` overrides the new name as the reference target.
    client.post("/api/delegates", json=_acp("fable"))
    client.post("/api/delegates", json=_acp("opusx"))
    fake_io["doc"]["project_board"] = {"coder": "fable", "coders": {"reasoning": "fable"}}
    r = client.put("/api/delegates/fable", params={"repoint_to": "opusx"}, json=_acp("fable2"))
    assert r.status_code == 200
    assert sorted(d["name"] for d in r.json()["delegates"]) == ["fable2", "opusx"]
    assert fake_io["doc"]["project_board"] == {"coder": "opusx", "coders": {"reasoning": "opusx"}}


def test_rename_keeps_the_stored_secret_under_the_new_name(fake_io):
    # _rekey_secrets: a renamed delegate keeps its credential — stored under the new name
    # and overlaid back at load.
    store.upsert_delegate({"name": "opus", "type": "openai", "url": "https://g/v1", "model": "m", "api_key": "K"})
    assert fake_io["secrets"]["delegate_secrets"]["opus.api_key"] == "K"
    store.rename_delegate("opus", {"name": "opus2", "type": "openai", "url": "https://g/v1", "model": "m"})
    assert fake_io["secrets"]["delegate_secrets"]["opus2.api_key"] == "K"
    merged = {d["name"]: d for d in store.merged_delegates()}
    assert set(merged) == {"opus2"} and merged["opus2"]["api_key"] == "K"


def test_the_roster_service_lists_delegates_without_credentials(monkeypatch):
    """Swarms offers these to its lead, so a token must never be among them."""
    import plugins.delegates as delegates
    from graph.plugins.testkit import FakeRegistry
    from runtime.state import STATE

    entry = dict(name="desk", type="a2a", description="Front desk", url="http://127.0.0.1:9/a2a",
                 auth=dict(scheme="bearer", token="s3cret"))
    monkeypatch.setattr(delegates, "_load_delegates_config", lambda: [entry])
    monkeypatch.setattr(STATE, "delegate_registry", None, raising=False)
    reg = FakeRegistry(plugin_id="delegates")
    delegates.register(reg)
    assert reg.services["delegates.roster"]() == [
        dict(name="desk", type="a2a", description="Front desk", url="http://127.0.0.1:9/a2a")
    ]
