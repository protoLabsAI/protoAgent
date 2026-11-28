"""Fail-fast at dispatch when a delegation prompt names tools the subagent won't have (#4327).

A delegated ``researcher`` asked to use ``read_file``/``pdf_look`` (bound to the LEAD, never
to the researcher) used to run to completion and come back "blocked": ``_subagent_tools``
silently dropped the ungranted names and the dispatch proceeded regardless. The guard scans
the PROMPT for lead tool names absent from the resolved subagent toolset and refuses BEFORE
the subagent graph is invoked. This does NOT change what a subagent inherits — only whether
we start. Builds the ``task``/``task_batch`` tools directly and fakes ``_run_subagent`` so no
real LLM runs, mirroring tests/test_task_batch.py.
"""

from __future__ import annotations

import asyncio

import pytest

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import tool

import graph.agent as agent_mod
from graph.agent import _dispatch_tool_gap, _prompt_missing_tools, _subagent_tools
from graph.config import LangGraphConfig
from graph.subagents.config import SUBAGENT_REGISTRY
from tools.lg_tools import SUBAGENT_DENIED_TOOLS, get_all_tools

RESEARCHER_TOOLS = list(SUBAGENT_REGISTRY["researcher"].tools)
# codebase-mapper allowlists read_file; a detached run gets it (full graph + fence), an
# in-graph task never does (pre-filesystem snapshot) — the split the background guard honours.
MAPPER_TOOLS = list(SUBAGENT_REGISTRY["codebase-mapper"].tools)


def _stub(name: str):
    """A minimal real BaseTool carrying ``name`` — the guard only reads ``.name``."""

    @tool(name)
    def _t() -> str:
        """stub tool"""
        return ""

    return _t


def _lead_tools(extra: list[str] | None = None) -> list:
    return [_stub(n) for n in [*RESEARCHER_TOOLS, *(extra or [])]]


class _FakeBackgroundMgr:
    """Records ``spawn`` calls and returns a stable job id — the detached dispatch path never
    runs a real subagent, so a refusal vs. a spawn is observable without an LLM."""

    def __init__(self):
        self.spawned: list[dict] = []

    async def spawn(self, **kwargs) -> str:
        self.spawned.append(kwargs)
        return f"bg-{len(self.spawned)}"


def _task_tools(monkeypatch, *, all_tools, lead_tool_names=None, recorder=None, background_mgr=None):
    """Build {name: tool} with ``_run_subagent`` replaced by a fake that records calls."""

    async def fake_run(**kwargs):
        if recorder is not None:
            recorder.append(kwargs)
        return f"OUT:{kwargs['description']}"

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(agent_mod, "_run_subagent", fake_run)
    tools = agent_mod._build_task_tools(
        LangGraphConfig(), all_tools, background_mgr=background_mgr, lead_tool_names=lead_tool_names
    )
    return {t.name: t for t in tools}


def _call(task, **args) -> str:
    out = asyncio.run(task.ainvoke({"name": "task", "args": args, "id": "tc-1", "type": "tool_call"}))
    return getattr(out, "content", out)


def _call_batch(task_batch, tasks, **args) -> str:
    out = asyncio.run(
        task_batch.ainvoke({"name": "task_batch", "args": {"tasks": tasks, **args}, "id": "tb-1", "type": "tool_call"})
    )
    return getattr(out, "content", out)


# ── _prompt_missing_tools (the scan) ──────────────────────────────────────────


def test_scan_flags_lead_tool_absent_from_subagent():
    missing = _prompt_missing_tools(
        "First use read_file to open docs/spec.md, then summarize it.",
        lead_tool_names=[*RESEARCHER_TOOLS, "read_file", "pdf_look"],
        sub_tool_names=RESEARCHER_TOOLS,
    )
    assert missing == ["read_file"]


def test_scan_flags_multiple_in_first_mention_order():
    missing = _prompt_missing_tools(
        "Run pdf_look on the attachment, then read_file the extracted text.",
        lead_tool_names=[*RESEARCHER_TOOLS, "read_file", "pdf_look"],
        sub_tool_names=RESEARCHER_TOOLS,
    )
    assert missing == ["pdf_look", "read_file"]


