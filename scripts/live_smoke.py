#!/usr/bin/env python3
"""CI live-smoke: boot the REAL server (lean `--ui none` tier) against a fake
OpenAI endpoint and drive a real A2A turn end-to-end.

This catches the green-but-wire-broken class that unit/mock tests miss — CRLF SSE
framing, A2A routing + version negotiation, the agent-card build, and lean-image
import gaps — by exercising the actual transport, not a mock. The fake model
(scripts/fake_openai_server.py) returns a canned completion so the turn reaches a
terminal state without a real gateway.

`--bin <path>` smokes a PyInstaller-frozen sidecar (the desktop build) instead of
`python -m server` — same wire checks, but against the actual frozen binary, so
per-platform under-collection fails CI instead of the first desktop user.

Exit 0 on success, non-zero (with a diagnostic) on any failure.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Windows consoles/pipes default to cp1252, which can't encode "✓" — the smoke
# then dies at its own success banner. Force UTF-8 (lossy on truly odd terminals).
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="protoAgent live-smoke")
    ap.add_argument(
        "--bin",
        dest="bin_path",
        default=None,
        help="smoke a frozen server binary (the desktop sidecar) instead of `python -m server`",
    )
    ap.add_argument(
        "--timeout",
        type=float,
        default=90.0,
        help="seconds to wait for /healthz (frozen onefile binaries self-extract on first boot)",
    )
    ap.add_argument(
        "--expect-console",
        action="store_true",
        help="boot `--ui console` (instead of the lean `none` tier) and assert /app/ "
        "serves the SPA — the desktop-sidecar contract (#2411): the frozen binary "
        "bundles apps/web/dist, so a paired phone can load the console from it",
    )
    return ap.parse_args()


def _wait_healthz(port: int, timeout: float = 90.0) -> bool:
    end = time.time() + timeout
    url = f"http://127.0.0.1:{port}/healthz"
    while time.time() < end:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(1.0)
    return False


def main() -> int:
    args = _parse_args()
    fake_port, agent_port = _free_port(), _free_port()
    # home_dir IS the instance root (PROTOAGENT_HOME): config lands at
    # <home>/config/langgraph-config.yaml, plugins at <home>/plugins, etc.
    home_dir = Path(tempfile.mkdtemp(prefix="smoke-home-"))
    # PROTOAGENT_HOME isolates only the INSTANCE tier. The box tier (host-config.yaml,
    # the Host cascade layer inherited by every instance on the machine) still resolves
    # to data_home() unless PROTOAGENT_BOX_ROOT says otherwise — so on a developer box
    # with a host-config, the smoke silently inherits it. A host-config that widens
    # `network.bind` makes the server refuse to boot here (no auth token is set), and
    # the smoke fails with "/healthz never returned 200" pointing at nothing. CI has no
    # such file, which is why this only ever bites locally.
    box_dir = Path(tempfile.mkdtemp(prefix="smoke-box-"))
    (home_dir / "config").mkdir(parents=True, exist_ok=True)
    (home_dir / "config" / "langgraph-config.yaml").write_text(
        "model:\n"
        "  name: protolabs/reasoning\n"
        f"  api_base: http://127.0.0.1:{fake_port}/v1\n"
        "middleware:\n  knowledge: false\n  scheduler: false\n"
    )
    env = {
        **os.environ,
        "OPENAI_API_KEY": "fake-smoke-key",
        "PROTOAGENT_HOME": str(home_dir),
        "PROTOAGENT_BOX_ROOT": str(box_dir),
        "PROTOAGENT_INSTANCE": "cismoke",
        "PROTOAGENT_HEADLESS_SETUP": "1",
        # PROTOAGENT_HOME/BOX_ROOT above isolate the INSTANCE/box config tiers, but the
        # spawned server still runs its normal at-boot fleet-discovery sweep, which
        # port-scans 127.0.0.1:7860-7910 regardless of instance isolation (#2651) — on a
        # dev host with a real protoAgent on 7870, an "isolated" smoke run was contacting
        # it. Disable just that automatic sweep for this spawned server; the smoke itself
        # never exercises fleet discovery, so nothing here is under test.
        "PROTOAGENT_DISCOVERY_DISABLE": "1",
        "PYTHONPATH": os.pathsep.join((str(ROOT / "src"), str(ROOT))),
    }

    ui_tier = "console" if args.expect_console else "none"
    if args.bin_path:
        # Frozen sidecar: run from a neutral cwd with no PYTHONPATH so the repo
        # checkout can't paper over PyInstaller under-collection — the desktop
        # app won't have the repo on disk either.
        env.pop("PYTHONPATH", None)
        agent_cmd = [str(Path(args.bin_path).resolve()), "--ui", ui_tier, "--port", str(agent_port)]
        agent_cwd = str(home_dir)
    else:
        agent_cmd = [sys.executable, "-m", "server", "--ui", ui_tier, "--port", str(agent_port)]
        agent_cwd = str(ROOT)

    fake = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "fake_openai_server.py"), str(fake_port)])
    agent = subprocess.Popen(agent_cmd, cwd=agent_cwd, env=env)
    try:
        if not _wait_healthz(agent_port, timeout=args.timeout):
            print("FAIL: /healthz never returned 200 (server did not become ready)")
            return 1
        print("ok: /healthz 200 (lean server booted + graph compiled)")

        # A healthy server can still have failed plugin imports. Check the actual
        # frozen runtime, where path-loaded plugins cannot see the build environment.
        if args.bin_path:
            with urllib.request.urlopen(f"http://127.0.0.1:{agent_port}/api/runtime/status", timeout=15) as r:
                plugins = json.load(r)["plugins"]
            swarms = next((p for p in plugins if p["id"] == "swarms"), None)
            if not swarms or not swarms.get("loaded") or swarms.get("error"):
                reason = (swarms or {}).get("error") or "missing or disabled"
                print(f"FAIL: bundled Swarms plugin did not load ({reason})")
                return 1
            print("ok: bundled Swarms plugin loaded")

        if args.expect_console:
            # The desktop-sidecar contract (#2411): /app serves the bundled SPA.
            # 200 here is only reachable when mount_react_app found dist/index.html
            # — a 404 means the freeze ran before the web build (ordering bug).
            with urllib.request.urlopen(f"http://127.0.0.1:{agent_port}/app/", timeout=5) as r:
                page = r.read().decode("utf-8", errors="replace")
                assert r.status == 200, f"/app/ returned {r.status}"
            assert "<div id=" in page, "/app/ did not serve the SPA index"
            print("ok: /app/ serves the bundled console SPA")

        # Agent card serves + has identity.
        with urllib.request.urlopen(f"http://127.0.0.1:{agent_port}/.well-known/agent-card.json", timeout=5) as r:
            card = json.loads(r.read())
        assert card.get("name"), "agent card has no name"
        assert card.get("skills"), "agent card has no skills"
        print(f"ok: agent card serves (name={card['name']}, skills={[s.get('id') for s in card['skills']]})")

        # Real A2A streaming turn over the actual transport.
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": "smoke",
                "method": "SendStreamingMessage",
                "params": {
                    "message": {
                        "role": "ROLE_USER",
                        "parts": [{"text": "ping"}],
                        "messageId": "m1",
                        "contextId": "smoke",
                    }
                },
            }
        ).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{agent_port}/a2a",
            data=body,
            headers={"A2A-Version": "1.0", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read().decode("utf-8", "replace")

        assert "data:" in raw, f"no SSE data frames in response: {raw[:300]!r}"
        terminal = "COMPLETED" in raw or "live smoke ok" in raw or '"artifact' in raw.lower()
        assert terminal, f"no terminal/answer frame; first 600 chars: {raw[:600]!r}"
        print("ok: A2A SendStreamingMessage turn decoded + reached a terminal frame")

        # Classic v0.3 vocabulary on the SAME endpoint (#1854): a2a-sdk 1.1.0
        # renamed the JSON-RPC methods, and without enable_v0_3_compat the whole
        # fleet's `message/send` clients got -32601. Pin that the compat adapter
        # stays mounted — the method must DISPATCH (any real turn outcome is
        # fine; a -32601 error means the adapter fell off).
        legacy = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": "smoke-v03",
                "method": "message/send",
                "params": {
                    "message": {
                        "role": "user",
                        "parts": [{"kind": "text", "text": "ping"}],
                        "messageId": "m2",
                        "contextId": "smoke-v03",
                    }
                },
            }
        ).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{agent_port}/a2a",
            data=legacy,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            legacy_raw = r.read().decode("utf-8", "replace")
        assert "-32601" not in legacy_raw and "Method not found" not in legacy_raw, (
            f"classic message/send got Method-not-found — v0.3 compat is off (#1854): {legacy_raw[:300]!r}"
        )
        print("ok: classic v0.3 message/send still dispatches (compat adapter mounted)")
        print("\nLIVE SMOKE PASSED ✓")
        return 0
    except Exception as e:  # noqa: BLE001 — smoke must report, not traceback-crash
        print(f"FAIL: {type(e).__name__}: {e}")
        return 1
    finally:
        for p in (agent, fake):
            p.terminate()
            try:
                p.wait(timeout=5)
            except Exception:
                p.kill()


if __name__ == "__main__":
    sys.exit(main())
