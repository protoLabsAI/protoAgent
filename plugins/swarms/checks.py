"""Run a project's own tests on a temporary copy that holds a swarm's files.

The project itself is never written. The command is the operator's, approved per project, but it runs
code that workers wrote: this is a clean environment, a time limit and a throwaway folder, not a sandbox.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import re
import shutil
import signal
import sys
import threading
import time
import tomllib
import uuid
from pathlib import Path

from infra.proc import akill_tree, child_env, group_kwargs, scrub_agent_env, track_tree, untrack_tree
from tools.fs_tools import _platform_shell_argv

MAX_FILES, MAX_BYTES = 200_000, 2_000_000_000  # only where copying is not instant
KEPT_OUTPUT = 12_000
ENV_SAMPLES = (".example", ".sample", ".template", ".dist")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
FAILURES = [re.compile(p, re.M) for p in (
    r"^(?:FAILED|ERROR) (\S+(?:::|\.py)\S*)",  # pytest
    r"^(?:FAIL|ERROR): (\w+ \([^)\n]+\))",  # unittest
    r"^\s*(?:FAIL|×|✕|✖)\s+(\S.*)$",  # vitest, jest, node
    r"^\s*not ok \d+ - (.+)$",  # TAP
    r"^\s*--- FAIL: (\S+)",  # go
    r"^test (\S+) \.\.\. FAILED",  # cargo
    r"^rspec (\S+)",
)]
PASSES = [re.compile(p, re.M) for p in (
    r"^\s*Tests:?\s.*?(\d+) passed", r"^(?:#|ℹ) pass (\d+)", r"^test result: ok\. (\d+) passed", r"\b(\d+) passed\b.* in [\d.]+", r"^Ran (\d+) tests? in",
)]
TEST_FILE = re.compile(
    r"(^|/)(tests?|__tests__|spec)/|(^|/)(test_[^/]+|conftest)\.py$|[._-](test|spec)\.[^/]+$|_test\.(go|py)$"
    r"|(^|/)(package\.json|pyproject\.toml|pytest\.ini|tox\.ini|setup\.cfg|Makefile|Cargo\.toml|(vite|vitest|jest|playwright)\.config\.[^/]+)$")


DOCS = (".md", ".txt", ".rst")


def is_test(name: str) -> bool:
    """A file of tests, not the settings they run with."""
    return bool(TEST_FILE.search(name) and ".config." not in name and re.search(r"\.(py|[cm]?[jt]sx?|go|rs|rb|java|kt|php|vue|svelte)$", name))


def related_tests(listed: list[dict], chosen: dict[str, str], room: int) -> list[str]:
    """The project's test files that fit in ``room`` characters, those named after a chosen file first."""
    stems = {Path(name).stem.lower() for name in chosen}
    tests = [f for f in listed if is_test(f["path"]) and f["path"] not in chosen]
    tests.sort(key=lambda f: (not any(s in f["path"].lower() for s in stems), f["size"]))
    picked = []
    for f in tests:
        if f["size"] <= room and len(picked) < 30:
            picked.append(f["path"])
            room -= f["size"]
    return picked


class NotTested(Exception):
    """The tests could not be run. This says nothing about the work."""


def suggest(root: Path) -> str:
    """The project's usual test command, or "" when it does not say."""
    def text(name):
        try:
            return (root / name).read_text(encoding="utf-8")[:400_000]
        except (OSError, UnicodeDecodeError):
            return ""

    try:
        script = json.loads(text("package.json") or "{}")["scripts"]["test"]
    except (ValueError, KeyError, TypeError):
        script = ""
    if isinstance(script, str) and script.strip() and "no test specified" not in script:
        locks = {"pnpm-lock.yaml": "pnpm", "yarn.lock": "yarn", "bun.lock": "bun run", "bun.lockb": "bun run"}
        return next((tool for lock, tool in locks.items() if (root / lock).exists()), "npm") + " test"
    try:
        project = tomllib.loads(text("pyproject.toml"))
    except tomllib.TOMLDecodeError:
        project = {}
    if "pytest" in project.get("tool", {}) or (root / "pytest.ini").exists() or any((root / "tests").glob("test_*.py")):
        if (root / "uv.lock").exists():
            return "uv run pytest -q"
        python = next((p for p in (".venv/bin/python", "venv/bin/python", ".venv\\Scripts\\python.exe") if (root / p).exists()),
                      "python" if os.name == "nt" else "python3")
        return f"{python} -m pytest -q"
    if (root / "Cargo.toml").exists():
        return "cargo test"
    if (root / "go.mod").exists():
        return "go test ./..."
    return "make test" if re.search(r"^test:", text("Makefile"), re.M) else ""