def test_scan_ignores_tool_the_subagent_has():
    missing = _prompt_missing_tools(
        "Use web_search to find the latest, then current_time to stamp it.",
        lead_tool_names=[*RESEARCHER_TOOLS, "read_file"],
        sub_tool_names=RESEARCHER_TOOLS,
    )
    assert missing == []


def test_scan_ignores_prose_and_names_the_lead_lacks():
    # "file" / "read" are prose; "frobnicate" is no tool at all — none are lead tools.
    missing = _prompt_missing_tools(
        "Please read the file carefully and frobnicate the result.",
        lead_tool_names=[*RESEARCHER_TOOLS, "read_file"],
        sub_tool_names=RESEARCHER_TOOLS,
    )
    assert missing == []


def test_scan_matches_whole_identifiers_only():
    # read_file embedded in a longer identifier must NOT match (word boundary).
    missing = _prompt_missing_tools(
        "The thread_filename and read_filename are unrelated.",
        lead_tool_names=[*RESEARCHER_TOOLS, "read_file"],
        sub_tool_names=RESEARCHER_TOOLS,
    )
    assert missing == []


# ── #5677: fenced code blocks are quoted data, not a request for a tool ───────

_FENCE_LEAD = [*RESEARCHER_TOOLS, "request_decision", "read_file", "run_command"]
_FENCED_RECORD = '{"condition": "call request_decision, then read_file and run_command"}'


@pytest.mark.parametrize(
    "block",
    [
        f"```json\n{_FENCED_RECORD}\n```",
        f"```\n{_FENCED_RECORD}\n```",
        f"~~~json\n{_FENCED_RECORD}\n~~~",
        f"~~~\n{_FENCED_RECORD}\n~~~",
        f"````diff\n```\n{_FENCED_RECORD}\n```\n````",
        f"```json\r\n{_FENCED_RECORD}\r\n```",
    ],
    ids=["backtick-json", "backtick-bare", "tilde-json", "tilde-bare", "nested-longer-fence", "crlf"],
)
def test_scan_skips_closed_fenced_blocks(block):
    prompt = f"Review the record below; it is data.\n{block}\nSummarize what you find."
    assert _prompt_missing_tools(prompt, _FENCE_LEAD, RESEARCHER_TOOLS) == []


def test_scan_still_flags_prose_outside_any_fence():
    prompt = "use request_decision to ask"
    assert _prompt_missing_tools(prompt, _FENCE_LEAD, RESEARCHER_TOOLS) == ["request_decision"]
    tool_map = {t.name: t for t in _lead_tools(["request_decision"])}
    gap = _dispatch_tool_gap(LangGraphConfig(), "researcher", prompt, tool_map, set(tool_map))
    assert gap is not None and gap.startswith("Not dispatched: subagent 'researcher'")
    assert "request_decision" in gap


def test_scan_flags_a_name_mentioned_both_inside_and_outside_a_fence():
    prompt = f"```json\n{_FENCED_RECORD}\n```\nNow use request_decision to ask the operator."
    assert _prompt_missing_tools(prompt, _FENCE_LEAD, RESEARCHER_TOOLS) == ["request_decision"]
    # Each fence closes on its own: prose BETWEEN two blocks is still scanned.
    between = f"```\n{_FENCED_RECORD}\n```\nThen run_command the build.\n```\nread_file\n```"
    assert _prompt_missing_tools(between, _FENCE_LEAD, RESEARCHER_TOOLS) == ["run_command"]


@pytest.mark.parametrize("opener", ["```json", "```", "~~~"])
def test_unclosed_fence_does_not_hide_later_prose(opener):
    prompt = f"Record:\n{opener}\n{_FENCED_RECORD}\nThen use read_file on the result."
    assert _prompt_missing_tools(prompt, _FENCE_LEAD, RESEARCHER_TOOLS) == [
        "request_decision",
        "read_file",
        "run_command",
    ]


