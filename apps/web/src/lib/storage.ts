// The console's ONE browser-storage seam (ADR 0114 D1).
//
// Every `localStorage` / `sessionStorage` access in the console goes through here — a vitest
// source guard (lib/storageGuard.test.ts) fails the build on any other call site. The rule
// this module exists to enforce: browser storage is a best-effort cache, so NO render and NO
// subscription may depend on a write succeeding. A full quota used to throw straight out of
// zustand's `persist` (it calls `setItem` synchronously inside `set()` and never catches)
// into the root error boundary, and Reload looped back to the crash.
//
// - `readKey` / `writeKey` / `removeKey` never throw. `writeKey` reports why it failed.
// - `writeKeyStrict` throws — for credentials only, where "saved" must mean saved.
// - `persistStorage(area)` is the zustand `StateStorage` adapter: `setItem` never throws.
// - The KEY REGISTRY names every key the console writes, by EXACT pattern (never a prefix:
//   `protoagent.chat.sessions:<slug>.dismissed` is a dismissal set, not a transcript).
// - The QUOTA LATCH: on a localStorage quota error run the eviction hook once, retry once,
//   then latch `failing`; while latched, writes to evictable categories fail fast.
//
// Deliberately import-free: AppCrash (the root boundary's fallback) imports this, and it
// must stay dependency-light because anything heavier may be the thing that threw.

export type StorageArea = "local" | "session";

export type KeyCategory =
  | "auth"
  | "tenant"
  | "theme"
  | "layout"
  | "prefs"
  | "transcript"
  | "index"
  | "dismissals"
  | "ephemeral";

export type WriteResult = { ok: true } | { ok: false; reason: "quota" | "unavailable" };

export type KeySpec = {
  /** Stable id for code that needs one specific key family (e.g. "chat.sessions"). */
  id: string;
  area: StorageArea;
  /** Anchored, exact pattern. Never a bare prefix. */
  pattern: RegExp;
  category: KeyCategory;
  /** The agent slug the key belongs to ("host" for the un-suffixed key), or null when the
   *  key is not per-agent. Always derived here — callers never parse suffixes (ADR 0114 D4). */
  slug: (m: RegExpMatchArray) => string | null;
  /** May eviction (S3) remove it under pressure? Also: writes to an evictable key fail fast
   *  while the quota latch is set. */
  evictable: boolean;
};

const hostOr = (s: string | undefined) => (s ? s : "host");
const noSlug = () => null;

// Slugs never contain ":" or "/" (URL path segment, ADR 0042). The class also refuses ".",
// so a `.dismissed` suffix can never be read as part of a slug; a dotted slug is simply
// unregistered (counted, never touched) rather than misfiled.
const SLUG = "([^:/.]+)";

