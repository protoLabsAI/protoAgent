"""Chat attachments -> persistent managed project files, through the agent tools."""

import base64
from io import BytesIO

from langchain_core.messages import HumanMessage
from PIL import Image
import pytest

from graph.config import LangGraphConfig
from graph.plugins.host import HOST
from infra.media import save_media
from plugins.image_assets import build_tools
from runtime.state import STATE
from server.chat import _vision_human_message
from tools.fs_tools import build_fs_tools

pytestmark = pytest.mark.platform_sensitive


def picture(fmt="PNG", color="blue"):
    stream = BytesIO()
    Image.new("RGB", (16, 16), color).save(stream, format=fmt)
    return stream.getvalue()


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "work"
    root.mkdir()
    spec = dict(name="workspace", path=str(root), write=True)
    config = LangGraphConfig(filesystem_enabled=True, filesystem_projects=[spec])
    monkeypatch.setattr(HOST, "config", lambda: config)
    monkeypatch.setattr(STATE, "graph_config", config)
    tools = {t.name: t for t in build_tools(build_fs_tools(config), config)}
    return root, config, tools["save_image_assets"], tools["organize_image_asset"]


@pytest.mark.parametrize("vision", [False, True])
def test_save_latest_batch_then_reuse_selected_original(project, vision):
    root, config, save, organize = project
    config.model_vision = vision
    originals = [picture(), picture("JPEG", "green")]
    images = [
        (mime, f"data:{mime};base64," + base64.b64encode(data).decode())
        for mime, data in zip(["image/png", "image/jpeg"], originals)
    ]
    state = dict(
        session_id="abc",
        messages=[
            _vision_human_message("earlier", images[:1], session_id="abc"),
            _vision_human_message("look", images, session_id="abc"),
            HumanMessage(content="Keep the last two"),
        ],
    )
    assert not list(root.iterdir())
    saved = save.invoke(dict(state=state, names=["front", "back"]))
    assert saved["ok"], saved
    paths = [entry["path"] for entry in saved["saved"]]
    assert paths == ["assets/images/front.png", "assets/images/back.jpg"]
    assert [(root / path).read_bytes() for path in paths] == originals

    move = dict(source_path=paths[0], destination_path="listing/main.png", action="move")
    assert organize.invoke(move)["ok"]
    assert not (root / paths[0]).exists()
    assert (root / "listing/main.png").read_bytes() == originals[0]
    selected = save.invoke(dict(state=state, media_ids=[saved["saved"][0]["media_id"]], folder="other"))
    assert (root / selected["saved"][0]["path"]).read_bytes() == originals[0]


def test_only_regular_same_session_attachments_can_be_saved(project):
    root, _, save, _ = project
    meta = dict(source="user_attachment", session_id="abc")
    valid = save_media(picture(), "image/png", meta)
    other = save_media(picture(), "image/png", {**meta, "session_id": "other"})
    generated = save_media(picture(), "image/png", {"session_id": "abc"})
    corrupt = save_media(b"not an image", "image/png", meta)
    for state in [{}, dict(session_id="abc", incognito=True), dict(session_id="other")]:
        assert not save.invoke(dict(state=state, media_ids=[valid.id]))["ok"]
    assert not list(root.iterdir())
    result = save.invoke(
        dict(state={"session_id": "abc"}, media_ids=[other.id, generated.id, "../bad", "a" * 32, corrupt.id, valid.id])
    )
    assert not result["ok"] and len(result["errors"]) == 5
    assert [row["media_id"] for row in result["saved"]] == [valid.id]


def test_fence_permissions_collisions_and_independent_copies(project):
    root, config, save, organize = project
    ref = save_media(picture(), "image/png", dict(source="user_attachment", session_id="abc"))
    args = dict(state={"session_id": "abc"}, media_ids=[ref.id], folder=".", names=["front"])
    for overrides in [dict(folder="../escape"), dict(names=["../escape"]), dict(names=["image.js"])]:
        assert not save.invoke({**args, **overrides})["ok"]
    assert not (root.parent / "escape").exists()
    assert save.invoke(args)["ok"]
    front, back = root / "front.png", root / "back.png"
    back.write_bytes(picture(color="red"))
    move = dict(source_path="front.png", destination_path="back.png", action="move")
    assert not organize.invoke(move)["ok"]
    assert front.read_bytes() == picture() and back.read_bytes() == picture(color="red")
    assert not save.invoke({**args, "names": ["back"]})["ok"]
    move["destination_path"] = "copy.png"
    config.filesystem_projects[0]["no_delete"] = True
    assert not organize.invoke(move)["ok"]
    assert organize.invoke({**move, "action": "copy"})["ok"]
    (root / "copy.png").write_bytes(b"changed")
    assert front.read_bytes() == ref.path.read_bytes() == picture()
    config.filesystem_projects[0]["write"] = False
    assert not save.invoke({**args, "names": ["new"]})["ok"]
    assert not (root / "new.png").exists()
    assert not build_tools([], config)


def test_symlink_is_never_moved_or_followed(project):
    root, _, _, organize = project
    (root / "real.png").write_bytes(picture())
    try:
        (root / "link.png").symlink_to(root / "real.png")
    except OSError:
        pytest.skip("symlinks unavailable here")
    result = organize.invoke(dict(source_path="link.png", destination_path="moved.png", action="move"))
    assert not result["ok"]
    assert (root / "real.png").is_file() and not (root / "moved.png").exists()


def test_reuse_in_new_chat_after_media_cleanup_requires_unchanged_upload(project):
    root, config, save, organize = project
    tools = {t.name: t for t in build_tools(build_fs_tools(config), config)}
    reuse = tools["reuse_image_assets"]
    for t in [save, reuse]:
        assert "state" not in t.tool_call_schema.model_json_schema()["properties"]
    ref = save_media(picture(), "image/png", dict(source="user_attachment", session_id="first"))
    saved = save.invoke(dict(state={"session_id": "first"}, media_ids=[ref.id]))
    ref.path.unlink()
    path = "renamed/photo.png"
    assert organize.invoke(dict(source_path=saved["saved"][0]["path"], destination_path=path, action="move"))["ok"]
    args = dict(paths=[path], state={"session_id": "second"})
    assert not reuse.invoke({**args, "state": {"session_id": "second", "incognito": True}})["ok"]
    ids = reuse.invoke(args)["media_ids"]
    assert ids != [ref.id]
    assert not save.invoke(dict(media_ids=ids, state={"session_id": "first"}))["ok"]
    copy = save.invoke(dict(media_ids=ids, state=args["state"]))
    assert (root / copy["saved"][0]["path"]).read_bytes() == picture()
    (root / path).write_bytes(picture(color="yellow"))
    assert not reuse.invoke(args)["ok"]
