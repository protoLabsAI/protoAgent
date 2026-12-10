"""The Claude Code version in the OAuth User-Agent is read off disk, never by running the CLI
when the install layout tells us — running it stalled boot 5s after every CLI auto-update."""

import json
import subprocess

import pytest

from graph.providers import anthropic_oauth as ao


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    monkeypatch.setattr(ao, "_version_cache", None)


def _no_exec(*_a, **_k):
    raise AssertionError("claude --version must not run when the install layout names the version")


@pytest.mark.platform_sensitive
def test_native_installer_symlink_names_the_version(tmp_path, monkeypatch):
    target = tmp_path / "share" / "claude" / "versions" / "2.1.341"
    target.parent.mkdir(parents=True)
    target.write_text("")
    link = tmp_path / "bin" / "claude"
    link.parent.mkdir()
    link.symlink_to(target)
    monkeypatch.setattr(ao.shutil, "which", lambda cmd: str(link) if cmd == "claude" else None)
    monkeypatch.setattr(subprocess, "run", _no_exec)
    assert ao._claude_code_version() == "2.1.341"


@pytest.mark.platform_sensitive
def test_npm_install_reads_package_json(tmp_path, monkeypatch):
    pkg = tmp_path / "node_modules" / "@anthropic-ai" / "claude-code"
    pkg.mkdir(parents=True)
    (pkg / "cli.js").write_text("")
    (pkg / "package.json").write_text(json.dumps({"name": "@anthropic-ai/claude-code", "version": "2.0.9"}))
    link = tmp_path / "claude"
    link.symlink_to(pkg / "cli.js")
    monkeypatch.setattr(ao.shutil, "which", lambda cmd: str(link) if cmd == "claude" else None)
    monkeypatch.setattr(subprocess, "run", _no_exec)
    assert ao._claude_code_version() == "2.0.9"


def test_unknown_layout_falls_back_to_running_the_cli(tmp_path, monkeypatch):
    exe = tmp_path / "claude"
    exe.write_text("")
    monkeypatch.setattr(ao.shutil, "which", lambda cmd: str(exe) if cmd == "claude" else None)
    calls = []

    def fake_run(args, **_k):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="2.1.50 (Claude Code)\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert ao._claude_code_version() == "2.1.50"
    assert calls and calls[0][1] == "--version"


def test_not_installed_uses_the_fallback(monkeypatch):
    monkeypatch.setattr(ao.shutil, "which", lambda cmd: None)

    def missing(*_a, **_k):
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", missing)
    assert ao._claude_code_version() == ao._CLAUDE_CODE_VERSION_FALLBACK
