"""``skills.self_edit_enabled``: the lead agent can edit and delete its own skills.

warBoss (2026-12-15) was asked to change its teaching skill and could not: ``update_skill``
only ever reached the background self-improvement reviewer, never the agent the operator
talks to. The setting binds it on the lead graph, off by default like
``soul.self_edit_enabled``, and never on a flat shared skill store.
"""

from __future__ import annotations

import pytest

from graph.config import LangGraphConfig


def _lead_graph_tool_names(**cfg) -> set[str]:
    from unittest.mock import patch

    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    class _Fake(GenericFakeChatModel):
        def bind_tools(self, tools, **k):
            return self

    fake = _Fake(messages=iter([AIMessage(content="x")]))
    with patch("graph.agent.create_llm", lambda *a, **k: fake):
        from graph.agent import create_agent_graph

        g = create_agent_graph(LangGraphConfig(**cfg))
    node = g.nodes["tools"]
    for obj in (node, getattr(node, "runnable", None), getattr(node, "bound", None)):
        tbn = getattr(obj, "tools_by_name", None)
        if tbn:
            return set(tbn.keys())
    raise AssertionError("could not locate the ToolNode tool map")


def test_off_by_default():
    names = _lead_graph_tool_names()
    assert "update_skill" not in names and "delete_skill" not in names


def test_on_binds_update_and_delete_on_the_lead_graph():
    names = _lead_graph_tool_names(skills_self_edit_enabled=True)
    assert {"update_skill", "delete_skill"} <= names


@pytest.mark.parametrize("cfg", [{"skills_scope": "shared"}, {"skills_shared": True}])
def test_never_on_a_shared_store(cfg):
    assert "update_skill" not in _lead_graph_tool_names(skills_self_edit_enabled=True, **cfg)


def test_read_from_yaml(tmp_path):
    p = tmp_path / "langgraph-config.yaml"
    p.write_text("skills:\n  self_edit_enabled: true\n")
    assert LangGraphConfig.from_yaml(str(p)).skills_self_edit_enabled is True


def test_a_plugin_skill_refusal_tells_the_agent_what_to_do(monkeypatch, tmp_path):
    import runtime.state as rs
    from tools.self_edit_tools import _build_skill_editor_tools

    class _Index:
        def all_skills(self):
            return [{"id": 1, "name": "wh40k-teach", "source": "disk", "tier": ""}]

    monkeypatch.setattr(rs.STATE, "skills_index", _Index(), raising=False)
    monkeypatch.setattr("infra.paths.user_skills_dir", lambda create=False: tmp_path)
    update_skill = _build_skill_editor_tools()[0]
    out = update_skill.invoke(
        {"name": "wh40k-teach", "description": "d", "body": "b", "reason": "operator asked"}
    )
    assert "Refusing to update bundled skill" in out and "tell the operator" in out


def test_a_plugin_skill_delete_refusal_tells_the_agent_what_to_do(monkeypatch, tmp_path):
    import runtime.state as rs
    from tools.self_edit_tools import _build_skill_editor_tools

    class _Index:
        def all_skills(self):
            return [{"id": 1, "name": "wh40k-teach", "source": "disk", "tier": ""}]

    monkeypatch.setattr(rs.STATE, "skills_index", _Index(), raising=False)
    monkeypatch.setattr("infra.paths.user_skills_dir", lambda create=False: tmp_path)
    delete_skill = _build_skill_editor_tools()[1]
    out = delete_skill.invoke({"name": "wh40k-teach", "reason": "operator asked"})
    assert "Refusing to delete bundled skill" in out and "tell the operator" in out
