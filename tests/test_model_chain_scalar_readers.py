"""``model.name`` may be an ordered chain (ADR 0133). Code that needs ONE model id must read
its first entry: a turn that ended before any model call reported usage used to raise
``'list' object has no attribute 'startswith'`` and lose its telemetry row."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from observability.telemetry_store import TelemetryStore

CHAIN = ["anthropic-oauth:claude-opus-5-5", "openai-codex:gpt-6.1-sol"]


@pytest.fixture
def state(monkeypatch, tmp_path):
    import runtime.state as rs
    from graph.config import LangGraphConfig

    cfg = LangGraphConfig()
    cfg.model_name = list(CHAIN)
    store = TelemetryStore(str(tmp_path / "telemetry.db"))
    monkeypatch.setattr(rs.STATE, "graph_config", cfg, raising=False)
    monkeypatch.setattr(rs.STATE, "telemetry_store", store, raising=False)
    return rs.STATE


def test_turn_with_no_model_call_is_recorded_under_the_first_model(state):
    from observability.turn_telemetry import record_turn

    record_turn(task_id="t1", session_id="s1", state="canceled", models=[])
    (row,) = state.telemetry_store.recent(limit=5)
    assert row["task_id"] == "t1"
    assert row["model"] == CHAIN[0]


def test_turn_account_reads_the_first_model_of_a_bare_chain(state, monkeypatch):
    import graph.delegation_usage as usage
    from observability.turn_telemetry import _turn_account

    state.graph_config.model_name = ["smart", "fast"]
    state.graph_config.model_provider = "anthropic-oauth"
    monkeypatch.setattr(usage, "provider_account", lambda provider: (provider, "acct"))
    assert _turn_account("smart", "") == ("anthropic-oauth", "acct")


def test_insights_price_the_first_model_before_any_turn(state, monkeypatch):
    from observability import pricing
    from operator_api.telemetry_routes import register_telemetry_routes

    seen = []
    monkeypatch.setattr(pricing, "cache_read_savings_usd", lambda model, tokens: seen.append(model) or 0.0)
    app = FastAPI()
    register_telemetry_routes(app)
    assert TestClient(app).get("/api/telemetry/insights").status_code == 200
    assert seen == [CHAIN[0]]


def test_blank_connection_test_sends_one_model_id(state, monkeypatch):
    import graph.config_io as config_io
    from operator_api.config_routes import register_config_routes

    state.graph_config.model_name = ["protolabs/smart", "protolabs/fast"]
    sent = []
    monkeypatch.setattr(
        config_io, "validate_model_connection", lambda base, key, model, **kw: sent.append(model) or (False, "x")
    )
    app = FastAPI()
    register_config_routes(app)
    TestClient(app).post("/api/config/test-model", json={})
    assert sent == ["protolabs/smart"]
