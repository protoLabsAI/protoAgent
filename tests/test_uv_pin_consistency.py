"""Keep every workflow on the same uv lockfile writer."""

from pathlib import Path

import pytest
import yaml


WORKFLOWS = Path(__file__).parent.parent / ".github" / "workflows"


def _assert_uv_pins_match(workflows: Path) -> None:
    pins = []
    for path in sorted(workflows.glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_name, job in workflow.get("jobs", {}).items():
            for index, step in enumerate(job.get("steps", []), start=1):
                if "astral-sh/setup-uv" in step.get("uses", ""):
                    version = (step.get("with") or {}).get("version")
                    pins.append((f"{path.name}:{job_name}:step {index}", version))

    assert pins, f"No astral-sh/setup-uv pins found in {workflows}"
    details = "\n".join(f"{location}: {version!r}" for location, version in pins)
    assert all(version for _, version in pins), f"setup-uv version missing:\n{details}"
    assert len({version for _, version in pins}) == 1, f"setup-uv versions differ:\n{details}"


def test_workflow_uv_pins_match() -> None:
    _assert_uv_pins_match(WORKFLOWS)


@pytest.mark.parametrize(
    "inputs, error",
    [
        ({"version": "2.0.0"}, "versions differ"),
        ({}, "version missing"),
        ({"version": None}, "version missing"),
        ({"version": ""}, "version missing"),
        (None, "version missing"),
    ],
)
def test_partial_bump_or_missing_pin_names_workflow(tmp_path, inputs, error) -> None:
    for filename, version_inputs in (
        ("checks.yml", {"version": "1.0.0"}),
        ("missed.yml", inputs),
    ):
        step = {"uses": "astral-sh/setup-uv@v7"}
        if version_inputs is not None:
            step["with"] = version_inputs
        workflow = {"jobs": {"build": {"steps": [step]}}}
        (tmp_path / filename).write_text(yaml.safe_dump(workflow), encoding="utf-8")

    with pytest.raises(AssertionError, match=error) as exc:
        _assert_uv_pins_match(tmp_path)
    assert "checks.yml:build:step 1: '1.0.0'" in str(exc.value)
    pin = inputs.get("version") if inputs is not None else None
    assert f"missed.yml:build:step 1: {pin!r}" in str(exc.value)


def test_no_setup_uv_steps_fails(tmp_path) -> None:
    (tmp_path / "other.yml").write_text(
        "jobs:\n  build:\n    steps:\n      - uses: actions/checkout@v7\n",
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="No astral-sh/setup-uv pins"):
        _assert_uv_pins_match(tmp_path)
