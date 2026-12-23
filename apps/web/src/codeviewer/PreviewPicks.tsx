import { Button } from "@protolabsai/ui/primitives";
import { useEffect, useRef, useState, useSyncExternalStore, type MouseEvent, type PointerEvent } from "react";

import { chatStore } from "../chat/chat-store";
import { togglePick, useDraftPicks, type DraftPick, type PickCursor, type PickReply } from "../chat/pickAttachments";
import { notePickBaseline, usePickStampPoll } from "../chat/pickStamps";
import type { PickLocator } from "../chat/turnPicks";

type Point = { x: number; y: number };
type CursorTarget = ({ handle: string } | { path: PickCursor["path"] }) & { move?: string };
type Target = Point | CursorTarget
  | (Point & { dx: number; dy: number })
  | { picks: Array<{ key: string; reveal?: boolean; page?: string } & Pick<PickCursor, "handle" | "path" | "tag">> };
type Kind = "pick" | "pick-hover" | "pick-scroll" | "pick-locate";
type Request = { t: Kind; sessionId: string | null; replace?: DraftPick; epoch: number };
type Box = [number, number, number, number];
/** Badge positions, valid only for the epoch they were measured in. */
type Measured = { epoch: number; boxes: Record<string, Box | null> };
const arrows: Record<string, string> = {
  ArrowUp: "parent", ArrowDown: "child", ArrowLeft: "left", ArrowRight: "right",
};
const center = { x: 0.5, y: 0.5 };

function cursorTarget({ handle, path }: PickCursor, move?: string): CursorTarget {
  // Only older panels without element handles navigate by index.
  return handle ? { handle, move } : { path, move };
}

function tag(cursor: PickCursor) {
  return [cursor.tag, cursor.component, cursor.size?.join("×")].filter(Boolean).join(" · ");
}

function point(event: MouseEvent | WheelEvent) {
  const r = (event.currentTarget as Element).getBoundingClientRect();
  return { x: (event.clientX - r.left) / r.width, y: (event.clientY - r.top) / r.height };
}

const percent = (n: number) => `${n * 100}%`;
const clamp = (n: number) => Math.min(1, Math.max(0, n));
/** Wait this long after the last scroll before measuring again. */
export const SETTLE_MS = 150;
/** Live badge measurements while frames arrive: at most one in flight, then this gap. */
const LOCATE_GAP_MS = 120;
const LOCATE_LOST_MS = 2_000;
const DRAG_SLOP_PX = 8;
/** After a variation flip, measurements scroll the turn's pick into view for this long:
 *  the rewritten files reach the page a little later (HMR), and the element may move. */
export const REVEAL_MS = 2_000;
const currentSession = () => chatStore.getSnapshot().currentSessionId;

