"""OS-level autostart for the protoAgent server.

Hooks the server into the OS so it launches on user login:

- macOS — a per-user LaunchAgent plist in ``~/Library/LaunchAgents``,
  which launchd loads at the next login.
- Linux — a systemd *user* unit (``systemctl --user enable``).
  A user unit starts at login; ``loginctl enable-linger <user>`` is
  needed for it to start at boot before anyone logs in.
- Windows — a Task Scheduler task with a logon trigger, registered
  from an XML task definition via ``schtasks /Create /XML``.

Design notes:

- The source of truth for "should autostart be on?" is
  ``runtime.autostart_on_boot`` in ``langgraph-config.yaml``. This
  module only installs / removes the OS artifact — it doesn't
  decide policy. The wizard and drawer toggle the YAML value and
  call these functions to bring the OS state in sync.

- ``sys.executable`` is captured at install time so reinstalling
  after a venv rebuild picks up the new interpreter path. If a user
  recreates their venv without reinstalling, the OS artifact keeps
  pointing at the stale path and will fail at next login — noisy
  log but not catastrophic. Documented in the docs.

- Install is idempotent: ``install_autostart`` overwrites any
  prior plist / unit / task so the same artifact always reflects
  current state, no stale entries piling up.

- Neither install nor uninstall starts or stops a server. They run
  INSIDE the server that handles the setting: install registers for
  the NEXT login only (starting a job now would launch a second server
  that can't bind the port and is retried forever), and uninstall
  removes the registration without stopping the job (``systemctl
  disable --now``, ``schtasks /End`` and ``launchctl unload`` would all
  kill the very server doing the uninstall when it was started by the
  OS artifact).
"""

from __future__ import annotations

import os
import platform
import re
import shlex
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

REPO_ROOT = Path(__file__).resolve().parents[1]  # import root (src/ in a checkout)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _launchd_path() -> str:
    """The PATH a launchd-started agent gets: launchd's minimal set plus the per-user
    tool dirs a login shell would add — `~/.cargo/bin` (beads-rust `br`), `~/.local/bin`
    (pip/npm `--user` installs: `gh`, ACP adapters), Homebrew. A launchd job inherits no
    shell, so without these the board and coder delegates fail "not on PATH"."""
    import os

    home = os.path.expanduser("~")
    dirs = ["/usr/local/bin", "/usr/bin", "/bin", "/opt/homebrew/bin", f"{home}/.cargo/bin", f"{home}/.local/bin"]
    return ":".join(dict.fromkeys(dirs))


def _systemd_path() -> str:
    """The PATH the systemd user unit sets: the FHS system dirs (what the
    user manager's own default PATH holds, sbin included) plus the per-user
    tool dirs a login shell would add — `~/.local/bin`, `~/.cargo/bin` — and
    Linuxbrew. A user service inherits no shell profile, so without these
    the board and coder delegates fail "not on PATH". No macOS dirs
    (``/opt/homebrew``); that set is :func:`_launchd_path`'s."""
    home = os.path.expanduser("~")
    dirs = [
        "/usr/local/sbin",
        "/usr/local/bin",
        "/usr/sbin",
        "/usr/bin",
        "/sbin",
        "/bin",
        f"{home}/.local/bin",
        f"{home}/.cargo/bin",
        "/home/linuxbrew/.linuxbrew/bin",
    ]
    return ":".join(dict.fromkeys(dirs))


# Where the user turns on "launch the desktop app at sign-in" instead.
_LOGIN_ITEMS = {
    "Darwin": "System Settings > General > Login Items",
    "Windows": "Settings > Apps > Startup",
    "Linux": "your desktop's autostart (startup applications) settings",
}

_TRUTHY = {"1", "true", "yes", "on"}


