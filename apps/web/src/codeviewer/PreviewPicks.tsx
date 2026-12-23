import { Button } from "@protolabsai/ui/primitives";
import { useEffect, useRef, useState, useSyncExternalStore, type MouseEvent } from "react";

import { chatStore } from "../chat/chat-store";
import { togglePick, useDraftPicks, type DraftPick, type PickCursor, type PickReply } from "../chat/pickAttachments";

type Target = { x: number; y: number } | { path: number[]; move?: string };
type Request = { t: "pick" | "pick-hover"; sessionId: string | null; replace?: DraftPick };
const arrows: Record<string, string> = {
  ArrowUp: "parent", ArrowDown: "child", ArrowLeft: "left", ArrowRight: "right",
};
const center = { x: 0.5, y: 0.5 };

function tag(cursor: PickCursor) {
  return [cursor.tag, cursor.component, cursor.size?.join("×")].filter(Boolean).join(" · ");
}

function point(event: MouseEvent) {
  const r = event.currentTarget.getBoundingClientRect();
  return { x: (event.clientX - r.left) / r.width, y: (event.clientY - r.top) / r.height };
}

const percent = (n: number) => `${n * 100}%`;
const currentSession = () => chatStore.getSnapshot().currentSessionId;

export function usePreviewPicks(project: string, run: string, picking: boolean, phone: boolean) {
  const sessionId = useSyncExternalStore(chatStore.subscribe, currentSession);
  const picks = useDraftPicks(sessionId);
  const frame = useRef<HTMLDivElement>(null);
  const [cursor, setCursor] = useState<PickCursor>();
  const [latest, setLatest] = useState<DraftPick>();
  const [notice, setNotice] = useState("");
  const [coarse, setCoarse] = useState(false);
  const touch = phone || coarse;
  const pending = useRef(new Map<number, Request>());
  const sequence = useRef(0);
  const hover = useRef(0);
  const page = useRef<HTMLDivElement>(null);
  const queuedPoint = useRef<Target | null>(null);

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

  function send(t: Request["t"], target: Target, replace?: DraftPick) {
    const iframe = frame.current?.querySelector("iframe");
    if (!iframe?.contentWindow) {
      if (t === "pick") setNotice("Preview is still opening.");
      return;
    }
    const request = ++sequence.current;
    if (t === "pick-hover") hover.current = request;
    else {
      clearHover();
      setNotice("");
    }
    const id = currentSession() ?? (t === "pick" ? chatStore.createSession().id : null);
    pending.current.set(request, { t, sessionId: id, replace });
    iframe.contentWindow.postMessage({ type: "preview-pick", t, request, ...target }, new URL(iframe.src).origin);
  }

  useEffect(() => {
    clearHover();
    setLatest(undefined);
    if (picking) setNotice("");
  }, [picking, sessionId, run]);

  useEffect(() => {
    const requests = pending.current;
    function receive(event: MessageEvent) {
      const iframe = frame.current?.querySelector("iframe");
      if (!iframe || event.source !== iframe.contentWindow || event.origin !== new URL(iframe.src).origin
          || event.data?.type !== "preview-pick-reply") return;
      const reply: PickReply & { request: number; t: string } = event.data.reply;
      if (reply?.t === "offline" || reply?.t === "ready") {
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
      if (reply.reloaded) setNotice("Preview reloaded to find the current line.");
      if (reply.t !== "pick" || !req.sessionId) {
        setNotice("Could not pick this Preview element.");
        return;
      }
      if (!chatStore.getSnapshot().sessions.some(s => s.id === req.sessionId)) return;
      try {
        const picked = togglePick(req.sessionId, project, run, reply, req.replace);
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

  const last = latest && picks.includes(latest) ? latest : undefined;
  const hint = picking && (
    <div className="preview-picks__hint">
      {touch ? last ? (
        <>
          <span>Picked: {last.chip.name}</span>
          <Button size="sm" disabled={!last.cursor.path.length}
            onClick={() => send("pick", { path: last.cursor.path, move: "parent" }, last)}>Parent</Button>
          <Button size="sm" disabled={!last.cursor.child}
            onClick={() => send("pick", { path: last.cursor.path, move: "child" }, last)}>Child</Button>
        </>
      ) : "Tap to pick · Tap a pick again to drop · Done to stop"
        : "Click to pick or drop · Tab into page · Arrows to move · Enter to pick · Esc to stop"}
    </div>
  );

  const overlay = (
    <>
      {picking && (
        <div ref={page} className="preview-picks__overlay" tabIndex={0} role="application"
          aria-label="Pick an element. Arrow keys move, Enter or Space picks, Escape stops."
          onFocus={() => { if (!cursor) send("pick-hover", center); }}
          onPointerMove={e => {
            if (e.pointerType === "touch") return;
            // One outstanding hover and one latest point, even on a slow remote.
            if (hover.current) queuedPoint.current = point(e);
            else send("pick-hover", point(e));
          }}
          onPointerLeave={e => { if (e.pointerType !== "touch") clearHover(); }}
          onClick={e => send("pick", point(e))}
          onKeyDown={e => {
            if (e.key === "Enter" || e.key === " ") {
              e.preventDefault();
              if (!e.repeat) send("pick", cursor ? { path: cursor.path } : center);
            } else if (arrows[e.key]) {
              e.preventDefault();
              send("pick-hover", cursor ? { path: cursor.path, move: arrows[e.key] } : center);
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
      {picks.filter(p => p.run === run).map(p => (
        <span key={p.chip.id} aria-hidden className="pl-prompt__chip-num preview-picks__badge"
          style={{ left: percent(p.cursor.box[0]), top: percent(p.cursor.box[1]) }}>{p.chip.number}</span>
      ))}
    </>
  );
  return { frame, overlay, hint, notice, count: picks.length };
}
