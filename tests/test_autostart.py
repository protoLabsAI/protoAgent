"""Autostart artifacts — LaunchAgent, systemd user unit, Task Scheduler task.

ADR 0023 promoted the single-file ``server.py`` into the ``server/``
package; ``autostart.py`` kept launching the deleted file, which made
the feature dead (the install-time exists() check always failed) and
left any legacy plist crash-looping at login. These tests pin the
plist to the ``python -m server`` module launch so a future rename
can't silently regress the launcher again, and exercise the
install-time existence check against the package layout.
"""

from __future__ import annotations

import configparser
import json
import plistlib
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

from infra import autostart

# Every test here renders or installs an OS-specific autostart artifact (plist,
# systemd unit, Task Scheduler XML), several of them for an OS other than the
# host's; the Windows PR lane runs them so a host-path leak shows up there, not
# only in the nightly full suite.
pytestmark = pytest.mark.platform_sensitive


@pytest.fixture(autouse=True)
def _not_desktop_or_fleet(monkeypatch):
    """Run as a plain source-checkout server: no desktop-app / fleet markers
    leaking in from the shell that runs the suite."""
    monkeypatch.delenv("PROTOAGENT_PARENT_PID", raising=False)
    monkeypatch.delenv("PROTOAGENT_FLEET_MEMBER", raising=False)
    monkeypatch.delattr(sys, "frozen", raising=False)


def _render(**overrides) -> bytes:
    kwargs = dict(
        label="ai.protolabs.protoagent",
        python="/repo/.venv/bin/python",
        port=7870,
        working_dir="/repo",
        agent_name="protoagent",
        stdout_log="/repo/logs/autostart.out.log",
        stderr_log="/repo/logs/autostart.err.log",
    )
    kwargs.update(overrides)
    return autostart._render_launchagent_plist(**kwargs).encode("utf-8")


def test_plist_launches_the_server_module_not_server_py():
    data = plistlib.loads(_render())
    args = data["ProgramArguments"]

    assert args[0] == "/repo/.venv/bin/python"
    assert args[1:3] == ["-m", "server"], "plist must launch `python -m server` (ADR 0023)"
    assert not any(a.endswith("server.py") for a in args), (
        "stale single-file launch — server.py was deleted by ADR 0023"
    )
    # Port flag preserved, after the module args.
    assert args[3:] == ["--port", "7870"]


def test_plist_resolves_the_module_via_cwd_and_pythonpath():
    data = plistlib.loads(_render(working_dir="/some/repo"))

    # `python -m` puts the cwd on sys.path; PYTHONPATH is the same
    # belt-and-braces entrypoint.sh uses.
    assert data["WorkingDirectory"] == "/some/repo"
    assert data["EnvironmentVariables"]["PYTHONPATH"] == "/some/repo"


def test_plist_keepalive_semantics_preserved():
    data = plistlib.loads(_render())

    assert data["RunAtLoad"] is True
    assert data["KeepAlive"] == {"SuccessfulExit": False}


def test_status_reports_the_server_package(monkeypatch):
    monkeypatch.setattr(autostart.platform, "system", lambda: "Darwin")
    status = autostart.autostart_status("protoagent")

    assert status["supported"] is True
    assert status["server_package"] == str(autostart.REPO_ROOT / "server")
    assert (autostart.REPO_ROOT / "server" / "__init__.py").is_file()
    assert "server_path" not in status  # the old single-file key