export const KEY_REGISTRY: readonly KeySpec[] = [
  { id: "missingFolders.dismissed", area: "session", pattern: new RegExp(`^protoagent\\.missingFolders\\.dismissed:${SLUG}$`), category: "dismissals", slug: (m) => m[1], evictable: true },
  // ── credentials / connection ──
  { id: "authToken", area: "local", pattern: /^protoagent\.authToken$/, category: "auth", slug: noSlug, evictable: false },
  // A paired device's own token (#4336 S3) — kept apart from the operator's `authToken`.
  { id: "deviceToken", area: "local", pattern: /^protoagent\.deviceToken$/, category: "auth", slug: noSlug, evictable: false },
  { id: "deviceId", area: "local", pattern: /^protoagent\.deviceId$/, category: "auth", slug: noSlug, evictable: false },
  // The paired device's address set and its "moved to" pointer (ADR 0121 D1, #4336 S7.5).
  { id: "deviceAddresses", area: "local", pattern: /^protoagent\.deviceAddresses$/, category: "auth", slug: noSlug, evictable: false },
  { id: "deviceMovedTo", area: "local", pattern: /^protoagent\.deviceMovedTo$/, category: "auth", slug: noSlug, evictable: false },
  { id: "apiBase", area: "local", pattern: /^protoagent\.apiBase$/, category: "auth", slug: noSlug, evictable: false },
  { id: "frame.sendTrust", area: "local", pattern: /^protoagent:frame-send-trust:v1$/, category: "auth", slug: noSlug, evictable: false },
  { id: "frame.openLinkTrust", area: "local", pattern: /^protoagent:frame-openlink-trust:v1$/, category: "auth", slug: noSlug, evictable: false },
  // ── tenant ──
  { id: "tenant.uid", area: "local", pattern: /^protoagent\.tenant\.uid$/, category: "tenant", slug: noSlug, evictable: false },
  { id: "tenant.switched", area: "session", pattern: /^protoagent\.tenant\.switched$/, category: "ephemeral", slug: noSlug, evictable: false },
  // ── theme (the DS's own key + our owner stamp) ──
  { id: "pl-theme", area: "local", pattern: /^pl-theme$/, category: "theme", slug: noSlug, evictable: false },
  { id: "pl-theme.owner", area: "local", pattern: /^pl-theme:agent$/, category: "theme", slug: noSlug, evictable: false },
  // The last agent-stamped theme rev this browser applied, as `<slug>:<rev>` (lib/agentTheme.ts).
  { id: "pl-theme.rev", area: "local", pattern: /^pl-theme:rev$/, category: "theme", slug: noSlug, evictable: false },
  // ── layout (ADR 0035 D5, per agent ADR 0042) ──
  { id: "ui", area: "local", pattern: new RegExp(`^protoagent\\.ui(?::${SLUG})?$`), category: "layout", slug: (m) => hostOr(m[1]), evictable: true },
  { id: "uislice", area: "local", pattern: /^proto:uislice:([^:]+)(?::([^:/]+))?$/, category: "layout", slug: (m) => hostOr(m[2]), evictable: true },
  // ── transcripts ──
  { id: "chat.sessions", area: "local", pattern: new RegExp(`^protoagent\\.chat\\.sessions(?::${SLUG})?$`), category: "transcript", slug: (m) => hostOr(m[1]), evictable: true },
  // A chunk of one chat's settled history (#4973, chat/transcriptChunks.ts): named by the chat
  // and a hash of its content. Evicted with its agent's main key, or as an orphan once that's gone.
  {
    id: "chat.chunk",
    area: "local",
    pattern: new RegExp(`^protoagent\\.chat\\.sessions(?::${SLUG})?\\.chunk\\.([^.]+)\\.([0-9a-z-]+)$`),
    category: "transcript",
    slug: (m) => hostOr(m[1]),
    evictable: true,
  },
  {
    id: "palette.chat",
    area: "local",
    // protoagent.palette.chat[:<slug>][:dm:<member>] — the slug group refuses a literal "dm"
    // so the host window's DM thread (`protoagent.palette.chat:dm:<member>`) parses right.
    pattern: /^protoagent\.palette\.chat(?::(?!dm:)([^:/]+))?(?::dm:([^:/]+))?$/,
    category: "transcript",
    slug: (m) => hostOr(m[1]),
    evictable: true,
  },
  // ── dismissal / seen sets ──
  { id: "chat.dismissed", area: "local", pattern: new RegExp(`^protoagent\\.chat\\.sessions(?::${SLUG})?\\.dismissed$`), category: "dismissals", slug: (m) => hostOr(m[1]), evictable: false },
  // ADR 0130 S6: a per-agent latch recording that this device already migrated its local tabs
  // + titles into the server-held session list (the one-time push happens once, then the server wins).
  { id: "chat.listMigrated", area: "local", pattern: new RegExp(`^protoagent\\.chat\\.sessions(?::${SLUG})?\\.listMigrated$`), category: "prefs", slug: (m) => hostOr(m[1]), evictable: false },
  { id: "chat.dismissedReports", area: "local", pattern: /^protoagent\.chat\.dismissedReports$/, category: "dismissals", slug: noSlug, evictable: false },
  { id: "chat.dismissedScheduled", area: "local", pattern: /^protoagent\.chat\.dismissedScheduled$/, category: "dismissals", slug: noSlug, evictable: false },
  { id: "chat.dismissedToolCalls", area: "local", pattern: /^protoagent\.chat\.dismissedToolCalls$/, category: "dismissals", slug: noSlug, evictable: false },
  { id: "bgjobs.seen", area: "local", pattern: /^protoagent\.bgjobs\.seen$/, category: "dismissals", slug: noSlug, evictable: false },
  { id: "goals.dismissed", area: "local", pattern: /^protoagent\.goals\.dismissed$/, category: "dismissals", slug: noSlug, evictable: false },
  // ── prefs ──
  { id: "newAgent.showPreviewArchetypes", area: "local", pattern: /^protoagent\.newAgent\.showPreviewArchetypes$/, category: "prefs", slug: noSlug, evictable: false },
  { id: "chat.bulkCloseHarvest", area: "local", pattern: /^protoagent\.chat\.bulkCloseHarvest$/, category: "prefs", slug: noSlug, evictable: false },
  { id: "keybindings", area: "local", pattern: /^protoagent\.keybindings$/, category: "prefs", slug: noSlug, evictable: false },
  // "You've been told the agent can run code" (Tools ▸ execute_code): a one-time reminder flag.
  { id: "tools.runCodeAcknowledged", area: "local", pattern: /^protoagent\.runCodeAcknowledged$/, category: "dismissals", slug: noSlug, evictable: false },
  { id: "chat.inputHistory", area: "local", pattern: /^protoagent\.chat\.inputHistory$/, category: "prefs", slug: noSlug, evictable: false },
  { id: "fleet.recent", area: "local", pattern: /^protoagent\.fleet\.recent$/, category: "prefs", slug: noSlug, evictable: false },
  // Fleet switcher (docs/design/fleet-switcher-groups.md): the last agents switched to from this
  // browser (newest first), and the group ids collapsed in the switcher. A SEPARATE key from the
  // legacy `fleet.recent` slug→timestamp map above — that store has a documented single writer
  // (fleetPalette.ts) and a different shape, so the switcher must not share it.
  { id: "fleet.switcherRecent", area: "local", pattern: /^protoagent\.fleet\.switcherRecent$/, category: "prefs", slug: noSlug, evictable: false },
  { id: "fleet.collapsed", area: "local", pattern: /^protoagent\.fleet\.collapsed$/, category: "prefs", slug: noSlug, evictable: false },
  // Other conversations (docs/design/other-conversations.md §4.7): whether this device has HIDDEN
  // the Conversations tab. Per device, not the S6 server chat list — hiding on one browser never
  // hides it on another. Per agent, like the chat list itself.
  { id: "conversations.hidden", area: "local", pattern: new RegExp(`^protoagent\\.conversations\\.hidden(?::${SLUG})?$`), category: "prefs", slug: (m) => hostOr(m[1]), evictable: false },
  { id: "palette.recent", area: "local", pattern: /^protoagent\.palette\.recent$/, category: "prefs", slug: noSlug, evictable: false },
  { id: "codePane.widened", area: "local", pattern: /^protoagent\.codePane\.widened$/, category: "prefs", slug: noSlug, evictable: false },
  { id: "kb.openGroups", area: "local", pattern: /^protoagent\.kb\.openGroups$/, category: "prefs", slug: noSlug, evictable: false },
  { id: "editor", area: "local", pattern: /^protoagent\.editor$/, category: "prefs", slug: noSlug, evictable: false },
  { id: "openFilesIn", area: "local", pattern: /^protoagent\.openFilesIn$/, category: "prefs", slug: noSlug, evictable: false },
  { id: "projectPath", area: "local", pattern: /^protoagent\.projectPath$/, category: "prefs", slug: noSlug, evictable: false },
  // The focused agent's display name per slug (lib/agentNameCache.ts) — the boot splash in
  // index.html reads it before the bundle runs so a switch can name the agent it's opening.
  { id: "agentName", area: "local", pattern: new RegExp(`^protoagent\\.agentName(?::${SLUG})?$`), category: "prefs", slug: (m) => hostOr(m[1]), evictable: false },
  // Settings → Storage's "Last automatic clear" (docs/design/settings-storage.md §3.5): when the
  // console last cleared old chats on its own, how many and from where. Written only by the
  // automatic paths (lib/storageEviction.ts), never by a clear the operator asks for.
  { id: "storage.lastAutoClear", area: "local", pattern: /^protoagent\.storage\.lastAutoClear$/, category: "ephemeral", slug: noSlug, evictable: false },
  // Which tab is streaming a turn (chat/turnOwner.ts, #5514): one short-lived marker per
  // (session, task), renewed on a heartbeat and removed when the stream ends. In localStorage
  // because other tabs must read it. Both ids are URI-encoded, so neither holds a ":".
  { id: "chat.turnOwner", area: "local", pattern: /^protoagent\.chat\.turnOwner:([^:]+):([^:]+)$/, category: "ephemeral", slug: noSlug, evictable: false },
  // ── sessionStorage (per tab) ──
  { id: "schedwatch.notified", area: "session", pattern: /^protoagent\.schedwatch\.notified$/, category: "ephemeral", slug: noSlug, evictable: false },
  { id: "bgwatch.notified", area: "session", pattern: /^protoagent\.bgwatch\.notified$/, category: "ephemeral", slug: noSlug, evictable: false },
  { id: "turnwatch.notified", area: "session", pattern: /^protoagent\.turnwatch\.notified$/, category: "ephemeral", slug: noSlug, evictable: false },
  { id: "setupGapDismissals", area: "session", pattern: /^protoagent\.setupGapDismissals:(.+)$/, category: "ephemeral", slug: (m) => m[1], evictable: false },
  { id: "chat.scratch", area: "session", pattern: /^protoagent\.chat\.(draft|steers|scroll):([^:]+):(.+)$/, category: "ephemeral", slug: (m) => m[2], evictable: false },
  { id: "codePane", area: "session", pattern: /^protoagent\.codePane$/, category: "ephemeral", slug: noSlug, evictable: false },
  { id: "events.since", area: "session", pattern: new RegExp(`^protoagent\\.events\\.since(?::${SLUG})?$`), category: "ephemeral", slug: (m) => hostOr(m[1]), evictable: false },
];