def _autostart_blocked_reason() -> str:
    """Why OS autostart must not be installed for THIS server, or ``""``.

    Something else already starts the server in two cases, and an OS
    artifact running ``sys.executable -m server`` on top of it would start a
    second server on the same port (or crash-loop under KeepAlive /
    Restart=on-failure):

    - a fleet member — the hub's supervisor starts it
      (``PROTOAGENT_FLEET_MEMBER=1``, graph/fleet/supervisor.py);
    - the desktop app's sidecar — the app spawns its bundled, PyInstaller-
      frozen server (``PROTOAGENT_PARENT_PID`` set, ``sys.frozen``).

    Fleet members are checked first: they inherit ``PROTOAGENT_PARENT_PID``
    too. Reads the env directly — infra must not import graph.config_load.
    """
    if os.environ.get("PROTOAGENT_FLEET_MEMBER", "").strip().lower() in _TRUTHY:
        return (
            "this agent is a fleet member — the hub starts it (fleet.autostart), "
            "so OS autostart is not used"
        )
    if os.environ.get("PROTOAGENT_PARENT_PID", "").strip() or getattr(sys, "frozen", False):
        where = _LOGIN_ITEMS.get(platform.system(), "your operating system's login items")
        return (
            "this server is started by the protoAgent desktop app — to start it when you "
            f"sign in, add the protoAgent app in {where}"
        )
    return ""


def _platform_supported() -> tuple[bool, str]:
    """Is this OS one we have an autostart mechanism for?"""
    system = platform.system()
    if system in ("Darwin", "Linux", "Windows"):
        return True, ""
    return False, f"autostart not implemented for platform {system!r}"


def autostart_supported() -> tuple[bool, str]:
    """Is this platform a supported autostart target?

    Returns ``(True, "")`` on supported platforms, ``(False, reason)``
    otherwise. Wizard / drawer check this before offering the toggle.
    Also ``(False, reason)`` when something else already starts this server
    (desktop app, fleet hub) — see :func:`_autostart_blocked_reason`.
    """
    ok, reason = _platform_supported()
    if not ok:
        return False, reason
    blocked = _autostart_blocked_reason()
    if blocked:
        return False, blocked
    return True, ""


def install_autostart(agent_name: str = "protoagent", port: int = 7870) -> tuple[bool, str]:
    """Install the OS artifact that runs the server on user login.

    Returns ``(ok, message)``. On success, ``message`` is a short
    human-readable note the UI can display; on failure it's the
    actual error (permission denied, launchctl exit code, etc).
    Refused — nothing written, no OS tool run — where something else
    already starts this server (desktop app, fleet hub).
    """
    ok, reason = autostart_supported()
    if not ok:
        return False, reason

    system = platform.system()
    if system == "Darwin":
        return _install_macos_launchagent(agent_name, port)
    if system == "Linux":
        return _install_linux_systemd_unit(agent_name, port)
    if system == "Windows":
        return _install_windows_task(agent_name, port)
    return False, "unreachable"  # autostart_supported already rejected


def uninstall_autostart(agent_name: str = "protoagent") -> tuple[bool, str]:
    """Remove the OS autostart artifact. Safe to call when nothing
    is installed — returns success in that case. Works even where install
    is refused (desktop app, fleet member) so an old install can be removed.
    """
    ok, reason = _platform_supported()
    if not ok:
        return False, reason

    system = platform.system()
    if system == "Darwin":
        return _uninstall_macos_launchagent(agent_name)
    if system == "Linux":
        return _uninstall_linux_systemd_unit(agent_name)
    if system == "Windows":
        return _uninstall_windows_task(agent_name)
    return False, "unreachable"


def autostart_status(agent_name: str = "protoagent") -> dict:
    """Report current on-disk state for diagnostics.

    The UI uses this to render accurate "autostart is currently
    on/off" without having to remember what it last wrote. Where install
    is refused (desktop app, fleet member) it still reports the on-disk
    state, with ``supported: False`` and the ``reason``.
    """
    ok, reason = _platform_supported()
    if not ok:
        return {"supported": False, "installed": False, "reason": reason}
    blocked = _autostart_blocked_reason()
    extra = {"supported": False, "reason": blocked} if blocked else {}
    return {**_platform_status(agent_name), **extra}


