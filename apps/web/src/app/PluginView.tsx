import { Spinner } from "@protolabsai/ui/data";
import { Button } from "@protolabsai/ui/primitives";
import { AlertTriangle, SlidersHorizontal } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { flushSync } from "react-dom";

import { apiUrl, authToken } from "../lib/api";
import { withViewQuery } from "../lib/viewDeepLink";
import { PLUGIN_FRAME_ALLOW, postInit, scheduleInitReposts, usePluginFrameThemeSync } from "./pluginFrameHandshake";
import { viewPathsAreSameOrigin } from "./pluginViewPath";
import { registerContextMenu } from "../contextMenu/registry";
import { useContextMenuStore } from "../contextMenu/store";
import type { MenuEntry } from "../contextMenu/types";
import { onTopic, replaySince } from "../lib/events";
import { registerKeybinding } from "../ext/keybindingRegistry";
import { isEditableTarget } from "../keybindings/combo";
import { runForwardedCombo } from "../keybindings/useKeybindings";
import { createPluginEventRelay, parseSubscribe } from "../lib/pluginEventRelay";
import { takeNavigateCatchUp, trackPluginViewMount, type PluginViewMountTracker } from "../lib/pluginNavigateCatchUp";
import { onPluginViewMessage, requeuePluginViewContext, takePluginViewMessages } from "../lib/pluginViewInbox";
import {
  codeOpenNotice,
  defaultRouteDeps,
  parsePluginCodeOpen,
  routePluginCodeOpen,
  useOptionalToast,
} from "../codeviewer/fromPlugin";
import {
  parsePluginMenuOpen,
  parsePluginMenuRegistration,
  type PluginMenuEntry,
  type PluginMenuOpen,
} from "../lib/pluginContextMenu";
import { pluginViewIcon } from "../lib/pluginIcon";
import { createPluginChatComposer, defaultComposeDeps } from "./pluginChatCompose";
import { applyNavIntent } from "./palette/nav";
import { parseForwardedKey, parsePluginKeybindings } from "../lib/pluginKeybindings";
import { RestartNow } from "../settings/RestartNow";
import { parsePluginRunOpen } from "../runs/fromPlugin";
import { openRunInspector } from "../runs/store";
import { useUI } from "../state/uiStore";
import { Tabs } from "@protolabsai/ui/navigation";
import type { PluginView as PluginViewType } from "../lib/types";

// The owning plugin's id — the namespace every page-declared thing is forced into: the
// topics it publishes (ADR 0039's no-cross-dependency clause), the chords it declares
// (#1457), and its context-menu item ids (#3030).
//
// The surface key App stamps on (`plugin:<id>:<viewId>`) is authoritative; the path is the
// fallback for a raw manifest-shaped view that never passed through App's mapping. A view
// PAGE serves from the public namespace — `/plugins/<id>/view` (ADR 0026); `/api/plugins/
// <id>/…` is the plugin's GATED DATA router — so the path form accepts both. Matching only
// the /api form (as this did before #3030) resolved to "" for every real view, which
// silently refused the whole keybinding batch and published page topics UNNAMESPACED.
export function pluginIdFromView(view: Pick<PluginViewType, "key" | "path">): string {
  const fromKey = view.key?.match(/^plugin:([^:]+):/)?.[1];
  if (fromKey) return fromKey;
  return view.path?.match(/\/(?:api\/)?plugins\/([^/]+)\b/)?.[1] ?? "";
}

// The context-menu type a plugin view's in-frame menu resolves under (#3030). ADR 0036
// keys menus by type, so giving each plugin its own — rather than letting pages register
// into `rail-surface` & co. — is what keeps one view's items out of every other menu.
export function pluginMenuType(pluginId: string): string {
  return `plugin-view:${pluginId}`;
}

// An agent can open a view while the operator is still typing in the console.
export function shouldFocusPluginFrame(activeElement: Element | null, embedded: boolean): boolean {
  return !embedded && !isEditableTarget(activeElement);
}

// Force a page-published topic into its own plugin's namespace (ADR 0039's
// no-cross-dependency clause), matching Python `registry.emit` (registry.py): prefix the
// plugin id ONLY when it's missing. A topic already equal to the id, or already under
// `<id>.`, is left alone — so `cadview.view.status` stays `cadview.view.status` rather than
// losing its first segment to become `cadview.status`. Any other topic (including one
// namespaced to a DIFFERENT plugin, e.g. `other.x`) is prefixed, so a page can still only
// ever publish under its own id (`other.x` → `cadview.other.x`, never `other.*`). With no
// pluginId there's no namespace to force into, so the topic is passed through unchanged.
export function namespacePublishTopic(pluginId: string, topic: string): string {
  if (!pluginId) return topic;
  if (topic === pluginId || topic.startsWith(`${pluginId}.`)) return topic;
  return `${pluginId}.${topic}`;
}

