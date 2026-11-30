"""Gallery provenance and kind badges at the registry summary boundary."""

import pytest
import yaml

from plugins.workflows.registry import WorkflowRegistry


def test_saved_override_and_delete_restore_bundled_summary(tmp_path):
    bundled = tmp_path / "bundled"
    writable = tmp_path / "saved"
    bundled.mkdir()
    recipe = {
        "name": "demo",
        "description": "Bundled demo",
        "inputs": [{"name": "topic", "required": True, "description": "Subject"}],
        "steps": [{"id": "a", "subagent": "researcher", "depends_on": "start", "gate": "human"}],
    }
    path = bundled / "demo.yml"
    path.write_text(yaml.safe_dump(recipe), encoding="utf-8")
    reg = WorkflowRegistry([str(bundled), str(writable)], writable_dir=str(writable))
    original = {
        "name": "demo",
        "description": "Bundled demo",
        "inputs": recipe["inputs"],
        "steps": [{"id": "a", "subagent": "researcher", "depends_on": ["start"], "gate": "human"}],
        "source": "bundled",
        "kinds": ["subagent"],
    }
    assert reg.list() == [original]
    assert reg.get("demo") == recipe

    reg.save({**recipe, "description": "Saved demo"})
    assert reg.list() == [{
        **original, "description": "Saved demo", "source": "saved", "overrides_bundled": True,
    }]
    assert reg.delete("demo") is True
    assert reg.list() == [original]

    # A failed bundled read must not leave a stale override badge.
    reg.save(recipe)
    path.write_text("name: [", encoding="utf-8")
    reg.reload()
    assert reg.list() == [{**original, "source": "saved"}]
    assert reg.delete("demo") is True
    assert reg.list() == []


@pytest.mark.parametrize("explicit_writable", [False, True])
@pytest.mark.parametrize("steps, kinds", [
    ([], []),
    ([{"id": "a"}, {"id": "b", "kind": "tool"}, {"id": "c", "kind": "tool"},
      {"id": "d", "kind": "shell"}, "ignored"], ["shell", "subagent", "tool"]),
])
def test_saved_recipe_kinds(tmp_path, explicit_writable, steps, kinds):
    # Equivalent directory spellings still identify the writable directory.
    writable = str(tmp_path / "unused" / "..") if explicit_writable else None
    reg = WorkflowRegistry([str(tmp_path)], writable_dir=writable)
    reg.save({"name": "fresh", "steps": steps})
    summary, = reg.list()
    assert summary["source"] == "saved"
    assert summary["kinds"] == kinds
    assert "overrides_bundled" not in summary


def test_later_bundled_directory_keeps_existing_precedence(tmp_path):
    writable = tmp_path / "saved"
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    (bundled / "demo.yaml").write_text("name: demo\n", encoding="utf-8")
    reg = WorkflowRegistry([str(writable), str(bundled)], writable_dir=str(writable))
    reg.save({"name": "demo", "description": "saved"})
    summary, = reg.list()
    assert summary["source"] == "bundled"
    assert summary["description"] == ""
    assert "overrides_bundled" not in summary
