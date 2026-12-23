"""On-demand original chat attachments and image organization in managed projects."""

from __future__ import annotations

import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
from typing import Annotated, Any, Literal

from langchain_core.tools import tool
from langgraph.prebuilt import InjectedState

from graph.fs_changes import publish_fs_changed
from graph.message_blocks import role_of, text_of
from graph.sdk import plugin_store
from infra.media import media_dir, resolve_media, save_media
from tools.fs_tools import live_project_registry

_SUFFIX = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif", "image/bmp": ".bmp"}
_UNAVAILABLE = "Image unavailable in this chat. Ask the user to reattach it."


def _latest_ids(messages) -> list[str]:
    for message in reversed(messages):
        if role_of(message) not in ("human", "user"):
            continue
        text = text_of(message)
        _, marker, refs = text.rpartition("[attached-image refs]")
        if marker:
            return re.findall(r"image \d+ = `([a-f0-9]{32})`", refs)
        # Never silently substitute a previous batch for an unbridged image.
        if "_[image_url]_" in text or "_[image]_" in text:
            break
    return []


def _attachment(mid: str, session_id: str) -> Path | None:
    if not session_id or not re.fullmatch("[a-f0-9]{32}", mid):
        raise ValueError(_UNAVAILABLE)
    sidecar = media_dir() / f".{mid}.json"
    try:
        if sidecar.is_symlink():
            raise ValueError
        record = json.loads(sidecar.read_text())
        meta = record["meta"]
        if record.get("owner") or meta["source"] != "user_attachment" or meta["session_id"] != session_id:
            raise ValueError
        mime = record["mime"]
        if mime not in _SUFFIX:
            return None
        found = resolve_media(mid + _SUFFIX[mime])
        if found and found[1] == mime and not found[0].is_symlink():
            return found[0]
    except (KeyError, TypeError, OSError, ValueError):
        pass
    raise ValueError(_UNAVAILABLE)


def _read_image(path: Path) -> tuple[bytes, str]:
    """Keep validation and any subsequent copy on the same bytes. Match view_image's limit."""
    from PIL import Image

    if not path.is_file() or path.suffix.lower() not in {*_SUFFIX.values(), ".jpeg"}:
        raise ValueError("Expected a JPEG, PNG, WebP, GIF or BMP file.")
    try:
        limit = 40 * 1024 * 1024
        with path.open("rb") as file:
            data = file.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Image exceeds the 40 MiB limit.")
        with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP", "GIF", "BMP"]) as image:
            mime = image.get_format_mimetype()
            if _SUFFIX[mime] != _suffix(path):
                raise ValueError("Image type and extension differ.")
            image.verify()
            return data, mime
    except (Image.DecompressionBombError, KeyError, SyntaxError, OSError) as exc:
        raise ValueError("Invalid or unreadable image.") from exc


def _suffix(path: Path) -> str:
    ext = path.suffix.lower()
    return ".jpg" if ext == ".jpeg" else ext


def _path(registry, project: str, relative: str) -> Path:
    if (
        not relative
        or relative != relative.strip()
        or "\\" in relative
        or ":" in relative
        or ".." in Path(relative).parts
    ):
        raise ValueError("Use a relative project path without traversal.")
    target = registry.resolve(project, relative)
    proj = registry.get(project)
    if not proj.write:
        raise ValueError("Project is read-only.")
    if target != proj.root / relative or target.is_symlink():
        raise ValueError("Choose a path without symbolic links.")
    return target


def _receipt(data: bytes) -> Path:
    # A moved or renamed original can be reattached even after media GC.
    # Retain only a digest, never another photo, chat ID or filename.
    return plugin_store("originals", plugin_id="image_assets") / hashlib.sha256(data).hexdigest()


def _copy(data: bytes, target: Path, *, original: bool = False) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    # Original image metadata may include location or camera details.
    out = open(target, "xb", opener=lambda path, flags: os.open(path, flags, 0o600))
    try:
        with out:
            out.write(data)
        if original:
            _receipt(data).touch()
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def _error(exc: Exception) -> str:
    if isinstance(exc, FileExistsError):
        return "Destination already exists. Choose another name."
    return str(exc) if isinstance(exc, ValueError) else "File operation failed. Check path and permissions."


def _changed(state, registry, project, paths, tool_name):
    publish_fs_changed(project, paths, source="agent")
    # Binary files are outside the text-edit journal. Warn even for mixed turns.
    try:
        from tools.turn_undo import note_unrecorded
    except ImportError:  # Older hosts have no undo journal.
        return
    note_unrecorded(state, tool_name, project, registry, reason="Undo does not restore image file changes.")


