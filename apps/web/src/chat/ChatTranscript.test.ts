import { act, createElement, Fragment, useState, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import type { ChatMessage, RuntimeStatus, TurnUsage } from "../lib/types";
import { useUI } from "../state/uiStore";
import { CANCELLED_DELEGATION_PREFIX } from "./dismissedToolCalls";

const messageRender = vi.hoisted(() => vi.fn());

vi.mock("@protolabsai/ui/ai", () => ({
  Conversation: ({ children }: { children: unknown }) => children,
  Message: ({ children, queuedLabel, onCancel }: { children: ReactNode; queuedLabel?: string; onCancel?: () => void }) =>
    createElement(
      "div",
      null,
      queuedLabel ? createElement("span", null, queuedLabel) : null,
      children,
      onCancel ? createElement("button", { type: "button", "aria-label": "Cancel queued message", onClick: onCancel }) : null,
    ),
}));

// The DS Tooltip is Radix-backed (portal + hover/focus + open-delay timers): driving it OPEN
// in jsdom is exactly what hangs a render test. Stub it to render its `label` eagerly so the
// full sent-time content behind the sent-timestamp widget is assertable without a portal/hover
// cycle. Only the real ChatMessageView (loaded via vi.importActual below) consumes this; the
// transcript-isolation suites mock ./ChatMessageView and never touch overlays.
vi.mock("@protolabsai/ui/overlays", () => ({
  Tooltip: ({ label, children }: { label: ReactNode; children: ReactNode }) =>
    createElement(
      "span",
      { "data-tip": true },
      children,
      createElement("span", { "data-testid": "tip-label" }, label),
    ),
}));

// The per-turn undo journal feed mounts in every non-Home transcript (#6070) and owns a
// react-query read; these isolation suites render without a QueryClient and assert nothing
// about undo (TurnResult.test.tsx covers it), so it renders nothing here.
vi.mock("./turnUndo", async (importActual) => ({
  ...(await importActual<typeof import("./turnUndo")>()),
  TurnUndoFeed: () => null,
}));

vi.mock("./ChatMessageView", () => ({
  ChatMessageView: ({ message }: { message: ChatMessage }) => {
    messageRender(message.id);
    return createElement("div", null, message.content);
  },
}));

import { ChatTranscript, HELD_STEER_LABEL, QUEUED_STEER_LABEL } from "./ChatTranscript";
import { STARTER_PROMPTS } from "./starterPrompts";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const messages: ChatMessage[] = Array.from({ length: 150 }, (_, index) => ({
  id: `message-${index}`,
  role: index % 2 ? "assistant" : "user",
  content: `Large transcript row ${index}`,
  createdAt: index,
  status: "done",
}));

const noop = () => {};
const actions = {};
const dismissedToolCalls = new Set<string>();
const steerQueue: { id: string; text: string; serverTaskId?: string }[] = [];

function Harness() {
  const [draft, setDraft] = useState("");
  return createElement(
    Fragment,
    null,
    createElement("button", { type: "button", onClick: () => setDraft((value) => `${value}a`) }, "type"),
    createElement("span", { "data-testid": "draft" }, draft),
    createElement(ChatTranscript, {
      sessionId: "long-session",
      messages,
      dismissedToolCalls,
      actions,
      steerQueue,
      serverTurnLabel: null,
      status: "idle",
      onCancelDelegation: noop,
      onDismissToolCall: noop,
      onCancelSteer: noop,
    }),
  );
}

const dismissedMessage: ChatMessage = {
  id: "settled-with-dismissal",
  role: "assistant",
  content: "Settled answer",
  status: "done",
  toolCalls: [
    {
      id: "cancelled-task",
      name: "task",
      input: "{}",
      output: `${CANCELLED_DELEGATION_PREFIX}]`,
      status: "error",
    },
  ],
};
const dismissedTask = new Set(["cancelled-task"]);

function StreamingHarness() {
  const [content, setContent] = useState("first frame");
  const streamingMessage: ChatMessage = {
    id: "live-row",
    role: "assistant",
    content,
    status: "streaming",
  };
  return createElement(
    Fragment,
    null,
    createElement("button", { type: "button", onClick: () => setContent("next frame") }, "stream"),
    createElement(ChatTranscript, {
      sessionId: "streaming-session",
      messages: [dismissedMessage, streamingMessage],
      dismissedToolCalls: dismissedTask,
      actions,
      steerQueue,
      serverTurnLabel: null,
      status: "streaming",
      onCancelDelegation: noop,
      onDismissToolCall: noop,
      onCancelSteer: noop,
    }),
  );
}

describe("ChatTranscript render isolation", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    messageRender.mockClear();
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    host.remove();
  });

  async function renderEmpty(
    onStarterPrompt?: (text: string) => void,
    starterPrompts?: RuntimeStatus["starter_prompts"],
    onEditStarterPrompts?: () => void,
  ) {
    await act(async () => root.render(createElement(ChatTranscript, {
      sessionId: "empty-session",
      messages: [],
      dismissedToolCalls,
      actions,
      steerQueue,
      serverTurnLabel: null,
      status: "idle",
      onCancelDelegation: noop,
      onDismissToolCall: noop,
      onCancelSteer: noop,
      onStarterPrompt,
      starterPrompts,
      onEditStarterPrompts,
    })));
  }

  const editLink = () => host.querySelector<HTMLButtonElement>('[data-testid="edit-starter-prompts"]');

  it("falls back to four built-in starters with their notes when starterPrompts is undefined", async () => {
    await renderEmpty(vi.fn());
    expect(host.textContent).toContain("Try one of these");
    expect(host.textContent).not.toContain("No messages in this session.");
    const chips = host.querySelectorAll("button");
    expect(chips).toHaveLength(4);
    STARTER_PROMPTS.forEach(({ label }, index) => expect(chips[index].textContent).toContain(label));
    expect(chips[3].textContent).toContain("Needs Claude Code installed");
  });

  it("passes each starter's full prompt to the composer callback without submitting", async () => {
    const onStarterPrompt = vi.fn();
    await renderEmpty(onStarterPrompt);
    const chips = host.querySelectorAll<HTMLButtonElement>("button");
    for (const [index, chip] of Array.from(chips).entries()) {
      expect(chip.type).toBe("button");
      await act(async () => chip.click());
      expect(onStarterPrompt).toHaveBeenNthCalledWith(index + 1, STARTER_PROMPTS[index].prompt);
    }
    expect(onStarterPrompt).toHaveBeenCalledTimes(4);
    expect(messageRender).not.toHaveBeenCalled();
  });

  it("renders only custom starters with their notes and fills the composer without submitting", async () => {
    const custom = [
      { label: "Plan my day", prompt: "Help me plan tomorrow.", note: "Needs a calendar" },
      { label: "Review my draft", prompt: "Review this draft with me." },
    ];
    const onStarterPrompt = vi.fn();
    const onSubmit = vi.fn((event: Event) => event.preventDefault());
    const form = document.createElement("form");
    document.body.appendChild(form);
    form.appendChild(host);
    form.addEventListener("submit", onSubmit);
    try {
      await renderEmpty(onStarterPrompt, custom);
      const chips = host.querySelectorAll<HTMLButtonElement>("button");
      expect(chips).toHaveLength(custom.length);
      for (const [index, { label, prompt, note }] of custom.entries()) {
        expect(chips[index].textContent).toBe(label + (note ?? ""));
        expect(chips[index].type).toBe("button");
        await act(async () => chips[index].click());
        expect(onStarterPrompt).toHaveBeenNthCalledWith(index + 1, prompt);
      }
      for (const { label } of STARTER_PROMPTS) expect(host.textContent).not.toContain(label);
      expect(onStarterPrompt).toHaveBeenCalledTimes(custom.length);
      expect(onSubmit).not.toHaveBeenCalled();
      expect(messageRender).not.toHaveBeenCalled();
    } finally {
      document.body.appendChild(host);
      form.remove();
    }
  });

  it("hides the starter title and chips for an empty runtime list, including after an update", async () => {
    const onStarterPrompt = vi.fn();
    await renderEmpty(onStarterPrompt);
    expect(host.querySelectorAll("button")).toHaveLength(4);
    await renderEmpty(onStarterPrompt, []);
    expect(host.textContent).not.toContain("Try one of these");
    expect(host.querySelector(".chat-starter-prompts")).toBeNull();
    expect(host.querySelectorAll("button")).toHaveLength(0);
    for (const { label } of STARTER_PROMPTS) expect(host.textContent).not.toContain(label);
    expect(onStarterPrompt).not.toHaveBeenCalled();
  });

  it("renders inert starter chips when no callback is supplied", async () => {
    await renderEmpty();
    expect(host.querySelectorAll("button")).toHaveLength(0);
    for (const { label } of STARTER_PROMPTS) expect(host.textContent).toContain(label);
    expect(host.textContent).toContain("Needs Claude Code installed");
  });

  it("renders an 'Edit suggestions' control below the chips when onEditStarterPrompts is passed", async () => {
    await renderEmpty(vi.fn(), undefined, vi.fn());
    const link = editLink();
    expect(link).toBeTruthy();
    expect(link!.textContent).toContain("Edit suggestions");
    // It sits after the four starter chips, so it is the last of the five buttons.
    const buttons = host.querySelectorAll("button");
    expect(buttons).toHaveLength(STARTER_PROMPTS.length + 1);
    expect(buttons[buttons.length - 1]).toBe(link);
  });

  it("calls onEditStarterPrompts once on click and sends no starter prompt to the composer", async () => {
    const onStarterPrompt = vi.fn();
    const onEditStarterPrompts = vi.fn();
    await renderEmpty(onStarterPrompt, undefined, onEditStarterPrompts);
    await act(async () => editLink()!.click());
    expect(onEditStarterPrompts).toHaveBeenCalledTimes(1);
    expect(onStarterPrompt).not.toHaveBeenCalled();
  });

  it("renders no 'Edit suggestions' control when the starter list is empty", async () => {
    await renderEmpty(vi.fn(), [], vi.fn());
    expect(editLink()).toBeNull();
  });

  it("renders no 'Edit suggestions' control when onEditStarterPrompts is not passed", async () => {
    await renderEmpty(vi.fn());
    expect(editLink()).toBeNull();
  });

  it("renders no 'Edit suggestions' control once the chat has messages", async () => {
    const onEditStarterPrompts = vi.fn();
    await act(async () =>
      root.render(
        createElement(ChatTranscript, {
          sessionId: "has-messages",
          messages: [{ id: "m1", role: "user", content: "hi", status: "done" }],
          dismissedToolCalls,
          actions,
          steerQueue,
          serverTurnLabel: null,
          status: "idle",
          onCancelDelegation: noop,
          onDismissToolCall: noop,
          onCancelSteer: noop,
          onStarterPrompt: vi.fn(),
          onEditStarterPrompts,
        }),
      ),
    );
    expect(editLink()).toBeNull();
    expect(onEditStarterPrompts).not.toHaveBeenCalled();
  });

  it("does not render settled rows again when a long chat's draft changes", async () => {
    await act(async () => root.render(createElement(Harness)));
    expect(messageRender).toHaveBeenCalledTimes(150);
    expect(host.textContent).not.toContain("Try one of these");

    const button = host.querySelector<HTMLButtonElement>("button")!;
    await act(async () => {
      button.click();
    });

    expect(host.querySelector('[data-testid="draft"]')?.textContent).toBe("a");
    expect(messageRender).toHaveBeenCalledTimes(150);
  });

  it("keeps a filtered settled row stable when another row streams", async () => {
    await act(async () => root.render(createElement(StreamingHarness)));
    expect(messageRender.mock.calls.map(([id]) => id)).toEqual(["settled-with-dismissal", "live-row"]);

    await act(async () => host.querySelector<HTMLButtonElement>("button")!.click());

    expect(messageRender.mock.calls.map(([id]) => id)).toEqual([
      "settled-with-dismissal",
      "live-row",
      "live-row",
    ]);
  });

  it("labels queued server-turn interjections with when they will be read — and gives them the same ✕", async () => {
    const onCancelSteer = vi.fn();
    await act(async () =>
      root.render(
        createElement(ChatTranscript, {
          sessionId: "server-session",
          messages: [],
          dismissedToolCalls,
          actions,
          steerQueue: [{ id: "i1", text: "Use the newest inbox item", serverTaskId: "task-9" }],
          serverTurnLabel: "running a scheduled task…",
          status: "idle",
          onCancelDelegation: noop,
          onDismissToolCall: noop,
          onCancelSteer,
        }),
      ),
    );

    expect(host.textContent).toContain("Use the newest inbox item");
    // #5106: the queue state AND the reason, verbatim.
    expect(host.textContent).toContain("Queued behind a running step. It will be read at the next model call.");
    // The live bug: a server-turn interjection rendered with no cancel affordance at all.
    await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="Cancel queued message"]')!.click());
    expect(onCancelSteer).toHaveBeenCalledWith("i1");
  });

  it("gives a steer into this browser's own running turn the same reason (#5106)", async () => {
    await act(async () =>
      root.render(
        createElement(ChatTranscript, {
          sessionId: "chat-session",
          messages: [],
          dismissedToolCalls,
          actions,
          steerQueue: [{ id: "s1", text: "also check the docs" }],
          serverTurnLabel: null,
          status: "streaming",
          onCancelDelegation: noop,
          onDismissToolCall: noop,
          onCancelSteer: noop,
        }),
      ),
    );
    expect(host.textContent).toContain(QUEUED_STEER_LABEL);
    expect(host.textContent).not.toContain(HELD_STEER_LABEL);
  });

  it("says a queued message is held while a form is open on the thread (#5106)", async () => {
    // A parked turn makes no model call, so nothing drains the queue until the form is answered.
    await act(async () =>
      root.render(
        createElement(ChatTranscript, {
          sessionId: "server-session",
          messages: [],
          dismissedToolCalls,
          actions,
          steerQueue: [{ id: "i1", text: "skip the flaky one", serverTaskId: "task-9" }],
          serverTurnLabel: null,
          status: "idle",
          onCancelDelegation: noop,
          onDismissToolCall: noop,
          onCancelSteer: noop,
          formOpen: true,
        }),
      ),
    );
    expect(host.textContent).toContain("Held until the open form is answered.");
    expect(host.textContent).not.toContain(QUEUED_STEER_LABEL);
  });

  it("never renders a message as queued once its id is settled in the transcript", async () => {
    await act(async () =>
      root.render(
        createElement(ChatTranscript, {
          sessionId: "server-session",
          messages: [{ id: "i1", role: "user", content: "yes 2024 as proposed", status: "done" }],
          dismissedToolCalls,
          actions,
          steerQueue: [
            { id: "i1", text: "yes 2024 as proposed", serverTaskId: "task-9" },
            { id: "i2", text: "and the resume too", serverTaskId: "task-9" },
          ],
          serverTurnLabel: "responding to background reports…",
          status: "idle",
          onCancelDelegation: noop,
          onDismissToolCall: noop,
          onCancelSteer: noop,
        }),
      ),
    );

    // i1 is a normal message now (the mocked row prints its content once); only i2 is pending.
    expect(host.textContent?.split("yes 2024 as proposed").length).toBe(2);
    expect(host.querySelectorAll('[aria-label="Cancel queued message"]')).toHaveLength(1);
    expect(host.textContent).toContain("and the resume too");
  });

  // Home dividers + announcer (#5545) are wired for the Home session ONLY.
  const day = (d: number, hour: number) => new Date(2026, 10, d, hour).getTime();
  const spanningDays: ChatMessage[] = [
    { id: "d1", role: "assistant", content: "First brief", status: "done", createdAt: day(1, 9) },
    { id: "d2", role: "user", content: "Thanks", status: "done", createdAt: day(1, 10) },
    { id: "d3", role: "assistant", content: "Second brief", status: "done", createdAt: day(2, 9) },
    { id: "d4", role: "assistant", content: "Third brief", status: "done", createdAt: day(3, 9) },
  ];
  const incognitoActions = { incognito: true };
  const transcript = (extra: Record<string, unknown>, list: ChatMessage[] = spanningDays) =>
    createElement(ChatTranscript, {
      sessionId: "days",
      messages: list,
      dismissedToolCalls,
      // Incognito: no feedback read, so the markup below is the transcript's alone.
      actions: incognitoActions,
      steerQueue,
      serverTurnLabel: null,
      status: "idle",
      onCancelDelegation: noop,
      onDismissToolCall: noop,
      onCancelSteer: noop,
      ...extra,
    });

  it("renders a non-Home session exactly as before: no dividers, no announcer, same markup", async () => {
    await act(async () => root.render(transcript({})));
    const plain = host.innerHTML;
    expect(host.querySelector(".pl-home-divider")).toBeNull();
    expect(host.querySelector("[aria-live]")).toBeNull();
    expect(host.querySelector('[role="status"]')).toBeNull();
    // Exactly the message rows, in order, and nothing else.
    expect(plain).toBe(spanningDays.map((message) => `<div>${message.content}</div>`).join(""));
    expect(messageRender.mock.calls.map(([id]) => id)).toEqual(["d1", "d2", "d3", "d4"]);

    // Home-only props reaching a non-Home transcript change nothing either.
    await act(async () => root.render(transcript({ homeOpen: true, homeLastReadAt: new Date(day(1, 12)).toISOString() })));
    expect(host.innerHTML).toBe(plain);
  });

  it("gives the Home session day dividers, an 'N new' line and one announcer — and no live transcript", async () => {
    const lastRead = new Date(day(1, 12)).toISOString();
    await act(async () => root.render(transcript({ home: true, homeOpen: true, homeLastReadAt: lastRead })));
    const lines = [...host.querySelectorAll(".pl-home-divider")].map((el) => el.textContent);
    expect(lines).toHaveLength(4); // three days + "2 new"
    expect(lines[2]).toBe("2 new");
    // "2 new" sits directly above the first entry newer than last_read_at (d3), under its day.
    const fresh = host.querySelector(".pl-home-divider--new")!;
    expect(fresh.previousElementSibling?.className).toBe("pl-home-divider");
    expect(fresh.nextElementSibling?.textContent).toBe("Second brief");
    // The one live region is the announcer; rows and dividers are not inside it.
    const live = host.querySelectorAll("[aria-live]");
    expect(live).toHaveLength(1);
    expect(live[0].getAttribute("role")).toBe("status");
    expect(live[0].textContent).toBe("");
    expect(host.querySelector('[role="separator"]')).toBeNull();
    messageRender.mockClear();

    // Marking Home read (last_read_at moves on) while it stays open keeps "2 new" in place, and
    // re-renders no settled row.
    await act(async () => root.render(transcript({ home: true, homeOpen: true, homeLastReadAt: new Date(day(4, 0)).toISOString() })));
    expect(host.querySelector(".pl-home-divider--new")?.textContent).toBe("2 new");
    expect(messageRender).not.toHaveBeenCalled();

    // A divider appearing or going away never remounts the rows around it.
    await act(async () => root.render(transcript({ home: true, homeOpen: false, homeLastReadAt: new Date(day(4, 0)).toISOString() })));
    expect(host.querySelector(".pl-home-divider--new")).toBeNull();
    expect(messageRender).not.toHaveBeenCalled();
  });

  it("announces a Home entry that arrives while Home is open, once", async () => {
    await act(async () => root.render(transcript({ home: true, homeOpen: true, homeLastReadAt: null })));
    const arrived: ChatMessage = { id: "d5", role: "assistant", content: "Deploy finished", status: "done", createdAt: Date.now() + 1000 };
    await act(async () => root.render(transcript({ home: true, homeOpen: true, homeLastReadAt: null }, [...spanningDays, arrived])));
    expect(host.querySelector('[role="status"]')?.textContent).toBe("New in Home: Deploy finished");
  });
});

