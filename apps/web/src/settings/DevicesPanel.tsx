import { Alert } from "@protolabsai/ui/data";
import { Input } from "@protolabsai/ui/forms";
import { useToast } from "@protolabsai/ui/overlays";
import { Accordion, AccordionItem } from "@protolabsai/ui/navigation";
import { Badge, Button } from "@protolabsai/ui/primitives";
import { Copy, KeyRound, Network, QrCode, RefreshCw } from "lucide-react";
import { useCallback, useEffect, useId, useRef, useState } from "react";

import { formatCountdown, hostKindLabel, newlyPaired, secondsLeft, tailnetFirst, type PairKind } from "../lib/agentPairing";
import { api, DEVICE_SCOPE_MESSAGE } from "../lib/api";
import { copyText } from "../lib/clipboard";
import { currentSlug } from "../lib/api/routing";
import { currentDeviceId } from "../lib/credentials";
import {
  PUBLIC_CONSOLE_DOCS,
  PUBLIC_CONSOLE_WARNING,
  PUBLIC_URL_GUIDE,
  publicConsoleUrl,
  reachKey,
  reachKindLabel,
  reachLabel,
  reachRequirement,
  waitForRestart,
} from "../lib/deviceReach";
import { DeviceList, MAX_DEVICE_NAME } from "./DeviceList";
import { InfoButton } from "./InfoButton";
import { PairingTokenRecoveryError, savePairingToken } from "./pairingToken";
import { NotificationKeyCard } from "./NotificationKeyCard";
import { PushCard } from "./PushCard";
import { SettingsSubPanel } from "./SettingsSubPanel";
import { TapLog, useTapLog } from "./TapLog";
import "./devices.css";

import type { PairAddress, PairedDevice, PairHost, PairReach } from "../lib/api";

type Device = PairedDevice;
/** A live code. `kind` is the dialog it belongs to: a phone QR (`device`) or a typeable agent
 *  code (`agent`, ADR 0113) — the same state machine, reachability step and claim-poll serve
 *  both, so the loopback fix below exists exactly once. */
type Pairing = { kind: PairKind; code: string; expires_at: number; ttl: number; hosts: PairHost[]; name?: string };
/** Loopback-bound: what we COULD bind to, so the panel can offer the fix rather than
 *  dead-ending on an error the operator has no way to act on. */
type Unreachable = { error: string; available: PairAddress[]; authConfigured: boolean; kind: PairKind };
/** A `tailscale serve` attempt that didn't work, with where to fix it when there's a place. */
type ServeProblem = { error: string; enableUrl?: string };

/** The pairing QR as an image source. An SVG loaded through `<img>` is inert: no script, no
 *  event handlers, no access to this document. */
export function qrImageSrc(svg: string): string {
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
}

/**
 * Settings ▸ Devices — paired devices and the QR that adds one (ADR 0087), plus "Pair an
 * agent" (ADR 0113): a typeable code another agent's hub redeems to join this agent as a
 * remote fleet member. The hub is just another paired client, so it lands in this same list
 * (badged "Agent") and is revoked the same way.
 *
 * Wrapped in `SettingsSubPanel` like every other hand-built panel (Keyboard, Delegates) so
 * the header/padding/scroll treatment comes from one container and can't drift per panel,
 * and rows reuse `.subagent-list`/`.subagent-row`, the list shape the other managers use.
 * Only the pairing card is bespoke, because nothing else in Settings looks like it.
 *
 * The QR arrives rendered from the server: doing it here would mean a QR library in the
 * console AND the pairing URL assembled in two places, and fetching it from a `GET …?code=`
 * endpoint would put the code in access logs — the leak the fragment design avoids.
 */