export type KeyMatch = { spec: KeySpec; slug: string | null };

/** The registry entry a key belongs to, by exact pattern — or null for an unregistered key
 *  (plugins, the design system), which is counted but never touched. */
export function matchKey(area: StorageArea, key: string): KeyMatch | null {
  for (const spec of KEY_REGISTRY) {
    if (spec.area !== area) continue;
    const m = key.match(spec.pattern);
    if (m) return { spec, slug: spec.slug(m) };
  }
  return null;
}

// ── quota detection ────────────────────────────────────────────────────────────────────

/** Chromium: name QuotaExceededError / code 22. Firefox: NS_ERROR_DOM_QUOTA_REACHED / 1014.
 *  WebKit: QuotaExceededError ("The quota has been exceeded."). */
export function isQuotaError(err: unknown): boolean {
  if (!err || typeof err !== "object") return false;
  const e = err as { name?: unknown; code?: unknown };
  return (
    e.name === "QuotaExceededError" ||
    e.name === "NS_ERROR_DOM_QUOTA_REACHED" ||
    e.code === 22 ||
    e.code === 1014
  );
}

function syntheticQuotaError(): Error {
  try {
    return new DOMException("The quota has been exceeded.", "QuotaExceededError");
  } catch {
    const e = new Error("The quota has been exceeded.");
    e.name = "QuotaExceededError";
    return e;
  }
}