// Pure per-view state: 100 ms last-value-wins windows, burst 20, refill 10/s.
// Bound pending distinct topics to 256; count coalesced and over-limit events.
export function createPublishThrottle() {
  const pending = new Map<string, unknown>();
  let tokens = 20;
  let last: number | undefined;
  let due: number | undefined;
  let dropped = 0;
  return {
    push(topic: string, data: unknown, now: number) {
      if (pending.has(topic)) dropped++;
      else if (pending.size >= 256) { dropped++; return; }
      pending.set(topic, data);
      due ??= now + 100;
    },
    drain(now: number) {
      tokens = Math.min(20, tokens + Math.max(0, now - (last ?? now)) / 100);
      last = now;
      const events: Array<{ topic: string; data: unknown }> = [];
      if (due !== undefined && now >= due) {
        for (const [topic, data] of pending) {
          if (tokens >= 1) { tokens--; events.push({ topic, data }); }
          else dropped++;
        }
        pending.clear();
        due = undefined;
      }
      const drops = dropped;
      dropped = 0;
      return { events, drops };
    },
  };
}

// The console theme snapshot + its derived --pl-* var list now live in the shared
// handshake module (pluginFrameHandshake.ts), where the other iframe hosts reuse them.
// Re-exported here so existing importers (App, Launcher, the token-set tests) keep their
// `./PluginView` import paths.
export { consoleTheme, PL_TOKEN_VARS } from "./pluginFrameHandshake";

// Host for a plugin-contributed console surface (ADR 0026): a same-origin iframe
// of the page the plugin serves, with optional view-tabs, a loading overlay, a
// failure fallback, and a post-load handshake that hands the page the operator
// bearer + theme tokens via postMessage (never a token in the URL).
// Mount with `key={view key}` so switching views resets state. ``embedded`` is for a
// host-owned container such as the per-plugin Configure dialog: it keeps the same iframe
// isolation/bridge but does not let the page opt into App's rail background-mount policy
// or offer the redundant Configure context-menu action from inside Configure itself.
/** The view frame — or, for a view whose path leaves the agent's own server, a refusal.
 *  The check sits in front of the whole component so no hook of it (the probe, the frame,
 *  the token handshake) ever runs for such a path. */
export function PluginView(props: Parameters<typeof PluginViewFrame>[0]) {
  if (!viewPathsAreSameOrigin(props.view)) {
    return (
      <div className="plugin-view-body">
        <div className="plugin-view-state" role="alert">
          This view isn’t shown: it points outside this agent’s own server.
        </div>
      </div>
    );
  }
  return <PluginViewFrame {...props} />;
}