export function DevicesPanel() {
  const toast = useToast();
  const [devices, setDevices] = useState<Device[]>([]);
  const [loading, setLoading] = useState(true);
  // This console's OWN credential is device scope (ADR 0121 D4) — a paired phone. The server
  // refuses it pairing and Promote/Limit regardless; this only keeps those buttons from being
  // dead ones.
  const [limited, setLimited] = useState(false);
  const [callerDeviceId, setCallerDeviceId] = useState<string | null>(null);
  // The server said, in so many words, that this credential is full access (and the hub
  // agrees). Unlike `limited`, an answer with no `caller` leaves this false: the
  // notification key card shows only on a positive answer.
  const [fullAccess, setFullAccess] = useState(false);
  const [pairing, setPairing] = useState<Pairing | null>(null);
  const [pairError, setPairError] = useState<string | null>(null);
  const [unreachable, setUnreachable] = useState<Unreachable | null>(null);
  const [exposing, setExposing] = useState<string | null>(null);
  const [needsRestart, setNeedsRestart] = useState(false);
  // How this agent is reachable (#4336 S4): Tailscale, restart ability, token — from the
  // latest pairing-start answer, so the reach section renders from server facts.
  const [reach, setReach] = useState<PairReach | null>(null);
  // The operator's declared public console origin (ADR 0121 D2, `network.public_console_url`),
  // "" when unset. From the device list (so the warning shows the moment the panel opens) and
  // refreshed by every pairing-start answer.
  const [publicUrl, setPublicUrl] = useState("");
  const [serving, setServing] = useState(false);
  const [serveProblem, setServeProblem] = useState<ServeProblem | null>(null);
  const [restarting, setRestarting] = useState(false);
  // A token MINTED by this flow exists nowhere the operator can see it — it goes straight
  // into this browser's localStorage. Every other client (the desktop app's own webview, the
  // CLI, another browser) then gets 401s with no way to know the secret. Surface it once.
  const [mintedToken, setMintedToken] = useState<string | null>(null);
  // "New access token" (#4683, under Advanced): a named device-scope token minted with no phone
  // to pair, for a tool or script. Full-scope callers only (the server 403s a device-scope one). `mintOpen`
  // shows the name field; `issuedToken` is the secret shown ONCE here and kept nowhere else —
  // dismissing it drops it from state, and it is never persisted.
  const [mintOpen, setMintOpen] = useState(false);
  const [mintName, setMintName] = useState("");
  const [minting, setMinting] = useState(false);
  const [issuedToken, setIssuedToken] = useState<string | null>(null);
  const [recoveryToken, setRecoveryToken] = useState<string | null>(null);
  const [remaining, setRemaining] = useState(0);
  const [hostIdx, setHostIdx] = useState(0);
  // The device-pair address is revealed on request (slice 5c): a fresh code starts it hidden.
  const [showAddress, setShowAddress] = useState(false);
  // Every mutating action gets a visible pending state — a button that looks identical
  // before and after a click is indistinguishable from a dead one.
  const [starting, setStarting] = useState<PairKind | null>(null);
  // The code that ran out, so the panel can offer "New code" instead of silently vanishing —
  // an agent code is typed on ANOTHER machine, and the operator may only find out it expired
  // when the hub says "invalid or expired".
  const [expired, setExpired] = useState<PairKind | null>(null);
  const taps = useTapLog();
  const mintHeadingId = useId();
  const pollRef = useRef<number | null>(null);
  const devicesRef = useRef<Device[]>(devices);
  devicesRef.current = devices;

  const refresh = useCallback(async () => {
    try {
      const res = await api.devices();
      setDevices(res.devices || []);
      setPublicUrl(publicConsoleUrl(res.public_console_url));
      let lim = res.caller?.scope === "device";
      if (!lim && currentSlug() !== "host") {
        // A member's list is answered for the HUB's fleet token (always full): what this
        // console may do is decided by the hub, so ask the hub who we are.
        const hub = await api.devices({ host: true }).catch(() => null);
        lim = hub?.caller?.scope === "device";
      }
      setLimited(lim);
      setFullAccess(res.caller?.scope === "full" && !lim);
      setCallerDeviceId(res.caller?.device_id ?? null);
    } catch {
      /* read-mostly panel; a transient failure just leaves the last list */
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  // Countdown + expiry. The code dies server-side at TTL regardless; this keeps the UI
  // honest rather than showing a QR that silently stopped working.
  useEffect(() => {
    if (!pairing) return;
    const tick = () => {
      const left = secondsLeft(pairing.expires_at);
      setRemaining(left);
      if (left <= 0) {
        setPairing(null);
        setExpired(pairing.kind);
      }
    };
    tick();
    const id = window.setInterval(tick, 1000);
    return () => window.clearInterval(id);
  }, [pairing]);

  // While a code is live, poll for the device that claims it — the phone can't tell this
  // window it succeeded, so the list growing IS the confirmation.
  useEffect(() => {
    if (!pairing) {
      if (pollRef.current) window.clearInterval(pollRef.current);
      pollRef.current = null;
      return;
    }
    // The ids paired BEFORE this code, from the latest list (a ref, not this render's closure).
    // Compared by id, not count: a refresh that lands meanwhile — a revoke shrinking the list,
    // say — can't make the claimed device look like no change.
    const before = new Set(devicesRef.current.map((d) => d.id));
    pollRef.current = window.setInterval(async () => {
      const res = await api.devices().catch(() => null);
      if (!res) return;
      const fresh = newlyPaired(before, res.devices || []);
      if (fresh.length > 0) {
        setDevices(res.devices);
        setPairing(null); // claimed — the code is spent
        if (pairing.kind === "agent") {
          // The newest agent row is the hub that just claimed — name it, since the operator
          // is looking at THIS machine while the success happened on another one.
          const hub = [...fresh].reverse().find((d) => d.kind === "agent");
          toast({
            tone: "success",
            title: "Agent paired",
            message: `${hub?.name ?? "The other agent"} can now reach this agent. Remove it here to take access away.`,
          });
        } else {
          const phone = [...fresh].reverse().find((d) => d.kind !== "agent");
          toast({
            tone: "success",
            title: "Device paired",
            message: `${phone?.name ?? "It"} can now reach this agent. Rename it in the list below.`,
          });
        }
      }
    }, 2000);
    return () => {
      if (pollRef.current) window.clearInterval(pollRef.current);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pairing]);

  // A live code is cancelled when the panel goes away too (Settings closed, section changed)
  // — not only via the Cancel button — so an abandoned agent code doesn't stay claimable for
  // the rest of its 5 minutes. A ref, because the unmount cleanup sees the FIRST render's
  // closure otherwise.
  const liveRef = useRef<PairKind | null>(null);
  liveRef.current = pairing?.kind ?? null;
  // The dialog to reopen after a restart.
  const lastKindRef = useRef<PairKind>("device");
  useEffect(
    () => () => {
      if (liveRef.current) void api.pairingCancel(liveRef.current).catch(() => {});
    },
    [],
  );

  async function startPairing(kind: PairKind) {
    lastKindRef.current = kind;
    setPairError(null);
    setUnreachable(null);
    setExpired(null);
    // Switching dialogs drops the other kind's code rather than leaving it claimable unseen.
    if (pairing && pairing.kind !== kind) {
      setPairing(null);
      void api.pairingCancel(pairing.kind).catch(() => {});
    }
    setStarting(kind);
    try {
      const res = await api.pairingStart(kind);
      setReach(res.reach ?? null);
      if (res.reach && "public_console_url" in res.reach) setPublicUrl(publicConsoleUrl(res.reach.public_console_url));
      if (res.ok) {
        setPairing({
          kind,
          code: res.code,
          expires_at: res.expires_at,
          ttl: res.ttl,
          // Tailnet first: it works from any network the other side is on (the server already
          // sorts this way; sorting again keeps the promise if it ever stops).
          hosts: tailnetFirst(res.hosts),
          name: res.name,
        });
        setHostIdx(0);
        setShowAddress(false);
      } else if (res.reason === "no_console") {
        // `--ui none` (a hub console can open a headless member's Devices): the server's
        // message is the whole story — no address list would help.
        setPairError(res.error);
      } else if (res.available.length) {
        // Loopback-bound but fixable — offer the addresses instead of an error the operator
        // can't act on. This is the desktop app's default state.
        setUnreachable({ error: res.error, available: res.available, authConfigured: res.authConfigured, kind });
      } else if (res.reach?.tailscale.running && res.reach.tailscale.dns_name) {
        // No IP to offer, but Tailscale is up: `tailscale serve` needs no bind at all.
        setUnreachable({ error: res.error, available: [], authConfigured: res.authConfigured, kind });
      } else {
        setPairError(`${res.error} No Tailscale or local network address was found on this computer either.`);
      }
    } catch (err) {
      setPairError(err instanceof Error ? err.message : "could not start pairing");
    } finally {
      setStarting(null);
    }
  }

  /**
   * Mint an auth token if the SERVER has none — both ways of reaching this agent from a phone
   * need one: a non-loopback bind is refused at boot without it, and `tailscale serve`
   * forwards from 127.0.0.1, so a tokenless agent would be open to the whole tailnet.
   *
   * Decided from what the SERVER reports, never from what this browser happens to hold.
   * Those are different facts and they diverge the moment a token is rotated or removed —
   * and acting on the wrong one wrote a non-loopback bind onto an instance with no token,
   * which the boot guard then refuses, bricking the app until someone edits YAML by hand.
   *
   * ORDER MATTERS. `auth.token` applies LIVE (no restart), so writing it would 401 this very
   * session on the next request if the browser didn't already hold it. Store it locally
   * first, then save; roll the local value back if the save fails, or we'd lock ourselves
   * out with a token the server never accepted.
   */
  async function ensureToken() {
    const serverHasToken = unreachable?.authConfigured === true || reach?.auth_configured === true;
    if (serverHasToken) return;
    const token = crypto.randomUUID().replace(/-/g, "") + crypto.randomUUID().replace(/-/g, "");
    // Strict (ADR 0114 D1): if the browser can't keep the token, throw BEFORE the server is
    // told about a token this session wouldn't be sending.
    await savePairingToken(token, (value) => api.saveSettings({ "auth.token": value }, "agent"));
    setMintedToken(token);
    setReach((r) => (r ? { ...r, auth_configured: true } : r));
  }

  /**
   * Listen on the address the operator picked (#4336 S4), minting a token first if needed.
   *
   * The picked IP, not `0.0.0.0`: this server also listens on loopback beside a picked
   * interface (`server/bind.py`), so the desktop app's webview — which reaches its sidecar
   * over `http://127.0.0.1:<port>` — keeps working. An OLDER server (no `bind_interface` in
   * its answer) binds exactly one host, where a specific address DROPS loopback and bricks
   * the desktop app; for it this still writes `0.0.0.0`.
   *
   * `network.bind` is host-scoped and restart-gated, hence "Restart now" rather than a
   * silent "done".
   */
  async function makeReachable(addr: PairAddress) {
    setExposing(addr.host);
    try {
      await ensureToken();
      const target = reach?.bind_interface ? addr.host : "0.0.0.0";
      const bind = await api.saveSettings({ "network.bind": target }, "host");
      if (!bind.ok) throw new Error(bind.messages.join(" · ") || "could not set the bind address");
      setUnreachable(null);
      setNeedsRestart(true);
    } catch (err) {
      if (err instanceof PairingTokenRecoveryError) setRecoveryToken(err.priorToken);
      setPairError(err instanceof Error ? err.message : "could not update the bind address");
    } finally {
      setExposing(null);
    }
  }

  /**
   * Serve this agent over tailnet HTTPS with `tailscale serve` (#4336 S4, ADR 0121 D1). The
   * agent STAYS on localhost — tailscaled terminates HTTPS and forwards to 127.0.0.1 — so no
   * bind change and no restart. A token is required first (see `ensureToken`); the server
   * refuses without one too.
   */
  async function setTailscaleHttps(on: boolean, kind: PairKind = pairing?.kind ?? unreachable?.kind ?? "device") {
    setServing(true);
    setServeProblem(null);
    try {
      if (on) await ensureToken();
      const res = await api.tailscaleServe(on);
      if (!res.ok) {
        setServeProblem({ error: res.error ?? "tailscale serve failed", enableUrl: res.enable_url });
        return;
      }
      toast(
        on
          ? { tone: "success", title: "HTTPS via Tailscale is on", message: res.url ?? "Devices on your tailnet can reach this agent." }
          : { title: "Tailscale HTTPS is off", message: "This agent is no longer served on your tailnet." },
      );
      setUnreachable(null);
      await startPairing(kind);
    } catch (err) {
      if (err instanceof PairingTokenRecoveryError) setRecoveryToken(err.priorToken);
      setServeProblem({ error: err instanceof Error ? err.message : "tailscale serve failed" });
    } finally {
      setServing(false);
    }
  }

  /** Restart from the panel (`POST /api/restart`: drain, re-exec with the same argv), wait
   *  for the server to come back, then reopen the dialog on the new bind. */
  async function restartNow() {
    setRestarting(true);
    try {
      await api.restart();
      const back = await waitForRestart(() => api.serverUp());
      if (!back) {
        setPairError("protoAgent didn't come back within a minute. Check the terminal or app it runs in.");
        return;
      }
      setNeedsRestart(false);
      toast({ tone: "success", title: "Restarted", message: "The new network setting is live." });
      await startPairing(lastKindRef.current);
    } catch (err) {
      setPairError(err instanceof Error ? err.message : "could not restart");
    } finally {
      setRestarting(false);
    }
  }

  async function stopPairing() {
    const kind = pairing?.kind;
    setPairing(null);
    setExpired(null);
    // Scoped to this dialog's kind: an unscoped cancel would also drop a code of the other
    // kind (ADR 0113 — both kinds share the pending store).
    if (kind) await api.pairingCancel(kind).catch(() => {});
  }

  /** Mint a named device-scope token (#4683). On success the secret is shown ONCE below and
   *  the list refreshes so the new (Limited) row appears; a refusal — an empty name 400, a
   *  device-scope 403 — surfaces the server's `detail` as a toast and shows no token. */
  async function mintToken() {
    const name = mintName.trim();
    if (!name) return; // the field is `required`; a programmatic submit can't slip past it
    setMinting(true);
    try {
      const res = await api.mintDeviceToken(name);
      setIssuedToken(res.token);
      setMintOpen(false);
      setMintName("");
      await refresh();
    } catch (err) {
      toast({
        tone: "error",
        title: "Couldn't create an access token",
        message: err instanceof Error ? err.message : "Try again.",
      });
    } finally {
      setMinting(false);
    }
  }

  const host = pairing?.hosts[hostIdx];
  // Advanced holds the rare tools. A device-scope caller can't mint a token (the server
  // refuses it), so — like Promote/Limit in the list — that row is hidden rather than dead;
  // it waits for the first list answer so a limited console never sees it flash. The key card
  // needs full access, which implies the token row, so the section shows exactly when the
  // token row or a tap log would.
  const canMint = !limited && !loading;
  const showAdvanced = canMint || taps.rows.length > 0;
  const ts = reach?.tailscale;
  // Tailscale is up on this machine and has a name to serve — "HTTPS via Tailscale" is on offer.
  const tsReady = Boolean(ts?.running && ts.dns_name);
  const restartOwed = needsRestart || reach?.restart.pending === true;
  // Restart targets the HOST process (api.restart is host-routed), so only offer it from the
  // host's own console, and only where a re-exec actually applies the new bind.
  const canRestart =
    reach?.restart.supported !== false && !reach?.restart.bind_pinned && !reach?.restart.container && currentSlug() === "host";

  return (
    <SettingsSubPanel
      label="devices"
      title="Paired devices"
      kicker="Phones, tablets and other agents that can reach this agent."
      actions={
        pairing ? (
          <Button type="button" variant="ghost" onClick={stopPairing}>
            Cancel
          </Button>
        ) : (
          <>
            <Button
              type="button"
              variant="ghost"
              onClick={() => startPairing("agent")}
              loading={starting === "agent"}
              disabled={starting != null || limited}
              title={limited ? DEVICE_SCOPE_MESSAGE : undefined}
            >
              <Network size={15} aria-hidden /> {starting === "agent" ? "Preparing…" : "Pair an agent"}
            </Button>
            <Button
              type="button"
              onClick={() => startPairing("device")}
              loading={starting === "device"}
              disabled={starting != null || limited}
              title={limited ? DEVICE_SCOPE_MESSAGE : undefined}
            >
              <QrCode size={15} aria-hidden /> {starting === "device" ? "Preparing…" : "Add a device"}
            </Button>
          </>
        )
      }
    >
      {publicUrl ? (
        // Persistent while the console is declared public (ADR 0121 D6): the token-only posture
        // is supported, but the operator must know who can reach the sign-in.
        <div className="devices-public" data-testid="public-console-warning">
          <Alert status="warning" title={PUBLIC_CONSOLE_WARNING}>
            This agent is public at {publicUrl}.{" "}
            <a href={PUBLIC_CONSOLE_DOCS} target="_blank" rel="noreferrer">
              How to put Access in front of it
            </a>
          </Alert>
        </div>
      ) : (
        // Only while a device pairing is under way: that is the one moment a phone that isn't
        // on Tailscale is the operator's problem, and the link is the thing to do about it.
        pairing?.kind === "device" && (
          <p className="setting-desc" data-testid="public-console-hint">
            Phone not on Tailscale? Use your own HTTPS address instead.{" "}
            <a href={PUBLIC_URL_GUIDE} target="_blank" rel="noreferrer">
              Set up a public URL
            </a>
          </p>
        )
      )}
      {limited && (
        <p className="setting-desc" data-testid="devices-limited-note">
          <strong>This device has limited access.</strong> It can rename or remove itself, but
          pairing devices, changing another device and promoting one need a full-access device,
          such as the desktop app.
        </p>
      )}

      {pairError && <p className="setting-desc devices-error">{pairError}</p>}

      {recoveryToken !== null && (
        <section className="devices-notice" aria-label="Recover previous token">
          <p className="setting-desc">
            Save your previous token before leaving this panel. After restoring browser storage,
            use it to reconnect when prompted.
          </p>
          <div className="devices-token"><code>{recoveryToken}</code></div>
        </section>
      )}

      {restartOwed && (
        <section className="devices-notice" aria-label="Restart required">
          <p className="devices-pair-hint">
            <strong>Restart protoAgent to finish.</strong> The network address only takes effect
            at startup.
            {canRestart ? " This device reconnects on its own." : null}
          </p>
          {canRestart ? (
            <div className="devices-hosts">
              <Button type="button" onClick={restartNow} loading={restarting} disabled={restarting}>
                <RefreshCw size={14} aria-hidden /> {restarting ? "Restarting…" : "Restart now"}
              </Button>
            </div>
          ) : (
            <p className="setting-desc" data-testid="restart-hint">
              {reach?.restart.hint ||
                (currentSlug() !== "host"
                  ? "Restart this agent from its own window or from Settings ▸ Agents, then add your device or pair the other agent."
                  : "Quit and reopen the app (or stop and start protoAgent the way you launched it), then add your device or pair the other agent.")}
            </p>
          )}
          {mintedToken && (
            <>
              <p className="setting-desc">
                This agent had no token, so one was created. <strong>Save it now</strong> — it
                isn&apos;t shown again. Anything else that talks to this agent (the desktop app
                after restart, the CLI, another browser) will ask for it.
              </p>
              <div className="devices-token">
                <code>{mintedToken}</code>
                <Button
                  type="button"
                  variant="ghost"
                  onClick={() => {
                    void copyText(mintedToken).then((ok) =>
                      toast(
                        ok
                          ? { title: "Token copied", message: "Keep it somewhere safe." }
                          : { tone: "error", title: "Couldn't copy the token", message: "Select it and copy it by hand." },
                      ),
                    );
                  }}
                >
                  <Copy size={14} aria-hidden /> Copy
                </Button>
              </div>
            </>
          )}
        </section>
      )}

      {unreachable && (
        <section className="devices-notice" aria-label="Make this agent reachable">
          <p className="devices-pair-hint">{unreachable.error}</p>
          {tsReady && ts && (
            // The preferred path (ADR 0121 D1): no bind change, no restart, a stable name and a
            // real certificate. Offered first whenever this machine is on a tailnet.
            <div className="devices-reach-option" data-testid="reach-tailscale">
              <p className="setting-desc">
                <strong>Recommended: HTTPS via Tailscale.</strong> This agent stays private to this computer;
                Tailscale serves it at <code>https://{ts.dns_name}</code> to devices signed in to
                your Tailscale account. The phone needs the Tailscale app, signed in to the same
                Tailscale account.
                {unreachable.authConfigured ? null : " An auth token is created first."}
              </p>
              {!ts.https && (
                <p className="setting-desc">
                  HTTPS certificates aren&apos;t turned on in your Tailscale account yet. Turn them on in
                  the{" "}
                  <a href={ts.https_admin_url} target="_blank" rel="noreferrer">
                    Tailscale admin page (DNS ▸ HTTPS Certificates)
                  </a>
                  , then come back.
                </p>
              )}
              <div className="devices-hosts">
                <Button type="button" onClick={() => setTailscaleHttps(true, unreachable.kind)} loading={serving} disabled={serving || exposing != null}>
                  Use HTTPS via Tailscale
                </Button>
              </div>
            </div>
          )}
          {unreachable.available.length > 0 && (
            <>
              <p className="setting-desc">
                {tsReady ? "Or listen on a network address. " : null}
                {reach?.bind_interface ? (
                  <>
                    This agent will listen on the address you pick, and on this computer so this app keeps
                    working, and will require a token
                  </>
                ) : (
                  <>
                    This agent will start listening on <strong>all</strong> your network connections instead of
                    only this computer. That keeps this app working while your phone or another agent
                    connects. It will require a token
                  </>
                )}
                ; one is generated now if you don&apos;t have one. It takes a restart. To undo it, open
                Agents ▸ Network &amp; ports, set Listening address to this computer&apos;s own address, then restart.{" "}
                <InfoButton label="undoing network access">
                  This computer&apos;s own address is 127.0.0.1. Type it into Listening address to stop other devices from reaching this agent.
                </InfoButton>
              </p>
              <div className="devices-hosts">
                {unreachable.available.map((a) => {
                  // The visible label names the kind only; the address lives in the Info button.
                  // The accessible name keeps the host so two Tailscale addresses don't share one.
                  const kind = a.kind === "tailnet" ? "Tailscale" : "Wi-Fi";
                  return (
                    <span key={a.host} className="devices-host-option">
                      <Button
                        type="button"
                        variant="ghost"
                        aria-label={`${kind} · ${a.host}`}
                        loading={exposing === a.host}
                        disabled={exposing != null || serving}
                        onClick={() => makeReachable(a)}
                      >
                        {kind}
                      </Button>
                      <InfoButton label={`the address ${a.host}`}>
                        Address: <code>{a.host}</code>
                      </InfoButton>
                    </span>
                  );
                })}
              </div>
              <p className="setting-desc">
                {unreachable.available.some((a) => a.kind === "tailnet")
                  ? "A Tailscale address is the safer one to share: only your own devices can reach it, from any network — and each phone needs the Tailscale app signed in to the same Tailscale account. A Wi-Fi address works only while the phone is on this Wi-Fi, and anything on that network can reach it."
                  : "This is a local-network address: it works only while the phone is on this Wi-Fi, and anything on that network can reach it."}
              </p>
            </>
          )}
          {serveProblem && (
            <p className="setting-desc devices-error" data-testid="serve-problem">
              {serveProblem.error}
              {serveProblem.enableUrl ? (
                <>
                  {" "}
                  <a href={serveProblem.enableUrl} target="_blank" rel="noreferrer">
                    Enable it in Tailscale
                  </a>
                </>
              ) : null}
            </p>
          )}
        </section>
      )}

      {expired && !pairing && (
        <section className="devices-notice" aria-label="Pairing code expired">
          <p className="devices-pair-hint">
            The {expired === "agent" ? "agent code" : "QR code"} expired before it was used.
          </p>
          <div className="devices-hosts">
            <Button type="button" onClick={() => startPairing(expired)} loading={starting === expired}>
              <RefreshCw size={14} aria-hidden /> New code
            </Button>
            <Button type="button" variant="ghost" onClick={() => setExpired(null)}>
              Dismiss
            </Button>
          </div>
        </section>
      )}

      {pairing?.kind === "agent" && (
        // An agent code is READ off this screen and TYPED on another machine's hub (ADR 0113
        // D2), so it gets the room a QR gets for phones: big, monospace, copyable. Every
        // reachable base URL is listed (tailnet first) because the hub needs one of them if
        // its discovery didn't already find this agent.
        <section className="devices-pair devices-pair--agent" aria-label="Pair another agent">
          <div className="devices-pair-body">
            <p className="devices-pair-hint">
              Enter this code on the other computer. Expires in{" "}
              <strong>{formatCountdown(remaining)}</strong>.
            </p>
            <div className="devices-code">
              <code data-testid="agent-pair-code" aria-label={`Pairing code ${pairing.code.split("").join(" ")}`}>
                {pairing.code}
              </code>
              <Button
                type="button"
                variant="ghost"
                onClick={() => {
                  void copyText(pairing.code).then((ok) =>
                    toast(
                      ok
                        ? { title: "Code copied", message: "Paste it into Pair… on the other computer." }
                        : { tone: "error", title: "Couldn't copy the code", message: "Type it into Pair… on the other computer." },
                    ),
                  );
                }}
              >
                <Copy size={14} aria-hidden /> Copy
              </Button>
            </div>
            {pairing.hosts.length > 0 && (
              <>
                <p className="setting-desc">
                  {pairing.name ? <strong>{pairing.name}</strong> : "This agent"} is reachable at:
                </p>
                <ul className="devices-agent-hosts">
                  {pairing.hosts.map((h) => (
                    <li key={reachKey(h)}>
                      <Badge status={h.kind === "tailnet" ? "info" : h.kind === "public" ? "warning" : "neutral"}>
                        {hostKindLabel(h.kind)}
                      </Badge>
                      <code>{h.url}</code>
                    </li>
                  ))}
                </ul>
              </>
            )}
            <p className="setting-desc">
              On the other computer: <strong>Settings ▸ Agents ▸ Pair…</strong>.{" "}
              <InfoButton label="pairing from the command line">
                Or run: <code>protoagent fleet pair &lt;url&gt; &lt;code&gt;</code>
              </InfoButton>
            </p>
          </div>
        </section>
      )}

      {pairing?.kind !== "agent" && pairing && host && (
        <section className="devices-pair" aria-label="Pair a new device">
          {host.qr ? (
            // Server-rendered SVG, shown as an IMAGE — never injected as markup. In a remote
            // member's window this response comes from that member's server, and an image
            // can't run script or reach the page it sits in.
            <div className="devices-qr">
              <img src={qrImageSrc(host.qr)} alt="Pairing QR code" />
            </div>
          ) : (
            <p className="setting-desc">Scan unavailable — type the code below instead.</p>
          )}
          <div className="devices-pair-body">
            <p className="devices-pair-hint">
              Scan with the device&apos;s camera. Expires in <strong>{formatCountdown(remaining)}</strong>.
            </p>
            {/* The SAME code the QR carries (ADR 0087 D3 amendment), for a phone that can't
                scan: open the console URL below, then "Have a pairing code?" and type it. */}
            <p className="setting-desc">Can&apos;t scan? Open this on the device, tap <strong>Have a pairing code?</strong>, and enter:</p>
            <div className="devices-code">
              <code data-testid="device-pair-code" aria-label={`Pairing code ${pairing.code.split("").join(" ")}`}>
                {pairing.code}
              </code>
            </div>
            {showAddress ? (
              <code className="devices-url devices-url--open" data-testid="device-pair-url">
                {host.base_url ?? host.url.split("#")[0]}
              </code>
            ) : (
              // A native <button>, so Enter and Space reveal it from the keyboard.
              <div className="devices-hosts">
                <Button type="button" variant="ghost" onClick={() => setShowAddress(true)}>
                  Show address
                </Button>
              </div>
            )}
            {pairing.hosts.length > 1 && (
              <div className="devices-hosts">
                {pairing.hosts.map((h, i) => {
                  // Until "Show address" is pressed the options name the kind only — never the
                  // address. Two options of the same kind get a number so they stay distinct.
                  let label = reachLabel(h);
                  if (!showAddress) {
                    const kind = reachKindLabel(h);
                    const same = pairing.hosts.filter((o) => reachKindLabel(o) === kind);
                    label = same.length > 1 ? `${kind} ${same.indexOf(h) + 1}` : kind;
                  }
                  return (
                    <button
                      key={reachKey(h)}
                      type="button"
                      className={`devices-host${i === hostIdx ? " on" : ""}`}
                      onClick={() => setHostIdx(i)}
                    >
                      {label}
                    </button>
                  );
                })}
              </div>
            )}
            <p className="setting-desc" data-testid="device-pair-requirement">
              {reachRequirement(host)}
            </p>
            {tsReady && ts && (
              // Tailnet HTTPS from the QR card itself: on when it isn't (the QR then leads with
              // the https name), off when it is. Only this agent's handler is ever touched.
              <div className="devices-hosts">
                {ts.served ? (
                  <Button type="button" variant="ghost" onClick={() => setTailscaleHttps(false)} loading={serving} disabled={serving}>
                    Turn off Tailscale HTTPS
                  </Button>
                ) : (
                  <Button type="button" variant="ghost" onClick={() => setTailscaleHttps(true)} loading={serving} disabled={serving}>
                    Use HTTPS via Tailscale
                  </Button>
                )}
              </div>
            )}
            {serveProblem && !unreachable && (
              <p className="setting-desc devices-error" data-testid="serve-problem">
                {serveProblem.error}
                {serveProblem.enableUrl ? (
                  <>
                    {" "}
                    <a href={serveProblem.enableUrl} target="_blank" rel="noreferrer">
                      Enable it in Tailscale
                    </a>
                  </>
                ) : null}
              </p>
            )}
          </div>
        </section>
      )}

      {/* The paired-devices list — rename, "This device", revoke (DeviceList.tsx). */}
      <DeviceList devices={devices} loading={loading} onChanged={refresh} callerLimited={limited} callerDeviceId={callerDeviceId} />
      {/* This device's own closed-console notifications (ADR 0135 D10 / W2e). The push service
          comes from this device's own row in the list loaded above. */}
      <PushCard
        provider={devices.find((d) => d.id === currentDeviceId())?.push?.provider}
        onPair={limited ? undefined : () => void startPairing("device")}
        onChanged={() => void refresh()}
      />
      {showAdvanced && (
        // Rare admin tools, folded away so the device list comes first. Each row hides itself
        // when it has nothing to show, and the whole section goes when none would render.
        <Accordion className="devices-advanced" data-testid="devices-advanced">
          <AccordionItem title="Advanced">
            {canMint && (
              <section className="devices-advanced-row" data-testid="devices-advanced-token" aria-labelledby={mintHeadingId}>
                <h3 id={mintHeadingId} className="devices-push-heading">
                  Access token for a script
                </h3>
                <p className="setting-desc">
                  For a tool or script that needs to reach this agent without pairing. It can use
                  this agent but can&apos;t pair devices or change sign-in settings.
                </p>
                {!mintOpen && (
                  <div className="devices-hosts">
                    <Button
                      type="button"
                      variant="ghost"
                      onClick={() => {
                        setIssuedToken(null);
                        setMintName("");
                        setMintOpen(true);
                      }}
                      // Not while a code is live: the claim-poll reads any new row as the
                      // device that claimed it, and a minted token is a new row.
                      disabled={starting != null || pairing != null}
                    >
                      <KeyRound size={15} aria-hidden /> New access token
                    </Button>
                  </div>
                )}
                {mintOpen && (
                  <section className="devices-notice" aria-label="New access token">
                    <p className="setting-desc">
                      Name the token after the tool or script that will use it. It works only on this
                      agent.
                    </p>
                    <form
                      className="devices-rename"
                      onSubmit={(e) => {
                        e.preventDefault();
                        void mintToken();
                      }}
                    >
                      <Input
                        autoFocus
                        aria-label="Name for the new access token"
                        placeholder="e.g. CI uploader"
                        value={mintName}
                        required
                        maxLength={MAX_DEVICE_NAME}
                        onChange={(e) => setMintName(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === "Escape") {
                            // Close this field only — not the whole Settings overlay.
                            e.stopPropagation();
                            setMintOpen(false);
                            setMintName("");
                          }
                        }}
                      />
                      <Button type="submit" loading={minting} disabled={minting || !mintName.trim()}>
                        Create token
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        onClick={() => {
                          setMintOpen(false);
                          setMintName("");
                        }}
                        disabled={minting}
                      >
                        Cancel
                      </Button>
                    </form>
                  </section>
                )}
                {issuedToken && (
                  <section className="devices-notice" aria-label="New access token created">
                    <p className="setting-desc">
                      Here&apos;s the new token. <strong>Save it now</strong> — it isn&apos;t shown again.
                      Put it in the tool or script that needs to reach this agent; remove it from the
                      device list above to revoke it.
                    </p>
                    <div className="devices-token">
                      <code data-testid="minted-device-token">{issuedToken}</code>
                      <Button
                        type="button"
                        variant="ghost"
                        onClick={() => {
                          void copyText(issuedToken).then((ok) =>
                            toast(
                              ok
                                ? { title: "Token copied", message: "Keep it somewhere safe." }
                                : { tone: "error", title: "Couldn't copy the token", message: "Select it and copy it by hand." },
                            ),
                          );
                        }}
                      >
                        <Copy size={14} aria-hidden /> Copy
                      </Button>
                      <Button type="button" variant="ghost" onClick={() => setIssuedToken(null)}>
                        Dismiss
                      </Button>
                    </div>
                  </section>
                )}
              </section>
            )}
            {/* The agent's notification signing key: full-access sign-ins only, and nothing
                until a key exists (NotificationKeyCard.tsx). */}
            <NotificationKeyCard fullAccess={fullAccess} />
            <TapLog rows={taps.rows} reload={taps.reload} />
          </AccordionItem>
        </Accordion>
      )}
    </SettingsSubPanel>
  );
}