// ── raw access ─────────────────────────────────────────────────────────────────────────

function store(area: StorageArea): Storage | null {
  try {
    const s = area === "local" ? globalThis.localStorage : globalThis.sessionStorage;
    return s && typeof s.getItem === "function" ? s : null;
  } catch {
    return null; // SecurityError: storage disabled for this origin / sandboxed frame
  }
}

/** UTF-16 bytes a key/value pair costs against the quota. */
export function entryBytes(key: string, value: string): number {
  return 2 * (key.length + value.length);
}

/** Every key currently in `area` (a snapshot — safe to remove while iterating it). */
export function listKeys(area: StorageArea): string[] {
  const s = store(area);
  if (!s) return [];
  const out: string[] = [];
  try {
    for (let i = 0; i < s.length; i++) {
      const k = s.key(i);
      if (k !== null) out.push(k);
    }
  } catch {
    /* unavailable mid-scan — what we have */
  }
  return out;
}

/** Every key with its size, largest first — registered or not. */
export function keySizes(area: StorageArea = "local"): { key: string; bytes: number }[] {
  return listKeys(area)
    .map((key) => ({ key, bytes: entryBytes(key, readKey(area, key) ?? "") }))
    .sort((a, b) => b.bytes - a.bytes);
}

/** Total UTF-16 bytes used in `area`, counting every key. */
export function usageBytes(area: StorageArea = "local"): number {
  return listKeys(area).reduce((n, key) => n + entryBytes(key, readKey(area, key) ?? ""), 0);
}