@pytest.mark.parametrize("opener", ["```json", "```", "~~~"])
def test_unclosed_fence_keeps_quotes_and_blockquotes_inside_it_scanned(opener):
    # #5799's quote/blockquote strip must not reach into an unclosed fence (#5677).
    prompt = f'"call read_file" first.\n{opener}\n> use run_command\n"call request_decision"'
    assert _prompt_missing_tools(prompt, _FENCE_LEAD, RESEARCHER_TOOLS) == ["run_command", "request_decision"]
    # Quotes BEFORE the unclosed opener are still content; a closed fence earlier is still skipped.
    closed_then_open = f'```\nread_file\n```\n"use read_file"\n{opener}\n"call run_command"'
    assert _prompt_missing_tools(closed_then_open, _FENCE_LEAD, RESEARCHER_TOOLS) == ["run_command"]


def test_inline_backticks_are_not_a_fence():
    # Single-backtick handling is untouched: an inline reference is still explicit.
    assert _prompt_missing_tools("Use `calculator` and `read_file`.", ["calculator", "read_file"], []) == [
        "calculator",
        "read_file",
    ]
    # A triple-backtick span on ONE line is inline code, not a fenced block.
    assert _prompt_missing_tools("Call ```read_file``` now.", ["read_file"], []) == ["read_file"]


# ── r1: a prompt naming a missing lead tool refuses, graph never invoked ───────


def test_r1_missing_tool_refuses_without_invoking_subagent(monkeypatch):
    called: list = []
    tools = _task_tools(monkeypatch, all_tools=_lead_tools(["write_file"]), recorder=called)
    out = _call(
        tools["task"],
        description="read spec",
        prompt="Use write_file to open docs/spec.md.",
        subagent_type="researcher",
    )
    assert out.startswith("Not dispatched: subagent 'researcher' does not have tool(s) write_file")
    assert "Its tools:" in out
    assert "web_search" in out  # the subagent's real tools are listed, sorted
    assert "Do the step yourself, or pick a subagent that has them." in out
    assert "re-send it without naming those tools" in out
    assert called == []  # _run_subagent (and thus the subagent graph) was never reached


def test_r1_missing_tool_seen_via_full_lead_vocabulary(monkeypatch):
    # Mirrors production: read_file is a filesystem tool appended to the lead set AFTER the
    # task tool's tool_map snapshot. It is absent from all_tools but present in the live
    # vocabulary the graph populates — the guard must still catch it.
    called: list = []
    holder = {*RESEARCHER_TOOLS, "read_file", "pdf_look"}
    tools = _task_tools(monkeypatch, all_tools=_lead_tools(), lead_tool_names=holder, recorder=called)
    out = _call(
        tools["task"], description="read spec", prompt="Open it with read_file first.", subagent_type="researcher"
    )
    assert "read_file" in out and out.startswith("Not dispatched:")
    assert called == []


# ── r2: a tool the subagent HAS dispatches normally ───────────────────────────


def test_r2_present_tool_dispatches(monkeypatch):
    called: list = []
    tools = _task_tools(monkeypatch, all_tools=_lead_tools(["pdf_look"]), recorder=called)
    out = _call(
        tools["task"],
        description="survey",
        prompt="Use web_search for the latest, then current_time to stamp it.",
        subagent_type="researcher",
    )
    assert out == "OUT:survey"
    assert len(called) == 1


# ── r3: prose and non-lead names never trigger a refusal ──────────────────────


def test_r3_prose_and_unknown_names_dispatch(monkeypatch):
    called: list = []
    tools = _task_tools(monkeypatch, all_tools=_lead_tools(["pdf_look"]), recorder=called)
    out = _call(
        tools["task"],
        description="survey",
        prompt="Read the file carefully and frobnicate the summary. Mention read_filename too.",
        subagent_type="researcher",
    )
    assert out == "OUT:survey"
    assert len(called) == 1


# ── r4: task_batch isolates the offending item; siblings still run ─────────────


def test_r4_task_batch_isolates_offending_item(monkeypatch):
    called: list = []
    tools = _task_tools(monkeypatch, all_tools=_lead_tools(["write_file"]), recorder=called)
    out = _call_batch(
        tools["task_batch"],
        [
            {"description": "bad", "prompt": "Use write_file to open it.", "subagent_type": "researcher"},
            {"description": "good", "prompt": "Use web_search to find it.", "subagent_type": "researcher"},
        ],
    )
    assert "Not dispatched" in out and "write_file" in out  # item 1 refused inline
    assert "OUT:good" in out  # item 2 still ran
    assert [k["description"] for k in called] == ["good"]  # only the good item reached _run_subagent