def _platform_status(agent_name: str) -> dict:
    system = platform.system()
    if system == "Darwin":
        plist = _macos_plist_path(agent_name)
        return {
            "supported": True,
            "installed": plist.exists(),
            "plist_path": str(plist),
            "python": sys.executable,
            "server_package": str(REPO_ROOT / "server"),
        }
    if system == "Linux":
        unit = _linux_unit_path(agent_name)
        return {
            "supported": True,
            "installed": unit.exists(),
            "unit_path": str(unit),
            "python": sys.executable,
            "server_package": str(REPO_ROOT / "server"),
            "note": _LINGER_NOTE,
        }
    if system == "Windows":
        task = _autostart_label(agent_name)
        state, out = _windows_task_state(task)
        status = {
            "supported": True,
            "installed": state == "present",
            "task_name": task,
            "python": sys.executable,
            "server_package": str(REPO_ROOT / "server"),
        }
        if state == "unknown":
            status["error"] = f"could not query the task: {out}"
        return status
    return {"supported": False, "installed": False, "reason": "unreachable"}


# ---------------------------------------------------------------------------
# macOS — LaunchAgent plist
# ---------------------------------------------------------------------------


_SAFE_LABEL_RE = re.compile(r"[^a-z0-9_.-]+")


def _autostart_label(agent_name: str) -> str:
    """The artifact name on every platform — the LaunchAgent label, the systemd
    unit's basename and the Task Scheduler task name. Namespaced so it doesn't
    collide with system labels.

    Sanitizes the input: only ``[a-z0-9_.-]`` survive. Leading / trailing
    dots and hyphens are stripped so the resulting filename can't be
    a hidden file or look like a path-segment. Path-traversal
    characters like ``/`` and ``..`` are filtered here rather than at
    the filesystem layer so ``install_autostart(agent_name="../../x")``
    can't escape ``~/Library/LaunchAgents/`` (or the systemd user unit dir,
    or the Windows autostart dir).
    """
    sanitized = _SAFE_LABEL_RE.sub("-", agent_name.lower()).strip("-.")
    if not sanitized:
        sanitized = "protoagent"
    return f"ai.protolabs.{sanitized}"


def _macos_plist_path(agent_name: str) -> Path:
    home = Path.home()
    return home / "Library" / "LaunchAgents" / f"{_autostart_label(agent_name)}.plist"


def _install_macos_launchagent(agent_name: str, port: int) -> tuple[bool, str]:
    """Write the plist into ``~/Library/LaunchAgents``; run no ``launchctl``.

    launchd loads every plist in that directory at login, so the job
    starts at the NEXT login. No ``launchctl load`` now: with
    ``RunAtLoad`` it would start a second server beside the one handling
    this request. No ``launchctl unload`` of a prior incarnation either:
    unloading a loaded job stops it, and that job may be this server.
    Overwriting the file is idempotent; launchd reads it at next login.
    """
    python = sys.executable
    server_pkg = REPO_ROOT / "server" / "__init__.py"
    if not server_pkg.exists():
        return False, f"server package not found at {server_pkg}"

    label = _autostart_label(agent_name)
    plist_path = _macos_plist_path(agent_name)
    log_dir = REPO_ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    plist = _render_launchagent_plist(
        label=label,
        python=python,
        port=port,
        working_dir=str(REPO_ROOT),
        agent_name=agent_name,
        stdout_log=str(log_dir / "autostart.out.log"),
        stderr_log=str(log_dir / "autostart.err.log"),
    )

    try:
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        plist_path.write_text(plist, encoding="utf-8")
    except OSError as e:
        return False, f"failed to write {plist_path}: {e}"

    return True, (
        f"installed • {plist_path.name} • runs `{shlex.quote(python)} -m server` "
        f"{_NEXT_LOGIN}"
    )


def _uninstall_macos_launchagent(agent_name: str) -> tuple[bool, str]:
    """Remove the plist; run no ``launchctl``.

    ``launchctl unload`` (and ``bootout``/``remove``) stops a loaded job —
    launchd sends it SIGTERM — and when this server was started at login
    by the job, that kills the server handling this request. Deleting the
    file is enough: launchd only reads ``~/Library/LaunchAgents`` at login,
    so nothing starts at the next login. Until then a job loaded at this
    login stays loaded, so launchd still restarts a crash this session.
    """
    plist_path = _macos_plist_path(agent_name)
    if not plist_path.exists():
        return True, "autostart was not installed"

    try:
        plist_path.unlink()
    except OSError as e:
        return False, f"failed to remove plist: {e}"

    return True, f"uninstalled • removed {plist_path.name}"


