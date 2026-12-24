import { Tabs } from "@protolabsai/ui/navigation";
import { Button } from "@protolabsai/ui/primitives";
import { useEffect, useRef, useState, useSyncExternalStore, type MouseEvent, type PointerEvent } from "react";

import { chatStore } from "../chat/chat-store";
import { useCodeViewer } from "./store";
import {
  areaBox, removePicks, restorePicks, sameCursor, togglePick, useDraftPicks,
  type Box, type DraftPick, type PickCursor, type PickReply,
} from "../chat/pickAttachments";
import { notePickBaseline, usePickStampPoll } from "../chat/pickStamps";
import type { PickLocator } from "../chat/turnPicks";

type Point = { x: number; y: number };
type CursorTarget = ({ handle: string } | { path: PickCursor["path"] }) & { move?: string };
type Target = Point | CursorTarget
  | (Point & { dx: number; dy: number })
  | { picks: Array<{ key: string; reveal?: boolean; page?: string } & Pick<PickCursor, "handle" | "path" | "tag">> };
type AreaTarget = { x: number; y: number; w: number; h: number };
type Kind = "pick" | "pick-area" | "pick-hover" | "pick-scroll" | "pick-locate";
/** `area`: the rectangle a "pick-area" asked for, as fractions of the stream. */
type Request = { t: Kind; sessionId: string | null; replace?: DraftPick; epoch: number; area?: Box; done?: () => void };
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
/** A press that moves less than this (console CSS px) is a click, not an area (§4.10). */
export const AREA_MIN_PX = 4;
/** A pick, or an area pick that becomes one: both make a numbered pick in this chat. */
const picksSomething = (t: Kind) => t === "pick" || t === "pick-area";

/** After a variation flip, measurements scroll the turn's pick into view for this long:
 *  the rewritten files reach the page a little later (HMR), and the element may move. */
export const REVEAL_MS = 2_000;
const currentSession = () => chatStore.getSnapshot().currentSessionId;

function postPickMode(iframe: HTMLIFrameElement, enabled: boolean) {
  iframe.contentWindow?.postMessage({ type: "preview-pick", t: "pick-mode", enabled }, new URL(iframe.src).origin);
}

/** `editing`: the text editor is open (§4.9), so nothing is picked or drawn. `onEdit` opens the
 *  text editor on an element: a double-click, F2 on the outlined element, or "Edit text". */
