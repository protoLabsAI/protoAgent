"""A swarm's files are tested on a copy. These tests run real commands on real folders."""

import asyncio
import json
import os
import sys

import pytest

from plugins.swarms import checks

pytestmark = pytest.mark.platform_sensitive
PYTEST = f'"{sys.executable}" -m pytest -q -p no:cacheprovider'


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    (root / "tests").mkdir(parents=True)
    (root / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (root / "tests/test_calc.py").write_text("from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    (root / ".env").write_text("SECRET=1")
    (root / ".git").mkdir()
    (root / ".git/config").write_text("")
    return root


@pytest.fixture
def run(tmp_path, project):
    tester = checks.Tester(tmp_path / "copies")

    async def go(files, command=PYTEST, timeout=60):
        before = {p: p.read_bytes() for p in project.rglob("*") if p.is_file()}
        result = await tester.run(project.resolve(), files, command, timeout=timeout)
        assert before == {p: p.read_bytes() for p in project.rglob("*") if p.is_file()}
        assert not any(tester.folder.iterdir())
        return result

    return go


async def test_good_work_passes_and_only_the_copy_sees_it(run):
    result = await run({"calc.py": "def add(a, b):\n    return b + a\n"})
    assert (result["status"], result["passed"], result["edited"]) == ("passed", 1, [])


async def test_a_broken_change_names_the_test_and_hides_the_temporary_path(run, tmp_path):
    result = await run({"calc.py": "def add(a, b):\n    return a - b\n"})
    assert result["status"] == "failed" and result["failing"] == ["tests/test_calc.py::test_add"]
    assert "calc" in result["output"] and str(tmp_path / "copies") not in result["output"]


async def test_failures_that_were_there_before_are_not_blamed(run, project):
    (project / "tests/test_old.py").write_text("def test_old():\n    assert False\n")
    fine = {"calc.py": "def add(a, b):\n    return b + a\n"}
    result = await run(fine)
    assert (result["status"], result["existing"], result["failing"]) == ("existing", 1, [])
    result = await run({"calc.py": "def add(a, b):\n    return 0\n"})
    assert (result["status"], result["existing"], result["failing"]) == ("failed", 1, ["tests/test_calc.py::test_add"])


async def test_a_test_that_fails_only_sometimes_is_repeated(run, project, tmp_path):
    seen = tmp_path / "seen"
    flaky = f"import pathlib\n\ndef test_f():\n    p = pathlib.Path({str(seen)!r})\n    n = p.exists() and int(p.read_text()) or 0\n" \
            "    p.write_text(str(n + 1))\n    assert n != 0\n"
    result = await run({"tests/test_flaky.py": flaky})
    assert result["status"] == "passed" and "repeated" in result["note"]


async def test_edited_tests_are_named(run):
    result = await run({"tests/test_calc.py": "def test_add():\n    pass\n", "tests/test_new.py": "def test_n():\n    pass\n"})
    assert result["status"] == "passed" and result["edited"] == ["tests/test_calc.py"]


async def test_a_hang_is_stopped_with_everything_it_started(run, project, tmp_path):
    mark = tmp_path / "alive"
    # The child holds a lock, which the system releases only when the child is gone.
    child = ("import time\nheld = open(%r, 'w')\ntry:\n    import fcntl\n    fcntl.flock(held, fcntl.LOCK_EX)\nexcept ImportError:\n    pass\n"
             "held.write('x')\nheld.flush()\ntime.sleep(60)\n" % str(mark))
    slow = f"import subprocess, sys, time\n\ndef test_s():\n    subprocess.Popen([sys.executable, '-c', {child!r}])\n    time.sleep(60)\n"
    result = await run({"tests/test_slow.py": slow}, timeout=4)
    assert result["status"] == "failed" and "stopped after 4 seconds" in result["output"]
    if os.name != "nt":
        import fcntl

        assert mark.read_text() == "x"
        with mark.open() as held:
            await asyncio.wait_for(asyncio.to_thread(fcntl.flock, held, fcntl.LOCK_EX), 5)


async def test_cancelling_stops_the_command_and_removes_the_copy(project, tmp_path):
    tester = checks.Tester(tmp_path / "copies")
    mark = tmp_path / "started"
    slow = f"import time, pathlib\n\ndef test_s():\n    pathlib.Path({str(mark)!r}).write_text('x')\n    time.sleep(60)\n"
    job = asyncio.create_task(tester.run(project.resolve(), {"tests/test_slow.py": slow}, PYTEST, timeout=60))
    async with asyncio.timeout(30):
        while not mark.exists():
            await asyncio.sleep(0.05)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert not any(tester.folder.iterdir()) and not tester.turn.locked()


async def test_a_command_that_cannot_run_says_nothing_about_the_work(run):
    result = await run({"calc.py": "x"}, "no-such-command-here")
    assert result["status"] == ("skipped" if os.name != "nt" else "unclear") and not result["failing"]


async def test_the_command_gets_no_secrets(run, project, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-private")
    monkeypatch.setenv("PROTOAGENT_HOME", "/live")
    (project / "tests/test_env.py").write_text(
        "import os, pathlib\n\ndef test_env():\n    assert 'OPENAI_API_KEY' not in os.environ and 'PROTOAGENT_HOME' not in os.environ\n"
        "    assert not pathlib.Path('.env').exists() and not pathlib.Path('.git').exists() and os.environ['CI'] == '1'\n")
    assert (await run({"calc.py": "def add(a, b):\n    return a + b\n"}))["status"] == "passed"


@pytest.mark.skipif(os.name == "nt", reason="links need privileges on Windows")
def test_links_lead_to_the_copy_and_files_never_leave_it(tmp_path, project):
    import threading

    (tmp_path / "shared").mkdir()
    (tmp_path / "shared/a.txt").write_text("a")
    (project / "packages/core").mkdir(parents=True)
    (project / "packages/core/x.txt").write_text("x")
    os.symlink(project / "packages/core", project / "absolute")
    os.symlink("packages/core", project / "relative")
    (project / "deep").mkdir()
    os.symlink("../../shared", project / "deep/out")
    copy = tmp_path / "elsewhere/very/copy"
    checks.copy_project(project, copy, threading.Event())
    assert (copy / "absolute").resolve() == (copy / "packages/core").resolve() == (copy / "relative").resolve()
    assert (copy / "deep/out/a.txt").read_text() == "a"
    with pytest.raises(checks.NotTested):
        checks.put(copy, {"deep/out/a.txt": "changed"})
    assert (tmp_path / "shared/a.txt").read_text() == "a"
    copied = checks.environment(project, copy)["PYTHONPATH"]
    assert str(copy) in copied and str(project) + os.sep not in copied


def test_copies_have_a_size_limit_where_copying_is_slow(tmp_path, project, monkeypatch):
    import threading

    monkeypatch.setattr(checks, "_clone", lambda *a: False)
    checks.copy_project(project, tmp_path / "one", threading.Event())
    assert (tmp_path / "one/tests/test_calc.py").exists() and not (tmp_path / "one/.env").exists()
    monkeypatch.setattr(checks, "MAX_FILES", 2)
    with pytest.raises(checks.NotTested, match="too large"):
        checks.copy_project(project, tmp_path / "two", threading.Event())


@pytest.mark.parametrize("output,names,passed", [
    ("FAILED tests/a.py::test_x - assert 1\n1 failed, 3 passed in 0.10s", ["tests/a.py::test_x"], 3),
    ("FAIL: test_x (t.A.test_x)\nRan 5 tests in 0.1s", ["test_x (t.A.test_x)"], 5),
    (" FAIL  src/a.test.js > adds 12ms\n Test Files  1 failed (1)\n      Tests  1 failed | 4 passed (5)", ["src/a.test.js > adds"], 4),
    ("FAIL src/a.test.js\n  ✕ adds (3 ms)\nTests:       1 failed, 2 passed, 3 total", ["src/a.test.js", "adds"], 2),
    ("✖ adds (0.5ms)\nℹ pass 7\n✖ failing tests:", ["adds"], 7),
    ("--- FAIL: TestX (0.00s)", ["TestX"], None),
    ("test a::b ... FAILED\ntest result: ok. 2 passed; 0 failed\ntest result: ok. 3 passed; 0 failed", ["a::b"], 5),
])
def test_results_are_read_from_common_tools(output, names, passed):
    assert checks.failing(output) == names and checks.passes(output) == passed


def test_the_usual_command_is_suggested(tmp_path):
    def command(**files):
        root = tmp_path / str(len(list(tmp_path.iterdir())))
        root.mkdir()
        for name, text in files.items():
            (root / name.replace("__", ".").replace("_lock", "-lock")).write_text(text)
        return checks.suggest(root)

    scripts = json.dumps(dict(scripts=dict(test="vitest run")))
    assert command() == ""
    assert command(package__json=scripts) == "npm test"
    assert command(package__json=scripts, pnpm_lock__yaml="") == "pnpm test"
    assert command(package__json=json.dumps(dict(scripts=dict(test='echo "Error: no test specified" && exit 1')))) == ""
    assert command(package__json="[]") == command(package__json="{") == ""
    assert command(pytest__ini="").endswith(" -m pytest -q")
    assert command(pytest__ini="", uv__lock="") == "uv run pytest -q"
    assert command(go__mod="") == "go test ./..." and command(Makefile="test:\n\ttrue") == "make test"


@pytest.mark.skipif(not __import__("shutil").which("node"), reason="needs node")
async def test_a_javascript_project(tmp_path):
    root = tmp_path / "js"
    root.mkdir()
    (root / "package.json").write_text(json.dumps(dict(type="module", scripts=dict(test="node --test"))))
    (root / "sum.js").write_text("export const sum = (a, b) => a + b;\n")
    (root / "sum.test.js").write_text("import test from 'node:test';import a from 'node:assert';import { sum } from './sum.js';"
                                      "test('adds', () => a.equal(sum(1, 2), 3));\n")
    tester = checks.Tester(tmp_path / "copies")
    good = await tester.run(root.resolve(), {"sum.js": "export const sum = (a, b) => b + a;\n"}, "node --test", timeout=60)
    bad = await tester.run(root.resolve(), {"sum.js": "export const sum = (a, b) => a - b;\n"}, "node --test", timeout=60)
    assert good["status"] == "passed" and good["passed"] == 1
    assert bad["status"] == "failed" and "adds" in bad["failing"]
