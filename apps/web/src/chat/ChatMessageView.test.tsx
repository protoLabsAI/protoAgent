// Visible text is never yanked. A reasoning model's turn streams `reasoning → "protoAgent is…"`
// into the bubble unfolded, then calls a tool — which completes the reason+tool pair and folds the
// turn into the WorkBlock. The sentence used to vanish into the collapsed "Working…" block at that
// instant (the launch-demo glitch). These render the real ChatMessageView through that sequence.
// createRoot/act, like the other console UI suites.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, createElement as h } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { registerChatComponent } from "../ext/componentRegistry";
import type { ChatMessage, ChatPart, ComponentSpec, ToolCall } from "../lib/types";
import { ChatMessageView } from "./ChatMessageView";
import { loadDraft, loadDraftContext } from "./scratchState";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

// A hermetic stand-in for the artifact-ref renderer (the real one is registered by an app bootstrap
// the unit env doesn't load). Echoes the props so a test can count the renders AND read the height
// the S8c handover injects — without depending on the Artifact panel being available in the store.
registerChatComponent("artifact-ref", ({ props }) =>
  h("div", {
    "data-testid": "artifact-ref-stub",
    "data-artifact-id": String(props.artifact_id ?? ""),
    "data-inline": String(props.inline === true),
    "data-height": String(props.height ?? ""),
  }),
);

const SENTENCE = "protoAgent is a private, plugin-extensible desktop agent.";
const ANSWER = "Done — the three bullets are in your notes.";

let container: HTMLElement;
let root: Root;
const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });

function render(message: ChatMessage) {
  act(() => root.render(h(QueryClientProvider, { client: qc }, h(ChatMessageView, { message }))));
}

function msg(parts: ChatPart[], status: ChatMessage["status"], toolCalls?: ToolCall[]): ChatMessage {
  return { id: "a1", role: "assistant", content: "", status, parts, toolCalls };
}

/** Elements whose own text is exactly `text`, rendered OUTSIDE the folded WorkBlock — i.e. on
 *  screen in the bubble rather than behind the collapsed "Working…/Worked" disclosure. */
function visibleOutsideWork(text: string): Element[] {
  return [...container.querySelectorAll("p, span, div")].filter(
    (el) => el.textContent?.trim() === text && el.children.length === 0 && !el.closest(".work"),
  );
}