export function usePreviewPicks(project: string, run: string, picking: boolean, mobile: boolean, editing = false,
  onEdit?: (cursor: PickCursor, from: HTMLElement | null, runIndex?: number) => void) {
  const sessionId = useSyncExternalStore(chatStore.subscribe, currentSession);
  const picks = useDraftPicks(sessionId);
  // An edit nothing reports (an outside editor, a terminal, run_command) still turns an
  // exact pick approximate while the Preview is open (pickStamps.ts).
  usePickStampPoll(picks);
  const frame = useRef<HTMLDivElement>(null);
  const [cursor, setCursor] = useState<PickCursor>();
  const [latest, setLatest] = useState<DraftPick>();
  const [notice, setNotice] = useState("");
  // Screen reader only (§4.10 announcements): the visible notice line is for problems, so
  // a pick, drop or cancel never pushes the page down.
  const [live, setLive] = useState("");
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
  /** The press that may become an area; `drawing` once it moved AREA_MIN_PX. */
  const area = useRef<{ id: number; x: number; y: number; drawing: boolean } | null>(null);
  /** The rectangle being drawn, as fractions of the overlay. */
  const [drawn, setDrawn] = useState<Box | null>(null);
  /** Touch: Element (tap picks, a drag scrolls) or Area (one finger draws, two scroll). */
  const [touchMode, setTouchMode] = useState<"element" | "area">("element");
  const touches = useRef(new Set<number>());
  /** Page CSS px per stream fraction, from the last element measured (for the size tag). */
  const scale = useRef<[number, number] | null>(null);
  /** A click that may be the first half of a double-click: the picks before it, and its
   *  request, so a double-click leaves the picks exactly as they were (§4.9). */
  const gesture = useRef<{ sessionId: string; before: DraftPick[]; request: number } | null>(null);
  /** The hover request whose reply opens the text editor (a double-click). */
  const editRequest = useRef(0);
  const onEditRef = useRef(onEdit);
  onEditRef.current = onEdit;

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

  function send(t: Kind, target: Target | AreaTarget, replace?: DraftPick, done?: () => void) {
    const iframe = frame.current?.querySelector("iframe");
    if (!iframe?.contentWindow) {
      if (picksSomething(t)) setNotice("Preview is still opening.");
      return false;
    }
    const request = ++sequence.current;
    if (t === "pick-hover") hover.current = request;
    else if (picksSomething(t)) {
      clearHover();
      setNotice("");
      setLive("");
    }
    if (t !== "pick-scroll") {
      const id = currentSession() ?? (picksSomething(t) ? chatStore.createSession().id : null);
      const asked = t === "pick-area" && "w" in target
        ? { area: [target.x, target.y, target.x + target.w, target.y + target.h] as Box } : {};
      pending.current.set(request, { t, sessionId: id, replace, epoch: epochRef.current, ...asked, ...(done ? { done } : {}) });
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

  /** Remember how many page CSS px one stream fraction is, so the size tag reads page px
   *  even in a scaled device frame. */
  function noteScale(c: PickCursor | undefined) {
    const w = c ? c.box[2] - c.box[0] : 0, h = c ? c.box[3] - c.box[1] : 0;
    if (c?.size && w > 0 && h > 0 && c.size[0] > 0 && c.size[1] > 0) scale.current = [c.size[0] / w, c.size[1] / h];
  }

  /** A variation flip revealing an area pick: its containing element is in view now, so
   *  scroll the rest of the way to the rectangle itself, once, then stop revealing. */
  function revealArea(boxes: Record<string, Box | null>) {
    const target = Date.now() < revealUntil.current ? revealTarget.current : null;
    const container = target?.area && boxes[target.key];
    if (!target?.area || !container) return;
    const [l, t, r, b] = areaBox(target.area, container);
    const off = (lo: number, hi: number) => lo < 0 ? lo : hi > 1 ? Math.min(hi - 1, lo) : 0;
    const iframe = frame.current?.querySelector("iframe")?.getBoundingClientRect();
    const dx = off(l, r) * (iframe?.width ?? 0), dy = off(t, b) * (iframe?.height ?? 0);
    if (!dx && !dy) return;
    revealUntil.current = 0;
    send("pick-scroll", { ...center, dx, dy });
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

  // Prepare the stream before the first pointer move. Mode changes have no reply.
  useEffect(() => {
    const iframe = frame.current?.querySelector("iframe");
    if (!picking || !iframe) return;
    postPickMode(iframe, true);
    return () => { if (iframe.isConnected) postPickMode(iframe, false); };
  }, [picking, run]);

  useEffect(() => {
    clearHover();
    setLatest(undefined);
    lastPoint.current = null;
    drag.current = null;
    area.current = null;
    touches.current.clear();
    setDrawn(null);
    if (picking) setNotice("");
    setLive("");
  }, [picking, sessionId, run]);
  // The touch choice stays until changed or Pick ends (§4.10).
  useEffect(() => { if (!picking) setTouchMode("element"); }, [picking]);
  // The text editor opened mid-drag: drop the rectangle, add nothing.
  useEffect(() => {
    if (!editing) {
      clearPendingAsk();
      return;
    }
    area.current = null;
    setDrawn(null);
  }, [editing]);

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
        if (reply.t === "offline" && [...requests.values()].some(r => picksSomething(r.t))) {
          setNotice("Preview disconnected before the pick arrived.");
        }
        if (reply.t === "offline") requests.clear();
        else requests.delete(hover.current);
        clearHover();
        if (reply.t === "ready" && page.current) {
          postPickMode(iframe, true);
          if (page.current === document.activeElement) send("pick-hover", center);
        }
        return;
      }
      const req = requests.get(reply?.request);
      if (!req) return;
      requests.delete(reply.request);
      if (req.t === "pick-locate") {
        locateDone();
        // Measured before a later scroll or reload: the trailing settle measures again.
        if (req.epoch === epochRef.current) {
          setMeasured({ epoch: req.epoch, boxes: reply.boxes ?? {} });
          revealArea(reply.boxes ?? {});
        }
        return;
      }
      if (req.t === "pick-hover") {
        if (editRequest.current === reply.request) {
          editRequest.current = 0;
          if (reply.cursor) {
            setCursor(reply.cursor);
            onEditRef.current?.(reply.cursor, page.current, reply.cursor.run_index);
          }
        }
        if (hover.current !== reply.request) return;
        hover.current = 0;
        setCursor(reply.cursor);
        noteScale(reply.cursor);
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
        setNotice(req.t === "pick-area" ? "Could not pick this Preview area." : "Could not pick this Preview element.");
        return;
      }
      if (req.done && currentSession() !== req.sessionId) return;
      if (!chatStore.getSnapshot().sessions.some(s => s.id === req.sessionId)) return;
      // An area pick keeps the rectangle that was drawn; anything else is an element pick.
      const isArea = req.t === "pick-area" && reply.kind === "area";
      const answer: PickReply = isArea ? { ...reply, area: req.area } : { ...reply, kind: undefined };
      try {
        const picked = togglePick(req.sessionId, project, run, answer, req.replace);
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
          // An area shows as its rectangle, never as its containing element's outline.
          if (!isArea) setCursor(reply.cursor);
        }
        if (picked?.area) setLive(`Pick ${picked.chip.number}, ${picked.chip.label!.split(", ")[1]}.`);
        if (picked) req.done?.();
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

  /** Where a pointer is, as fractions of the overlay, clamped to the visible page. */
  function at(x: number, y: number): Point {
    const r = page.current!.getBoundingClientRect();
    return { x: clamp((x - r.left) / (r.width || 1)), y: clamp((y - r.top) / (r.height || 1)) };
  }

  function startArea(e: PointerEvent<HTMLDivElement>) {
    area.current = null;
    if (editing || e.button !== 0 || !page.current) return;   // §4.9: no drawing while editing text
    area.current = { id: e.pointerId, x: e.clientX, y: e.clientY, drawing: false };
  }

  /** True while this pointer draws an area (so it neither hovers nor scrolls). */
  function moveArea(e: PointerEvent<HTMLDivElement>) {
    const a = area.current;
    if (!a || a.id !== e.pointerId || editing || !page.current) return false;
    if (!a.drawing) {
      if (Math.max(Math.abs(e.clientX - a.x), Math.abs(e.clientY - a.y)) < AREA_MIN_PX) return false;
      a.drawing = true;
      dragged.current = true;   // the click that ends this press never picks an element
      lastPoint.current = null;
      clearHover();
      try { page.current.setPointerCapture?.(e.pointerId); } catch { /* not capturable: still drawn */ }
    }
    const p = at(a.x, a.y), q = at(e.clientX, e.clientY);
    setDrawn([Math.min(p.x, q.x), Math.min(p.y, q.y), Math.max(p.x, q.x), Math.max(p.y, q.y)]);
    return true;
  }

  function endArea(e: PointerEvent<HTMLDivElement>, cancel = false) {
    const a = area.current;
    if (!a || a.id !== e.pointerId) return;
    area.current = null;
    setDrawn(null);
    if (!a.drawing || cancel || editing) return;
    const p = at(a.x, a.y), q = at(e.clientX, e.clientY);
    const x = Math.min(p.x, q.x), y = Math.min(p.y, q.y);
    send("pick-area", { x, y, w: Math.max(p.x, q.x) - x, h: Math.max(p.y, q.y) - y });
  }

  /** Esc during a drag: no area, picks unchanged. False when no area is being drawn. */
  function cancelArea() {
    if (!area.current?.drawing) return false;
    area.current = null;
    setDrawn(null);
    setNotice("");
    setLive("Area cancelled.");
    return true;
  }

  /** Only the latest Ask Engineer request for an open edit can change the draft. */
  function clearPendingAsk() {
    for (const [id, req] of pending.current) if (req.done) pending.current.delete(id);
  }

  /** Ask Engineer from a refused text edit: add this element ONCE to the draft's picks (an
   *  element already picked stays as it is), then `done`. */
  function addPick(c: PickCursor, done?: () => void) {
    clearPendingAsk();
    if (picksRef.current.some(p => !p.area && sameCursor(p.cursor, c))) {
      done?.();
      return;
    }
    send("pick", cursorTarget(c), undefined, done);
  }

  /** A double-click: forget its first click's pick (sent or already applied), then open the
   *  editor on the element under the pointer once the page names it. */
  function editAt(e: MouseEvent) {
    const g = gesture.current;
    gesture.current = null;
    if (g) {
      pending.current.delete(g.request);
      restorePicks(g.sessionId, g.before);
      setLatest(undefined);
      setLive("");
    }
    if (send("pick-hover", point(e))) editRequest.current = sequence.current;
  }

  function drop(p: DraftPick) {
    if (!sessionId) return;
    removePicks(sessionId, [p]);
    if (latest?.chip.id === p.chip.id) setLatest(undefined);
    setNotice("");
    setLive(`Pick ${p.chip.number} dropped.`);
  }

  /** The live size tag, in page CSS px when an element measurement gives the scale. */
  function areaSize([l, t, r, b]: Box) {
    const el = page.current?.getBoundingClientRect();
    const [sx, sy] = scale.current ?? [el?.width ?? 0, el?.height ?? 0];
    return `Area · ${Math.round((r - l) * sx)}×${Math.round((b - t) * sy)}`;
  }

  const last = latest && picks.find(p => p.chip.id === latest.chip.id);
  const hint = picking && (
    <div className="preview-picks__hint">
      {touch && (
        // A drag on touch scrolls: Area makes one finger draw instead (§4.10).
        <Tabs variant="segmented" active={touchMode} ariaLabel="Pick"
          onSelect={m => setTouchMode(m === "area" ? "area" : "element")}
          items={[{ id: "element", label: "Element" }, { id: "area", label: "Area" }]} />
      )}
      {touch ? last ? (
        <>
          <span>Picked: {last.chip.name}</span>
          {/* An area has no parent or child: draw again to change it. */}
          <Button size="sm" disabled={!!last.area || !last.cursor.path.length}
            onClick={() => send("pick", cursorTarget(last.cursor, "parent"), last)}>Parent</Button>
          <Button size="sm" disabled={!!last.area || !last.cursor.child}
            onClick={() => send("pick", cursorTarget(last.cursor, "child"), last)}>Child</Button>
          {onEdit && (
            <Button size="sm" disabled={!!last.area || editing}
              onClick={e => onEdit(last.cursor, e.currentTarget)}>Edit text</Button>
          )}
        </>
      ) : touchMode === "area" ? <span className="preview-picks__help">Drag to mark an area · Tap its number to drop · Done to stop</span>
        : <span className="preview-picks__help">Tap to pick · Tap a pick again to drop · Done to stop</span>
        // Short enough for a narrow pane: Tab, arrow and Enter help lives in the overlay's label.
        : <span className="preview-picks__help">{onEdit
          ? "Click to pick or drop · Drag for an area · Double-click or F2 to edit text · Esc to stop"
          : "Click to pick or drop · Drag for an area · Esc to stop"}</span>}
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

  function endDrag(e: PointerEvent<HTMLDivElement>, cancel = false) {
    touches.current.delete(e.pointerId);
    endArea(e, cancel);
    if (drag.current?.id === e.pointerId) drag.current = null;
  }

  const shown = measured.epoch === epoch ? measured.boxes : {};
  /** Where the outlined element is now (the editor anchors to it); undefined when unknown. */
  const boxOf = (c: PickCursor) => cursor && sameCursor(cursor, c) ? cursor.box : undefined;
  const overlay = (
    <>
      {picking && (
        <div ref={page} className="preview-picks__overlay" tabIndex={0} role="application"
          aria-label="Pick an element. Tab into the page, arrow keys move, Enter or Space picks, Escape stops."
          aria-keyshortcuts={onEdit ? "F2" : undefined}
          aria-description={onEdit ? "F2 edits the outlined element's text." : undefined}
          onFocus={() => { if (!cursor) send("pick-hover", center); }}
          onPointerDown={e => {
            if (e.pointerType !== "touch") {
              dragged.current = false;
              startArea(e);
              return;
            }
            touches.current.add(e.pointerId);
            if (touchMode === "area") {
              // One finger draws; a second finger turns the gesture into a scroll.
              if (touches.current.size === 1) {
                dragged.current = false;
                startArea(e);
                return;
              }
              if (area.current) {
                area.current = null;
                setDrawn(null);
              }
              dragged.current = true;
              drag.current = { id: e.pointerId, x: e.clientX, y: e.clientY, moved: false };
              return;
            }
            drag.current = { id: e.pointerId, x: e.clientX, y: e.clientY, moved: false };
            dragged.current = false;
          }}
          onPointerMove={e => {
            if (moveArea(e)) return;
            if (e.pointerType === "touch") {
              touchDrag(e);
              return;
            }
            lastPoint.current = point(e);
            // One outstanding hover and one latest point, even on a slow remote.
            if (hover.current) queuedPoint.current = point(e);
            else send("pick-hover", point(e));
          }}
          onPointerUp={e => endDrag(e)}
          onPointerCancel={e => endDrag(e, true)}
          onPointerLeave={e => {
            if (e.pointerType !== "touch") {
              lastPoint.current = null;
              clearHover();
            }
          }}
          onClick={e => {
            // A touch drag scrolls the page and an area drag picks an area: neither picks an element.
            if (dragged.current) {
              dragged.current = false;
              return;
            }
            // Page picking is suspended while the text editor is open (§4.9), and a
            // double-click's second click never picks.
            if (editing || e.detail >= 2) return;
            const sid = currentSession();
            gesture.current = onEdit && sid
              ? { sessionId: sid, before: useCodeViewer.getState().picks.get(sid) ?? [], request: sequence.current + 1 }
              : null;
            send("pick", point(e));
          }}
          onDoubleClick={e => {
            if (!onEdit || editing || dragged.current) return;
            e.preventDefault();
            editAt(e);
          }}
          onKeyDown={e => {
            if (editing) return;
            if (e.key === "F2" && onEdit) {
              e.preventDefault();
              if (cursor) onEdit(cursor, e.currentTarget);
            } else if (e.key === "Enter" || e.key === " ") {
              e.preventDefault();
              if (!e.repeat) send("pick", cursor ? cursorTarget(cursor) : center);
            } else if (arrows[e.key]) {
              e.preventDefault();
              send("pick-hover", cursor ? cursorTarget(cursor, arrows[e.key]) : center);
            }
          }}>
          {drawn && (
            <>
              <span className="preview-picks__outline" style={{
                left: percent(drawn[0]), top: percent(drawn[1]),
                width: percent(drawn[2] - drawn[0]), height: percent(drawn[3] - drawn[1]),
              }} />
              <span className="preview-picks__tag" aria-hidden style={{
                left: `clamp(0px, ${percent(drawn[0])}, 100% - 16rem)`,
                top: `clamp(0px, ${percent(drawn[1])} - 26px, 100% - 26px)`,
              }}>{areaSize(drawn)}</span>
            </>
          )}
          {cursor && !drawn && (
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
        const measuredBox = shown[p.chip.id];
        const box = measuredBox && p.area ? areaBox(p.area, measuredBox) : measuredBox;
        if (!box || box[2] <= 0 || box[3] <= 0 || box[0] >= 1 || box[1] >= 1) return null;
        if (p.area) {
          // The rectangle, clamped to the visible page, with a badge that drops it (§4.10).
          const [l, t, r, b] = box.map(clamp);
          return (
            <span key={p.chip.id}>
              <span className="preview-picks__area" aria-hidden style={{
                left: percent(l), top: percent(t), width: percent(r - l), height: percent(b - t),
              }} />
              <button type="button" tabIndex={-1} className="pl-prompt__chip-num preview-picks__badge preview-picks__badge--area"
                aria-label={`Drop pick ${p.chip.number}`} onClick={() => drop(p)}
                style={{ left: percent(l), top: percent(t) }}>{p.chip.number}</button>
            </span>
          );
        }
        return (
          <span key={p.chip.id} aria-hidden className="pl-prompt__chip-num preview-picks__badge"
            style={{ left: percent(clamp(box[0])), top: percent(clamp(box[1])) }}>{p.chip.number}</span>
        );
      })}
    </>
  );
  /** Scroll the page by `dy` console px (the text editor making room beside its text, §4.9). */
  const scrollBy = (dy: number) => scroll(center, 0, dy);
  return { frame, overlay, hint, notice, live, count: picks.length, moved, reveal, cancelArea, addPick, boxOf, scrollBy };
}