def _private(name: str) -> bool:
    low = name.lower()
    return low == ".git" or low == ".env" or (low.startswith(".env.") and not low.endswith(ENV_SAMPLES))


def _clone(source: Path, target: Path) -> bool:
    """An instant copy-on-write copy where macOS offers one."""
    if sys.platform != "darwin":
        return False
    try:
        return ctypes.CDLL(None, use_errno=True).clonefile(os.fsencode(source), os.fsencode(target), 1) == 0  # 1: keep links
    except (OSError, AttributeError):
        return False


def copy_project(root: Path, target: Path, stop: threading.Event) -> None:
    """Everything the tests need: uncommitted work and installed packages, without Git data or .env files."""
    count = size = 0

    def check(folder, names):
        nonlocal count, size
        if stop.is_set():
            raise NotTested("Stopped")
        skip = []
        for name in names:
            path = os.path.join(folder, name)
            if _private(name) or not (os.path.islink(path) or os.path.isfile(path) or os.path.isdir(path)):
                skip.append(name)
            elif not os.path.islink(path) and os.path.isfile(path):
                count, size = count + 1, size + os.path.getsize(path)
        if count > MAX_FILES or size > MAX_BYTES:
            raise NotTested("The project is too large to copy for a test run")
        return skip

    target.mkdir(parents=True)
    try:
        for entry in os.scandir(root):
            source, copy = Path(entry.path), target / entry.name
            if stop.is_set():
                raise NotTested("Stopped")
            if _private(entry.name):
                continue
            if entry.is_symlink():
                os.symlink(os.readlink(source), copy)
            elif not _clone(source, copy):
                if entry.is_dir():
                    shutil.copytree(source, copy, symlinks=True, ignore=check)
                elif entry.is_file() and not check(str(root), [entry.name]):
                    shutil.copy2(source, copy)
        for folder, dirs, files in os.walk(target):
            if stop.is_set():
                raise NotTested("Stopped")
            for name in [n for n in dirs if _private(n)]:
                dirs.remove(name)
                shutil.rmtree(os.path.join(folder, name))
            for name in [*dirs, *files]:
                path = os.path.join(folder, name)
                if _private(name) and not os.path.isdir(path):
                    os.unlink(path)
                elif os.path.islink(path):
                    _relink(root, target, path)
    except (OSError, shutil.Error) as exc:
        raise NotTested(f"The project could not be copied: {str(exc)[:200]}") from exc


def _relink(root: Path, target: Path, path: str) -> None:
    """A link into the project must lead to the copy, and a relative link out of it must still arrive."""
    raw = os.readlink(path)
    source = root / os.path.relpath(path, target)
    goal = Path(os.path.normpath(source.parent / raw))
    inside = goal.is_relative_to(root)
    if os.path.isabs(raw) != inside:
        return
    os.unlink(path)
    os.symlink(target / goal.relative_to(root) if inside else goal, path)


def put(target: Path, files: dict[str, str]) -> None:
    base = target.resolve()
    for name, text in files.items():
        path = target / name
        if not path.resolve().is_relative_to(base):
            raise NotTested(f"{name} is in a folder linked from outside the project")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="")


def environment(root: Path, target: Path, passthrough=()) -> dict[str, str]:
    """The agent's own environment without its identity or credentials. Python imports the copy, never the original."""
    env = scrub_agent_env(child_env(), passthrough=passthrough)
    for name in ("VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"):
        env.pop(name, None)
    env.update(CI="1", NO_COLOR="1", PYTHONDONTWRITEBYTECODE="1")
    paths = [target / "src"] if (target / "src").is_dir() else [target]
    for link in [*target.glob("*venv/lib/python*/site-packages/*.pth"), *target.glob("*venv/Lib/site-packages/*.pth")]:
        for line in link.read_text(encoding="utf-8", errors="replace").splitlines():
            if os.path.isabs(line.strip()) and Path(line.strip()).is_relative_to(root):
                paths.append(target / Path(line.strip()).relative_to(root))  # an editable install names the original
    if any(target.glob("*.py")) or any((target / n).exists() for n in ("pyproject.toml", "setup.cfg", "pytest.ini", "requirements.txt")):
        env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(map(str, paths)))
    return env