beforeEach(() => {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  window.matchMedia = ((q: string) => ({ matches: false, media: q, addEventListener() {}, removeEventListener() {} })) as never;
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

describe("ChatMessageView — pre-tool text stays put when the turn folds", () => {
  const reasoning: ChatPart = { kind: "reasoning", text: "The operator wants a summary and a note." };
  const sentence: ChatPart = { kind: "text", text: SENTENCE };
  const tools: ChatPart = { kind: "tools", ids: ["note-1"] };
  const running: ToolCall[] = [{ id: "note-1", name: "append_note", status: "running" }];
  const done: ToolCall[] = [{ id: "note-1", name: "append_note", status: "done" }];

  it("keeps the streamed sentence rendered — the same DOM node — after tool_start folds the turn", () => {
    render(msg([reasoning, sentence], "streaming"));
    const [before] = visibleOutsideWork(SENTENCE);
    expect(before).toBeDefined();

    // tool_start: the reason+tool turn folds behind the WorkBlock.
    render(msg([reasoning, sentence, tools], "streaming", running));
    expect(container.querySelector(".work")).not.toBeNull();
    const after = visibleOutsideWork(SENTENCE);
    expect(after).toHaveLength(1);
    // Not remounted: the node the viewer was reading is the node still on screen.
    expect(after[0]).toBe(before);
    // …and it sits ABOVE the WorkBlock (emission order: preamble, then the tool work).
    const work = container.querySelector(".work")!;
    expect(after[0].compareDocumentPosition(work) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("the final answer lands below without losing or duplicating the sentence", () => {
    render(msg([reasoning, sentence], "streaming"));
    render(msg([reasoning, sentence, tools], "streaming", running));
    render(msg([reasoning, sentence, tools, { kind: "text", text: ANSWER }], "done", done));

    expect(visibleOutsideWork(SENTENCE)).toHaveLength(1);
    expect(visibleOutsideWork(ANSWER)).toHaveLength(1);
    // The sentence is not ALSO folded into the work timeline (no duplicate behind the disclosure).
    expect(container.querySelector(".work")!.textContent).not.toContain(SENTENCE);
    const [s] = visibleOutsideWork(SENTENCE);
    const [a] = visibleOutsideWork(ANSWER);
    expect(s.compareDocumentPosition(a) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});

describe("ChatMessageView — streaming inline artifact hands over without doubling (S8c)", () => {
  // The inline artifact-ref (S7b) the streaming show_artifact hands its preview over to.
  const ref: ChatPart = {
    kind: "component",
    spec: {
      component: "artifact-ref",
      props: { artifact_id: "art-inline", version: 1, versions_total: 1, title: "Streamed page", kind: "html", inline: true, height: 160 },
    },
  };
  const reasoning: ChatPart = { kind: "reasoning", text: "Writing the page…" };
  const tools: ChatPart = { kind: "tools", ids: ["art-i"] };
  const refStubs = () => [...container.querySelectorAll('[data-testid="artifact-ref-stub"]')];

  it("while streaming, the landed ref renders exactly once — in the spotlight handover, not the answer", () => {
    const streamingDone: ChatMessage = {
      id: "a1",
      role: "assistant",
      content: "",
      status: "streaming",
      parts: [reasoning, tools, ref],
      toolCalls: [{ id: "art-i", name: "show_artifact", input: "", status: "done" }],
      toolArgs: { "art-i": { arg: "code", text: '<style>#x{color:red}</style><div id="x">live', done: true } },
    };
    render(streamingDone);
    // The handover replaced the preview with the real frame — no preview card is left up …
    expect(container.querySelector('[data-testid="streaming-preview"]')).toBeNull();
    // … and the ref renders exactly ONCE (pulled out of the answer so it doesn't stack below the
    // spotlight), seeded with the preview's starting height since no frame measured one (no jump).
    const stubs = refStubs();
    expect(stubs).toHaveLength(1);
    expect(stubs[0].getAttribute("data-inline")).toBe("true");
    expect(stubs[0].getAttribute("data-height")).toBe("240");
  });

  it("once the turn settles, the ref renders once in the answer and the spotlight is gone", () => {
    const settled: ChatMessage = {
      id: "a1",
      role: "assistant",
      content: "",
      status: "done",
      parts: [reasoning, tools, ref, { kind: "text", text: "Here's the streamed page." }],
      toolCalls: [{ id: "art-i", name: "show_artifact", input: "", status: "done" }],
      // toolArgs are dropped when the turn settles (ADR 0118 D3).
    };
    render(settled);
    expect(container.querySelector(".work-spotlight")).toBeNull();
    const stubs = refStubs();
    expect(stubs).toHaveLength(1);
    // Now the answer owns it, at its own height hint — the spotlight no longer seeds the height.
    expect(stubs[0].getAttribute("data-height")).toBe("160");
  });
});

describe("ChatMessageView — a SECOND streaming inline artifact never hands over to the first (S8c)", () => {
  // The regression the review caught: a turn that already rendered inline artifact A, then streams a
  // second inline `show_artifact` B. The handover must be keyed to the SPOTLIT call (B) by emission
  // order — not the last inline ref in the turn (which, until B's own ref lands, is A's). Otherwise
  // A gets yanked out of the answer and, on B's `done`, B's preview is swapped for A's frame.
  const reasoning: ChatPart = { kind: "reasoning", text: "Writing two pages…" };
  const toolsA: ChatPart = { kind: "tools", ids: ["art-A"] };
  const refA: ChatPart = {
    kind: "component",
    spec: {
      component: "artifact-ref",
      props: { artifact_id: "art-A", version: 1, versions_total: 1, title: "First page", kind: "html", inline: true, height: 160 },
    },
  };
  const toolsB: ChatPart = { kind: "tools", ids: ["art-B"] };
  const refB: ChatPart = {
    kind: "component",
    spec: {
      component: "artifact-ref",
      props: { artifact_id: "art-B", version: 1, versions_total: 1, title: "Second page", kind: "html", inline: true, height: 200 },
    },
  };
  const refStubs = () => [...container.querySelectorAll('[data-testid="artifact-ref-stub"]')];
  const byArtifactId = () =>
    Object.fromEntries(refStubs().map((s) => [s.getAttribute("data-artifact-id"), s]));

  it("B's code finishing (before B's ref lands) does NOT swap B's preview for A's frame", () => {
    // B's buffer is `done` but B's own artifact-ref has not been emitted yet. The ONLY inline ref in
    // the turn so far is A's. The buggy, un-keyed handover grabbed A's ref here — swapping B's preview
    // for A's frame and blanking A from the answer.
    const bWriting: ChatMessage = {
      id: "a1",
      role: "assistant",
      content: "",
      status: "streaming",
      parts: [reasoning, toolsA, refA, toolsB],
      toolCalls: [
        { id: "art-A", name: "show_artifact", input: "", status: "done" },
        { id: "art-B", name: "show_artifact", input: "", status: "done" },
      ],
      toolArgs: { "art-B": { arg: "code", text: '<style>#y{color:green}</style><div id="y">second', done: true } },
    };
    render(bWriting);
    // B keeps its OWN preview — it has not mis-handed over to A's frame.
    expect(container.querySelector('[data-testid="streaming-preview"]')).not.toBeNull();
    // A's inline frame is still in the transcript (not pulled into B's slot), at A's own height hint —
    // a normal answer render, not the 240 the spotlight handover would have seeded.
    const stubs = refStubs();
    expect(stubs).toHaveLength(1);
    expect(stubs[0].getAttribute("data-artifact-id")).toBe("art-A");
    expect(stubs[0].getAttribute("data-height")).toBe("160");
  });

  it("once B's own ref lands, the handover targets B and A stays in the answer", () => {
    const bLanded: ChatMessage = {
      id: "a1",
      role: "assistant",
      content: "",
      status: "streaming",
      parts: [reasoning, toolsA, refA, toolsB, refB],
      toolCalls: [
        { id: "art-A", name: "show_artifact", input: "", status: "done" },
        { id: "art-B", name: "show_artifact", input: "", status: "done" },
      ],
      toolArgs: { "art-B": { arg: "code", text: '<style>#y{color:green}</style><div id="y">second', done: true } },
    };
    render(bLanded);
    // B's preview gave way to B's OWN frame; A is untouched. Two frames total, one per artifact.
    expect(container.querySelector('[data-testid="streaming-preview"]')).toBeNull();
    const byId = byArtifactId();
    expect(Object.keys(byId).sort()).toEqual(["art-A", "art-B"]);
    // A renders in the answer at its own hint; B is the spotlight handover, seeded with the preview's
    // fixed starting height (no frame measured one) so the slot does not jump.
    expect(byId["art-A"].getAttribute("data-height")).toBe("160");
    expect(byId["art-B"].getAttribute("data-height")).toBe("240");
  });
});

describe("ChatMessageView — a dangling markdown marker never paints while streaming", () => {
  const md = () => [...container.querySelectorAll(".markdown")].map((el) => el.textContent ?? "").join("|");

  it("holds back a bare `**` first delta, then renders the bold once it has content", () => {
    render(msg([{ kind: "text", text: "**" }], "streaming"));
    expect(md()).not.toContain("**");

    render(msg([{ kind: "text", text: "Done:\n\n- **" }], "streaming"));
    expect(md()).not.toContain("**");
    expect(md()).toContain("Done:");

    render(msg([{ kind: "text", text: "Done:\n\n- **protoAgent" }], "streaming"));
    expect(container.querySelector('.markdown [data-streamdown="strong"]')?.textContent).toBe("protoAgent");
  });

  it("only the still-streaming LAST part is trimmed; settled text renders verbatim", () => {
    const tools: ChatPart = { kind: "tools", ids: ["t1"] };
    const calls: ToolCall[] = [{ id: "t1", name: "append_note", status: "done" }];
    render(msg([{ kind: "text", text: "Rate: 5 **" }, tools, { kind: "text", text: "`" }], "streaming", calls));
    expect(md()).toContain("Rate: 5 **");
    expect(md()).not.toContain("`");

    render(msg([{ kind: "text", text: "Rate: 5 **" }, tools, { kind: "text", text: "`" }], "done", calls));
    expect(md()).toContain("`");
  });
});

describe("ChatMessageView — a send-to-chat user turn shows a 'from ‹title›' label (ADR 0118 D4)", () => {
  it("renders the artifact's title on a user message tagged with sentVia", () => {
    const message: ChatMessage = {
      id: "u1",
      role: "user",
      content: "Recompute at 42",
      status: "done",
      sentVia: { via: "artifact", artifact_id: "art-inline", version: 2, title: "Inline calc" },
    };
    render(message);
    const label = container.querySelector(".pl-message__origin");
    expect(label?.textContent).toContain("from Inline calc");
    // The text itself still renders as an ordinary, visible user turn.
    expect(container.querySelector(".pl-message--user")?.textContent).toContain("Recompute at 42");
  });

  it("falls back to the artifact id when no title rode along, and renders model text, not markup", () => {
    const message: ChatMessage = {
      id: "u2",
      role: "user",
      content: "go",
      status: "done",
      sentVia: { via: "artifact", artifact_id: "art-xyz", version: 1, title: '<img src=x onerror="window.__pwned=1">' },
    };
    render(message);
    expect(container.querySelector(".pl-message__origin")?.textContent).toContain(
      '<img src=x',
    );
    expect(container.querySelector("img")).toBeNull();
    expect((window as unknown as { __pwned?: number }).__pwned).toBeUndefined();
  });

  it("an ordinary typed user turn has no from-label", () => {
    render({ id: "u3", role: "user", content: "hello", status: "done" });
    expect(container.querySelector(".pl-message__origin")).toBeNull();
  });

  it("the label sits on its own line, outside the message text (#4124)", () => {
    // `inline-flex` once ran the chip into the message text ("from Bill SplitterI am splitting…").
    // The DS Message `origin` slot renders it as its OWN block above the content (its CSS is
    // block-level flex), so the label must be a sibling of the content, never inside it.
    render({
      id: "u4",
      role: "user",
      content: "I am splitting the bill",
      status: "done",
      sentVia: { via: "artifact", artifact_id: "art-bill", version: 1, title: "Bill Splitter" },
    });
    const origin = container.querySelector(".pl-message__origin");
    expect(origin).not.toBeNull();
    expect(origin!.closest(".pl-message__content")).toBeNull();
    expect(container.querySelector(".pl-message__content")?.textContent).not.toContain("Bill Splitter");
  });
});

describe("ChatMessageView — a local system note renders a structured component card", () => {
  const sysRoot = () => container.querySelector(".pl-message--system")!;

  it("renders the component (dt/dd) instead of the markdown body, with a neutral class", () => {
    render({
      id: "s1",
      role: "system",
      content: "fallback text",
      status: "done",
      component: { component: "keyvalue", props: { items: [{ label: "a", value: "b" }] } },
    });
    // The keyvalue card is rendered…
    const dts = [...container.querySelectorAll("dt")].map((el) => el.textContent);
    const dds = [...container.querySelectorAll("dd")].map((el) => el.textContent);
    expect(dts).toContain("a");
    expect(dds).toContain("b");
    // …the plain-markdown fallback is NOT shown anywhere…
    expect(container.textContent).not.toContain("fallback text");
    // …and the card sits on a neutral root — no toned `.chat-note` alert styling.
    const root = sysRoot();
    expect(root.classList.contains("chat-note-card")).toBe(true);
    expect(root.classList.contains("chat-note")).toBe(false);
    expect(root.classList.contains("chat-note--info")).toBe(false);
  });

  it("falls back to the markdown note when `component` is malformed", () => {
    render({
      id: "s2",
      role: "system",
      content: "fallback text",
      status: "done",
      noteTone: "info",
      // An object missing the `component` kind is not renderable → today's note rendering.
      component: {} as unknown as ComponentSpec,
    });
    const root = sysRoot();
    expect(root.classList.contains("chat-note")).toBe(true);
    expect(root.classList.contains("chat-note--info")).toBe(true);
    expect(root.classList.contains("chat-note-card")).toBe(false);
    expect(container.textContent).toContain("fallback text");
    expect(container.querySelector("dt")).toBeNull();
  });

  it("a system note WITHOUT a component renders as a NoteCard, toned by its icon", () => {
    render({
      id: "s3",
      role: "system",
      content: "ingested 3 files",
      status: "done",
      noteTone: "success",
      noteTitle: "Ingest notes.md",
    });
    const root = sysRoot();
    expect(root.classList.contains("chat-note")).toBe(true);
    expect(root.classList.contains("chat-note--success")).toBe(true);
    expect(root.classList.contains("chat-note-card")).toBe(false);
    const card = container.querySelector('[data-testid="note-card"]')!;
    expect(card.classList.contains("note-card--success")).toBe(true);
    expect(card.querySelector(".note-card__title")!.textContent).toBe("Ingest notes.md");
    expect(card.querySelector(".note-card__body")!.textContent).toContain("ingested 3 files");
  });
});

it("renders persisted thumbnails and opens a larger preview", async () => {
  const { chatStore, flushChatPersist, sanitizePersisted } = await import("./chat-store");
  const sessionId = chatStore.getSnapshot().currentSessionId!;
  const message: ChatMessage = {
    id: "image-message", role: "user", content: "Look at this",
    attachments: [{ name: "photo.png", mime: "image/png", thumb: "data:image/jpeg;base64,YQ==" }],
  };
  chatStore.updateMessages(sessionId, [message]);
  flushChatPersist();
  const saved = JSON.parse(localStorage.getItem("protoagent.chat.sessions")!);
  const restored = sanitizePersisted(saved)!.sessions.find((s) => s.id === sessionId)!.messages[0];
  render(restored);
  expect(container.querySelector("img")?.getAttribute("src")).toBe(message.attachments![0].thumb);
  expect(container.textContent).toContain("Look at this");
  expect(container.textContent).not.toContain("Attached:");
  act(() => container.querySelector<HTMLButtonElement>('button[aria-label="Preview photo.png"]')!.click());
  expect(document.querySelector('[role="dialog"] img')?.getAttribute("src")).toBe(message.attachments![0].thumb);
});

// A Home entry (#5545) is stored as a human message carrying Home metadata. It renders as the
// HomeAlertCard, never as the operator's bubble showing the model's reference text.
describe("ChatMessageView — Home entries", () => {
  const TEXT = "[Home entry: notify from fleet-health, importance high. For reference; not a request.]\nFleet member sol stopped";

  it("renders a message with Home metadata as a HomeAlertCard", () => {
    render({
      id: "home-entry-n1", role: "user", content: TEXT, status: "done",
      home: { kind: "notify", importance: "high", source: "fleet-health", notice_id: "n1" },
    });
    const card = container.querySelector("article.pl-home-alert-card")!;
    expect(card).not.toBeNull();
    expect(card.querySelector("h3")!.textContent).toBe("Fleet member sol stopped");
    expect(container.querySelector(".pl-message--user")).toBeNull();
    expect(container.textContent).not.toContain("[Home entry");
  });

  it("leaves the same message a plain bubble when it carries no Home metadata", () => {
    render({ id: "u1", role: "user", content: "Fleet member sol stopped", status: "done" });
    expect(container.querySelector("article.pl-home-alert-card")).toBeNull();
    expect(container.querySelector(".pl-message--user")).not.toBeNull();
  });
});

// "Reply" on a Home card (#5545) quotes the entry into Home's composer draft. In any other
// chat a scheduled result keeps its existing actions and offers no Reply.
describe("ChatMessageView — Reply on a Home report card", () => {
  const HOME_ID = "chat-home-reports";
  const report = (collapse = false): ChatMessage => ({
    id: "sched-1", role: "system", content: "", status: "done",
    scheduled: { jobId: "digest", firedAt: "2026-11-19T14:05:00Z", summary: "**3 PRs** merged.\n\nNothing is blocked.", status: "completed", collapse },
  });
  const renderIn = (message: ChatMessage, sessionId: string) =>
    act(() => {
      root.render(h(QueryClientProvider, { client: qc }, h(ChatMessageView, { message, actions: { sessionId } })));
    });
  const button = (label: string) => [...container.querySelectorAll("button")].find((b) => b.textContent?.trim() === label);
  const click = (el: Element) => act(() => { el.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 })); });

  beforeEach(() => sessionStorage.clear());

  it("writes a quote of the report to Home's draft, with the job as its hidden context", () => {
    renderIn(report(), HOME_ID);
    click(button("Reply")!);
    expect(loadDraft(HOME_ID)).toBe("> Scheduled task digest ran\n> 3 PRs merged.\n>\n> Nothing is blocked.\n\n");
    const context = loadDraftContext(HOME_ID);
    expect(context).toContain('the result of scheduled job "digest" (completed, fired 2026-11-19T14:05:00Z)');
    expect(context).toContain("do not resume or steer");
  });

  it("offers Reply from an expanded recurring chip too", () => {
    renderIn(report(true), HOME_ID);
    expect(button("Reply")).toBeUndefined();
    click(container.querySelector(".chat-scheduled-chip-toggle")!);
    click(button("Reply")!);
    expect(loadDraft(HOME_ID)).toContain("> Scheduled task digest ran");
  });

  it("offers no Reply on a scheduled result outside Home", () => {
    renderIn(report(), "chat-abc123");
    expect(button("View full result")).not.toBeUndefined();
    expect(button("Reply")).toBeUndefined();
  });

  it("passes Home's session to an alert card, whose Reply writes the draft", () => {
    renderIn({
      id: "home-entry-n1", role: "user", status: "done",
      content: "[Home entry: notify from fleet-health, importance high. For reference; not a request.]\nFleet member sol stopped",
      home: { kind: "notify", importance: "high", source: "fleet-health", notice_id: "n1" },
    }, HOME_ID);
    click(button("Reply")!);
    expect(loadDraft(HOME_ID)).toBe("> Fleet member sol stopped\n\n");
  });
});

// §4.5 "Sent picks in the history": a sent message names each pick as its chip did — number,
// element, file and line — through the existing "Attached:" line, never a bare "Pick 1".
describe("ChatMessageView — sent picks in the history", () => {
  it("shows number, element, file and line for exact, unknown and approximate picks", async () => {
    const { pickAttachment } = await import("./pickAttachments");
    const { sentAttachments } = await import("./imageThumbnails");
    const reply = (tag: string, file: string | null, line: number | null, approximate = false, screenshot?: string) => ({
      cursor: { path: [0], tag, component: "", child: false, size: [10, 10] as [number, number], box: [0, 0, 1, 1] as [number, number, number, number] },
      untrusted: `--- AGENT_BROWSER_PAGE_CONTENT nonce=n ---\n${JSON.stringify({ file })}\n--- END_AGENT_BROWSER_PAGE_CONTENT nonce=n ---`,
      line, approximate, screenshot,
    });
    const picks = [
      pickAttachment(reply("button", "src/Hero.tsx", 9, false, "anBlZw=="), "app", "run", 1),
      pickAttachment(reply("quote", null, null), "app", "run", 2),
      pickAttachment(reply("a", "src/Hero.tsx", 10, true), "app", "run", 3),
    ];
    // What the composer sends: piped context names plus native images (a pick has no thumb).
    const piped = picks.filter((p) => !p.attachment.native).map((p) => p.attachment.name);
    const images = picks.filter((p) => p.attachment.native).map((p) => p.attachment);
    const { bubble } = sentAttachments("Make 1 bigger", images, piped);
    render({ id: "u1", role: "user", content: bubble, status: "done" });
    const text = container.textContent ?? "";
    expect(text).toContain("Make 1 bigger");
    for (const chip of ["1 Button · Hero.tsx:9", "2 Quote · source unknown", "3 A · Hero.tsx:~10"]) {
      expect(text).toContain(chip);
    }
    expect(text).not.toMatch(/Pick \d/);
    // The existing attachment line, not buttons.
    expect(container.querySelector(".chat-user-text button")).toBeNull();
  });
});