// ── dev flag: storage.simulateQuotaBytes (ADR 0068) ────────────────────────────────────
// `?flag:storage.simulateQuotaBytes=<N>` on the console URL (or the test hook
// `globalThis.__protoagentSimulateQuotaBytes = N`) makes localStorage writes throw a synthetic
// QuotaExceededError once total usage would exceed N bytes — a full quota on demand, for QA
// and e2e. Read here rather than through flags/flags.ts: a numeric knob, and this module must
// stay import-free.

type SimGlobals = { __protoagentSimulateQuotaBytes?: number };

const _querySimBytes: number | null = (() => {
  try {
    const raw = new URLSearchParams(globalThis.location?.search ?? "").get("flag:storage.simulateQuotaBytes");
    const n = raw === null ? NaN : Number(raw);
    return Number.isFinite(n) && n >= 0 ? n : null;
  } catch {
    return null;
  }
})();

// QA hooks are available only in dev builds or the dev runtime channel. A production console ignores the
// knob and the crash hook, so a crafted link can't switch a real operator's saving off.
let _devHooks: boolean = (() => {
  try {
    return import.meta.env?.DEV === true;
  } catch {
    return false;
  }
})();
const _devHookListeners = new Set<() => void>();

/** Are the storage QA hooks (simulateQuotaBytes, the forced crash) live on this page? */
export function devHooksEnabled(): boolean {
  return _devHooks;
}

export function setDevHooksEnabled(on: boolean): void {
  if (_devHooks === on) return;
  _devHooks = on;
  _devHookListeners.forEach((fn) => fn());
}

export function subscribeDevHooks(fn: () => void): () => void {
  _devHookListeners.add(fn);
  return () => {
    _devHookListeners.delete(fn);
  };
}

function simulatedQuota(): number | null {
  if (!_devHooks) return null;
  const g = (globalThis as SimGlobals).__protoagentSimulateQuotaBytes;
  if (typeof g === "number" && Number.isFinite(g) && g >= 0) return g;
  return _querySimBytes;
}