def _render_launchagent_plist(
    *,
    label: str,
    python: str,
    port: int,
    working_dir: str,
    agent_name: str,
    stdout_log: str,
    stderr_log: str,
) -> str:
    """Render the plist XML.

    Every interpolated string is XML-escaped because several fields
    (``agent_name`` most notably) come from user input — a wizard
    user who names their agent ``bad<name>`` or ``me & co`` would
    otherwise produce a malformed or injection-vulnerable plist.
    ``port`` is an int so it's safe as-is, but we coerce+escape it
    anyway for consistency.

    ADR 0023: the server is launched as a module (``python -m server``),
    not the deleted single-file ``server.py``. ``WorkingDirectory`` is the
    repo root (``python -m`` puts the cwd on ``sys.path``) and
    ``PYTHONPATH`` is set to it as well — same belt-and-braces as
    ``entrypoint.sh`` — so the ``server`` package and its sibling
    top-level modules (``paths``, ``events``, ``graph``, …) resolve.
    """
    e = xml_escape
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{e(label)}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{e(python)}</string>
        <string>-m</string>
        <string>server</string>
        <string>--port</string>
        <string>{e(str(port))}</string>
    </array>
    <key>WorkingDirectory</key>
    <string>{e(working_dir)}</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>AGENT_NAME</key>
        <string>{e(agent_name)}</string>
        <key>PATH</key>
        <string>{e(_launchd_path())}</string>
        <key>PYTHONPATH</key>
        <string>{e(working_dir)}</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <dict>
        <key>SuccessfulExit</key>
        <false/>
    </dict>
    <key>StandardOutPath</key>
    <string>{e(stdout_log)}</string>
    <key>StandardErrorPath</key>
    <string>{e(stderr_log)}</string>
</dict>
</plist>
"""


# ---------------------------------------------------------------------------
# Shared helpers (Linux + Windows)
# ---------------------------------------------------------------------------


_NEXT_LOGIN = "at your next login (nothing is started now)"

_LINGER_NOTE = (
    "the unit starts when you log in; run `loginctl enable-linger $USER` "
    "once to also start it at boot before you log in"
)


def _run(cmd: list[str]) -> tuple[int, str]:
    """Run an OS tool, returning ``(returncode, output)``.

    A missing binary (no ``systemctl`` in a container, no ``schtasks``)
    comes back as exit 127 with the OSError text instead of raising, so
    callers turn it into a readable ``(False, message)``.
    """
    try:
        result = subprocess.run(cmd, capture_output=True, check=False)
    except OSError as e:
        return 127, str(e)
    out = (result.stderr or b"").decode("utf-8", errors="replace").strip() or (
        result.stdout or b""
    ).decode("utf-8", errors="replace").strip()
    return result.returncode, out


def _log_paths() -> tuple[str, str]:
    """The same stdout/stderr log files the LaunchAgent writes."""
    log_dir = REPO_ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return str(log_dir / "autostart.out.log"), str(log_dir / "autostart.err.log")


# ---------------------------------------------------------------------------
# Linux — systemd user unit
# ---------------------------------------------------------------------------


def _linux_unit_name(agent_name: str) -> str:
    return f"{_autostart_label(agent_name)}.service"


def _linux_unit_path(agent_name: str) -> Path:
    """``$XDG_CONFIG_HOME/systemd/user/<label>.service`` (``~/.config`` by
    default) — the per-user unit directory ``systemctl --user`` reads."""
    config_home = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(config_home) / "systemd" / "user" / _linux_unit_name(agent_name)


def _systemd_escape(value: str, *, exec_arg: bool = False) -> str:
    """Escape a value for a unit file line.

    Newlines would end the directive (and let a hostile agent name inject
    new ones), so they collapse to spaces. ``%`` starts a specifier in every
    directive we write, so it doubles; ``$`` is variable expansion only in
    ``ExecStart=`` arguments.
    """
    value = value.replace("\r", " ").replace("\n", " ").replace("%", "%%")
    if exec_arg:
        value = value.replace("$", "$$")
    return value


def _systemd_quote(value: str, *, exec_arg: bool = False) -> str:
    """Double-quote a value per systemd's C-style quoting rules."""
    value = _systemd_escape(value, exec_arg=exec_arg).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{value}"'