def test_install_checks_for_the_server_package(monkeypatch, tmp_path):
    """With REPO_ROOT pointing somewhere without server/__init__.py,
    install must fail with a message naming the package — proving the
    exists() gate checks the post-ADR-0023 layout, not server.py."""
    monkeypatch.setattr(autostart.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(autostart, "REPO_ROOT", tmp_path)

    ok, message = autostart.install_autostart("protoagent", port=7870)

    assert ok is False
    assert str(tmp_path / "server" / "__init__.py") in message


# ---------------------------------------------------------------------------
# Linux (systemd user unit) + Windows (Task Scheduler) — #6033
# ---------------------------------------------------------------------------

_TASK_NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


class _FakeRun:
    """Records every subprocess.run argv; answers from a per-call rule."""

    def __init__(self, rule=None):
        self.calls: list[list[str]] = []
        self._rule = rule or (lambda cmd: 0)

    def __call__(self, cmd, **_kwargs):
        self.calls.append(list(cmd))
        rc = self._rule(cmd)
        return subprocess.CompletedProcess(cmd, rc, b"", b"boom" if rc else b"")


# Words that would start or stop a server. Install and uninstall run inside
# the server that handles the setting, so neither may start a second one nor
# stop the running one.
_START_OR_STOP = {"--now", "start", "stop", "restart", "/Run", "/End", "load", "unload", "bootstrap", "bootout", "kickstart", "remove"}


def _assert_starts_and_stops_nothing(calls):
    for call in calls:
        assert not _START_OR_STOP.intersection(call), f"{call} starts or stops a server"


@pytest.fixture
def macos(monkeypatch, tmp_path, fake_repo):
    monkeypatch.setattr(autostart.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(autostart.Path, "home", lambda: tmp_path / "home")
    fake = _FakeRun()
    monkeypatch.setattr(autostart.subprocess, "run", fake)
    return fake


def test_macos_install_writes_the_plist_and_runs_no_launchctl(macos, tmp_path, fake_repo):
    """No `launchctl load`: with RunAtLoad it would start a second server now.
    launchd loads ~/Library/LaunchAgents at the next login."""
    ok, message = autostart.install_autostart("protoagent", port=7870)

    assert ok is True, message
    assert "next login" in message and "nothing is started now" in message
    assert macos.calls == []
    plist = tmp_path / "home" / "Library" / "LaunchAgents" / "ai.protolabs.protoagent.plist"
    data = plistlib.loads(plist.read_bytes())
    assert data["ProgramArguments"][:3] == [sys.executable, "-m", "server"]
    assert data["KeepAlive"] == {"SuccessfulExit": False}
    assert data["StandardOutPath"] == str(fake_repo / "logs" / "autostart.out.log")

    # Repeated install: overwritten in place, still no launchctl.
    ok, _ = autostart.install_autostart("protoagent", port=7871)
    assert ok is True
    assert plistlib.loads(plist.read_bytes())["ProgramArguments"][-1] == "7871"
    assert macos.calls == []
    assert autostart.autostart_status("protoagent")["installed"] is True


def test_macos_uninstall_removes_the_plist_and_runs_no_launchctl(macos, tmp_path):
    """No `launchctl unload`: it stops a loaded job, which may be this server."""
    assert autostart.uninstall_autostart("protoagent") == (True, "autostart was not installed")
    autostart.install_autostart("protoagent")

    ok, message = autostart.uninstall_autostart("protoagent")

    assert ok is True and "uninstalled" in message
    assert macos.calls == []
    assert not (tmp_path / "home" / "Library" / "LaunchAgents" / "ai.protolabs.protoagent.plist").exists()
    assert autostart.autostart_status("protoagent")["installed"] is False


@pytest.fixture
def fake_repo(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    (repo / "server").mkdir(parents=True)
    (repo / "server" / "__init__.py").write_text("")
    monkeypatch.setattr(autostart, "REPO_ROOT", repo)
    return repo


_POSIX_HOME = "/home/tester"


@pytest.fixture
def posix_home(monkeypatch):
    """A Linux home for the systemd tests, whatever the host. `~` expands via
    HOME (posixpath) or USERPROFILE (ntpath); without this a Windows host puts
    `C:\\Users\\...` into the unit's PATH, which a Linux install never would."""
    monkeypatch.setenv("HOME", _POSIX_HOME)
    monkeypatch.setenv("USERPROFILE", _POSIX_HOME)
    return _POSIX_HOME


@pytest.fixture
def linux(monkeypatch, tmp_path, fake_repo, posix_home):
    monkeypatch.setattr(autostart.platform, "system", lambda: "Linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    fake = _FakeRun()
    monkeypatch.setattr(autostart.subprocess, "run", fake)
    return fake


def _unit(**overrides) -> configparser.ConfigParser:
    kwargs = dict(
        python="/repo/.venv/bin/python",
        port=7870,
        working_dir="/repo",
        agent_name="protoagent",
        stdout_log="/repo/logs/autostart.out.log",
        stderr_log="/repo/logs/autostart.err.log",
    )
    kwargs.update(overrides)
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    parser.read_string(autostart._render_systemd_unit(**kwargs))
    return parser


def test_supported_on_all_three_platforms(monkeypatch):
    for system in ("Darwin", "Linux", "Windows"):
        monkeypatch.setattr(autostart.platform, "system", lambda s=system: s)
        assert autostart.autostart_supported() == (True, "")
    monkeypatch.setattr(autostart.platform, "system", lambda: "FreeBSD")
    ok, reason = autostart.autostart_supported()
    assert ok is False and "FreeBSD" in reason


def test_systemd_unit_mirrors_the_plist(posix_home):
    unit = _unit()
    service = unit["Service"]
    assert service["ExecStart"] == '"/repo/.venv/bin/python" "-m" "server" "--port" "7870"'
    assert service["Restart"] == "on-failure"
    assert service["WorkingDirectory"] == "/repo"
    assert service["StandardOutput"] == "append:/repo/logs/autostart.out.log"
    assert service["StandardError"] == "append:/repo/logs/autostart.err.log"
    assert unit["Install"]["WantedBy"] == "default.target"
    text = autostart._render_systemd_unit(
        python="/p", port=1, working_dir="/repo", agent_name="protoagent", stdout_log="/o", stderr_log="/e"
    )
    assert 'Environment="AGENT_NAME=protoagent"' in text
    assert f'Environment="PATH={autostart._systemd_path()}"' in text
    assert (
        'Environment="PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:'
        '/home/tester/.local/bin:/home/tester/.cargo/bin:/home/linuxbrew/.linuxbrew/bin"'
    ) in text
    assert 'Environment="PYTHONPATH=/repo"' in text


def test_systemd_unit_path_is_linux_flavored_not_launchd():
    path = autostart._systemd_path().split(":")
    assert "/opt/homebrew/bin" not in path  # launchd/macOS-only dir
    for d in ("/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin"):
        assert d in path
    assert any(d.endswith("/.local/bin") for d in path)
    assert any(d.endswith("/.cargo/bin") for d in path)


def test_systemd_unit_escapes_hostile_agent_names():
    text = autostart._render_systemd_unit(
        python="/opt/my $py/python",
        port=7870,
        working_dir="/repo",
        agent_name='evil"\nExecStartPre=/bin/rm -rf ~ 100%',
        stdout_log="/o",
        stderr_log="/e",
    )
    assert "\nExecStartPre=" not in text  # the newline can't start a new directive
    assert 'Environment="AGENT_NAME=evil\\" ExecStartPre=/bin/rm -rf ~ 100%%"' in text
    assert '"/opt/my $$py/python"' in text


def test_linux_install_writes_the_unit_and_enables_it(monkeypatch, linux, tmp_path, fake_repo):
    # A Linux interpreter path: on a Windows host sys.executable is
    # `D:\...\python.exe`, whose backslashes the unit's C-style quoting doubles.
    python = "/home/tester/.venv/bin/python"
    monkeypatch.setattr(sys, "executable", python)
    ok, message = autostart.install_autostart("protoagent", port=7870)

    assert ok is True, message
    unit_path = tmp_path / "xdg" / "systemd" / "user" / "ai.protolabs.protoagent.service"
    text = unit_path.read_text()
    assert f'"{python}" "-m" "server" "--port" "7870"' in text  # captured at install
    assert f"append:{fake_repo / 'logs' / 'autostart.out.log'}" in text
    assert f"append:{fake_repo / 'logs' / 'autostart.err.log'}" in text
    assert f"{_POSIX_HOME}/.local/bin" in text
    assert linux.calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "ai.protolabs.protoagent.service"],
    ]
    _assert_starts_and_stops_nothing(linux.calls)
    assert "loginctl enable-linger" in message
    assert "next login" in message and "nothing is started now" in message

    # Repeated install is idempotent: same file, same calls, no error.
    ok, _ = autostart.install_autostart("protoagent", port=7871)
    assert ok is True
    assert '"--port" "7871"' in unit_path.read_text()
    assert linux.calls[2:] == linux.calls[:2]
    assert autostart.autostart_status("protoagent")["installed"] is True


def test_linux_install_reports_a_missing_user_bus(monkeypatch, linux):
    monkeypatch.setattr(
        autostart.subprocess, "run", _FakeRun(lambda cmd: 1 if "enable" in cmd else 0)
    )
    ok, message = autostart.install_autostart("protoagent")
    assert ok is False
    assert "systemctl --user enable` failed" in message and "boom" in message


def test_linux_install_reports_missing_systemctl(monkeypatch, linux):
    def _missing(cmd, **_kw):
        raise FileNotFoundError(2, "No such file or directory", "systemctl")

    monkeypatch.setattr(autostart.subprocess, "run", _missing)
    ok, message = autostart.install_autostart("protoagent")
    assert ok is False and "daemon-reload" in message


def test_linux_uninstall_disables_removes_and_reloads(linux, tmp_path):
    assert autostart.autostart_status("protoagent")["installed"] is False
    assert autostart.uninstall_autostart("protoagent") == (True, "autostart was not installed")
    assert linux.calls == []

    autostart.install_autostart("protoagent")
    linux.calls.clear()
    ok, message = autostart.uninstall_autostart("protoagent")

    assert ok is True, message
    assert linux.calls == [
        ["systemctl", "--user", "disable", "ai.protolabs.protoagent.service"],
        ["systemctl", "--user", "daemon-reload"],
    ]
    _assert_starts_and_stops_nothing(linux.calls)
    status = autostart.autostart_status("protoagent")
    assert status["installed"] is False
    assert status["unit_path"].endswith("ai.protolabs.protoagent.service")


# -- Windows ---------------------------------------------------------------


class _FakeSchtasks(_FakeRun):
    """schtasks with a registry of tasks: /Create adds, /Delete removes,
    /Query succeeds only for a registered task."""

    def __init__(self):
        self.tasks: set[str] = set()
        super().__init__(self._answer)

    NOT_FOUND = b"ERROR: The system cannot find the file specified."

    def _answer(self, cmd):
        verb, name = cmd[1], cmd[3]
        if verb == "/Create":
            self.tasks.add(name)
        elif verb == "/Delete":
            self.tasks.discard(name)
        elif verb == "/Query":
            return 0 if name in self.tasks else 1
        return 0

    def __call__(self, cmd, **_kwargs):
        self.calls.append(list(cmd))
        rc = self._answer(cmd)
        return subprocess.CompletedProcess(cmd, rc, b"", self.NOT_FOUND if rc else b"")


@pytest.fixture
def windows(monkeypatch, tmp_path, fake_repo):
    monkeypatch.setattr(autostart.platform, "system", lambda: "Windows")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("USERDOMAIN", "BOX")
    monkeypatch.setenv("USERNAME", "kj")
    fake = _FakeSchtasks()
    monkeypatch.setattr(autostart.subprocess, "run", fake)
    return fake


def _task_xml(**overrides) -> ET.Element:
    kwargs = dict(
        task_name="ai.protolabs.protoagent",
        python=r"C:\venv\Scripts\pythonw.exe",
        launcher=r"C:\Users\kj\AppData\Local\protoAgent\autostart\ai.protolabs.protoagent.py",
        working_dir=r"C:\repo\src",
        user="BOX\\kj",
    )
    kwargs.update(overrides)
    xml = autostart._render_windows_task_xml(**kwargs)
    # ElementTree refuses a str with an encoding declaration; strip it.
    return ET.fromstring(xml.split("?>", 1)[1])


def test_task_xml_runs_at_logon_and_restarts_on_failure():
    root = _task_xml()
    trigger = root.find("t:Triggers/t:LogonTrigger", _TASK_NS)
    assert trigger is not None
    assert trigger.find("t:UserId", _TASK_NS).text == "BOX\\kj"
    restart = root.find("t:Settings/t:RestartOnFailure", _TASK_NS)
    assert restart.find("t:Interval", _TASK_NS).text == "PT1M"
    assert restart.find("t:Count", _TASK_NS).text == "999"
    assert root.find("t:Settings/t:ExecutionTimeLimit", _TASK_NS).text == "PT0S"
    assert root.find("t:Principals/t:Principal/t:LogonType", _TASK_NS).text == "InteractiveToken"
    exec_ = root.find("t:Actions/t:Exec", _TASK_NS)
    assert exec_.find("t:Command", _TASK_NS).text == r"C:\venv\Scripts\pythonw.exe"
    assert exec_.find("t:Arguments", _TASK_NS).text == (
        r'"C:\Users\kj\AppData\Local\protoAgent\autostart\ai.protolabs.protoagent.py"'
    )
    assert exec_.find("t:WorkingDirectory", _TASK_NS).text == r"C:\repo\src"


def test_task_xml_escapes_user_input():
    root = _task_xml(user="me & <co>", working_dir="C:\\a&b")
    assert root.find("t:Triggers/t:LogonTrigger/t:UserId", _TASK_NS).text == "me & <co>"
    assert root.find("t:Actions/t:Exec/t:WorkingDirectory", _TASK_NS).text == "C:\\a&b"


@pytest.mark.platform_sensitive
def test_windows_launcher_sets_env_logs_and_runs_the_server_module(tmp_path):
    """Run the generated launcher against a stub ``server`` package: it must
    set AGENT_NAME/PYTHONPATH, pass --port, and redirect output to the logs."""
    repo = tmp_path / "repo"
    (repo / "server").mkdir(parents=True)
    (repo / "server" / "__init__.py").write_text("")
    (repo / "server" / "__main__.py").write_text(
        "import json, os, sys\n"
        "print(json.dumps({'argv': sys.argv[1:], 'name': os.environ['AGENT_NAME'],"
        " 'pp': os.environ['PYTHONPATH'], 'cwd': os.getcwd()}))\n"
    )
    out, err = tmp_path / "out.log", tmp_path / "err.log"
    launcher = tmp_path / "launcher.py"
    launcher.write_text(
        autostart._render_windows_launcher(
            port=7870,
            working_dir=str(repo),
            agent_name="me & 'co'",
            stdout_log=str(out),
            stderr_log=str(err),
        )
    )
    subprocess.run([sys.executable, str(launcher)], check=True, cwd=tmp_path, timeout=60)

    payload = json.loads(out.read_text().strip())
    assert payload["argv"] == ["--port", "7870"]
    assert payload["name"] == "me & 'co'"
    assert payload["pp"].split(autostart.os.pathsep)[0] == str(repo)
    assert autostart.Path(payload["cwd"]).resolve() == repo.resolve()


def test_windows_install_registers_the_task_without_running_it(windows, tmp_path):
    ok, message = autostart.install_autostart("protoagent", port=7870)

    assert ok is True, message
    task_dir = tmp_path / "local" / "protoAgent" / "autostart"
    xml_path = task_dir / "ai.protolabs.protoagent.xml"
    assert windows.calls == [
        ["schtasks", "/Create", "/TN", "ai.protolabs.protoagent", "/XML", str(xml_path), "/F"],
    ]
    _assert_starts_and_stops_nothing(windows.calls)
    assert "next login" in message and "nothing is started now" in message
    xml = xml_path.read_bytes()
    assert xml[:2] in (b"\xff\xfe", b"\xfe\xff")  # UTF-16 with BOM for schtasks
    text = xml.decode("utf-16")
    assert "<LogonTrigger>" in text and "<UserId>BOX\\kj</UserId>" in text
    launcher = (task_dir / "ai.protolabs.protoagent.py").read_text()
    assert "--port" in launcher and "'7870'" in launcher

    # Repeated install: /Create /F replaces the definition in place.
    ok, _ = autostart.install_autostart("protoagent", port=7870)
    assert ok is True
    assert windows.calls[1:] == windows.calls[:1]
    assert windows.tasks == {"ai.protolabs.protoagent"}
    status = autostart.autostart_status("protoagent")
    assert status["installed"] is True and status["task_name"] == "ai.protolabs.protoagent"


def test_windows_task_uses_the_install_time_interpreter(windows, tmp_path):
    autostart.install_autostart("protoagent")
    text = (tmp_path / "local" / "protoAgent" / "autostart" / "ai.protolabs.protoagent.xml").read_text(
        encoding="utf-16"
    )
    assert f"<Command>{autostart._windows_python(sys.executable)}</Command>" in text


def test_windows_python_prefers_pythonw_beside_python(tmp_path):
    python = tmp_path / "python.exe"
    python.write_text("")
    assert autostart._windows_python(str(python)) == str(python)
    (tmp_path / "pythonw.exe").write_text("")
    assert autostart._windows_python(str(python)) == str(tmp_path / "pythonw.exe")


def test_windows_install_reports_create_failure(monkeypatch, windows):
    monkeypatch.setattr(autostart.subprocess, "run", _FakeRun(lambda cmd: 1))
    ok, message = autostart.install_autostart("protoagent")
    assert ok is False and "schtasks /Create failed" in message


def test_windows_uninstall_deletes_the_task_without_ending_it(windows, tmp_path):
    assert autostart.autostart_status("protoagent")["installed"] is False
    assert autostart.uninstall_autostart("protoagent") == (True, "autostart was not installed")
    assert windows.calls == [["schtasks", "/Query", "/TN", "ai.protolabs.protoagent"]] * 2

    autostart.install_autostart("protoagent")
    windows.calls.clear()
    ok, message = autostart.uninstall_autostart("protoagent")

    assert ok is True, message
    assert windows.calls == [
        ["schtasks", "/Query", "/TN", "ai.protolabs.protoagent"],
        ["schtasks", "/Delete", "/TN", "ai.protolabs.protoagent", "/F"],
    ]
    _assert_starts_and_stops_nothing(windows.calls)
    assert not list((tmp_path / "local" / "protoAgent" / "autostart").iterdir())
    assert autostart.autostart_status("protoagent")["installed"] is False


def test_macos_status_reports_installed_and_not_installed(monkeypatch, tmp_path):
    monkeypatch.setattr(autostart.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(autostart.Path, "home", lambda: tmp_path)
    assert autostart.autostart_status("protoagent")["installed"] is False
    plist = tmp_path / "Library" / "LaunchAgents" / "ai.protolabs.protoagent.plist"
    plist.parent.mkdir(parents=True)
    plist.write_text("")
    assert autostart.autostart_status("protoagent")["installed"] is True


def test_windows_uninstall_does_not_report_success_when_query_errors(monkeypatch, windows, tmp_path):
    """A /Query failure that isn't "task not found" (access denied, service
    down) must not be read as "not installed": uninstall still tries the
    delete, and reports failure if that fails too."""

    def _rule(cmd):
        return 1 if cmd[1] in ("/Query", "/Delete") else 0

    class _Denied(_FakeRun):
        def __call__(self, cmd, **_kw):
            self.calls.append(list(cmd))
            rc = _rule(cmd)
            return subprocess.CompletedProcess(cmd, rc, b"", b"ERROR: Access is denied." if rc else b"")

    fake = _Denied()
    monkeypatch.setattr(autostart.subprocess, "run", fake)
    ok, message = autostart.uninstall_autostart("protoagent")
    assert ok is False
    assert "Access is denied" in message
    assert ["schtasks", "/Delete", "/TN", "ai.protolabs.protoagent", "/F"] in fake.calls

    status = autostart.autostart_status("protoagent")
    assert status["installed"] is False and "Access is denied" in status["error"]


def test_windows_uninstall_deletes_when_query_errors_but_delete_works(monkeypatch, windows):
    class _QueryBroken(_FakeRun):
        def __call__(self, cmd, **_kw):
            self.calls.append(list(cmd))
            rc = 1 if cmd[1] == "/Query" else 0
            return subprocess.CompletedProcess(cmd, rc, b"", b"ERROR: service unavailable" if rc else b"")

    fake = _QueryBroken()
    monkeypatch.setattr(autostart.subprocess, "run", fake)
    ok, message = autostart.uninstall_autostart("protoagent")
    assert ok is True and "uninstalled" in message
    assert fake.calls[-1] == ["schtasks", "/Delete", "/TN", "ai.protolabs.protoagent", "/F"]


def test_windows_missing_schtasks_is_unknown_not_absent(monkeypatch, windows):
    def _missing(cmd, **_kw):
        raise FileNotFoundError(2, "No such file or directory", "schtasks")

    monkeypatch.setattr(autostart.subprocess, "run", _missing)
    ok, _ = autostart.uninstall_autostart("protoagent")
    assert ok is False


# -- Refusal where something else starts the server -----------------------

_PLATFORMS = {
    "Darwin": ("launchctl", "System Settings > General > Login Items"),
    "Linux": ("systemctl", "autostart"),
    "Windows": ("schtasks", "Settings > Apps > Startup"),
}


@pytest.fixture(params=sorted(_PLATFORMS))
def any_os(request, monkeypatch, tmp_path, fake_repo):
    system = request.param
    monkeypatch.setattr(autostart.platform, "system", lambda: system)
    monkeypatch.setattr(autostart.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    fake = _FakeSchtasks() if system == "Windows" else _FakeRun()
    monkeypatch.setattr(autostart.subprocess, "run", fake)
    return system, fake


def _artifact_files(tmp_path):
    return [p for p in tmp_path.rglob("*") if p.is_file() and "repo" not in p.parts]


_DESKTOP_MARKERS = [
    pytest.param({"env": {"PROTOAGENT_PARENT_PID": "4242"}}, id="parent-pid"),
    pytest.param({"frozen": True}, id="frozen"),
    pytest.param({"env": {"PROTOAGENT_PARENT_PID": "4242"}, "frozen": True}, id="both"),
]


@pytest.mark.parametrize("markers", _DESKTOP_MARKERS)
def test_install_refused_inside_the_desktop_app(markers, any_os, monkeypatch, tmp_path):
    system, fake = any_os
    for k, v in markers.get("env", {}).items():
        monkeypatch.setenv(k, v)
    if markers.get("frozen"):
        monkeypatch.setattr(sys, "frozen", True, raising=False)

    ok, message = autostart.install_autostart("protoagent", port=7870)

    assert ok is False
    assert "desktop app" in message and _PLATFORMS[system][1] in message
    assert fake.calls == []  # no launchctl / systemctl / schtasks
    assert _artifact_files(tmp_path) == []  # no plist / unit / task files
    assert autostart.autostart_supported() == (False, message)
    status = autostart.autostart_status("protoagent")
    assert status["supported"] is False and status["reason"] == message


@pytest.mark.parametrize("flag", ["1", "true"])
def test_install_refused_for_a_fleet_member(flag, any_os, monkeypatch, tmp_path):
    system, fake = any_os
    monkeypatch.setenv("PROTOAGENT_FLEET_MEMBER", flag)
    monkeypatch.setenv("PROTOAGENT_PARENT_PID", "4242")  # members inherit it too

    ok, message = autostart.install_autostart("protoagent", port=7870)

    assert ok is False
    assert "fleet member" in message and "hub starts it" in message and "fleet.autostart" in message
    assert fake.calls == []
    assert _artifact_files(tmp_path) == []
    assert autostart.autostart_supported() == (False, message)


def test_fleet_member_flag_off_is_not_a_member(monkeypatch):
    monkeypatch.setattr(autostart.platform, "system", lambda: "Linux")
    monkeypatch.setenv("PROTOAGENT_FLEET_MEMBER", "0")
    assert autostart.autostart_supported() == (True, "")


@pytest.mark.parametrize("marker", ["desktop", "fleet"])
def test_uninstall_still_removes_an_old_install_when_refused(marker, any_os, monkeypatch, tmp_path):
    system, fake = any_os
    ok, message = autostart.install_autostart("protoagent", port=7870)
    assert ok is True, message
    assert autostart.autostart_status("protoagent")["installed"] is True

    if marker == "desktop":
        monkeypatch.setenv("PROTOAGENT_PARENT_PID", "4242")
    else:
        monkeypatch.setenv("PROTOAGENT_FLEET_MEMBER", "1")
    fake.calls.clear()

    status = autostart.autostart_status("protoagent")
    assert status["supported"] is False and status["installed"] is True

    ok, message = autostart.uninstall_autostart("protoagent")
    assert ok is True and "uninstalled" in message
    if system == "Darwin":
        assert fake.calls == []  # the plist is just removed; no launchctl
    else:
        assert any(call[0] == _PLATFORMS[system][0] for call in fake.calls)
    _assert_starts_and_stops_nothing(fake.calls)
    assert autostart.autostart_status("protoagent")["installed"] is False