async def execute(command: str, folder: Path, env: dict[str, str], timeout: float) -> tuple[int | None, str]:
    """(exit code, output). The code is None after a timeout. Nothing it started outlives the call."""
    argv, _ = _platform_shell_argv(command)
    log = folder.with_name(folder.name + ".log")
    # A file, so a server the tests leave running cannot hold the output open.
    with log.open("wb") as out:
        options = dict(cwd=folder, env=env, stdin=asyncio.subprocess.DEVNULL, stdout=out, stderr=out, **group_kwargs())
        if isinstance(argv, str):
            from tools.shell import _spawn_command_line

            proc = await _spawn_command_line(argv, **options)
        else:
            proc = await asyncio.create_subprocess_exec(*argv, **options)
        track_tree(proc.pid)
        code = None
        try:
            code = await asyncio.wait_for(proc.wait(), timeout)
        except TimeoutError:
            pass
        finally:
            await akill_tree(proc)
            if os.name != "nt":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)  # what a finished command left behind
                except (ProcessLookupError, PermissionError):
                    pass
            await proc.wait()
            untrack_tree(proc.pid)
    with log.open("rb") as stream:
        stream.seek(max(0, log.stat().st_size - 400_000))
        text = stream.read().decode("utf-8", "replace")
    text = ANSI.sub("", text).replace("\r\n", "\n")
    for path in {str(folder.resolve()), str(folder)}:
        text = text.replace(path + os.sep, "").replace(path, ".")
    return code, text.strip()


def failing(output: str) -> list[str]:
    names = {}
    for pattern in FAILURES:
        for name in pattern.findall(output):
            name = re.sub(r"\s+(\(?[\d.]+ ?m?s\)?|# .*)$", "", name.strip())
            if name and not name.endswith(":"):
                names[name[:200]] = None
    return list(names)


def trouble(output: str) -> str:
    """The output without the lines about tests that passed. They name files that are fine."""
    return "\n".join(line for line in output.splitlines() if not re.match(r"\s*(?:✔|✓|√|ok \d+|PASS(?:ED)?\b|--- PASS)|.*\bPASSED\b|test \S+ \.\.\. ok$", line))


def passes(output: str) -> int | None:
    for pattern in PASSES:
        if found := pattern.findall(output):
            return sum(map(int, found)) if "test result" in pattern.pattern else int(found[-1])
    return None


def judge(code, output, before_code, before_output) -> dict:
    """Compare a failing run with the same command on the untouched project."""
    now, before = failing(output), failing(before_output)
    if before_code == 0:
        return dict(status="failed", failing=now, existing=0)
    new = [name for name in now if name not in before]
    if new or (code is None and before_code is not None) or (before and not now):
        return dict(status="failed", failing=new, existing=len(before))
    return dict(status="existing" if now else "unclear", failing=[], existing=len(now))


class Tester:
    """One test run at a time: a project's tests can use every core."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.turn = asyncio.Lock()

    def sweep(self):
        """Remove copies that a crash left behind."""
        shutil.rmtree(self.folder, ignore_errors=True)

    async def _thread(self, work, *args):
        """Run ``work`` in a thread. A cancelled caller waits until it stopped touching files."""
        stop = threading.Event()
        job = asyncio.ensure_future(asyncio.to_thread(work, *args, stop))
        try:
            return await asyncio.shield(job)
        except asyncio.CancelledError:
            stop.set()
            await asyncio.wait([job])
            job.exception()
            raise

    async def run(self, root: Path, files: dict[str, str], command: str, *, timeout: float, passthrough=()) -> dict:
        async with self.turn:
            started, place = time.time(), self.folder / uuid.uuid4().hex[:12]
            try:
                return dict(command=command, **await self._run(root, place, files, command, timeout, passthrough),
                            seconds=round(time.time() - started))
            except NotTested as exc:
                return dict(command=command, status="skipped", note=str(exc), failing=[], existing=0, output="", edited=[])
            finally:
                await asyncio.shield(asyncio.to_thread(shutil.rmtree, place, True))

    async def _run(self, root, place, files, command, timeout, passthrough):
        changed, clean = place / "changed", place / "before"

        async def attempt(folder):
            try:
                return await execute(command, folder, environment(root, folder, passthrough), timeout)
            except OSError as exc:
                raise NotTested(f"The command could not start: {exc.strerror or exc}") from exc

        await self._thread(copy_project, root, changed)
        edited = [name for name, text in files.items() if TEST_FILE.search(name) and (changed / name).is_file()
                  and (changed / name).read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n") != text.replace("\r\n", "\n")]
        put(changed, files)
        code, output = await attempt(changed)
        note = ""
        if code == 0:
            result = dict(status="passed", failing=[], existing=0)
        elif code in (126, 127):
            raise NotTested(f"The command could not run: {output[-300:] or command}")
        else:
            await self._thread(copy_project, root, clean)
            result = judge(code, output, *await attempt(clean))
            if result["status"] == "failed" and code is not None:
                # A test that fails only sometimes is not the swarm's doing.
                again, second = await attempt(changed)
                if again == 0:
                    result, output = dict(status="passed", failing=[], existing=0), second
                    note = "Some tests failed once and passed when repeated."
        if code is None:
            output = f"{output}\n(stopped after {timeout:g} seconds)".strip()
        return dict(result, passed=passes(output), output=output[-KEPT_OUTPUT:], edited=edited, note=note)