def build_tools(all_tools, config):
    available = {t.name for t in all_tools}
    if not config.filesystem_enabled or "write_file" not in available:
        return []

    @tool
    def save_image_assets(
        media_ids: list[str] | None = None,
        names: list[str] | None = None,
        folder: str = "assets/images",
        project: str = "workspace",
        state: Annotated[Any, InjectedState] = None,
    ) -> dict:
        """Save chat photos as original files only on request or when a task needs files.
        Defaults to all photos in the latest attachment batch. For a selection, pass
        ordered media_ids from this chat's attached-image refs. Optional names are
        filenames without extensions, one per photo. Never overwrites. Returns paths
        for view_image and other project tools plus any per-image errors.
        """
        state = state or {}
        if state.get("incognito") or not state.get("session_id"):
            return {"ok": False, "error": "Use a regular chat with attached images."}
        ids = media_ids if media_ids is not None else _latest_ids(state.get("messages", []))
        if not ids:
            return {"ok": False, "error": _UNAVAILABLE}
        if names is not None and len(names) != len(ids):
            return {"ok": False, "error": "Supply one name per selected image."}
        registry = live_project_registry(config)
        saved, errors = [], []
        for index, mid in enumerate(ids):
            try:
                source = _attachment(mid, state.get("session_id"))
                if source is None:
                    raise ValueError("Use a JPEG, PNG, WebP, GIF or BMP attachment.")
                name = names[index] if names is not None else mid
                if not name.strip() or name.startswith(".") or Path(name).name != name:
                    raise ValueError("Use a single filename per image.")
                if not Path(name).suffix:
                    name += source.suffix
                if _suffix(Path(name)) != source.suffix:
                    raise ValueError("Omit the extension or match the original image type.")
                target = _path(registry, project, (Path(folder) / name).as_posix())
                data, _ = _read_image(source)
                _copy(data, target, original=True)
                saved.append({"media_id": mid, "path": target.relative_to(registry.get(project).root).as_posix()})
            except (ValueError, OSError) as exc:
                errors.append({"image": index + 1, "error": _error(exc)})
        if saved:
            _changed(state, registry, project, [item["path"] for item in saved], "save_image_assets")
        return {"ok": not errors, "project": project, "saved": saved, "errors": errors}

    @tool
    def organize_image_asset(
        source_path: str,
        destination_path: str,
        action: Literal["move", "copy"],
        project: str = "workspace",
        state: Annotated[Any, InjectedState] = None,
    ) -> dict:
        """Move (including rename) or copy a saved image within a managed project.
        Use relative file paths including the same image extension. Never overwrites.
        """
        registry = live_project_registry(config)
        try:
            source = _path(registry, project, source_path)
            target = _path(registry, project, destination_path)
            if _suffix(source) != _suffix(target):
                raise ValueError("Keep the same image extension.")
            data, _ = _read_image(source)
            if action == "move":
                if registry.get(project).no_delete or "delete_file" not in available:
                    raise ValueError("Moves are disabled here. Use copy.")
                # A same-volume rename with no replacement, including on POSIX.
                target.parent.mkdir(parents=True, exist_ok=True)
                os.link(source, target)
                try:
                    source.unlink()
                except OSError:
                    _changed(state, registry, project, [destination_path], "organize_image_asset")
                    return {
                        "ok": False,
                        "error": "Both paths now link to the same file. Could not remove the old name.",
                    }
            else:
                _copy(data, target)
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": _error(exc)}
        _changed(state, registry, project, [source_path, destination_path], "organize_image_asset")
        return {"ok": True, "project": project, "path": destination_path}

    @tool
    def reuse_image_assets(
        paths: list[str],
        project: str = "workspace",
        state: Annotated[Any, InjectedState] = None,
    ) -> dict:
        """Get fresh chat media IDs for original photos previously saved with save_image_assets.
        Use when another tool needs media IDs, e.g. to add saved photos to Inventory
        in a later chat. Pass ordered relative paths. Renamed or moved originals work.
        For simple inspection use view_image directly.
        """
        state = state or {}
        if state.get("incognito") or not state.get("session_id") or not paths:
            return {"ok": False, "error": "Specify saved photo paths in a regular chat."}
        registry = live_project_registry(config)
        media_ids = []
        for path in paths:
            try:
                data, mime = _read_image(_path(registry, project, path))
                if not _receipt(data).is_file():
                    raise ValueError("This file is not an unchanged saved chat photo.")
                meta = {"source": "user_attachment", "via": "image_assets", "session_id": state["session_id"]}
                media_ids.append(save_media(data, mime, meta).id)
            except (ValueError, OSError) as exc:
                return {"ok": False, "path": path, "error": _error(exc)}
        return {"ok": True, "media_ids": media_ids}

    if "view_image" not in available:
        return [save_image_assets]
    return [save_image_assets, organize_image_asset, reuse_image_assets]


def register(registry):
    registry.register_late_tool_factory(build_tools)