export function usePreviewPicks(project: string, run: string, picking: boolean, mobile: boolean) {
  const sessionId = useSyncExternalStore(chatStore.subscribe, currentSession);
  const picks = useDraftPicks(sessionId);
  // An edit nothing reports (an outside editor, a terminal, run_command) still turns an
  // exact pick approximate while the Preview is open (pickStamps.ts).
  usePickStampPoll(picks);
  const frame = useRef<HTMLDivElement>(null);
  const [cursor, setCursor] = useState<PickCursor>();
  const [latest, setLatest] = useState<DraftPick>();
  const [notice, setNotice] = useState("");
  const [coarse, setCoarse] = useState(false);
  // Pointer type, not pane width: a mouse in a narrow pane still gets the Click hint.
  const touch = mobile || coarse;
  const pending = useRef(new Map<number, Request>());
  const sequence = useRef(0);
  const hover = useRef(0);
  const page = useRef<HTMLDivElement>(null);
  const queuedPoint = useRef<Target | null>(null);
  const runPicks = picks.filter(p => p.run === run);
  const picksRef = useRef(runPicks);
  picksRef.current = runPicks;
  // Every scroll, reload or layout change we know of starts a new epoch; a badge
  // shows only at a position measured in the current one.
  const [epoch, setEpoch] = useState(0);
  const epochRef = useRef(0);
  const [measured, setMeasured] = useState<Measured>({ epoch: 0, boxes: {} });
  /** When the in-flight measurement was sent (0 = none). A lost reply expires. */
  const locating = useRef(0);
  const relocate = useRef(false);
  const locateTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const settleTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const lastPoint = useRef<Point | null>(null);
  const drag = useRef<{ id: number; x: number; y: number; moved: boolean } | null>(null);
  const dragged = useRef(false);
  /** Until when locates ask the page to scroll `revealTarget` into view (0 = no reveal). */
  const revealUntil = useRef(0);
  const revealTarget = useRef<PickLocator | null>(null);

  useEffect(() => {
    const query = window.matchMedia?.("(pointer: coarse)");
    if (!query) return;
    const read = () => setCoarse(query.matches);
    read();
    query.addEventListener?.("change", read);
    return () => query.removeEventListener?.("change", read);
  }, []);

  function clearHover() {
    hover.current = 0;
    queuedPoint.current = null;
    setCursor(undefined);
  }

  function send(t: Kind, target: Target, replace?: DraftPick) {
    const iframe = frame.current?.querySelector("iframe");
    if (!iframe?.contentWindow) {
      if (t === "pick") setNotice("Preview is still opening.");
      return false;
    }
    const request = ++sequence.current;
    if (t === "pick-hover") hover.current = request;
    else if (t === "pick") {
      clearHover();
      setNotice("");
    }
    if (t !== "pick-scroll") {
      const id = currentSession() ?? (t === "pick" ? chatStore.createSession().id : null);
      pending.current.set(request, { t, sessionId: id, replace, epoch: epochRef.current });
    }
    iframe.contentWindow.postMessage({ type: "preview-pick", t, request, ...target }, new URL(iframe.src).origin);
    return true;
  }

  /** Measure every badge's element again (live: one in flight, then a short gap). */
  function locate() {
    const target = Date.now() < revealUntil.current ? revealTarget.current : null;
    if (!picksRef.current.length && !target) return;
    if ((locating.current && Date.now() - locating.current < LOCATE_LOST_MS) || locateTimer.current) {
      relocate.current = true;
      return;
    }
    const items: Array<{ key: string; reveal?: boolean; page?: string } & Pick<PickCursor, "handle" | "path" | "tag">> =
      picksRef.current.map(p => ({ key: p.chip.id, handle: p.cursor.handle, path: p.cursor.path, tag: p.cursor.tag }));
    if (target) {
      // The turn's own pick (never a draft pick). The page scrolls only on the page it was
      // picked on, only when the element is out of view, and not when it is gone.
      const { key, handle, path, tag, page } = target;
      const reveal = { key, handle, path, tag, page, reveal: true };
      const at = items.findIndex(i => i.key === key);
      if (at >= 0) items[at] = reveal;
      else items.push(reveal);
    }
    const sent = send("pick-locate", { picks: items });
    locating.current = sent ? Date.now() : 0;
  }

  function locateDone() {
    locating.current = 0;
    if (!relocate.current) return;
    relocate.current = false;
    locateTimer.current = setTimeout(() => {
      locateTimer.current = undefined;
      locate();
    }, LOCATE_GAP_MS);
  }

  /** The page moved under the badges: hide them until a measurement after it settles. */
  function moved() {
    epochRef.current += 1;
    setEpoch(epochRef.current);
    clearHover();
    clearTimeout(settleTimer.current);
    settleTimer.current = setTimeout(() => {
      settleTimer.current = undefined;
      locate();
      if (lastPoint.current && page.current) send("pick-hover", lastPoint.current);
    }, SETTLE_MS);
  }

  /** A variation flip rewrote the page (§4.8): bring the element the flipped turn was about
   *  (its first sent pick, turnPicks.ts) into view while the new version arrives. No
   *  locator (the turn had no pick, or it was sent elsewhere): only measure the badges again. */
  function reveal(target: PickLocator | null) {
    revealTarget.current = target;
    revealUntil.current = target ? Date.now() + REVEAL_MS : 0;
    moved();
  }

  function scroll(at: Point, dx: number, dy: number) {
    if (!dx && !dy) return;
    revealUntil.current = 0;   // the operator scrolls: never pull the page back
    send("pick-scroll", { ...at, dx, dy });
    moved();
  }

  // The overlay takes the wheel so it must forward it: React's wheel listener is
  // passive, and the console behind the Preview must not scroll instead.
  useEffect(() => {
    const el = page.current;
    if (!picking || !el) return;
    function onWheel(event: WheelEvent) {
      event.preventDefault();
      const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? el!.clientHeight : 1;
      scroll(point(event), event.deltaX * unit, event.deltaY * unit);
    }
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  });

  useEffect(() => () => {
    clearTimeout(settleTimer.current);
    clearTimeout(locateTimer.current);
  }, []);

  // A new or dropped pick: measure the set again (the new one is seeded from its reply).
  const pickKeys = runPicks.map(p => p.chip.id).join(" ");
  useEffect(() => { if (pickKeys) locate(); }, [pickKeys]);

  useEffect(() => {
    clearHover();
    setLatest(undefined);
    lastPoint.current = null;
    drag.current = null;
    if (picking) setNotice("");
  }, [picking, sessionId, run]);

  useEffect(() => {
    const requests = pending.current;
    function receive(event: MessageEvent) {
      const iframe = frame.current?.querySelector("iframe");
      if (!iframe || event.source !== iframe.contentWindow || event.origin !== new URL(iframe.src).origin
          || event.data?.type !== "preview-pick-reply") return;
      const reply: PickReply & { request: number; t: string; boxes?: Record<string, Box | null> } = event.data.reply;
      if (reply?.t === "frame") {
        locate();   // a new frame may have moved the page: follow the badges
        return;
      }
      if (reply?.t === "moved") {
        moved();    // the operator scrolled the page itself, or it navigated
        return;
      }
      if (reply?.t === "offline" || reply?.t === "ready") {
        locating.current = 0;
        moved();
        // Never let a lost hover block the next connection. Keyboard users
        // may have tabbed in while the panel was still connecting.
        if (reply.t === "offline" && [...requests.values()].some(r => r.t === "pick")) {
          setNotice("Preview disconnected before the pick arrived.");
        }
        if (reply.t === "offline") requests.clear();
        else requests.delete(hover.current);
        clearHover();
        if (reply.t === "ready" && page.current === document.activeElement) send("pick-hover", center);
        return;
      }
      const req = requests.get(reply?.request);
      if (!req) return;
      requests.delete(reply.request);
      if (req.t === "pick-locate") {
        locateDone();
        // Measured before a later scroll or reload: the trailing settle measures again.
        if (req.epoch === epochRef.current) setMeasured({ epoch: req.epoch, boxes: reply.boxes ?? {} });
        return;
      }
      if (req.t === "pick-hover") {
        if (hover.current !== reply.request) return;
        hover.current = 0;
        setCursor(reply.cursor);
        if (queuedPoint.current) {
          send("pick-hover", queuedPoint.current);
          queuedPoint.current = null;
        }
        return;
      }
      if (reply.reloaded) {
        setNotice("Preview reloaded to find the current line.");
        moved();
      }
      if (reply.t !== "pick" || !req.sessionId) {
        setNotice("Could not pick this Preview element.");
        return;
      }
      if (!chatStore.getSnapshot().sessions.some(s => s.id === req.sessionId)) return;
      try {
        const picked = togglePick(req.sessionId, project, run, reply, req.replace);
        notePickBaseline(picked);
        // The reply measured the element just now, unless the page reloaded since.
        if (picked && !reply.reloaded && req.epoch === epochRef.current) {
          setMeasured(m => ({
            epoch: req.epoch,
            boxes: { ...(m.epoch === req.epoch ? m.boxes : {}), [picked.chip.id]: reply.cursor.box },
          }));
        }
        if (page.current && currentSession() === req.sessionId) {
          setLatest(picked);
          setCursor(reply.cursor);
        }
      } catch {
        if (!reply.reloaded) setNotice("Could not read this Preview pick.");
      }
    }
    window.addEventListener("message", receive);
    return () => {
      window.removeEventListener("message", receive);
      requests.clear();
    };
  }, [project, run]);

  const last = latest && picks.find(p => p.chip.id === latest.chip.id);
  const hint = picking && (
    <div className="preview-picks__hint">
      {touch ? last ? (
        <>
          <span>Picked: {last.chip.name}</span>
          <Button size="sm" disabled={!last.cursor.path.length}
            onClick={() => send("pick", cursorTarget(last.cursor, "parent"), last)}>Parent</Button>
          <Button size="sm" disabled={!last.cursor.child}
            onClick={() => send("pick", cursorTarget(last.cursor, "child"), last)}>Child</Button>
        </>
      ) : "Tap to pick · Tap a pick again to drop · Done to stop"
        : "Click to pick or drop · Tab into page · Arrows to move · Enter to pick · Esc to stop"}
    </div>
  );

  function touchDrag(e: PointerEvent<HTMLDivElement>) {
    const d = drag.current;
    if (!d || d.id !== e.pointerId) return;
    const dx = d.x - e.clientX, dy = d.y - e.clientY;
    if (!d.moved && Math.hypot(dx, dy) < DRAG_SLOP_PX) return;
    d.moved = true;
    dragged.current = true;
    d.x = e.clientX;
    d.y = e.clientY;
    scroll(point(e), dx, dy);
  }

  function endDrag(e: PointerEvent<HTMLDivElement>) {
    if (drag.current?.id === e.pointerId) drag.current = null;
  }

  const shown = measured.epoch === epoch ? measured.boxes : {};
  const overlay = (
    <>
      {picking && (
        <div ref={page} className="preview-picks__overlay" tabIndex={0} role="application"
          aria-label="Pick an element. Arrow keys move, Enter or Space picks, Escape stops."
          onFocus={() => { if (!cursor) send("pick-hover", center); }}
          onPointerDown={e => {
            if (e.pointerType !== "touch") return;
            drag.current = { id: e.pointerId, x: e.clientX, y: e.clientY, moved: false };
            dragged.current = false;
          }}
          onPointerMove={e => {
            if (e.pointerType === "touch") {
              touchDrag(e);
              return;
            }
            lastPoint.current = point(e);
            // One outstanding hover and one latest point, even on a slow remote.
            if (hover.current) queuedPoint.current = point(e);
            else send("pick-hover", point(e));
          }}
          onPointerUp={endDrag}
          onPointerCancel={endDrag}
          onPointerLeave={e => {
            if (e.pointerType !== "touch") {
              lastPoint.current = null;
              clearHover();
            }
          }}
          onClick={e => {
            // A touch drag scrolls the page; it never picks.
            if (dragged.current) {
              dragged.current = false;
              return;
            }
            send("pick", point(e));
          }}
          onKeyDown={e => {
            if (e.key === "Enter" || e.key === " ") {
              e.preventDefault();
              if (!e.repeat) send("pick", cursor ? cursorTarget(cursor) : center);
            } else if (arrows[e.key]) {
              e.preventDefault();
              send("pick-hover", cursor ? cursorTarget(cursor, arrows[e.key]) : center);
            }
          }}>
          {cursor && (
            <>
              <span className="preview-picks__outline" style={{
                left: percent(cursor.box[0]), top: percent(cursor.box[1]),
                width: percent(cursor.box[2] - cursor.box[0]), height: percent(cursor.box[3] - cursor.box[1]),
              }} />
              <span className="preview-picks__tag" aria-live="polite" style={{
                left: `clamp(0px, ${percent(cursor.box[0])}, 100% - 16rem)`,
                top: `clamp(0px, ${percent(cursor.box[1])} - 26px, 100% - 26px)`,
              }}>{tag(cursor)}</span>
            </>
          )}
        </div>
      )}
      {runPicks.map(p => {
        // Only where the element was measured since the last move; off screen or gone hides it.
        const box = shown[p.chip.id];
        if (!box || box[2] <= 0 || box[3] <= 0 || box[0] >= 1 || box[1] >= 1) return null;
        return (
          <span key={p.chip.id} aria-hidden className="pl-prompt__chip-num preview-picks__badge"
            style={{ left: percent(clamp(box[0])), top: percent(clamp(box[1])) }}>{p.chip.number}</span>
        );
      })}
    </>
  );
  return { frame, overlay, hint, notice, count: picks.length, moved, reveal };
}