function rawSet(area: StorageArea, s: Storage, key: string, value: string): void {
  const cap = area === "local" ? simulatedQuota() : null;
  if (cap !== null) {
    const prev = s.getItem(key);
    const next = usageBytes("local") - (prev === null ? 0 : entryBytes(key, prev)) + entryBytes(key, value);
    if (next > cap) throw syntheticQuotaError();
  }
  s.setItem(key, value);
}

// ── pressure state + quota latch ───────────────────────────────────────────────────────

export type StoragePressure = { state: "ok" | "failing" };

let _pressure: StoragePressure = { state: "ok" };
const _pressureListeners = new Set<() => void>();

function setPressure(state: StoragePressure["state"]) {
  if (_pressure.state === state) return;
  _pressure = { state };
  _pressureListeners.forEach((fn) => {
    try {
      fn();
    } catch (err) {
      console.error("[storage] pressure listener threw", err);
    }
  });
}

/** Current storage pressure — `failing` while the localStorage quota latch is set. */
export function storagePressure(): StoragePressure {
  return _pressure;
}

/** Subscribe to pressure transitions (useSyncExternalStore-compatible). */
export function subscribeStoragePressure(fn: () => void): () => void {
  _pressureListeners.add(fn);
  return () => {
    _pressureListeners.delete(fn);
  };
}

/** The eviction hook runs once per localStorage quota error, before the single retry. It
 *  returns the bytes it freed; anything > 0 releases the latch. Slice 1 registers none —
 *  eviction (ADR 0114 D5) arrives in slice 3. */
export type EvictionHook = (ctx: { key: string; bytes: number }) => number;

let _evict: EvictionHook = () => 0;

export function registerEvictionHook(hook: EvictionHook | null): void {
  _evict = hook ?? (() => 0);
}

/** Per key: the smallest write size that failed even after eviction, while latched. */
const _failedBytes = new Map<string, number>();

function releaseLatch() {
  _failedBytes.clear();
  setPressure("ok");
}

function runEviction(key: string, bytes: number): number {
  try {
    const freed = _evict({ key, bytes });
    if (freed > 0) releaseLatch();
    return freed;
  } catch (err) {
    console.error("[storage] eviction hook threw", err);
    return 0;
  }
}

try {
  // A sibling tab must actually free space before clearing the warning.
  globalThis.addEventListener?.("storage", (event: StorageEvent) => {
    if (event.storageArea && event.storageArea !== store("local")) return;
    if (event.key === null || (event.oldValue !== null &&
        (event.newValue === null || event.newValue.length < event.oldValue.length))) releaseLatch();
  });
} catch {
  /* non-browser context */
}

// ── public API ─────────────────────────────────────────────────────────────────────────

/** Read a key. Never throws: missing, unavailable, or blocked all read as null. */
export function readKey(area: StorageArea, key: string): string | null {
  const s = store(area);
  if (!s) return null;
  try {
    const v = s.getItem(key);
    return typeof v === "string" ? v : null;
  } catch {
    return null;
  }
}

/** Write a key. Never throws. On a localStorage quota error: evict once, retry once, then
 *  latch `failing`. While latched, evictable keys fail fast without touching storage.
 *  A caller dropping optional data may opt into a strictly smaller retry of a failed key. */
