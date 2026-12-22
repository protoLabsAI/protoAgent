"""Preview sharpness comes from Chrome's launch scale, with layout in CSS pixels."""

import importlib
from pathlib import Path

import pytest

from graph.plugins.testkit import load_plugin

_PKG = load_plugin(Path(__file__).resolve().parents[1] / "plugins" / "agent_browser")
runtime = importlib.import_module(f"{_PKG.__name__}.runtime")


@pytest.mark.parametrize(
    ("cfg", "expected"),
    [
        ({}, ["--force-device-scale-factor=2"]),
        ({"device_scale_factor": 1}, []),
        ({"device_scale_factor": "1"}, []),
        ({"device_scale_factor": 1.5}, ["--force-device-scale-factor=1.5"]),
        ({"device_scale_factor": "invalid"}, ["--force-device-scale-factor=2"]),
        ({"browser_args": "--mute-audio,--force-device-scale-factor=1.25"}, ["--force-device-scale-factor=1.25"]),
    ],
)
def test_preview_scales_frames_without_page_zoom(cfg, expected):
    flags = runtime.launch_flags(cfg)
    args = flags[flags.index("--args") + 1].split(",")
    assert [arg for arg in args if arg.startswith("--force-device-scale-factor")] == expected
    assert all("zoom" not in flag.lower() for flag in flags)