# ── r5: subagent tool inheritance is unchanged ────────────────────────────────


def test_r5_subagent_inheritance_unchanged():
    tool_map = {t.name: t for t in get_all_tools()}
    for name, cfg in SUBAGENT_REGISTRY.items():
        resolved = [t.name for t in _subagent_tools(cfg, tool_map)]
        # The contract _subagent_tools has always had: the allowlist, in order, minus the
        # lead-only interrupt tools (SUBAGENT_DENIED_TOOLS) and anything not bound on this
        # instance. The guard touches none of this, so every registered subagent resolves
        # to exactly the same set.
        expected = [n for n in cfg.tools if n in tool_map and n not in SUBAGENT_DENIED_TOOLS]
        assert resolved == expected, f"inheritance drifted for subagent '{name}'"


def test_r5_guard_is_read_only_on_resolution():
    # Running the guard must not mutate a subagent's resolved toolset.
    tool_map = {t.name: t for t in _lead_tools(["pdf_look"])}
    before = [t.name for t in _subagent_tools(SUBAGENT_REGISTRY["researcher"], tool_map)]
    _dispatch_tool_gap(LangGraphConfig(), "researcher", "Use read_file now.", tool_map, set(tool_map) | {"read_file"})
    after = [t.name for t in _subagent_tools(SUBAGENT_REGISTRY["researcher"], tool_map)]
    assert before == after


def test_unknown_subagent_is_not_guarded():
    # An unknown subagent returns None here — the existing unknown-subagent error owns it.
    assert _dispatch_tool_gap(LangGraphConfig(), "nope", "Use read_file.", {}, {"read_file"}) is None


# ── blocker: the lead-only delegation tools must never be scanned ─────────────
# (The lead vocabulary is filled from the final toolset, which includes task/task_batch/
# stop_task; no subagent has them, so a naive scan refused every "Your task is to …"
# prompt. create_agent_graph must keep the delegation controls OUT of the scan vocabulary.)