function PluginViewFrame({
  view,
  embedded = false,
  onRestartPending,
  onEscape,
}: {
  view: PluginViewType;
  embedded?: boolean;
  /** An embedded host can handle the frame's Escape locally before global shortcuts. */
  onEscape?: () => void;
  // A Configure page (embedded settings tab) can post
  // `protoagent:settings:restart-pending {keys:[labels]}` to fold its restart-only changes
  // into the settings pane's one banner (settings-ux C2, #4489). Validated with the same
  // source+origin checks as every other page→host message below.
  onRestartPending?: (labels: string[]) => void;
}) {
  const tabs = view.tabs ?? [];
  // Feedback for a `protoagent:code:open` that had nowhere to go (no pane, no editor). Held in a
  // ref so the message effect below reads the current one without re-subscribing.
  const toast = useOptionalToast();
  const toastRef = useRef(toast);
  toastRef.current = toast;
  // Held in a ref (like toastRef) so the message effect reads the current callback without
  // re-subscribing the window listener each render.
  const onRestartPendingRef = useRef(onRestartPending);
  onRestartPendingRef.current = onRestartPending;
  const onEscapeRef = useRef(onEscape);
  onEscapeRef.current = onEscape;
  const [activeTab, setActiveTab] = useState(tabs[0]?.id ?? "");
  const src = useMemo(() => {
    const t = tabs.find((x) => x.id === activeTab);
    return withViewQuery(t?.path ?? view.path, view.deepLinkQuery);
  }, [tabs, activeTab, view.path, view.deepLinkQuery]);

  const [loaded, setLoaded] = useState(false);
  // null = no error; a string = an actionable failure message to show in the panel.
  const [error, setError] = useState<string | null>(null);
  // Probed and reachable (HTTP ok) — only then do we mount the iframe. Until the probe
  // resolves we show the loading state; this keeps a 404 from ever rendering the server's
  // bare {"detail":"Not Found"} body as the "view".
  const [reachable, setReachable] = useState(false);
  const [probeAttempt, setProbeAttempt] = useState(0);
  const [restartRequest, setRestartRequest] = useState(0);
  const restartLabels = useRef<string[]>([]);
  useEffect(() => {
    const clear = () => { restartLabels.current = []; setRestartRequest(0); };
    clear();
    window.addEventListener("protoagent:settings-restarted", clear);
    return () => window.removeEventListener("protoagent:settings-restarted", clear);
  }, [src]);
  const frameRef = useRef<HTMLIFrameElement | null>(null);
  // Pending init re-post timers (see handleLoad) — cleared on unmount / src change.
  const initTimers = useRef<number[]>([]);
  // Unregister fns for chords this view declared (#1457). Held in a ref so the message
  // handler can replace the set in place, and dropped on teardown — a keybinding that
  // outlived its iframe would post into a dead window.
  const pluginBindings = useRef<Array<() => void>>([]);
  // The item set the page declared with `protoagent:contextmenu:register` (#3030) — the
  // default a bare `:open` uses. Held in a ref so a re-register swaps it without a
  // re-render, and so the open path reads the CURRENT set rather than a captured one.
  const pluginMenuItems = useRef<PluginMenuEntry[]>([]);
  // Disarms the open menu's "focus went back into the frame" watcher (see openPluginMenu).
  const menuDismiss = useRef<(() => void) | null>(null);
  // Has the frame navigated to the plugin page? Gates the posts below: a mounted-but-not-yet
  // -navigated iframe is still on about:blank, which INHERITS the console's origin — under the
  // desktop app that's `tauri://localhost`, so a post targeted at the sidecar origin is refused
  // outright: "Unable to post message to http://127.0.0.1:7870. Recipient has origin
  // tauri://localhost." The frame had no listener yet either way, so the post was always a
  // no-op; gate it and drop the noise.
  //
  // Written at the LIFECYCLE EDGES, never mirrored off the `loaded` state during render. Two
  // things prove navigation, and BOTH are needed: the iframe's own load event, and any message
  // FROM the frame. The page's script runs (and posts its first `subscribe`) BEFORE the parent
  // sees `load` — so gating the `since` replay on load alone dropped it and broke reopen
  // catch-up (#1640). A message can only come from the navigated page; about:blank has no
  // script. Reset when the frame is re-pointed.
  const navigatedRef = useRef(false);
  // Has the page said it's LISTENING (`protoagent:ready`, posted by the DS plugin-kit)? Gates
  // host → page deliveries (lib/pluginViewInbox.ts, #3617): a message posted before the page
  // registered its listener is simply lost, so queued ones wait for this. Reset per page load.
  const pageReadyRef = useRef(false);
  useEffect(() => {
    pageReadyRef.current = false;
  }, [src]);
  const pluginId = useMemo(() => pluginIdFromView(view), [view.key, view.path]);
  const publishThrottle = useMemo(() => createPublishThrottle(), [pluginId, src]);
  useEffect(() => {
    let stopped = false;
    let busy = false;
    let token = "";
    let renewAt = 0;
    const headers = () => ({
      "Content-Type": "application/json",
      ...(authToken() ? { Authorization: `Bearer ${authToken()}` } : {}),
    });
    const timer = window.setInterval(async () => {
      if (busy) return;
      const { events, drops } = publishThrottle.drain(performance.now());
      if (drops) console.debug(`[plugin publish] dropped ${drops} events (${pluginId})`);
      if (!events.length) return;
      busy = true;
      try {
        if (pluginId && (!token || performance.now() >= renewAt)) {
          const response = await fetch(apiUrl("/api/events/publish-token"), {
            method: "POST", headers: headers(), body: JSON.stringify({ plugin_id: pluginId }),
          });
          if (!response.ok) throw new Error("publish token unavailable");
          token = (await response.json()).token;
          if (!token) throw new Error("publish token missing");
          renewAt = performance.now() + 12 * 60 * 60 * 1000;
        }
        if (stopped) return;
        await Promise.all(events.map((event) => fetch(apiUrl("/api/events/publish"), {
          method: "POST",
          headers: { ...headers(), ...(token ? { "X-Plugin-View-Token": token } : {}) },
          body: JSON.stringify(event),
        }).then((response) => {
          if (response.status === 403) token = ""; // restart/expiry: mint again on the next batch
          if (!response.ok) console.debug(`[plugin publish] dropped 1 event (HTTP ${response.status})`);
        }).catch(() => {
          // Account for each failed POST and keep the batch busy until all settle.
          console.debug("[plugin publish] dropped 1 event (transport unavailable)");
        })));
      } catch {
        console.debug(`[plugin publish] dropped ${events.length} events (transport unavailable)`);
      } finally {
        busy = false;
      }
    }, 100);
    return () => { stopped = true; window.clearInterval(timer); };
  }, [publishThrottle, pluginId]);
  // A rail/background view and its Configure page can be mounted simultaneously.
  // Keep the established plugin-wide ids for rail views, but give embedded pages a
  // stable tab-local namespace so registering `refresh` in Configure cannot replace
  // (and then delete on dialog close) the still-mounted rail view's `refresh` binding.
  const bindingPluginId = embedded && pluginId && view.id ? `${pluginId}.settings.${view.id}` : pluginId;
  // Background delivery (#1640): a `background: true` subscribe from the page asks App
  // to keep this view mounted (hidden) when another surface is active. Store-reported;
  // App owns the mount policy.
  const setPluginBackground = useUI((s) => s.setPluginBackground);

  // Open the console's context menu (ADR 0036) for a right-click the PAGE reported (#3030).
  //
  // The page owns the event — a right-click inside the frame never bubbles to the host, and
  // under the desktop app the frame is cross-origin, so the host can't listen on its document
  // either. So the page calls preventDefault() and posts `:open` with the cursor in its own
  // viewport; we translate through the iframe's rect and open the menu there, clamped INTO
  // the frame (a plugin doesn't get to place a console menu over the console's chrome).
  const openPluginMenu = (req: PluginMenuOpen) => {
    const frame = frameRef.current;
    if (!frame || !pluginId) return;
    const rect = frame.getBoundingClientRect();
    // A view kept mounted for background delivery (#1640) is `display: none`'d by App, so
    // its frame measures 0×0. Opening its menu would drop it in the console's top-left,
    // over whatever surface IS showing — an off-screen page doesn't get to pop menus.
    if (!rect.width || !rect.height) return;
    // Items for THIS menu if the page sent some, else whatever it registered earlier.
    const specs = req.entries ?? pluginMenuItems.current;
    const origin = (() => {
      try {
        return new URL(apiUrl(src), window.location.href).origin;
      } catch {
        return window.location.origin;
      }
    })();
    const entries: MenuEntry[] = specs.map((spec) =>
      "divider" in spec
        ? { id: spec.id, divider: true }
        : {
            id: spec.id,
            label: spec.label,
            // A NAME, resolved against the console's own icon set — no plugin markup.
            icon: spec.icon ? pluginViewIcon(spec.icon, 14) : undefined,
            danger: spec.danger,
            disabled: spec.disabled,
            run: (_ctx, helpers) => {
              helpers.close();
              try {
                // Fire back with the id the PAGE knows, not our namespaced one.
                frameRef.current?.contentWindow?.postMessage(
                  { type: "protoagent:contextmenu:action", itemId: spec.pluginLocalId },
                  origin,
                );
              } catch {
                /* cross-origin / detached — best effort */
              }
            },
          },
    );
    // The plugin's own affordances, then the console's. Configure… is the same action the
    // rail icon's menu offers (ADR 0036 D6) — a view that suppressed the browser menu should
    // never leave the operator with an EMPTY menu, so this is appended even for an empty set.
    if (entries.length) entries.push({ id: "plugin-view-div", divider: true });
    if (!embedded) {
      entries.push({
        id: "plugin-view-configure",
        label: "Configure…",
        icon: <SlidersHorizontal size={14} />,
        // The view's label stands in for the plugin's display name — App resolves the real
        // one from runtime status for the rail menu, which isn't worth a query from here.
        run: () => useUI.getState().openPluginConfig(pluginId, view.label),
      });
    }
    // Configure embeds intentionally omit the recursive Configure action. If the
    // page did not contribute any of its own items either, do not open empty host
    // chrome over the iframe.
    if (!entries.length) return;

    useContextMenuStore.getState().openMenu(
      pluginMenuType(pluginId),
      rect.left + Math.min(Math.max(req.x, 0), rect.width),
      rect.top + Math.min(Math.max(req.y, 0), rect.height),
      { entries },
    );

    // A click back inside the frame is invisible to the host's dismiss listener (it's another
    // document), so the menu would hang there until Escape. Focus moving into the frame DOES
    // blur the host window — close on that. Armed a tick late so the menu taking focus on
    // open doesn't immediately trip it.
    menuDismiss.current?.();
    const onBlur = () => {
      useContextMenuStore.getState().close();
      disarm();
    };
    const disarm = () => {
      window.removeEventListener("blur", onBlur);
      menuDismiss.current = null;
    };
    const armed = window.setTimeout(() => window.addEventListener("blur", onBlur), 0);
    menuDismiss.current = () => {
      clearTimeout(armed);
      disarm();
    };
  };

  // This view's menu type exists only while the view is mounted. `items` reads the entries
  // off the ctx the open passes, so the resolved menu is always the one built for THAT
  // right-click — including the frame-specific `run` closures that post the action back.
  useEffect(() => {
    if (!pluginId) return;
    return registerContextMenu({
      type: pluginMenuType(pluginId),
      items: (ctx: { entries?: MenuEntry[] } | undefined) => ctx?.entries ?? [],
    });
  }, [pluginId]);

  // Probe the view URL before mounting the iframe. A same-origin HTTP error (a 404 from an
  // unmounted /api/plugins/<id>/<view>, FastAPI's {"detail":"Not Found"}) fires the iframe's
  // onLoad — NOT onError — so trusting onLoad would render the raw 404 as a blank panel. We
  // must read res.status. On !ok we phrase the cause from the owning plugin's load state:
  //   • plugin reported an error (missing env / deps not installed) → surface it verbatim
  //   • enabled but not loaded → the view route isn't serving yet (mount race / restart)
  //   • otherwise → the HTTP status. One retry covers a sub-second race with a hot-mount reload.
  useEffect(() => {
    let cancelled = false;
    let retryTimer: number | undefined;
    navigatedRef.current = false; // re-pointed frame: back to about:blank until it navigates
    setLoaded(false);
    setError(null);
    setReachable(false);

    function describeFailure(status: number | null): string {
      if (view.pluginError) return view.pluginError;
      if (view.pluginLoaded === false)
        return `The plugin view at ${src} isn’t mounted yet. If you just enabled it, give it a moment — or restart the server to finish enabling.`;
      if (status != null) return `The plugin page at ${src} returned HTTP ${status}.`;
      return `The plugin page at ${src} didn’t respond.`;
    }

    async function probe(attempt: number): Promise<void> {
      try {
        const res = await fetch(apiUrl(src), {
          headers: { ...(authToken() ? { Authorization: `Bearer ${authToken()}` } : {}) },
        });
        if (cancelled) return;
        if (res.ok) {
          setReachable(true);
          return;
        }
        // Retry once on a server-side miss — covers the brief window where the rail
        // renders the view before the hot-mount include_router commits (#822 reload race).
        if (attempt === 0 && (res.status === 404 || res.status >= 500)) {
          retryTimer = window.setTimeout(() => void probe(1), 600);
          return;
        }
        setError(describeFailure(res.status));
      } catch {
        if (cancelled) return;
        // True network/CORS failure (connection refused, blocked) — no status to read.
        if (attempt === 0) {
          retryTimer = window.setTimeout(() => void probe(1), 600);
          return;
        }
        setError(describeFailure(null));
      }
    }

    void probe(0);
    return () => {
      cancelled = true;
      if (retryTimer !== undefined) window.clearTimeout(retryTimer);
    };
  }, [src, view.pluginLoaded, view.pluginError, probeAttempt]);

  // "Is this view open?" for the `ui.navigate` handler (#4283): a navigate to a mounted view
  // leaves it alone, one to an unmounted view arms the catch-up above. Live views only, since
  // the Configure dialog's embedded copy isn't the surface a navigate opens.
  // Keyed on `src` too: a re-pointed frame is a new page that hasn't subscribed yet.
  const mountTracker = useRef<PluginViewMountTracker | null>(null);
  useEffect(() => {
    if (embedded || !view.key) return;
    const tracker = trackPluginViewMount(view.key);
    mountTracker.current = tracker;
    return () => {
      tracker.release();
      if (mountTracker.current === tracker) mountTracker.current = null;
    };
  }, [embedded, view.key, src]);

  // Event-bus relay across the sandbox (ADR 0039, extended #1640). The page subscribes via
  // `protoagent:subscribe {patterns, since?, background?}`; the host forwards matching bus
  // events in (`protoagent:event {topic, data, seq}`) and accepts `protoagent:publish
  // {topic,data}` back, forcing the topic into this plugin's namespace before POSTing.
  // `since` triggers an immediate replay of retained ring-buffer events newer than that seq
  // (the console's client-side mirror — lib/events.ts), so a freshly (re)mounted page can
  // catch up on what it missed instead of polling; `seq` on every relayed frame is the
  // page's high-water mark for its next `since`. Normally only the *visible* plugin's
  // iframe is mounted, so the relay is scoped to it; `background: true` asks App (via the
  // ui store) to keep this view mounted-but-hidden so delivery continues off-screen.
  useEffect(() => {
    const origin = (() => {
      try {
        return new URL(apiUrl(src), window.location.href).origin;
      } catch {
        return window.location.origin;
      }
    })();
    // Pattern matching + since-replay + seq dedupe live in the pure relay
    // (lib/pluginEventRelay.ts) — this effect only wires postMessage to it.
    const relay = createPluginEventRelay({
      post: (frame) => {
        if (!navigatedRef.current) return; // pre-navigation frame — see navigatedRef
        frameRef.current?.contentWindow?.postMessage({ type: "protoagent:event", ...frame }, origin);
      },
      replaySince,
    });

    // Host → page deliveries queued for this view (#3617) — posted only once the page is
    // listening, targeted at the plugin page's origin like every other host post.
    const flushInbox = () => {
      if (embedded || !view.key || !pageReadyRef.current) return;
      const win = frameRef.current?.contentWindow;
      if (!win) return;
      for (const msg of takePluginViewMessages(view.key)) {
        try {
          win.postMessage(msg, origin);
        } catch {
          /* detached — best effort */
        }
      }
    };
    const offInbox = onPluginViewMessage((key) => {
      if (key === view.key) flushInbox();
    });

    // `protoagent:chat:compose` — DRAFT a chat message for the operator to review and send
    // (never a send; see pluginChatCompose.ts). One composer per bridge lifetime, so its
    // throttle is per view. Provenance rides the toast: the view's label and plugin id.
    const composeLabel = view.label && pluginId ? `${view.label} (${pluginId})` : view.label || pluginId || "A plugin view";
    const composeToChat = createPluginChatComposer(
      composeLabel,
      defaultComposeDeps(applyNavIntent, (t) => toastRef.current?.(t)),
    );

    const onWindowMessage = (e: MessageEvent) => {
      // Only trust messages from THIS iframe's window.
      if (!frameRef.current || e.source !== frameRef.current.contentWindow) return;
      // The frame may navigate after mount while retaining the same contentWindow.
      // Source-only validation would then let an unrelated origin publish events,
      // register shortcuts, or open host context menus through the old bridge.
      if (e.origin !== origin) return;
      // It spoke, so it's the navigated plugin page — not the about:blank placeholder. This
      // is what unblocks the `since` replay below: the page's first `subscribe` beats the
      // parent's load event, and the replay posts back inside this very handler.
      navigatedRef.current = true;
      const m = e.data || {};
      if (m.type === "protoagent:ready") {
        // The kit announced it's now listening. It registers its `message` handler
        // asynchronously (dynamic import of the plugin-kit), so the load-time init post
        // can race ahead of it and be dropped — leaving the view on the kit's default
        // theme until a manual switch. Re-send the bearer + theme now that we know it's
        // listening, so it themes immediately. (Older kits don't ping; handleLoad's
        // retry covers those.)
        if (frameRef.current?.contentWindow) postInit(frameRef.current.contentWindow, src);
        pageReadyRef.current = true;
        // A fresh page load has none of the view's sticky context (#4076) — queue it again.
        if (!embedded && view.key) requeuePluginViewContext(view.key);
        flushInbox();
      } else if (m.type === "protoagent:subscribe") {
        const req = parseSubscribe(m);
        if (!req) return;
        // Hidden-delivery opt-in/out (#1640) — only an explicit boolean toggles it, so
        // pre-#1640 subscribes (no `background` field) never touch the mount policy.
        if (!embedded && req.background !== undefined && view.key) {
          setPluginBackground(view.key, req.background);
        }
        // A `ui.navigate` that MOUNTED this view (it wasn't open) armed a catch-up (#4283):
        // answer the page's first subscribe as if it had asked for `since`, so what the
        // navigating tool published just before the navigate still reaches it. A page that
        // names its own `since` stays authoritative; the armed one is consumed either way.
        const catchUp = !embedded && view.key ? takeNavigateCatchUp(view.key) : null;
        relay.subscribe(req.since === undefined && catchUp !== null ? { ...req, since: catchUp } : req);
        mountTracker.current?.markSubscribed();
      } else if (m.type === "protoagent:keybindings") {
        // The page declares chords it wants (#1457). Ids are namespaced in the parser —
        // a view can't register or replace a core binding, or collide with another
        // plugin. The chord it names is a DEFAULT: the operator's override wins through
        // the same Settings ▸ Keyboard path as everything else.
        const specs = parsePluginKeybindings(m, bindingPluginId);
        if (!specs) return;
        // Re-registering REPLACES the previous set, so a view that drops a chord doesn't
        // leave a ghost binding firing into a page that forgot about it.
        pluginBindings.current.forEach((off) => off());
        pluginBindings.current = specs.map((spec) =>
          registerKeybinding({
            id: spec.id,
            label: spec.label,
            group: spec.group,
            defaultKeys: spec.defaultKeys,
            run: () => {
              // Fire back with the id the PAGE knows, not our namespaced one.
              frameRef.current?.contentWindow?.postMessage(
                { type: "protoagent:keybinding", id: spec.pluginLocalId },
                origin,
              );
            },
          }),
        );
      } else if (m.type === "protoagent:contextmenu:register") {
        // The page declares a DEFAULT item set (#3030). Ids are namespaced in the parser —
        // a view can't register over a core menu item or collide with another plugin. Like
        // the keybinding bridge, re-registering REPLACES the previous set (`items: []`
        // clears it), so a dropped item doesn't linger as a ghost entry.
        const entries = parsePluginMenuRegistration(m, pluginId);
        if (entries) pluginMenuItems.current = entries;
      } else if (m.type === "protoagent:contextmenu:open") {
        // "The operator right-clicked here" — the only way the host learns about a
        // right-click inside the frame. Items may ride along (a menu for whatever is under
        // the cursor) or be omitted to use the registered set.
        const req = parsePluginMenuOpen(m, pluginId);
        if (req) openPluginMenu(req);
      } else if (m.type === "protoagent:keydown") {
        // A chord the page didn't handle. Without this, every host shortcut was dead
        // while a plugin view had focus — the iframe is a separate document, so its
        // keydowns never reach the host listener at all.
        const key = parseForwardedKey(m);
        if (key?.combo === "escape" && onEscapeRef.current) onEscapeRef.current();
        else if (key) runForwardedCombo(key.combo, key.editable);
      } else if (m.type === "protoagent:code:open") {
        // "Show this code" (the Artifact panel's code-linked diagrams). Trusted as far as the
        // checks above take it — THIS plugin iframe at its own origin; a nested sandboxed frame
        // posting to the top can't pass them. The pane's fenced routes refuse anything the fs
        // fence or the secret deny list would.
        const target = parsePluginCodeOpen(m);
        if (!target) return;
        const deps = defaultRouteDeps();
        void routePluginCodeOpen(target, deps).then((outcome) => {
          const toast = toastRef.current;
          const notice = codeOpenNotice(target, outcome, deps);
          if (toast && notice) toast({ tone: "info", ...notice });
        });
      } else if (m.type === "protoagent:run:open") {
        // "Show the operator this run" (the org chart's View run, #4726): open the run
        // inspector drawer. Read-only, operator-dismissable; the id is shape-checked.
        const runId = parsePluginRunOpen(m);
        if (runId) openRunInspector(runId);
      } else if (m.type === "protoagent:chat:compose") {
        // "Ask the agent about this" — prefill the visible chat composer and focus it; the
        // operator sends. Same trust as above (this iframe, its own origin); bounded, plain
        // text, always the chat on screen, never auto-sent.
        composeToChat(m);
      } else if (m.type === "protoagent:publish") {
        // The no-build kit sends `name`; retain `topic` for existing wire clients.
        let publishTopic = typeof m.topic === "string" ? m.topic : m.name;
        if (typeof publishTopic !== "string") return;
        // Kit 0.71 qualifies names with `<id>:`; the host bus uses `<id>.`.
        if (typeof m.topic !== "string" && publishTopic.startsWith(`${pluginId}:`)) {
          publishTopic = `${pluginId}.${publishTopic.slice(pluginId.length + 1)}`;
        }
        // Force the plugin's namespace — a page can only publish under its own id. Prefix
        // only when missing (like `registry.emit`): a topic already under `<id>.` keeps all
        // its segments, so `view.status` from `cadview` lands on the bus as
        // `cadview.view.status`, not `cadview.status`.
        const topic = namespacePublishTopic(pluginId, publishTopic);
        publishThrottle.push(topic, m.data || {}, performance.now());
      } else if (m.type === "protoagent:restart-request") {
        setRestartRequest((value) => value + 1);
      } else if (m.type === "protoagent:settings:restart-pending") {
        // "These changes of mine need a restart" — a Configure page folding restart-only
        // settings into the settings pane's one banner (settings-ux C2, #4489). Trusted as
        // far as the source + origin checks above take it (this plugin iframe at its own
        // origin). `keys` carries operator-facing labels; drop blanks and non-strings.
        const labels = Array.isArray(m.keys)
          ? m.keys.filter((k: unknown): k is string => typeof k === "string" && k.trim() !== "")
          : [];
        if (labels.length) {
          restartLabels.current = [...new Set([...restartLabels.current, ...labels])];
          onRestartPendingRef.current?.(labels);
        }
      }
    };
    window.addEventListener("message", onWindowMessage);

    const off = onTopic("#", (data, topic, seq) => relay.deliver(topic, data, seq));

    // A page that went ready before this (re)subscription (the effect re-runs on a key or
    // background change while the frame stays loaded) still gets anything queued meanwhile.
    flushInbox();

    return () => {
      window.removeEventListener("message", onWindowMessage);
      offInbox();
      off();
      // Drop any pending init re-posts — the iframe is being torn down / re-pointed.
      initTimers.current.forEach(clearTimeout);
      initTimers.current = [];
      // …and the chords it registered, for the same reason.
      pluginBindings.current.forEach((off) => off());
      pluginBindings.current = [];
      // A menu whose items post into a frame that's going away must go with it — the
      // registration itself is dropped by its own effect.
      menuDismiss.current?.();
      pluginMenuItems.current = [];
      if (useContextMenuStore.getState().type === pluginMenuType(pluginId)) {
        useContextMenuStore.getState().close();
      }
    };
  }, [src, pluginId, bindingPluginId, view.key, view.label, embedded, setPluginBackground, publishThrottle]);

  // Live re-theme (ADR 0026/0042): re-post the FRESH theme to the mounted iframe on any
  // theme/accent change so the view repaints WITHOUT a reload. `handleLoad` covers the first
  // paint; this covers every subsequent switch. Lives in the shared handshake module so the
  // other iframe hosts re-theme identically.
  usePluginFrameThemeSync(frameRef, src, navigatedRef);

  function handleLoad(e: React.SyntheticEvent<HTMLIFrameElement>) {
    // Mark navigation before postInit: the page can answer with `subscribe` in this tick.
    navigatedRef.current = true;
    // Commit visibility before focusing: browsers ignore focus on a hidden iframe.
    flushSync(() => setLoaded(true));
    const win = e.currentTarget.contentWindow;
    if (!win) return;
    // Hand the page the bearer + theme AFTER load — same origin, targeted, not in the URL.
    // The plugin page registers its `message` listener asynchronously (dynamic import of the
    // plugin-kit), so the first post can land BEFORE the kit is listening and be dropped —
    // the view then renders with the kit's default theme until a manual theme switch (the
    // "toggle around for it to load" bug). scheduleInitReposts posts once immediately then
    // re-posts on a short schedule; a retry lands once the kit is ready, and postInit is
    // idempotent so the extra posts are harmless. A newer kit that pings `protoagent:ready`
    // makes this exact (handled above); the retry is the fallback for kits that only listen.
    initTimers.current.forEach(clearTimeout);
    initTimers.current = scheduleInitReposts(win, src);
    if (shouldFocusPluginFrame(document.activeElement, embedded)) {
      e.currentTarget.focus({ preventScroll: true });
    }
  }

  // ADR 0038 — plugin views are sandboxed iframes (the plugin serves its own page). Module
  // Federation + the in-process `ui: react` path were retired; rich plugins serve their own UI.
  return (
    <>
      {restartRequest > 0 && <RestartNow labels={restartLabels.current.length ? restartLabels.current : [view.label]} requestId={restartRequest} />}
      {/* Sub-tab strip above the panel card — only when there's more than one tab. A
          single-/no-tab view (e.g. Notes) has nothing to switch, so we skip the strip;
          rendering it anyway showed an empty switcher on mobile (responsive Tabs). */}
      {tabs.length > 1 && (
        // `attached` (DS 0.63) fuses the strip to the panel below as one card — the padding /
        // top-only border / bg-raised the old `.pl-appshell__col > .pl-tabs` override used to
        // supply. Only in rail/dock mode: embedded Configure renders `plugin-view--embedded`,
        // not a column card, so it must NOT carry the attached edge.
        <Tabs responsive attached={!embedded} active={activeTab} onSelect={setActiveTab}
              items={tabs.map((t) => ({ id: t.id, label: t.label }))} />
      )}
      <section className={embedded ? "plugin-view plugin-view--embedded" : "panel stage-panel plugin-view"}>
      <div className="plugin-view-body">
        {error ? (
          <div className="plugin-view-state" role="alert">
            <AlertTriangle size={18} />
            <span>Couldn’t load “{view.label}”. {error}</span>
            <Button type="button" size="sm" variant="ghost" onClick={() => setProbeAttempt((attempt) => attempt + 1)}>
              Retry
            </Button>
          </div>
        ) : (
          <>
            {!loaded ? (
              <div className="plugin-view-state" role="status">
                <Spinner size={18} />
                <span>Loading {view.label}…</span>
              </div>
            ) : null}
            {/* Mount the iframe ONLY after the status probe confirms the route serves —
                a 404 fires onLoad (not onError), so an unprobed iframe would render the
                server's raw 404 body as a blank "view". */}
            {reachable ? (
              // sandbox: allow-popups (+ -to-escape-sandbox) so links / window.open inside
              // a plugin open as normal un-sandboxed pages instead of being blocked.
              // Pointer lock is gated by the allow-pointer-lock SANDBOX token alone — it is not a
              // Permissions-Policy feature (Chrome warns "Unrecognized feature: 'pointer-lock'"
              // on an allow="pointer-lock"), so there is nothing to delegate in `allow=`. The
              // nested artifact iframe carries the same token, so games / canvas / 3D can
              // capture the mouse. Esc always releases it.
              // allow: clipboard via Permissions-Policy (no sandbox token exists for clipboard)
              // so copy/paste work in plugin UIs.
              // allow: fullscreen (#4286). Fullscreen is a Permissions-Policy feature whose default
              // allowlist is 'self', so only a SAME-origin frame inherits it. In the desktop app the
              // console is tauri://localhost and every plugin frame is http://127.0.0.1:<port>,
              // cross-origin: a <video controls> fullscreen button did nothing and
              // requestFullscreen() rejected ("disabled by permissions policy"; Campaign Studio's
              // video thumbnails). Delegating it here fixes that; the artifact shell re-delegates
              // to its nested frame only for its own video doc. allowFullScreen is the legacy
              // attribute (same grant) for engines that still read it.
              // allow-downloads: a sandboxed frame cannot start a download without it, so
              // the artifact panel's Download button (ADR 0092 D2/D3 file artifacts — a
              // plain <a download>.click()) was refused outright: "Not allowed to download
              // due to sandboxing". Scoped to the plugin-view frame, which already carries
              // allow-same-origin + allow-scripts; the artifact plugin's NESTED frame stays
              // without it, so model-generated code still can't push a file at the operator.
              <iframe
                ref={frameRef}
                className="plugin-view-frame"
                src={apiUrl(src)}
                title={view.label}
                sandbox="allow-scripts allow-forms allow-same-origin allow-popups allow-popups-to-escape-sandbox allow-pointer-lock allow-downloads"
                allow={PLUGIN_FRAME_ALLOW}
                allowFullScreen
                onLoad={handleLoad}
                onError={() => setError(`The plugin page at ${src} didn’t respond.`)}
                style={{ visibility: loaded ? "visible" : "hidden" }}
              />
            ) : null}
          </>
        )}
      </div>
      </section>
    </>
  );
}
