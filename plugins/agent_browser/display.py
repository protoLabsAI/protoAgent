"""macOS: Chrome can't capture a page while the display is asleep.

Measured on Chrome 149 / agent-browser 0.45 (2026-12-16). With the Mac's display asleep,
Chrome, headless included, gets no frames. Its frame clock follows the display, so
``Page.captureScreenshot`` never returns. The CLI gives up when its socket read timeout
expires (at least 30 s), and macOS reports that as
``Failed to read: Resource temporarily unavailable (os error 35)``. Reading the page
(eval, snapshot, get text) still works, because it needs no frame. The hub's 9 am job hit
this every day while the display was off.

What was tried, with the display really asleep:

* ``--disable-gpu-vsync``, ``--disable-gpu``, ``--disable-gpu-compositing``: still hang.
* ``--disable-frame-rate-limit``: captures work, but every open page then renders nonstop
  (176-288 % CPU idle), and browsers stay open indefinitely. Not acceptable.
* Waking the display while a browser that lost it is open: still hangs, so Chrome doesn't
  recover.
* **Waking the display BEFORE Chrome launches: captures work.** ``browser_open`` does that
  (:func:`wake_if_asleep`). A browser that was already open when the display slept
  can't be repaired in place. :func:`explain_capture_timeout` tells the agent to close
  and reopen it, which goes through the wake again. The Preview / Browser panel stream does
  the same when an armed screencast sends no first frame although the page answers
  (``browser_panel._relaunch``): by itself once when only that page is open, else behind
  a Reopen browser button.

Everything here does nothing off macOS.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import subprocess
import sys
import time

log = logging.getLogger(__name__)

_CG = None  # CoreGraphics handle, loaded once; False when unavailable


def _is_mac() -> bool:
    return sys.platform == "darwin"


def _coregraphics():
    global _CG
    if _CG is None:
        try:
            lib = ctypes.CDLL(ctypes.util.find_library("CoreGraphics") or "CoreGraphics")
            lib.CGMainDisplayID.restype = ctypes.c_uint32
            lib.CGDisplayIsAsleep.argtypes = [ctypes.c_uint32]
            lib.CGDisplayIsAsleep.restype = ctypes.c_bool
            _CG = lib
        except (OSError, AttributeError) as e:
            log.debug("CoreGraphics unavailable, display-sleep checks off: %s", e)
            _CG = False
    return _CG or None


def asleep() -> bool:
    """True when this Mac's main display is asleep. Always False elsewhere or when the
    state can't be read, so a failed check never blocks a browser call."""
    if not _is_mac():
        return False
    cg = _coregraphics()
    if cg is None:
        return False
    try:
        return bool(cg.CGDisplayIsAsleep(cg.CGMainDisplayID()))
    except Exception:  # noqa: BLE001 — a check, never a failure
        return False


def wake_if_asleep(wait_s: float = 3.0) -> bool:
    """Wake the display (macOS ``caffeinate -u``, which declares user activity) when it's
    asleep, then wait up to ``wait_s`` for it to come on. Returns True when it was asleep.
    It lights the screen for a moment and then the display sleeps again after its usual
    idle time. That's enough: the browser only needs it when it launches."""
    if not asleep():
        return False
    try:
        subprocess.Popen(["caffeinate", "-u", "-t", "2"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        log.warning("Could not wake the display for the browser: %s", e)
        return True
    deadline = time.monotonic() + wait_s
    while asleep() and time.monotonic() < deadline:
        time.sleep(0.1)
    log.info("Woke the display before launching the browser (Chrome can't capture while it's asleep)")
    return True


# What the CLI prints when its read from the daemon times out (EAGAIN: 35 on macOS).
_READ_TIMEOUT = "Failed to read: Resource temporarily unavailable (os error 35)"


def explain_capture_timeout(out: str, verb: str) -> str:
    """Replace the CLI's socket-timeout error on a capture with what actually happened and
    what to do about it. Leaves every other output unchanged."""
    if not _is_mac() or _READ_TIMEOUT not in (out or ""):
        return out
    return (f"Error: browser_{verb} timed out because Chrome produced no frame to capture. On a "
            "Mac that happens when the display went to sleep while this browser was open: "
            "Chrome stops drawing and doesn't recover. Reading the page (browser_snapshot, "
            "browser_eval) still works. To capture, call browser_close, then browser_open the "
            f"page again (that wakes the display before the browser starts), then browser_{verb}. "
            f"(CLI said: {_READ_TIMEOUT})")
