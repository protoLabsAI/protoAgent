"""The test-policy gate's arithmetic (``scripts/check_test_policy.py``, docs/dev/testing.md).

The gate itself runs against the real tree in ``scripts/gate.py``; this pins the
decisions a wrong edit would silently break: what a change is charged for, that a small
fix always fits, and that ``--tighten`` can never loosen a burndown.
"""

from __future__ import annotations

import json

import pytest

from scripts import check_test_policy as policy

LIMITS = {
    "free_test_lines": 250,
    "py_test_lines_per_source_line": 2.0,
    "web_unit_test_lines_per_source_line": 1.5,
    "e2e_tests": 5,
}


def _delta(**over: int) -> dict[str, int]:
    return {"py_test": 0, "py_source": 0, "web_test": 0, "web_source": 0, "e2e_tests": 0} | over


@pytest.mark.parametrize(
    ("delta", "over"),
    [
        (_delta(py_test=250, py_source=3), []),  # a small fix with its tests: free allowance
        (_delta(py_test=1000, py_source=500), []),  # at 2x source
        (_delta(py_test=582), ["Python"]),  # test-only, past the free allowance
        (_delta(py_test=588, py_source=192), ["Python"]),  # 3x source
        (_delta(py_test=300, py_source=-40), ["Python"]),  # removed source earns no budget
        (_delta(web_test=299, web_source=89), ["console unit"]),
        (_delta(e2e_tests=6), ["Playwright"]),
        (_delta(py_test=-400, web_test=-10, e2e_tests=-2), []),  # deleting is always fine
    ],
)
def test_a_change_is_charged_only_for_its_own_diff(delta, over):
    messages = policy.change_violations(delta, LIMITS)
    assert len(messages) == len(over)
    assert all(label in message for label, message in zip(over, messages))


def test_the_message_says_how_much_to_cut():
    (message,) = policy.change_violations(_delta(py_test=588, py_source=192), LIMITS)
    assert "budget is 384" in message and "cut 204" in message


def test_burndowns_fail_over_their_ceiling_and_tighten_never_raises_one():
    actual = {"web_e2e_tests": 999, "py_real_sleeps": 3, "e2e_fixed_waits": 1}
    ceilings = {"py_real_sleeps": 2, "e2e_fixed_waits": 5}
    assert [m.split(":")[0] for m in policy.violations(actual, ceilings)] == ["py_real_sleeps"]
    assert policy.tightened(actual, ceilings) == {"py_real_sleeps": 2, "e2e_fixed_waits": 1}


@pytest.mark.parametrize(
    ("used", "source", "allowed", "waive", "status"),
    [(180, 0, 250, False, 0), (262, 0, 250, False, 1),
     (262, 0, 250, True, 0), (401, 200, 400, False, 1)],
)
def test_cli_reports_budgets_on_pass_fail_and_waiver(tmp_path, monkeypatch, capsys, used, source, allowed, waive, status):
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps({"per_change": LIMITS, "burndown": {}}))
    monkeypatch.setattr(policy, "BASELINE", baseline)
    monkeypatch.setattr(policy, "measure", lambda: {})
    monkeypatch.setattr(policy, "change_delta", lambda: _delta(py_test=used, py_source=source, web_test=30, e2e_tests=2))
    monkeypatch.setenv("TEST_POLICY_ALLOW", "1" if waive else "0")
    assert policy.main([]) == status
    output = capsys.readouterr()
    assert f"budget Python tests {used} used of {allowed} ({allowed - used} left)" in output.out
    assert "budget console unit tests 30 used of 250 (220 left)" in output.out
    assert "budget Playwright tests 2 used of 5 (3 left)" in output.out
    if status:
        assert "FAIL  this change adds" in output.err
        assert f"cut {used - allowed}" in output.err
    if waive:
        assert "ALLOWED (test-budget)" in output.out


def test_budget_only_skips_burndowns_but_default_still_enforces_them(tmp_path, monkeypatch, capsys):
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps({"per_change": LIMITS, "burndown": {"py_real_sleeps": 0}}))
    monkeypatch.setattr(policy, "BASELINE", baseline)
    monkeypatch.setattr(policy, "change_delta", lambda: _delta())

    def unexpected_scan():
        pytest.fail("budget-only must not scan the tree")

    monkeypatch.setattr(policy, "measure", unexpected_scan)
    assert policy.main(["--budget"]) == 0
    assert "budget Python tests 0 used of 250 (250 left)" in capsys.readouterr().out
    monkeypatch.setattr(policy, "measure", lambda: {"py_real_sleeps": 1})
    monkeypatch.setenv("TEST_POLICY_ALLOW", "1")
    assert policy.main([]) == 1
    assert "FAIL  py_real_sleeps" in capsys.readouterr().err


def test_untracked_files_count_like_added_files(tmp_path, monkeypatch):
    files = {
        "tests/new test.py": "one\ntwo",  # final unterminated line counts in git
        "src/new.py": "source\n",
        "apps/web/src/new.test.ts": "test\n",
        "apps/web/src/new.ts": "source\n",
        "apps/web/e2e/new.spec.ts": "test('new', () => {});\n",
        "tests/binary.py": "binary\0data",
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    monkeypatch.setattr(policy, "REPO", tmp_path)
    responses = {
        ("merge-base", "HEAD", "base"): "fork\n",
        ("diff", "--numstat", "fork"): "3\t1\ttests/existing.py\n",
        ("diff", "-U0", "fork", "--", policy.WEB_E2E): "",
        ("ls-files", "--others", "--exclude-standard", "-z"): "\0".join(files) + "\0",
    }
    monkeypatch.setattr(policy, "_git", lambda *args: responses[args])
    assert policy.change_delta("base") == _delta(py_test=4, py_source=1, web_test=1, web_source=1, e2e_tests=1)