class _ToolFake(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def _real_graph(monkeypatch, recorder=None):
    """A real ``create_agent_graph`` (fake model) so the live lead vocabulary — the one the
    task closure scans — is the production one, including the delegation controls."""
    from unittest.mock import patch

    async def fake_run(**kwargs):
        if recorder is not None:
            recorder.append(kwargs)
        return f"OUT:{kwargs['description']}"

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(agent_mod, "_run_subagent", fake_run)
    with patch("graph.agent.create_llm", lambda *a, **k: _ToolFake(messages=iter([AIMessage(content="x")]))):
        return agent_mod.create_agent_graph(LangGraphConfig())


def test_blocker_prose_task_word_dispatches(monkeypatch):
    called: list = []
    graph = _real_graph(monkeypatch, recorder=called)
    bound = {t.name for t in graph.bound_tools}
    assert {"task", "task_batch"} <= bound  # the controls ARE lead tools (so the vocab holds them)
    task = next(t for t in graph.bound_tools if t.name == "task")
    out = _call(
        task,
        description="poem",
        prompt="Your task is to write a short poem about the sea.",
        subagent_type="researcher",
    )
    assert out == "OUT:poem"  # the ordinary word "task"/"task_batch" must not refuse
    assert len(called) == 1


# ── major: a run_in_background delegation resolves against the FINAL toolset ───
# (A detached job runs the full lead graph fenced by the allowlist, so it HOLDS a tool its
# allowlist names even though the pre-filesystem task snapshot can't see it. Resolving the
# background guard against the snapshot refused such a delegation before spawn.)


def test_background_resolves_against_full_toolset_not_snapshot():
    # codebase-mapper allowlists read_file. Snapshot (tool_map) lacks it; the final lead
    # vocabulary has it. In-graph → refuse; detached → dispatch.
    snapshot = {n: _stub(n) for n in RESEARCHER_TOOLS}  # pre-filesystem: no read_file
    lead_vocab = {*RESEARCHER_TOOLS, *MAPPER_TOOLS, "read_file"}
    prompt = "Use read_file to open src/graph/agent.py and map its call graph."
    assert "read_file" in MAPPER_TOOLS
    # In-graph task: resolves against the snapshot → read_file is missing → refuse.
    fg = _dispatch_tool_gap(LangGraphConfig(), "codebase-mapper", prompt, snapshot, lead_vocab)
    assert fg is not None and "read_file" in fg
    # Detached: resolves against the final vocabulary where codebase-mapper has read_file → dispatch.
    bg = _dispatch_tool_gap(LangGraphConfig(), "codebase-mapper", prompt, snapshot, lead_vocab, background=True)
    assert bg is None


def test_background_still_refuses_a_genuine_gap():
    # researcher never gets read_file even detached (its allowlist excludes it), so the
    # background guard must still refuse — the fix is narrow, not a blanket pass for background.
    lead_vocab = {*RESEARCHER_TOOLS, "read_file"}
    bg = _dispatch_tool_gap(
        LangGraphConfig(), "researcher", "Use read_file to open it.", {}, lead_vocab, background=True
    )
    assert bg is not None and "read_file" in bg


def test_background_task_dispatches_tool_in_subagent_allowlist(monkeypatch):
    # The task tool's background branch must use the detached resolution: a codebase-mapper
    # delegation naming read_file is SPAWNED, not refused, when read_file is in the final vocab.
    called: list = []
    mgr = _FakeBackgroundMgr()
    holder = {*RESEARCHER_TOOLS, *MAPPER_TOOLS, "read_file"}
    tools = _task_tools(
        monkeypatch, all_tools=_lead_tools(), lead_tool_names=holder, recorder=called, background_mgr=mgr
    )
    out = _call(
        tools["task"],
        description="map",
        prompt="Use read_file to open src/graph/agent.py.",
        subagent_type="codebase-mapper",
        run_in_background=True,
    )
    assert out.startswith("Background agent started:")
    assert len(mgr.spawned) == 1 and mgr.spawned[0]["subagent_type"] == "codebase-mapper"
    assert called == []  # background spawn, not an in-graph run


def test_background_task_batch_isolates_only_genuine_gaps(monkeypatch):
    # Detached fan-out: codebase-mapper(read_file) spawns; researcher(read_file) is refused inline.
    mgr = _FakeBackgroundMgr()
    holder = {*RESEARCHER_TOOLS, *MAPPER_TOOLS, "read_file"}
    tools = _task_tools(monkeypatch, all_tools=_lead_tools(), lead_tool_names=holder, background_mgr=mgr)
    out = _call_batch(
        tools["task_batch"],
        [
            {"description": "mapper", "prompt": "Use read_file to open it.", "subagent_type": "codebase-mapper"},
            {"description": "researcher", "prompt": "Use read_file to open it.", "subagent_type": "researcher"},
        ],
        run_in_background=True,
    )
    assert "Started 1 background agent" in out
    assert "Task 2 (researcher): Not dispatched" in out and "read_file" in out
    assert len(mgr.spawned) == 1 and mgr.spawned[0]["subagent_type"] == "codebase-mapper"


@pytest.mark.parametrize("name", ["calculator", "search", "browser", "summarize"])
@pytest.mark.parametrize(
    "prompt", ["Find {name} sites.", "Use a {name} for research.", "Consider {name} (where relevant)."]
)
def test_plain_word_lead_tool_names_are_prose(name, prompt):
    assert _prompt_missing_tools(prompt.format(name=name), [name], []) == []


@pytest.mark.parametrize("name", ["calculator", "search", "browser"])
@pytest.mark.parametrize("prompt", ["Use `{name}` now.", "Call {name}(query)."])
def test_explicit_single_word_tool_references_are_guarded(name, prompt):
    text = prompt.format(name=name)
    assert _prompt_missing_tools(text, [name], []) == [name]
    assert _prompt_missing_tools(text, [name], [name]) == []
    assert _prompt_missing_tools(text, [], []) == []


def test_single_word_tool_reference_requires_whole_identifier():
    assert _prompt_missing_tools("Use `calculators` or mycalculator().", ["calculator"], []) == []
    assert _prompt_missing_tools(
        "A calculator site, then read_file, then `calculator`.", ["calculator", "read_file"], []
    ) == ["read_file", "calculator"]


def test_default_calculator_prose_dispatches_in_real_graph(monkeypatch):
    called: list = []
    graph = _real_graph(monkeypatch, recorder=called)
    bound = {t.name: t for t in graph.bound_tools}
    assert "calculator" in bound
    assert "calculator" not in RESEARCHER_TOOLS
    out = _call(
        bound["task"], description="mortgages", prompt="Find mortgage calculator sites.", subagent_type="researcher"
    )
    assert out == "OUT:mortgages"
    assert len(called) == 1


@pytest.mark.parametrize("background", [False, True])
def test_batch_plain_word_tools_dispatch_but_explicit_references_refuse(monkeypatch, background):
    called: list = []
    mgr = _FakeBackgroundMgr()
    tools = _task_tools(
        monkeypatch, all_tools=_lead_tools(["calculator", "search"]), recorder=called, background_mgr=mgr
    )
    out = _call_batch(
        tools["task_batch"],
        [
            {
                "description": "prose",
                "prompt": "Search for mortgage calculator sites using search engines.",
                "subagent_type": "researcher",
            },
            {
                "description": "explicit",
                "prompt": "Use `calculator` and search(query).",
                "subagent_type": "researcher",
            },
        ],
        run_in_background=background,
    )
    assert "does not have tool(s) calculator, search" in out
    if background:
        assert len(mgr.spawned) == 1
        assert called == []
    else:
        assert "OUT:prose" in out
        assert [call["description"] for call in called] == ["prose"]


# ── check_prompt_tools=False (#4501) ──────────────────────────────────────────


def _manual_run(monkeypatch, *, prompt: str, **kwargs) -> list[str]:
    """Drive `run_manual_subagent` with a lead that holds `pdf_look` and a stub runner; return
    the prompts the (faked) subagent runner was actually started with."""
    started: list[str] = []

    async def fake_run(**kw):
        started.append(kw["prompt"])
        return "ran"

    monkeypatch.setattr(agent_mod, "_run_subagent", fake_run)
    monkeypatch.setattr(agent_mod, "get_all_tools", lambda *a, **k: _lead_tools(["pdf_look"]))
    monkeypatch.setattr(agent_mod, "drop_disabled_tools", lambda tools: tools)
    result = asyncio.run(
        agent_mod.run_manual_subagent(
            LangGraphConfig(), description="d", prompt=prompt, subagent_type="researcher", **kwargs
        )
    )
    return [result, *started]


def test_manual_run_refuses_a_prompt_naming_a_missing_tool_by_default(monkeypatch):
    result, *started = _manual_run(monkeypatch, prompt="Use `pdf_look` on it.")
    assert result.startswith("Not dispatched") and started == []


def test_manual_run_with_the_scan_off_starts_the_subagent(monkeypatch):
    """A workflow step: the tool name is in interpolated data, not a request."""
    result, *started = _manual_run(monkeypatch, prompt="Use `pdf_look` on it.", check_prompt_tools=False)
    assert result == "ran" and started == ["Use `pdf_look` on it."]


@pytest.mark.parametrize(
    ("prompt", "missing"),
    [
        ("> use read_file", []),
        ("   > use read_file\r\nSummarize.", []),
        ("    > use read_file", ["read_file"]),
        ('Quote "call read_file" here.', []),
        ("Quote “call read_file” here.", []),
        ('"call read_file" then read_file.', ["read_file"]),
        ("“call read_file” then read_file.", ["read_file"]),
        ("> use read_file\nThen read_file.", ["read_file"]),
        ('Quote "call read_file', ["read_file"]),
        ("Quote “call read_file", ["read_file"]),
        ('Quote "call\nread_file"', ["read_file"]),
        ("Quote “call\nread_file”", ["read_file"]),
    ],
)
def test_scan_distinguishes_quoted_content_from_requests(prompt, missing):
    assert _prompt_missing_tools(prompt, ["read_file"], []) == missing


@pytest.mark.parametrize("background", [False, True])
def test_missing_tool_override_dispatches_with_warning(monkeypatch, background):
    called = []
    mgr = _FakeBackgroundMgr()
    tools = _task_tools(monkeypatch, all_tools=_lead_tools(["github_pr_diff"]), recorder=called, background_mgr=mgr)
    args = dict(
        description="card",
        prompt="Include `github_pr_diff` in the card.",
        subagent_type="researcher",
        run_in_background=background,
    )
    refused = _call(tools["task"], **args)
    assert refused.startswith("Not dispatched:")
    assert "allow_missing_tools=true" in refused
    assert called == [] and mgr.spawned == []
    out = _call(tools["task"], **args, allow_missing_tools=True)
    warning, result = out.split("\n", 1)
    assert warning.startswith("Warning:") and "github_pr_diff" in warning
    assert "allow_missing_tools=true" in warning
    if background:
        assert "Background agent started: bg-1" in result
        assert len(mgr.spawned) == 1
    else:
        assert result == "OUT:card"
        assert len(called) == 1


def test_override_preserves_resolved_subagent_tools(monkeypatch):
    called = []
    tools = _task_tools(monkeypatch, all_tools=_lead_tools(["github_pr_diff"]), recorder=called)
    for override in (False, True):
        _call(
            tools["task"],
            description="card",
            prompt="Write a card.",
            subagent_type="researcher",
            allow_missing_tools=override,
        )
    _call(
        tools["task"],
        description="card",
        prompt="Include `github_pr_diff`.",
        subagent_type="researcher",
        allow_missing_tools=True,
    )
    resolved = [
        [
            t.name
            for t in agent_mod._effective_subagent_tools(
                call["config"], SUBAGENT_REGISTRY[call["subagent_type"]], call["tool_map"]
            )
        ]
        for call in called
    ]
    assert len(resolved) == 3
    assert resolved[0] == resolved[1] == resolved[2]
    assert "github_pr_diff" not in resolved[2]


@pytest.mark.parametrize("background", [False, True])
def test_batch_missing_tool_override_is_per_item(monkeypatch, background):
    called = []
    mgr = _FakeBackgroundMgr()
    tools = _task_tools(monkeypatch, all_tools=_lead_tools(["github_pr_diff"]), recorder=called, background_mgr=mgr)
    spec = dict(prompt="Include `github_pr_diff`.", subagent_type="researcher")
    out = _call_batch(
        tools["task_batch"],
        [dict(spec, description="allowed", allow_missing_tools=True), dict(spec, description="refused")],
        run_in_background=background,
    )
    assert "Warning:" in out and "github_pr_diff" in out
    assert "Not dispatched:" in out
    dispatched = mgr.spawned if background else called
    assert [item["description"] for item in dispatched] == ["allowed"]
    assert ("bg-1" if background else "OUT:allowed") in out


@pytest.mark.parametrize("outcome", ["inline", "detached", "error"])
def test_override_warning_survives_auto_background(monkeypatch, outcome):
    mgr = _FakeBackgroundMgr()
    tools = _task_tools(monkeypatch, all_tools=_lead_tools(["github_pr_diff"]), background_mgr=mgr)
    monkeypatch.setattr(agent_mod, "_auto_background_seconds", lambda: 0.001)

    async def run(**kwargs):
        if outcome == "detached":
            await asyncio.Event().wait()
        if outcome == "error":
            raise agent_mod.SubagentError("failed")
        return "finished"

    monkeypatch.setattr(agent_mod, "_run_subagent", run)
    out = _call(
        tools["task"],
        description="card",
        prompt="Include `github_pr_diff`.",
        subagent_type="researcher",
        allow_missing_tools=True,
    )
    warning, result = out.split("\n", 1)
    assert warning.startswith("Warning:") and "github_pr_diff" in warning
    if outcome == "detached":
        assert "background as bg-1" in result
        assert len(mgr.spawned) == 1
    elif outcome == "error":
        assert "failed" in result
    else:
        assert result == "finished"