def _render_systemd_unit(
    *,
    python: str,
    port: int,
    working_dir: str,
    agent_name: str,
    stdout_log: str,
    stderr_log: str,
) -> str:
    """Render the systemd user unit — the Linux twin of the plist.

    ``Restart=on-failure`` mirrors ``KeepAlive.SuccessfulExit=false``: a
    crash is restarted, a clean exit (operator quit) is not.
    ``StartLimitIntervalSec=0`` keeps systemd from giving up after a burst
    of failures, matching launchd's throttled-but-endless retries.
    ``WantedBy=default.target`` is what makes the user manager start it at
    login (or at boot with lingering enabled).
    """
    q = _systemd_quote
    exec_start = " ".join(
        q(a, exec_arg=True) for a in (python, "-m", "server", "--port", str(int(port)))
    )
    return f"""# Generated by protoAgent autostart (runtime.autostart_on_boot).
# Rewritten on every install; removed on uninstall.
[Unit]
Description={_systemd_escape(f"protoAgent server ({agent_name})")}
After=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory={_systemd_escape(working_dir)}
Environment={q("AGENT_NAME=" + agent_name)}
Environment={q("PATH=" + _systemd_path())}
Environment={q("PYTHONPATH=" + working_dir)}
ExecStart={exec_start}
Restart=on-failure
RestartSec=10
StandardOutput=append:{_systemd_escape(stdout_log)}
StandardError=append:{_systemd_escape(stderr_log)}

[Install]
WantedBy=default.target
"""


def _install_linux_systemd_unit(agent_name: str, port: int) -> tuple[bool, str]:
    """Write the unit, ``daemon-reload``, then ``enable`` it (no ``--now``).

    ``enable`` only links the unit into ``default.target.wants`` so it
    starts at the next login; nothing is started now (a second server
    could not bind the port and ``Restart=on-failure`` would retry it
    forever). Idempotent: the unit file is overwritten and ``enable`` is
    a no-op for an already-enabled unit. A running instance is never
    restarted — the caller is often that very process.
    """
    python = sys.executable
    server_pkg = REPO_ROOT / "server" / "__init__.py"
    if not server_pkg.exists():
        return False, f"server package not found at {server_pkg}"

    unit_name = _linux_unit_name(agent_name)
    unit_path = _linux_unit_path(agent_name)
    stdout_log, stderr_log = _log_paths()
    unit = _render_systemd_unit(
        python=python,
        port=port,
        working_dir=str(REPO_ROOT),
        agent_name=agent_name,
        stdout_log=stdout_log,
        stderr_log=stderr_log,
    )
    try:
        unit_path.parent.mkdir(parents=True, exist_ok=True)
        unit_path.write_text(unit, encoding="utf-8")
    except OSError as e:
        return False, f"failed to write {unit_path}: {e}"

    rc, out = _run(["systemctl", "--user", "daemon-reload"])
    if rc != 0:
        return False, f"unit written but `systemctl --user daemon-reload` failed: {out or f'exit={rc}'}"
    rc, out = _run(["systemctl", "--user", "enable", unit_name])
    if rc != 0:
        return False, f"unit written but `systemctl --user enable` failed: {out or f'exit={rc}'}"

    return True, (
        f"installed • {unit_name} • runs `{shlex.quote(python)} -m server` {_NEXT_LOGIN} • {_LINGER_NOTE}"
    )


def _uninstall_linux_systemd_unit(agent_name: str) -> tuple[bool, str]:
    unit_name = _linux_unit_name(agent_name)
    unit_path = _linux_unit_path(agent_name)
    if not unit_path.exists():
        return True, "autostart was not installed"

    # Best effort: a missing user bus must not strand the unit file.
    # No --now: that stops the unit, which may be this very server.
    _run(["systemctl", "--user", "disable", unit_name])
    try:
        unit_path.unlink()
    except OSError as e:
        return False, f"failed to remove unit: {e}"
    _run(["systemctl", "--user", "daemon-reload"])

    return True, f"uninstalled • removed {unit_name}"