// The sent-timestamp footer widget (#3458) lives in the SHARED ChatMessageView renderer, so
// proving it on that renderer proves it for both consumers (main chat + palette chat). The real
// renderer is pulled in with vi.importActual because this file mocks ./ChatMessageView for the
// transcript-isolation suites above.
describe("ChatMessageView sent-timestamp footer (#3458)", () => {
  let ChatMessageView: (props: { message: ChatMessage }) => ReactNode;
  let tsHost: HTMLDivElement | null = null;
  let tsRoot: Root | null = null;
  // UsageFooter reads runtime status through react-query; a client whose queries are disabled
  // satisfies the hook without any network.
  const queryClient = new QueryClient({ defaultOptions: { queries: { enabled: false, retry: false } } });
  const withQuery = (node: ReactNode) => createElement(QueryClientProvider, { client: queryClient }, node);

  beforeAll(async () => {
    ({ ChatMessageView } = (await vi.importActual("./ChatMessageView")) as {
      ChatMessageView: (props: { message: ChatMessage }) => ReactNode;
    });
  });

  async function render(message: ChatMessage): Promise<HTMLElement> {
    // Tear down any prior mount so a multi-render test (the invalid-input sweep) doesn't leak
    // roots or leave a stale host in the query scope.
    if (tsRoot) await act(async () => tsRoot!.unmount());
    tsHost?.remove();
    tsHost = document.createElement("div");
    document.body.appendChild(tsHost);
    await act(async () => {
      tsRoot = createRoot(tsHost!);
      tsRoot.render(withQuery(createElement(ChatMessageView, { message })));
    });
    return tsHost;
  }

  /** Re-render the SAME root — a streamed turn settling in place. */
  async function rerender(message: ChatMessage): Promise<HTMLElement> {
    await act(async () => tsRoot!.render(withQuery(createElement(ChatMessageView, { message }))));
    return tsHost!;
  }

  afterEach(async () => {
    await act(async () => tsRoot?.unmount());
    tsHost?.remove();
    tsRoot = null;
    tsHost = null;
  });

  // A FIXED epoch (never the wall clock), formatted with the SAME runtime Intl the widget uses,
  // so the assertions hold under any CI locale/timezone rather than pinning a literal string.
  const SENT = 1_700_000_000_000;
  const sent = new Date(SENT);
  const shortLabel = sent.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const fullLabel = sent.toLocaleString([], { dateStyle: "full", timeStyle: "medium" });

  const chip = (el: HTMLElement) => el.querySelector<HTMLElement>(".chat-sent-time");

  it("renders the widget for a settled assistant message with a valid createdAt", async () => {
    const el = await render({ id: "a1", role: "assistant", content: "Done.", status: "done", createdAt: SENT });
    expect(chip(el)).toBeTruthy();
    expect(el.querySelector(".chat-sent-time-label")?.textContent).toBe(shortLabel);
    expect(chip(el)!.querySelector("svg")).toBeTruthy(); // the reused Clock icon
  });

  it("renders NO sent time on a user message — it lives only in the answer's footer", async () => {
    const el = await render({ id: "u1", role: "user", content: "Hi", status: "done", createdAt: SENT });
    expect(chip(el)).toBeNull();
    expect(el.querySelector(".chat-msg-meta")).toBeNull(); // no empty footer row either
  });

  it("exposes the full local date-and-time via the DS Tooltip plus a focusable accessible name", async () => {
    const el = await render({ id: "a2", role: "assistant", content: "Done.", status: "done", createdAt: SENT });
    // The full timestamp rides the DS Tooltip's label (no bespoke tooltip).
    expect(el.querySelector('[data-testid="tip-label"]')?.textContent).toBe(fullLabel);
    // Keyboard/AT path: the chip is focusable and names the full sent time.
    expect(chip(el)!.getAttribute("tabindex")).toBe("0");
    expect(chip(el)!.getAttribute("aria-label")).toBe(`Sent ${fullLabel}`);
  });

  it("renders NO widget for missing, zero, negative, non-finite, or invalid timestamps", async () => {
    for (const createdAt of [undefined, 0, -1, Number.NaN, Number.POSITIVE_INFINITY, 8.64e15 + 1]) {
      const el = await render({ id: "x", role: "assistant", content: "hi", status: "done", createdAt });
      expect(chip(el)).toBeNull();
      expect(el.textContent).not.toContain("Invalid Date");
    }
  });

  it("hides the widget while streaming, then shows it once the SAME message settles", async () => {
    const live: ChatMessage = { id: "live", role: "assistant", content: "partial", status: "streaming", createdAt: SENT };
    let el = await render(live);
    expect(chip(el)).toBeNull();
    el = await rerender({ ...live, status: "done", content: "final" });
    expect(chip(el)).toBeTruthy();
    expect(el.querySelector(".chat-sent-time-label")?.textContent).toBe(shortLabel);
  });

  const usage = (over: Partial<TurnUsage> = {}): TurnUsage => ({
    inputTokens: 25_700,
    outputTokens: 601,
    totalTokens: 26_301,
    cacheReadTokens: 0,
    cacheCreationTokens: 0,
    costUsd: 0.09,
    durationMs: 15_700,
    ...over,
  });

  it("folds the sent time INTO the usage stats' one hover card under an answer", async () => {
    useUI.setState({ showChatUsage: true });
    try {
      const el = await render({ id: "a3", role: "assistant", content: "Done.", status: "done", createdAt: SENT, usage: usage() });
      const rows = el.querySelectorAll(".chat-msg-meta");
      expect(rows).toHaveLength(1);
      const usageRow = rows[0].querySelector(".chat-usage");
      expect(usageRow).toBeTruthy();
      // The chip sits INSIDE the usage trigger, as its last item (after cost)…
      expect(usageRow!.querySelector(".chat-sent-time")).toBe(chip(el));
      expect(usageRow!.lastElementChild).toBe(chip(el));
      expect(chip(el)!.querySelector(".chat-sent-time-label")?.textContent).toBe(shortLabel);
      expect(chip(el)!.getAttribute("aria-label")).toBe(`Sent ${fullLabel}`);
      // …and there is exactly ONE tooltip: the usage card, carrying a "Sent" row.
      const tips = el.querySelectorAll('[data-testid="tip-label"]');
      expect(tips).toHaveLength(1);
      const sentRow = [...tips[0].querySelectorAll(".chat-usage-tip-row")].find(
        (r) => r.querySelector(".chat-usage-tip-label")?.textContent === "Sent",
      );
      expect(sentRow?.querySelector(".chat-usage-tip-value")?.textContent).toBe(fullLabel);
      expect(tips[0].querySelector(".chat-sent-time")).toBeNull();
      // The duration stat and the sent time no longer share the clock icon.
      expect(el.querySelector('[aria-label="duration"] svg')?.getAttribute("class")).toContain("lucide-timer");
      expect(chip(el)!.querySelector("svg")?.getAttribute("class")).toContain("lucide-clock");
    } finally {
      useUI.setState({ showChatUsage: false });
    }
  });

  it("keeps the time alone in the row when the usage stats are off", async () => {
    // showChatUsage defaults off (#2931): the answer's row carries only the time.
    const el = await render({ id: "a4", role: "assistant", content: "Done.", status: "done", createdAt: SENT, usage: usage() });
    expect(el.querySelectorAll(".chat-msg-meta")).toHaveLength(1);
    expect(el.querySelector(".chat-usage")).toBeNull();
    expect(chip(el)).toBeTruthy();
    // Standalone mode keeps its own tooltip with the full time.
    expect(el.querySelector('[data-testid="tip-label"]')?.textContent).toBe(fullLabel);
    expect(chip(el)!.getAttribute("tabindex")).toBe("0");
  });

  it("shows no sent time on a streaming answer even with the usage stats on", async () => {
    useUI.setState({ showChatUsage: true });
    try {
      const el = await render({ id: "s1", role: "assistant", content: "partial", status: "streaming", createdAt: SENT, usage: usage() });
      expect(chip(el)).toBeNull();
      expect(el.textContent).not.toContain(fullLabel);
    } finally {
      useUI.setState({ showChatUsage: false });
    }
  });

  it("renders no empty meta row when there is neither a sent time nor usage stats", async () => {
    const el = await render({ id: "a5", role: "assistant", content: "Done.", status: "done" });
    expect(el.querySelector(".chat-msg-meta")).toBeNull();
  });

  it("leaves a specialized card (background report) untouched — no sent-time footer on it", async () => {
    const el = await render({
      id: "r1",
      role: "system",
      content: "Report ready",
      status: "done",
      createdAt: SENT,
      report: { jobId: "job-1", title: "Nightly digest" },
    });
    expect(el.querySelector(".chat-report-chip")).toBeTruthy();
    expect(chip(el)).toBeNull();
  });
});
