import { flushSync } from "react-dom";

import { openView } from "../app/palette/nav";
import { chatStore } from "../chat/chat-store";
import { useUI } from "../state/uiStore";
import { isCodePaneEnabled } from "./enabled";
import { focusDiffFile, showCodeRef, useCodeViewer, type CodeRef } from "./store";
import { readKey, writeKey } from "../lib/storage";
import { autoOpenSuppressed, isMobileViewport } from "../lib/autoOpen";

// Routing the code pane onto a dock (ADR 0112). The store (store.ts) says WHAT to show; this
// says WHERE — and is the one place the placement rule, the one-time widen and the mobile
// no-auto-open rule live, so every opener (tool-card link, code-ref chip, palette, follow)
// behaves the same.

export const CODE_SURFACE_ID = "code";

/** The width the right dock is widened to on the pane's first open — a code line needs more
 *  than the 360 default. Inside the DS AppShell's 280–720 bounds, set ONCE, never re-clamped
 *  (PROTO.md: the AppShell width is controlled; re-clamping breaks drag-to-collapse). */
export const CODE_PANE_WIDTH = 560;
const WIDENED_KEY = "protoagent.codePane.widened";

/** Minimum gap between two follow-mode jumps (ms). */
export const FOLLOW_THROTTLE_MS = 800;

type Dock = "left" | "right" | "bottom";

function dockOf(id: string): Dock | null {
  const ro = useUI.getState().railOrder;
  if (ro.left.includes(id)) return "left";
  if (ro.right.includes(id)) return "right";
  if (ro.bottom.includes(id)) return "bottom";
  return null;
}

/** Placement rule: the pane opens on the dock where the operator KEEPS it. A surface that
 *  already has a dock (left/right/bottom) is never moved — not for chat, not for the view the
 *  open came from (a plugin view's code-linked diagram swaps out; its rail icon brings it
 *  back). Only a surface with no dock yet (hidden, or missing from railOrder) is placed, and
 *  then away from chat, so the first open reads NEXT TO the conversation instead of swapping
 *  it out. (ADR 0112 amendment, 2026-09-26: an earlier rule also relocated it off chat's dock
 *  and off the dock showing the view that opened it — that silently rewrote the operator's
 *  layout, e.g. dragging Code to the bottom dock on every diagram click.) Exported for tests. */
export function placeCodeSurface(): Dock {
  const code = dockOf(CODE_SURFACE_ID);
  if (code) return code;
  const chat = dockOf("chat") ?? "left";
  const target: Dock = chat === "right" ? "left" : "right";
  useUI.getState().moveSurface(CODE_SURFACE_ID, target);
  return target;
}

function widenedBefore(): boolean {
  try {
    return readKey("local", WIDENED_KEY) === "1";
  } catch {
    return false;
  }
}

/** Widen the right dock ONCE (first open ever, on this device) — after that the operator's
 *  own drag wins, forever. Only ever grows it; never touches it per render. */
function widenOnce(dock: Dock): void {
  if (dock !== "right" || widenedBefore()) return;
  try {
    writeKey("local", WIDENED_KEY, "1");
  } catch {
    /* storage blocked — at worst we widen once per page load */
  }
  const ui = useUI.getState();
  if (ui.rightWidth < CODE_PANE_WIDTH) ui.setRightWidth(CODE_PANE_WIDTH);
}

export type OpenCodeOptions = {
  /** An open the operator did NOT ask for (the agent's show_code). Never takes over a phone
   *  screen (ADR 0086): on a phone or a portrait touch tablet (lib/autoOpen.ts) it only seeds
   *  the pane; the chip opens it on a tap. */
  auto?: boolean;
};

/** Stamp the originating chat on a ref that doesn't carry one: an operator click (tool-card
 *  link, chip, palette) happens in the chat on screen, i.e. the active one. The live stream
 *  passes its own session explicitly (a background tab's turn is not the active chat). */
export function withOrigin<T extends { sessionId?: string }>(ref: T): T {
  if (ref.sessionId) return ref;
  let sid: string | null = null;
  try {
    sid = chatStore.getSnapshot().currentSessionId;
  } catch {
    sid = null;
  }
  return sid ? { ...ref, sessionId: sid } : ref;
}