# ---------------------------------------------------------------------------
# Windows — Task Scheduler (schtasks + XML task definition)
# ---------------------------------------------------------------------------


def _windows_autostart_dir() -> Path:
    """Per-user dir for the generated launcher and task XML."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "protoAgent" / "autostart"


def _windows_launcher_path(agent_name: str) -> Path:
    return _windows_autostart_dir() / f"{_autostart_label(agent_name)}.py"


def _windows_xml_path(agent_name: str) -> Path:
    return _windows_autostart_dir() / f"{_autostart_label(agent_name)}.xml"


def _windows_python(python: str) -> str:
    """Prefer the windowless ``pythonw.exe`` beside ``sys.executable`` so a
    logon start doesn't open a console window (closing it would kill the
    server). Falls back to ``sys.executable`` itself."""
    candidate = Path(python).with_name("pythonw.exe")
    if Path(python).name.lower() == "python.exe" and candidate.exists():
        return str(candidate)
    return python


def _windows_user() -> str:
    user = os.environ.get("USERNAME", "")
    domain = os.environ.get("USERDOMAIN", "")
    return f"{domain}\\{user}" if domain and user else user


# What `schtasks` prints for a task that isn't registered ("ERROR: The system
# cannot find the file specified." / "...does not exist..."). English only:
# a localized message is treated as unknown, never as "not installed".
_SCHTASKS_NOT_FOUND_RE = re.compile(r"cannot find|does not exist", re.IGNORECASE)


def _windows_task_state(task_name: str) -> tuple[str, str]:
    """``("present" | "absent" | "unknown", output)`` for the task.

    ``schtasks /Query`` exits 1 both for a missing task and for real errors
    (access denied, Task Scheduler service down), and exit 127 means
    ``schtasks`` itself is missing. Only a recognised not-found message is
    "absent"; anything else is "unknown", so uninstall never reports success
    for a task it could not see.
    """
    rc, out = _run(["schtasks", "/Query", "/TN", task_name])
    if rc == 0:
        return "present", out
    if rc != 127 and _SCHTASKS_NOT_FOUND_RE.search(out or ""):
        return "absent", out
    return "unknown", out or f"exit={rc}"


def _render_windows_launcher(
    *,
    port: int,
    working_dir: str,
    agent_name: str,
    stdout_log: str,
    stderr_log: str,
) -> str:
    """Render the Python launcher the task runs.

    Task Scheduler has no per-task environment block and no stdout
    redirection, so this script does what the plist's
    ``EnvironmentVariables`` / ``StandardOutPath`` do, then runs the
    server exactly as ``python -m server`` would. Every value is a
    ``repr()`` literal, so an agent name can't inject code. ``PATH`` is the
    logged-on user's own (the task runs with their interactive token).
    """
    return f"""# Generated by protoAgent autostart (runtime.autostart_on_boot).
# Rewritten on every install; removed on uninstall.
import os
import runpy
import sys

WORKING_DIR = {working_dir!r}
os.chdir(WORKING_DIR)
os.environ["AGENT_NAME"] = {agent_name!r}
os.environ["PYTHONPATH"] = os.pathsep.join(p for p in (WORKING_DIR, os.environ.get("PYTHONPATH", "")) if p)
sys.path.insert(0, WORKING_DIR)

_out = open({stdout_log!r}, "a", buffering=1, encoding="utf-8", errors="replace")
_err = open({stderr_log!r}, "a", buffering=1, encoding="utf-8", errors="replace")
for _fd, _f in ((1, _out), (2, _err)):
    try:
        os.dup2(_f.fileno(), _fd)
    except OSError:
        pass
sys.stdout, sys.stderr = _out, _err