export function writeKey(
  area: StorageArea, key: string, value: string,
  options: { retryReduced?: boolean } = {},
): WriteResult {
  const s = store(area);
  if (!s) return { ok: false, reason: "unavailable" };
  const bytes = entryBytes(key, value);
  let prevBytes: number | null = null;
  try {
    const prev = s.getItem(key);
    prevBytes = prev === null ? null : entryBytes(key, prev);
  } catch {
    /* unreadable — treat as new */
  }
  // A write that doesn't grow usage (a chat deleted, a layout reset) can always go through —
  // it does not need extra space, so the latch must never block it.
  const nonGrowing = prevBytes !== null && bytes <= prevBytes;
  const shrinking = prevBytes !== null && bytes < prevBytes;
  const latched = area === "local" && _pressure.state === "failing";
  const evictable = matchKey(area, key)?.spec.evictable ?? false;
  const failed = _failedBytes.get(key);
  const reducedRetry = latched && options.retryReduced === true && failed !== undefined && bytes < failed;
  if (latched && evictable && !nonGrowing && !reducedRetry) return { ok: false, reason: "quota" };
  try {
    rawSet(area, s, key, value);
    if (area === "local" && (shrinking || reducedRetry)) releaseLatch();
    return { ok: true };
  } catch (err) {
    if (!isQuotaError(err)) return { ok: false, reason: "unavailable" };
    // sessionStorage has its own per-tab quota: no eviction, no latch — just report it.
    if (area === "session") return { ok: false, reason: "quota" };
  }
  // While latched, don't re-run eviction for a write this size (or larger) of a key that
  // already failed after one — the hook found nothing then, and nothing has changed since
  // (any removal, storage event or successful eviction releases the latch and clears this).
  if (!(latched && failed !== undefined && bytes >= failed)) {
    runEviction(key, bytes);
    try {
      rawSet(area, s, key, value);
      if (reducedRetry) releaseLatch();
      return { ok: true };
    } catch (err) {
      if (!isQuotaError(err)) return { ok: false, reason: "unavailable" };
    }
  }
  _failedBytes.set(key, bytes);
  setPressure("failing");
  return { ok: false, reason: "quota" };
}

export class StorageWriteError extends Error {
  readonly reason: "quota" | "unavailable";
  constructor(key: string, reason: "quota" | "unavailable") {
    super(
      reason === "quota"
        ? `Browser storage is full — could not save ${key}`
        : `Browser storage is unavailable — could not save ${key}`,
    );
    this.name = "StorageWriteError";
    this.reason = reason;
  }
}

/** `writeKey` that THROWS on failure — for credentials, where the caller must not report
 *  success after the browser failed to keep the value (ADR 0114 D1). */
export function writeKeyStrict(area: StorageArea, key: string, value: string): void {
  const res = writeKey(area, key, value);
  if (!res.ok) throw new StorageWriteError(key, res.reason);
}

/** Remove a credential, reporting unavailable storage instead of claiming success. */
export function removeKeyStrict(area: StorageArea, key: string): void {
  const s = store(area);
  if (!s) throw new Error(`Browser storage is unavailable — could not remove ${key}`);
  const existed = s.getItem(key) !== null;
  s.removeItem(key);
  if (area === "local" && existed) releaseLatch();
}

/** Remove a key. Never throws. An actual localStorage removal releases the quota latch. */
export function removeKey(area: StorageArea, key: string): void {
  try {
    removeKeyStrict(area, key);
  } catch {
    /* Best-effort cache cleanup; credentials use removeKeyStrict directly. */
  }
}

/** The zustand `StateStorage` adapter (for `createJSONStorage(() => persistStorage(area))`).
 *  `getItem` returns exactly `string | null`; `setItem` never throws — including on zustand's
 *  migrate-on-hydrate path, where `setItem` runs inside hydration. `mapKey` turns the store's
 *  `name` into the real key (the per-agent suffix). A write whose value already equals what
 *  storage holds is skipped, so no-op sets never rewrite the blob (or retry a full quota). */
export function persistStorage(area: StorageArea, mapKey: (name: string) => string = (n) => n) {
  return {
    getItem: (name: string): string | null => readKey(area, mapKey(name)),
    setItem: (name: string, value: string): void => {
      const key = mapKey(name);
      if (readKey(area, key) === value) return;
      writeKey(area, key, value);
    },
    removeItem: (name: string): void => removeKey(area, mapKey(name)),
  };
}

/** Test-only: reset the latch + hook between cases. */
export function __resetStorageSeamForTests(): void {
  _pressure = { state: "ok" };
  _evict = () => 0;
  _failedBytes.clear();
}