/** Show `ref` in the code pane and bring the pane on screen. A no-op while the code pane
 *  toolset is off (ADR 0112 amendment) — there is no surface to open and its routes 404.
 *  Returns whether it opened. */
export function openCode(ref: CodeRef, opts: OpenCodeOptions = {}): boolean {
  if (!isCodePaneEnabled()) return false;
  if (!showCodeRef(withOrigin(ref))) return false;
  if (opts.auto && autoOpenSuppressed()) return false;
  const mobile = isMobileViewport();
  if (!mobile) widenOnce(placeCodeSurface());
  // flushSync: a collapsed dock UNMOUNTS its column (DS AppShell), so the pane only exists
  // after this commit — committing now lets the pane's scroll-to-line run against a real DOM.
  try {
    flushSync(() => openView(CODE_SURFACE_ID));
  } catch {
    openView(CODE_SURFACE_ID);
  }
  return true;
}

/** Show `project`'s changes in the pane's Diff tab (with `path` picked when given) and bring
 *  the pane on screen — the operator's "Open in Diff" (a chat turn result's file links,
 *  docs/design/engineer-workspace.md §4.6/§4.7). Same placement rules as `openCode`. */
export function openDiff(project: string, path?: string): void {
  if (!isCodePaneEnabled() || !project) return;
  if (path) focusDiffFile(project, path);
  else useCodeViewer.setState({ tab: "diff", diffProject: project });
  if (!isMobileViewport()) widenOnce(placeCodeSurface());
  try {
    flushSync(() => openView(CODE_SURFACE_ID));
  } catch {
    openView(CODE_SURFACE_ID);
  }
}

/** Show `project` in the pane's Preview tab, with `path` as the open file behind it. It never
 *  starts anything: the tab asks the operator before it serves or runs the project. */
export function openPreview(ref: CodeRef): void {
  if (openCode(ref)) useCodeViewer.setState({ tab: "preview", diffProject: ref.project });
}

// ── Follow mode ─────────────────────────────────────────────────────────────────────────
let lastJump = 0;
let pendingTimer: ReturnType<typeof setTimeout> | null = null;
let pendingJump: (() => void) | null = null;

function followAllowed(): boolean {
  const s = useCodeViewer.getState();
  return isCodePaneEnabled() && s.follow && !s.pinned && !autoOpenSuppressed();
}

/** The throttle both followers share: at most one jump per FOLLOW_THROTTLE_MS, trailing, so
 *  a burst lands on the LAST one instead of strobing through all of them. The opt-in and the
 *  pin are re-checked when a trailing jump fires. */
function throttledJump(jump: () => void, now: number): void {
  const wait = lastJump + FOLLOW_THROTTLE_MS - now;
  if (wait <= 0 && !pendingTimer) {
    lastJump = now;
    jump();
    return;
  }
  pendingJump = jump;
  if (pendingTimer) return;
  pendingTimer = setTimeout(
    () => {
      pendingTimer = null;
      const j = pendingJump;
      pendingJump = null;
      if (!j || !followAllowed()) return;
      lastJump = Date.now();
      j();
    },
    Math.max(0, wait),
  );
}

/** A live tool call touched `ref` — move the pane there if follow is on and not pinned.
 *  Throttled (`throttledJump`). Desktop only, and it never re-routes docks: follow updates
 *  the pane the operator already opened. */
export function followCode(ref: Omit<CodeRef, "source">, now: number = Date.now()): void {
  if (!followAllowed()) return;
  const next: CodeRef = withOrigin({ ...ref, source: "follow" });
  throttledJump(() => showCodeRef(next), now);
}

/** A coding DELEGATE edited `path` in `project` (an `fs.changed` on the bus) — with follow
 *  on, switch the pane to that file's changes: the Diff tab, that file picked, scrolled to
 *  its first hunk. The agent's OWN edits follow through `followCode` (the live tool stream)
 *  onto the File tab, as before. Same opt-in, pin, throttle and no-dock-routing rules. */
export function followDiff(project: string, path: string, now: number = Date.now()): void {
  if (!project || !path || !followAllowed()) return;
  throttledJump(() => focusDiffFile(project, path), now);
}

/** Test-only: forget the follow throttle. */
export function resetFollowThrottle(): void {
  if (pendingTimer) clearTimeout(pendingTimer);
  pendingTimer = null;
  pendingJump = null;
  lastJump = 0;
}
