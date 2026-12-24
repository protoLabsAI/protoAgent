"""The bundle template reacts to member releases immediately (#2960 S1).

examples/bundles/template/.github/workflows/verify-bundle.yml gains a
`member-released` repository_dispatch trigger so an archetype's `bump` job fires
the moment a member plugin repo publishes a release, instead of waiting for the
weekly cron; examples/bundles/member-release-notify.yml is the member-side
release.yml step that sends the dispatch. These are templates — inert under
examples/ — so the contract they encode is only enforceable here, by parsing.
"""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "examples" / "bundles" / "template" / ".github" / "workflows" / "verify-bundle.yml"
NOTIFY = ROOT / "examples" / "bundles" / "member-release-notify.yml"


def _triggers(workflow: dict) -> dict:
    # PyYAML reads a bare `on:` key as YAML-1.1 boolean True.
    return workflow.get("on") or workflow.get(True)


def test_member_released_dispatch_triggers_verify_bundle() -> None:
    workflow = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    assert _triggers(workflow)["repository_dispatch"] == {"types": ["member-released"]}


def test_bump_gate_passes_repository_dispatch_and_skips_pull_request() -> None:
    """`bump` must run on the new dispatch but keep skipping PR-triggered runs.

    The single `!= 'pull_request'` inequality is load-bearing: it admits
    schedule, workflow_dispatch, AND repository_dispatch without enumerating
    them, so the new trigger needs no job-level change. Tightening it to an
    allowlist that omits repository_dispatch would silently undo #2960. The branch
    guard stops the verify run that `bump` starts on `bump-pins` from bumping again.
    """
    workflow = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    condition = " ".join(workflow["jobs"]["bump"]["if"].split())
    assert condition == "github.event_name != 'pull_request' && github.ref_name != 'bump-pins'"


def test_the_bump_branch_result_is_posted_where_the_pr_shows_it() -> None:
    """A workflow_dispatch run's checks never appear on the PR, so without this a
    failing bump looks the same as a passing one to whoever merges it."""
    workflow = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    report = workflow["jobs"]["report"]
    assert report["needs"] == "verify"
    assert "always()" in report["if"] and "github.ref_name == 'bump-pins'" in report["if"]
    assert "context=verify" in report["steps"][0]["run"]
    assert report["permissions"] == {"statuses": "write"}


def test_the_job_that_runs_plugin_code_can_only_read() -> None:
    workflow = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    assert workflow["permissions"] == {"contents": "read"}
    assert "permissions" not in workflow["jobs"]["verify"]
    assert workflow["jobs"]["bump"]["permissions"]["actions"] == "write"


def test_a_crashed_update_checker_fails_the_job() -> None:
    """The checker is piped into `tee`; without `shell: bash` GitHub runs the step
    with no pipefail and a crash looks like "no updates"."""
    workflow = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    check = next(s for s in workflow["jobs"]["bump"]["steps"] if s.get("id") == "check")
    assert "| tee" in check["run"] and check["shell"] == "bash"


def test_pr_verify_and_weekly_cron_are_unchanged() -> None:
    """S1 adds the dispatch only — PR-triggered verify and the Monday cron stay
    as they were (the cadence change is S2's slice)."""
    workflow = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    triggers = _triggers(workflow)
    assert "pull_request" in triggers
    assert "workflow_dispatch" in triggers
    assert [entry["cron"] for entry in triggers["schedule"]] == ["17 6 * * 1"]


def test_member_notify_step_dispatches_member_released_to_archetypes() -> None:
    """The member-side snippet sends the exact event the template listens for,
    only on runs that actually created a release (`exists == 'false'`)."""
    workflow = yaml.safe_load(NOTIFY.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["release"]["steps"]
    notify = next(step for step in steps if step.get("name") == "Notify archetype repos")

    assert notify["if"] == "steps.v.outputs.exists == 'false'"
    assert "gh api repos/$repo/dispatches" in notify["run"]
    assert "event_type=member-released" in notify["run"]
    assert "client_payload[plugin]=${{ github.repository }}" in notify["run"]
    assert "client_payload[tag]=${{ steps.v.outputs.tag }}" in notify["run"]


def test_member_notify_snippet_defaults_to_no_archetypes() -> None:
    """`archetype_repos` defaults to empty on both triggers, so a plugin that is
    in no archetype carries the notify step as a no-op."""
    workflow = yaml.safe_load(NOTIFY.read_text(encoding="utf-8"))
    triggers = _triggers(workflow)
    for trigger in ("workflow_dispatch", "workflow_call"):
        assert triggers[trigger]["inputs"]["archetype_repos"]["default"] == ""