sys.argv = ["server", "--port", {str(int(port))!r}]
runpy.run_module("server", run_name="__main__", alter_sys=True)
"""


def _render_windows_task_xml(
    *,
    task_name: str,
    python: str,
    launcher: str,
    working_dir: str,
    user: str,
) -> str:
    """Render the Task Scheduler XML definition.

    - ``LogonTrigger`` scoped to the installing user (an any-user logon
      trigger needs admin) — the twin of ``RunAtLoad``.
    - ``InteractiveToken`` runs as that user without storing a password.
    - ``RestartOnFailure`` (every minute, up to 999 times — the schema
      maximum) is the twin of ``KeepAlive.SuccessfulExit=false``.
    - ``ExecutionTimeLimit PT0S`` = no time limit (the default kills a
      task after 72h); battery settings off so a laptop runs it too.
    - ``MultipleInstancesPolicy IgnoreNew`` keeps a re-install's
      ``/Run`` from starting a second server.
    """
    e = xml_escape
    user_xml = f"<UserId>{e(user)}</UserId>" if user else ""
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>{e(f"protoAgent server ({task_name}), runtime.autostart_on_boot")}</Description>
    <URI>\\{e(task_name)}</URI>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      {user_xml}
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      {user_xml}
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>999</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{e(python)}</Command>
      <Arguments>{e(f'"{launcher}"')}</Arguments>
      <WorkingDirectory>{e(working_dir)}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _install_windows_task(agent_name: str, port: int) -> tuple[bool, str]:
    """Write the launcher + XML and ``schtasks /Create /XML … /F``; no ``/Run``.

    The logon trigger starts the task at the next sign-in; nothing is
    started now (a second server could not bind the port). ``/F``
    replaces any prior definition, so a repeated install is idempotent.
    The XML is written UTF-16 with a BOM — the encoding ``schtasks /XML``
    reliably accepts.
    """
    python = sys.executable
    server_pkg = REPO_ROOT / "server" / "__init__.py"
    if not server_pkg.exists():
        return False, f"server package not found at {server_pkg}"

    task_name = _autostart_label(agent_name)
    launcher_path = _windows_launcher_path(agent_name)
    xml_path = _windows_xml_path(agent_name)
    stdout_log, stderr_log = _log_paths()
    launcher = _render_windows_launcher(
        port=port,
        working_dir=str(REPO_ROOT),
        agent_name=agent_name,
        stdout_log=stdout_log,
        stderr_log=stderr_log,
    )
    xml = _render_windows_task_xml(
        task_name=task_name,
        python=_windows_python(python),
        launcher=str(launcher_path),
        working_dir=str(REPO_ROOT),
        user=_windows_user(),
    )
    try:
        launcher_path.parent.mkdir(parents=True, exist_ok=True)
        launcher_path.write_text(launcher, encoding="utf-8")
        xml_path.write_text(xml, encoding="utf-16")
    except OSError as e:
        return False, f"failed to write task files under {launcher_path.parent}: {e}"

    rc, out = _run(["schtasks", "/Create", "/TN", task_name, "/XML", str(xml_path), "/F"])
    if rc != 0:
        return False, f"schtasks /Create failed: {out or f'exit={rc}'}"

    return True, f"installed • task {task_name} • runs `{shlex.quote(python)} -m server` {_NEXT_LOGIN}"


def _uninstall_windows_task(agent_name: str) -> tuple[bool, str]:
    task_name = _autostart_label(agent_name)
    leftovers = (_windows_launcher_path(agent_name), _windows_xml_path(agent_name))

    def _remove_leftovers() -> None:
        for path in leftovers:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass  # best effort: the task itself is already gone

    state, query_out = _windows_task_state(task_name)
    if state == "absent":
        _remove_leftovers()
        return True, "autostart was not installed"

    # "present" or "unknown": try the removal either way — an unknown query
    # result must not be mistaken for "nothing installed". No /End: that
    # kills a running instance — possibly this server, before /Delete runs.
    rc, out = _run(["schtasks", "/Delete", "/TN", task_name, "/F"])
    if rc != 0:
        if state == "unknown":
            return False, (
                f"could not confirm the task is removed: schtasks /Query: {query_out}; "
                f"schtasks /Delete: {out or f'exit={rc}'}"
            )
        return False, f"schtasks /Delete failed: {out or f'exit={rc}'}"
    _remove_leftovers()
    return True, f"uninstalled • removed task {task_name}"
