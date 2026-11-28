"""Host-free plugin test harness — load a plugin and exercise its REAL modules
(relative imports + host APIs) without a running protoAgent.

Why this exists: a plugin is a package whose modules use relative imports
(``from . import client``) and may touch host-only modules (``graph.*``,
``knowledge.store``) that protoAgent provides at runtime but aren't pip deps. So a
plain ``import client`` from the repo root fails, and a plugin's engine logic
(``fleet.autopilot`` role assignment, a trade-route ranker, …) goes untested unless
every bit is hand-extracted into dependency-free modules. This harness removes that
tax: it loads the plugin the way the host does, so its sibling modules are importable
and its host imports resolve to stubs.

Two capabilities:
  * ``load_plugin(root)``     — import the plugin dir as a package so ``from . import x``
    resolves and ``import <pkg>.fleet`` works → unit-test deep engine modules directly.
  * ``install_host_stubs()``  — register stub ``graph.*`` / ``knowledge.*`` modules in
    ``sys.modules`` so the plugin's host imports load (and are monkeypatchable) with no
    host. Plus ``FakeRegistry`` to capture what ``register()`` contributes.

Self-contained on purpose: **stdlib only, zero protoAgent-internal imports**, so it works
both in-repo (``from graph.plugins.testkit import load_plugin``) AND vendored verbatim into
a standalone plugin's CI (the scaffolder copies this file to ``tests/_plugin_testkit.py``).
The package naming mirrors ``graph/plugins/loader.py`` so tests exercise the SAME import
paths the runtime uses — keep the two in sync.

Rule for the plugin's ROOT ``__init__.py``: keep ``__init__.py`` importable standalone;
do relative imports inside ``register()``. pytest imports the root ``__init__.py`` on its
own (no parent package) before ``load_plugin`` runs, so a module-level ``from . import x``
there fails every test. Sibling modules may use relative imports among themselves.
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import os
import re
import sys
import tempfile
import types
from pathlib import Path, PurePosixPath

__all__ = [
    "plugin_module_name",
    "load_plugin",
    "install_host_stubs",
    "FakeRegistry",
    "use_fixture_python",
]


def plugin_module_name(plugin_id: str) -> str:
    """The synthetic package name a plugin loads under — mirrors
    ``graph.plugins.loader._plugin_module_name`` (a hyphen in the module name breaks the
    relative-import machinery, so non-identifier chars become ``_``)."""
    return "protoagent_plugin_" + re.sub(r"\W", "_", plugin_id)


def load_plugin(root, plugin_id: str | None = None, *, entry: str = "__init__.py"):
    """Import a plugin directory as a PACKAGE and return the package module.

    After this, the plugin's own relative imports resolve and you can reach its sibling
    modules — ``import <pkg>.fleet`` / ``getattr(pkg, "fleet")`` — to unit-test engine
    logic directly, exactly as the host loads it (under ``protoagent_plugin_<id>`` with the
    plugin dir on the package search path). Idempotent + reload-safe: re-loading purges the
    package AND its cached submodules so an edited sibling re-execs (mirrors the loader).

    Args:
        root: the plugin directory (where ``__init__.py`` lives).
        plugin_id: the plugin id; defaults to the directory name.
        entry: the entry module filename (``__init__.py`` or ``plugin.py``).
    """
    root = Path(root).resolve()
    name = plugin_module_name(plugin_id or root.name)
    for cached in [m for m in list(sys.modules) if m == name or m.startswith(name + ".")]:
        sys.modules.pop(cached, None)
    spec = importlib.util.spec_from_file_location(name, str(root / entry), submodule_search_locations=[str(root)])
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not create an import spec for {root / entry}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # register BEFORE exec so `from .x import y` finds the parent
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


# ── fixture Python runtime (#4807 part 2) ──────────────────────────────────────────────
# ``sdk.plugin_python`` / ``sdk.worker`` resolve a plugin's venv through
# ``infra.python_runtime``, which honours the ``PROTOAGENT_PLUGIN_PYTHON_<ID>`` override. A
# contract test for a worker shouldn't need ``uv`` to provision a venv in CI, so this builds a
# throwaway one with the stdlib ``venv`` module (from the test's own interpreter by default)
# and points that override at it. Host-free by contract, so the two constants + the key rule
# are duplicated from ``infra.python_runtime`` (a parity test keeps them in sync — same
# reasoning as the ``_slugify_slash`` / ``SERVICE_NAME_RE`` duplications below).
_VENV_ENV_PREFIX = "PROTOAGENT_PLUGIN_PYTHON_"
_VENV_MARKER = ".protoagent-plugin-runtime.json"


def _venv_env_key(plugin_id: str) -> str:
    """The override env var for ``plugin_id`` — mirrors ``infra.python_runtime._venv_env_key``
    (upper-cased id, every run of non-alphanumerics folded to ``_``)."""
    return _VENV_ENV_PREFIX + re.sub(r"[^A-Z0-9]+", "_", plugin_id.upper())


def _interpreter_version(interp: Path) -> str:
    """The ``major.minor`` of ``interp``. The running interpreter's is read directly; any other
    is probed once — written into the runtime marker so ``plugin_venv_state`` reads it as the
    provisioned version."""
    if interp == Path(sys.executable).resolve():
        return f"{sys.version_info.major}.{sys.version_info.minor}"
    import subprocess

    out = subprocess.run(  # noqa: S603 — fixed argv, interpreter path supplied by the test
        [str(interp), "-c", "import sys;print(f'{sys.version_info.major}.{sys.version_info.minor}')"],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def _build_fixture_venv(base: Path, interp: Path) -> None:
    """Create a REAL venv at ``base`` from ``interp`` with the stdlib ``venv`` module (no ``uv``,
    no pip, no network) so the interpreter it exposes (``bin/python`` / ``Scripts\\python.exe``)
    actually resolves its own stdlib on EVERY OS — a bare symlink or copy of ``python.exe`` can't
    on Windows (it has no ``pyvenv.cfg`` landmark, so it never finds its prefix). When ``interp``
    is the running interpreter we build in-process; otherwise we drive that interpreter's own
    ``-m venv``."""
    base.parent.mkdir(parents=True, exist_ok=True)
    if interp == Path(sys.executable).resolve():
        import venv

        venv.create(str(base), with_pip=False, clear=True, symlinks=os.name != "nt")
    else:
        import subprocess

        subprocess.run([str(interp), "-m", "venv", "--without-pip", "--clear", str(base)], check=True)  # noqa: S603


def use_fixture_python(plugin_id: str, path=None, *, version: str | None = None, root=None, monkeypatch=None) -> Path:
    """Point ``plugin_id``'s Python runtime at a fixture interpreter so ``sdk.plugin_python`` /
    ``sdk.worker`` resolve it WITHOUT ``uv`` — the seam a worker contract test uses in CI.

    Builds a real, throwaway venv at ``root`` from the fixture interpreter using the stdlib
    ``venv`` module (no ``uv``, no pip, no network) and sets the ``PROTOAGENT_PLUGIN_PYTHON_<ID>``
    override to it. A real venv — not a lone symlink/copy of ``python.exe`` — is what makes the
    resolved interpreter find its own stdlib on Windows as well as POSIX, so the worker actually
    runs there. Returns the venv directory.

    Args:
        plugin_id: the plugin whose runtime to redirect.
        path: the fixture interpreter; defaults to ``sys.executable`` (the test's own Python).
        version: the ``major.minor`` written into the marker, so ``plugin_venv_state`` /
            ``plugin_venv_python(version=…)`` read it as satisfied. Defaults to the fixture
            interpreter's own version (so ``plugin_venv_state`` reports ``"ok"``).
        root: where to build the venv; defaults to a fresh ``tempfile.mkdtemp``. Pass
            ``tmp_path / "venv"`` to tie its lifetime to pytest's cleanup.
        monkeypatch: a pytest ``monkeypatch`` fixture — when given, the env var is set through
            it so it is auto-restored; otherwise it is set on ``os.environ`` (unset it with
            ``os.environ.pop(testkit._venv_env_key(id))``).

    ```python
    def test_worker_round_trip(tmp_path, monkeypatch):
        testkit.use_fixture_python("my-plugin", root=tmp_path / "venv", monkeypatch=monkeypatch)
        assert sdk.worker("my-plugin", str(script), {"n": 1}) == {"doubled": 2}
    ```
    """
    interp = Path(path).resolve() if path else Path(sys.executable).resolve()
    base = Path(root) if root is not None else Path(tempfile.mkdtemp(prefix="protoagent-fixture-venv-"))
    _build_fixture_venv(base, interp)
    marker_version = str(version) if version else _interpreter_version(interp)
    (base / _VENV_MARKER).write_text(
        json.dumps({"version": marker_version, "requirements_hash": ""}), encoding="utf-8"
    )
    key = _venv_env_key(plugin_id)
    if monkeypatch is not None:
        monkeypatch.setenv(key, str(base))
    else:
        os.environ[key] = str(base)
    return base


# ── host stubs ───────────────────────────────────────────────────────────────────────
# protoAgent provides these modules at runtime but they aren't pip deps, so a plugin's
# `from graph.sdk import complete` / `from knowledge.store import KnowledgeStore` raise
# ModuleNotFoundError under bare pytest. We register lightweight stand-ins. Each undefined
# attribute resolves to a stub that's safe to IMPORT and to monkeypatch, but RAISES if
# actually called unpatched — so a test that exercises a host seam without patching it
# fails loudly rather than silently passing against a fake.


def _raise_unpatched(dotted: str):
    def _stub(*_a, **_k):
        raise RuntimeError(
            f"{dotted} is a stubbed host seam — monkeypatch it in your test "
            f"(install_host_stubs registered a placeholder so the import resolves)."
        )

    return _stub


class _StubModule(types.ModuleType):
    """A stub host module: declared attributes are returned as-is; any other attribute
    resolves to a raise-when-called placeholder (so imports succeed and seams are
    patchable). Marked as a package (``__path__``) so submodules resolve."""

    def __init__(self, name: str, attrs: dict | None = None):
        super().__init__(name)
        self.__path__ = []  # type: ignore[attr-defined]
        for k, v in (attrs or {}).items():
            setattr(self, k, v)

    def __getattr__(self, item: str):
        if item.startswith("__"):
            raise AttributeError(item)
        return _raise_unpatched(f"{self.__name__}.{item}")


# Some host seams a plugin doesn't just IMPORT but CALLS at register() time — it constructs a
# ``SubagentConfig`` and builds knob tools while wiring the registry. Those can't be the
# raise-when-called placeholder (that turns a scaffolded plugin's own smoke test red before it
# writes a line — #1764); they need permissive, RECORD-ONLY stand-ins that run host-free while
# keeping the contribution assertable.


class _StubSubagentConfig:
    """Stand-in for ``graph.subagents.config.SubagentConfig`` — stores every kwarg as an
    attribute, so ``registry.register_subagent(SubagentConfig(name=..., ...))`` runs with no
    host and the captured config stays assertable (``reg.subagents[0].name``)."""

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _StubKnobs:
    """Chainable no-op stand-in for ``graph.knobs.Knobs`` (re-exported from ``graph.sdk``):
    ``define``/``preset`` record the declaration and return ``self`` so a plugin's fluent knob
    setup runs host-free; the reads mirror the real surface so an engine that reads a default
    back at register() time still works (and the record stays assertable)."""

    def __init__(self, *_a, **_k):
        self.defined: dict = {}
        self.defined_presets: dict = {}

    def define(self, name=None, default=None, **_k) -> "_StubKnobs":
        if name is not None:
            self.defined[name] = default
        return self

    def preset(self, name=None, overrides=None, **_k) -> "_StubKnobs":
        if name is not None:
            self.defined_presets[name] = dict(overrides or {})
        return self

    def get(self, name):
        return self.defined.get(name)

    def values(self) -> dict:
        return dict(self.defined)

    def presets(self) -> dict:
        return dict(self.defined_presets)


def _make_knob_tools(
    knobs=None, *, prefix: str = "knobs", show: bool = True, tune: bool = True, presets: bool = True, **_k
) -> list:
    """Stand-in for ``graph.knobs.make_knob_tools`` — returns one harmless, record-only stub
    tool per enabled control, named like the real ``<prefix>_knobs`` / ``_tune`` / ``_preset``,
    so a plugin can ``registry.register_tools(make_knob_tools(...))`` with no host and the tool
    contribution stays assertable (instead of the old raise-when-called placeholder)."""
    made: list = []
    for enabled, suffix in ((show, "knobs"), (tune, "tune"), (presets, "preset")):
        if enabled:
            made.append(types.SimpleNamespace(name=f"{prefix}_{suffix}"))
    return made


def _make_attach_file_stub():
    """Stand-in for ``graph.sdk.attach_file`` (#4252): records each call on ``.calls`` and
    returns False — host-free there is no armed turn to deliver a file to, which is exactly
    what the real seam returns outside one. A plugin that imports it directly (instead of the
    ``getattr(sdk, "attach_file", None)`` guard) keeps running under the testkit, and a test
    can assert what it tried to attach (``sys.modules["graph.sdk"].attach_file.calls``)."""
    calls: list[dict] = []

    def attach_file(ref, *, name: str = "", mime: str = "", ttl_s=None) -> bool:
        calls.append({"ref": ref, "name": name, "mime": mime, "ttl_s": ttl_s})
        return False

    attach_file.calls = calls  # type: ignore[attr-defined]
    return attach_file


def _make_plugin_store_stub():
    """Stand-in for ``graph.sdk.plugin_store`` (part of #4808): host-free there is no instance
    root, so this roots every plugin's store under a throwaway temp dir (``tempfile.mkdtemp``,
    created lazily — one root per ``install_host_stubs`` call) and returns the created
    ``<root>/<plugin_id>/<subdir>``. It keeps the real seam's guards — a non-bare ``plugin_id``
    or an absolute / upward-escaping ``subdir`` raises ValueError — so a plugin that writes under
    its own store (``sdk.plugin_store(plugin_id=registry.plugin_id) / "state.db"``) runs under
    the testkit instead of hitting the raise-when-called placeholder, and a test can exercise the
    path with no host. ``.root`` exposes the chosen temp root once materialized (``None`` until
    the first call), mirroring how ``_make_attach_file_stub`` exposes ``.calls``."""
    state: dict = {"root": None}

    def plugin_store(subdir: str = "", *, plugin_id: str) -> Path:
        pid = (plugin_id or "").strip()
        if not pid or ":" in pid or "/" in pid or "\\" in pid or pid in (".", ".."):
            raise ValueError(f"plugin_id must be a bare plugin id, got {plugin_id!r}")
        if state["root"] is None:
            state["root"] = Path(tempfile.mkdtemp(prefix="protoagent-plugin-store-"))
            plugin_store.root = state["root"]  # type: ignore[attr-defined]
        base = state["root"] / pid
        target = base
        if subdir:
            candidate = Path(subdir)
            if candidate.is_absolute():
                raise ValueError(f"subdir must be relative, got {subdir!r}")
            target = (base / candidate).resolve()
            # `..` in a subdir would hand a plugin the whole temp root (or the disk).
            if not target.is_relative_to(base.resolve()):
                raise ValueError(f"subdir must stay inside the plugin's store, got {subdir!r}")
        target.mkdir(parents=True, exist_ok=True)
        return target

    plugin_store.root = None  # type: ignore[attr-defined]
    return plugin_store


# Default host surface, derived from what real plugins import (spacetraders, project_board,
# notes, …). `extra` lets a plugin add its own; anything already importable is left alone.
def _default_stubs() -> dict:
    return {
        "graph": {},
        # Knobs/make_knob_tools are CALLED at register() time, so they're real stand-ins (not
        # raise-when-called); the rest (run_subagent / subagent_types / config / complete) stay
        # raise-unpatched placeholders — patch them in a test that exercises the model seam.
        # attach_file is a record-only False (no armed turn host-free), never raise-unpatched;
        # plugin_store is a temp-rooted stand-in (part of #4808) — host-free there is no instance
        # root, so it hands back a real created dir under a throwaway temp root instead of the
        # raise-when-called placeholder; console_url is None — host-free no server is serving,
        # which is what the real seam returns outside one (#4256). Patch console_url to exercise
        # a plugin's own-console path.
        "graph.sdk": {
            "Knobs": _StubKnobs,
            "make_knob_tools": _make_knob_tools,
            "attach_file": _make_attach_file_stub(),
            "plugin_store": _make_plugin_store_stub(),
            "console_url": lambda: None,
        },
        "graph.config": {"LangGraphConfig": type("LangGraphConfig", (), {})},
        "graph.config_io": {"secrets_yaml_path": lambda: Path("config/secrets.yaml")},
        "graph.goals": {},
        "graph.goals.types": {
            "VerifyResult": type("VerifyResult", (), {"__init__": lambda self, **kw: self.__dict__.update(kw)})
        },
        "graph.subagents": {},
        "graph.subagents.config": {"SubagentConfig": _StubSubagentConfig},
        "knowledge": {},
        "knowledge.store": {"KnowledgeStore": type("KnowledgeStore", (), {})},
    }


def install_host_stubs(extra: dict | None = None) -> list[str]:
    """Register stub host modules in ``sys.modules`` so a plugin's ``graph.*`` /
    ``knowledge.*`` imports resolve with no protoAgent present. Call BEFORE ``load_plugin``
    (or before importing any plugin module that imports the host).

    Idempotent and non-clobbering: a module that's already importable (a real one, or a
    stub from a previous call) is left untouched. ``extra`` is ``{module_name: {attr: val}}``
    to add or override host modules your plugin needs. Returns the names newly installed.
    """
    specs = _default_stubs()
    for name, attrs in (extra or {}).items():
        specs.setdefault(name, {}).update(attrs)
    installed: list[str] = []
    for name in sorted(specs, key=lambda n: n.count(".")):  # parents before children
        if name in sys.modules:
            continue  # already present (real or stubbed) — leave it
        try:
            __import__(name)  # a real host module is installed → use it
            continue
        except Exception:
            pass
        module = _StubModule(name, specs[name])  # attrs set only when we CREATE the stub,
        sys.modules[name] = module  # so a real host module is never clobbered
        installed.append(name)
        if "." in name:  # attach to the parent package
            parent, _, child = name.rpartition(".")
            if parent in sys.modules:
                setattr(sys.modules[parent], child, module)
    return installed


# ── fake registry ────────────────────────────────────────────────────────────────────
def _slugify_slash(raw: str) -> str:
    """Lowercase + non-alphanumerics→hyphens slug for a slash token — mirrors
    ``graph.slash_commands.slugify_slash`` (this file is host-free by contract, so it
    can't import it; a parity test in ``tests/test_plugin_testkit.py`` keeps them in sync)."""
    return re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-")


# ``<plugin_id>.<name>`` service name (ADR 0116) — duplicates
# ``graph.plugin_services.SERVICE_NAME_RE`` / ``is_service_name`` rather than importing them,
# because this file is host-free by contract (vendored verbatim into standalone plugin CI); a
# parity test keeps the copies in sync — same reasoning as ``_slugify_slash`` above.
_SERVICE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*\.[a-z][a-z0-9_]*$")


def _is_service_name(name) -> bool:
    """True for a well-formed ``<plugin_id>.<name>`` service name — mirrors
    ``graph.plugin_services.is_service_name``."""
    return isinstance(name, str) and len(name) <= 128 and bool(_SERVICE_NAME_RE.match(name))


def _accept_component_frame(plugin_id: str, frame, public_paths) -> str | None:
    """Validate a component ``frame`` exactly as ``PluginRegistry`` does (ADR 0118 D5):
    a path relative to ``/plugins/<id>`` that is safe (no leading ``/``, no ``..``) and
    covered by the manifest's ``public_paths``. Returns the cleaned path or ``None`` to
    refuse. Host-free by contract, so this duplicates
    ``graph.plugins.registry._accept_component_frame`` rather than importing it (a parity
    test keeps the copies in sync — same reasoning as ``_slugify_slash`` above)."""
    s = str(frame).strip()
    if not s or s.startswith("/") or ".." in PurePosixPath(s).parts:
        return None
    full = f"/plugins/{plugin_id}/{s}"
    if not any(full.startswith(pp) for pp in (public_paths or [])):
        return None
    return s


_READ_SEGMENT_RE = re.compile(r"[A-Za-z0-9._~:@+=,-]+")


def _accept_component_read(plugin_id: str, pattern) -> str | None:
    """Validate one component ``reads`` pattern exactly as ``PluginRegistry`` does (ADR 0118 D5
    amendment, #4143): a GET path relative to ``/api/plugins/<id>/`` (an absolute spelling must
    start with that exact prefix), ``*`` only as a whole segment, and no ``.``/``..``/empty
    segment, query string, fragment, ``**`` or non-URL-safe character. Returns the cleaned
    relative pattern or ``None`` to refuse. Duplicates
    ``graph.plugins.registry._accept_component_read`` (host-free by contract); a parity test
    keeps the copies in sync."""
    if not isinstance(pattern, str):
        return None
    s = pattern.strip()
    prefix = f"/api/plugins/{plugin_id}/"
    if s.startswith("/"):
        if not s.startswith(prefix):
            return None
        s = s[len(prefix) :]
    if not s or "?" in s or "#" in s or "**" in s:
        return None
    for seg in s.split("/"):
        if seg == "*":
            continue
        if seg in (".", "..") or not _READ_SEGMENT_RE.fullmatch(seg):
            return None
    return s


# ── footgun guards (#4804) — duplicated from graph.plugins.registry (host-free by contract, so
# this file can't import it; a parity test keeps the copies in sync, same as the validators
# above). Both are duck-typed so this copy needs neither FastAPI nor LangChain imported. ──────
_ASGI_INJECTED_TYPES = ("Request", "WebSocket", "Response", "BackgroundTasks")
_TOOL_RESERVED_PARAMS = ("config", "callbacks", "run_manager")


def _unresolved_annotation_name(annotation) -> str | None:
    """Return the type name carried by ``annotation`` when it is a bare string or an unresolved
    ``ForwardRef`` — the shape FastAPI leaves a parameter in when its class was imported inside a
    function under ``from __future__ import annotations``. ``None`` for a resolved annotation."""
    if isinstance(annotation, str):
        return annotation.strip()
    forward_arg = getattr(annotation, "__forward_arg__", None)  # typing.ForwardRef, duck-typed
    if isinstance(forward_arg, str):
        return forward_arg.strip()
    return None


def _annotation_names_type(annotation_name: str, type_name: str) -> bool:
    """True if the unresolved annotation string names ``type_name`` — bare, qualified or wrapped.
    A word boundary keeps ``MyRequest`` / ``RequestBody`` from matching ``Request``."""
    return bool(re.search(rf"\b{re.escape(type_name)}\b", annotation_name))


def _iter_router_api_routes(router, prefix: str = ""):
    """Yield ``(methods, path, route)`` for every route a plugin router carries, nested includes
    included. Duck-typed: a nested include exposes ``original_router``; a real route exposes a
    ``dependant``. Mirrors ``graph.plugins.registry._iter_router_api_routes``."""
    for entry in getattr(router, "routes", ()) or ():
        inner = getattr(entry, "original_router", None)
        if inner is not None:
            nested = getattr(getattr(entry, "include_context", None), "prefix", "") or ""
            yield from _iter_router_api_routes(inner, prefix + nested)
            continue
        if getattr(entry, "dependant", None) is None:
            continue  # a Mount / sub-app — no dependant to inspect
        path = prefix + (getattr(entry, "path", "") or "")
        methods = ",".join(sorted(getattr(entry, "methods", None) or ())) or "WS"
        yield methods, path, entry


def _query_param_unresolved_type(route, query_param) -> str | None:
    """The unresolved type name of one ``dependant.query_params`` entry, from the pydantic
    ``field_info.annotation`` or the endpoint's raw ``__annotations__`` — else ``None``."""
    candidates = [getattr(getattr(query_param, "field_info", None), "annotation", None)]
    raw = getattr(getattr(route, "endpoint", None), "__annotations__", None) or {}
    name = getattr(query_param, "name", None)
    if name in raw:
        candidates.append(raw[name])
    for candidate in candidates:
        resolved = _unresolved_annotation_name(candidate)
        if resolved:
            return resolved
    return None


def _router_param_footguns(router):
    """Yield ``(methods, path, param, type_name)`` for every plugin route whose query params
    carry an unresolved string/ForwardRef annotation naming an ASGI-injected type (footgun A)."""
    for methods, path, route in _iter_router_api_routes(router):
        for query_param in getattr(getattr(route, "dependant", None), "query_params", None) or ():
            resolved = _query_param_unresolved_type(route, query_param)
            if not resolved:
                continue
            for type_name in _ASGI_INJECTED_TYPES:
                if _annotation_names_type(resolved, type_name):
                    yield methods, path, getattr(query_param, "name", "?"), type_name
                    break


def _router_footgun_message(plugin_id: str, methods: str, path: str, param: str, type_name: str) -> str:
    """The one message both the live WARNING and the FakeRegistry ValueError use (footgun A)."""
    return (
        f"[plugins] {plugin_id}: route {methods} {path} parameter {param!r} is annotated "
        f"{type_name!r} as an unresolved forward reference, so FastAPI treated it as a required "
        f"query parameter and the route will answer 422 instead of receiving the {type_name}. "
        f"Import {type_name} at module level, or drop `from __future__ import annotations` from "
        f"the plugin module."
    )


def _tool_param_annotation_is_injected(param_name: str, annotation) -> bool:
    """True if ``annotation`` marks the parameter as the injected type LangChain reserves its
    name for: ``RunnableConfig`` for ``config``, a callback manager/handler for ``callbacks`` /
    ``run_manager``. An unannotated parameter is NOT injected."""
    if annotation is inspect.Parameter.empty:
        return False
    text = (getattr(annotation, "__name__", "") or "") + " " + (
        annotation if isinstance(annotation, str) else str(annotation)
    )
    if param_name == "config":
        return "RunnableConfig" in text
    return "Callback" in text  # Callbacks / BaseCallbackManager / *CallbackManagerForToolRun


def _tool_reserved_param_footgun(tool) -> str | None:
    """The name of a ``tool`` parameter LangChain reserves for an injected arg
    (``config`` / ``callbacks`` / ``run_manager``) but that the author did NOT annotate as that
    injected type — so the model never supplies it and its value arrives as ``None`` (footgun B).
    ``None`` when the tool is clean or has no introspectable callable."""
    func = getattr(tool, "func", None) or getattr(tool, "coroutine", None)
    # Explicit schemas also occur on tools with no func/coroutine to inspect.
    schema = getattr(tool, "args_schema", None)
    fields = getattr(schema, "model_fields", None)
    if fields is None:
        fields = getattr(schema, "__fields__", None)
    if isinstance(schema, dict):
        fields = schema.get("properties", {})
    for name in _TOOL_RESERVED_PARAMS:
        if fields and name in fields:
            annotation = getattr(fields[name], "annotation", None)
            if not _tool_param_annotation_is_injected(name, annotation):
                return name
    if func is None:
        return None
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return None
    for name in _TOOL_RESERVED_PARAMS:
        param = params.get(name)
        if param is None:
            continue
        if _tool_param_annotation_is_injected(name, param.annotation):
            continue
        return name
    return None


def _tool_footgun_message(plugin_id: str, tool_name, param: str) -> str:
    """The one message both the live WARNING and the FakeRegistry ValueError use (footgun B)."""
    return (
        f"[plugins] {plugin_id}: tool {tool_name!r} has a parameter named {param!r}, which "
        f"LangChain reserves for an injected RunnableConfig/callback manager — the model never "
        f"supplies it, so its value arrives as None. Rename the parameter so the model can pass it."
    )


class FakeRegistry:
    """Records what ``register(registry)`` contributes, with no host — mirrors the real
    ``graph.plugins.registry.PluginRegistry`` surface so a plugin's ``register()`` runs
    unchanged. Assert against the captured lists/dicts.

    e.g. ``reg = FakeRegistry(); plugin.register(reg); assert reg.tools and reg.verifiers``.

    **Parity contract: every public method on ``PluginRegistry`` (``register_*``, ``emit``,
    ``on``, ``navigate``, ``live_config``) must exist here with the same parameters** — a
    missing method makes that seam silently untestable (a plugin's ``hasattr`` guard skips
    it and a typo'd registration ships green). Enforced by
    ``tests/test_plugin_testkit.py::test_fake_registry_mirrors_the_full_plugin_registry_surface``
    — adding a seam to the registry without mirroring it here fails that test.

    Capture shapes are assert-friendly, not the registry's internal shapes. One behavioral
    divergence, on purpose: where the real registry *warns and skips* a bad registration
    (degrade-safe live), the fake **raises ``ValueError``** — a test harness must fail loud,
    not ship a silently-dropped registration green.
    """

    def __init__(
        self,
        config: dict | None = None,
        *,
        plugin_id: str = "test-plugin",
        plugin_dir=None,
        config_section=None,
        public_paths=None,
    ):
        # The registry attributes a plugin reads in register() (host is None — like the
        # real registry docstring says, "guard for None (e.g. in tests)").
        self.plugin_id = plugin_id
        self.plugin_dir = Path(plugin_dir) if plugin_dir is not None else Path(".")
        self.config = config or {}
        self.config_section = config_section or plugin_id
        # Manifest auth-exempt prefixes (ADR 0118 D5) — a component ``frame`` must live under
        # one of these. Pass them to exercise frame validation in a smoke test.
        self.public_paths = list(public_paths or [])
        self.host = None
        self.tools: list = []
        self.routers: list = []
        self.surfaces: list = []
        self.surface_specs: dict = {}  # name -> (start, stop, reload) — assert lifecycle wiring
        self.subagents: list = []
        self.middlewares: list = []
        self.mcp_servers: list = []
        self.a2a_skills: list = []
        self.skill_dirs: list = []
        self.workflow_dirs: list = []
        self.verifiers: dict = {}
        self.verifier_meta: dict = {}
        self.work_providers: dict = {}
        self.work_provider_meta: dict = {}
        self.goal_hooks: list = []
        self.watch_hooks: list = []
        self.lifecycle_hooks: list = []
        self.knowledge_stores: dict = {}
        self.embedders: dict = {}
        self.chat_commands: dict = {}  # slugified token -> handler
        self.components: dict = {}  # component-v1 kind -> props validator (#3617)
        self.component_frames: dict = {}  # kind -> frame page path (ADR 0118 D5, #4087)
        self.component_reads: dict = {}  # kind -> accepted read patterns (ADR 0118 D5, #4143)
        self.services: dict = {}  # "<plugin_id>.<name>" -> callable (ADR 0116)
        self.service_meta: dict = {}  # name -> {plugin_id, description}
        self.late_tool_factories: list = []
        self.saved_media: list = []  # (data, mime, meta) — save_media captures (#1929)
        self.handlers: dict = {}  # topic -> [handlers]
        self.emitted: list = []  # (topic, data)
        self.navigations: list = []
        self.thread_id_resolver = None
        self.setup_gaps: dict[str, str] = {}  # key -> message reported via report_setup_gap
        self.setup_gap_actions: dict = {}  # key -> raw action passed alongside a gap (unvalidated capture)
        self.setup_steps: dict = {}  # step -> fn registered via register_setup_step

    def live_config(self) -> dict:
        """The real registry re-reads host state here; with no host that falls back to
        the register-time snapshot — which is all the fake has."""
        return self.config

    def report_setup_gap(self, key: str, message: str | None, *, label: str | None = None, action=None) -> None:
        """Records what the plugin reported (``self.setup_gaps[key]``; ``None`` clears) so a
        smoke test can assert a preflight found — or cleared — its gap. The real
        registry forwards to the setup-gap store behind runtime status ``setup_gaps[]``.
        ``action`` mirrors the host signature (a declarative remediation hint); the raw
        value is captured on ``self.setup_gap_actions[key]`` so a plugin test can assert it
        passed one, while the host does the real bounds/allowlist validation. Driving a
        plugin through THIS method (not a hand-written fake) is what catches a wrong keyword:
        its signature is the host's, so an ``actions=`` call raises ``TypeError`` here too."""
        if message is None or not str(message).strip():
            self.setup_gaps.pop(key, None)
            self.setup_gap_actions.pop(key, None)
        else:
            self.setup_gaps[key] = str(message).strip()
            if action is not None:
                self.setup_gap_actions[key] = action

    def register_setup_step(self, step: str, fn) -> None:
        """Records the step (``self.setup_steps[step] = fn``) so a plugin test can run it the
        way the host's ``POST /api/plugin-setup/<id>/<step>`` would — call it and
        assert on the message / ``pending`` it returns. Same signature as the host method;
        the host also validates the id and caps the count."""
        self.setup_steps[step] = fn

    # contributions
    def register_tool(self, tool) -> None:
        footgun = _tool_reserved_param_footgun(tool)  # #4804 footgun B — live warns, fake raises
        if footgun:
            raise ValueError(_tool_footgun_message(self.plugin_id, getattr(tool, "name", "?"), footgun))
        self.tools.append(tool)

    def register_tools(self, tools) -> None:
        for tool in tools or []:  # per-tool, so a footgun in any one raises (mirrors the host)
            self.register_tool(tool)

    def register_component(self, name: str, validator, frame: str | None = None, reads=None) -> None:
        """Capture a component-v1 kind (``self.components[name] = validator``) so a plugin
        test can run its validator the way the host does. Same signature as the host method;
        the host also refuses a core/invalid name.

        A ``frame`` (ADR 0118 D5) is validated the SAME way the host does — a relative path
        under ``/plugins/<id>`` listed in ``public_paths``. A frame the host would refuse (an
        absolute path, a ``..`` segment, or one not in ``public_paths``) raises ``ValueError``
        here, where the host warns + skips (see the class docstring); an accepted frame is
        captured on ``self.component_frames[name]``.

        ``reads`` (ADR 0118 D5 amendment, #4143) is validated like the host too: ``reads``
        without a ``frame``, a non-list, or any pattern the host would refuse (escapes
        ``/api/plugins/<id>/``, ``..``, a query string, ``**``, a partial ``*``) raises
        ``ValueError``; accepted patterns are captured on ``self.component_reads[name]``."""
        accepted_reads: list = []
        if reads is not None:
            if frame is None:
                raise ValueError(f"component {name!r} declares reads without frame= — the host would ignore them")
            if isinstance(reads, (str, bytes)) or not hasattr(reads, "__iter__"):
                raise ValueError(f"component {name!r} reads must be a list of path patterns, got {reads!r}")
            for pattern in reads:
                cleaned = _accept_component_read(self.plugin_id, pattern)
                if cleaned is None:
                    raise ValueError(
                        f"component {name!r} read {pattern!r} would be refused by the host (escapes "
                        f"/api/plugins/{self.plugin_id}/, '..', a query string, '**' or a partial '*')"
                    )
                if cleaned not in accepted_reads:
                    accepted_reads.append(cleaned)
        if frame is not None:
            accepted = _accept_component_frame(self.plugin_id, frame, self.public_paths)
            if accepted is None:
                raise ValueError(
                    f"component {name!r} frame {frame!r} would be refused by the host "
                    f"(absolute, contains '..', or not under public_paths)"
                )
            self.component_frames[name] = accepted
        if accepted_reads:
            self.component_reads[name] = accepted_reads
        self.components[name] = validator

    def register_service(self, name: str, fn, description: str = "") -> None:
        """Capture a plugin service under its namespaced name (``self.services["<id>.<name>"]``),
        with the host's validation — a malformed name or non-callable raises here instead of
        being dropped with a warning, so a registration the host would refuse fails the test.
        To exercise a CONSUMER, put fakes in the live table instead:
        ``graph.plugin_services.set_plugin_services({"artifact.show": fake})``."""
        pid = self.plugin_id
        key = name if isinstance(name, str) and name.startswith(f"{pid}.") else f"{pid}.{name}"
        if not _is_service_name(key) or not callable(fn):
            raise ValueError(f"service {name!r} would be refused by the host (bad name or non-callable)")
        if key in self.services:
            raise ValueError(f"service {key} registered twice — the host keeps only the first")
        self.services[key] = fn
        self.service_meta[key] = {"plugin_id": pid, "description": description}

    def register_chat_command(self, name: str, handler) -> None:
        """Capture a user-only ``/<name>`` control command — with the real registry's
        slugify + validation, so a registration the host would refuse (empty/unslugifiable
        name, non-callable handler, a reserved core token ``goal``/``lifecycle``/``directives``,
        a duplicate token) fails the test instead of shipping green. Live those are
        warn-and-skip; here they raise (see the class docstring)."""
        token = _slugify_slash(name)
        if not token or not callable(handler):
            raise ValueError(f"register_chat_command needs a name + callable: {name!r} / {handler!r}")
        if token in ("goal", "lifecycle", "directives"):  # reserved core tokens — mirrors PluginRegistry (ADR 0074, 0127 D6)
            raise ValueError(f"chat command /{token} is reserved")
        if token in self.chat_commands:
            raise ValueError(f"chat command /{token} registered twice")
        self.chat_commands[token] = handler

    def register_router(self, router, prefix: str | None = None) -> None:
        for methods, path, param, type_name in _router_param_footguns(router):  # #4804 footgun A
            raise ValueError(_router_footgun_message(self.plugin_id, methods, path, param, type_name))
        self.routers.append((prefix, router))

    def register_surface(self, start, stop=None, name: str | None = None, reload=None) -> None:
        # Keep `surfaces` (names) for existing name-only assertions, AND capture the
        # start/stop/reload callables so a smoke test can actually exercise a surface's
        # lifecycle wiring (#1729) — e.g. call `start` and assert it armed its watches.
        # Keyed by the effective name (name or plugin_id), mirroring the real registry.
        self.surfaces.append(name)
        self.surface_specs[name or self.plugin_id] = (start, stop, reload)

    def register_subagent(self, config) -> None:
        self.subagents.append(config)

    def register_middleware(self, factory) -> None:
        self.middlewares.append(factory)

    def register_late_tool_factory(self, factory) -> None:
        self.late_tool_factories.append(factory)

    def register_mcp_server(self, factory) -> None:
        self.mcp_servers.append(factory)

    def register_a2a_skill(self, spec: dict) -> None:
        self.a2a_skills.append(spec)

    def register_skill_dir(self, path) -> None:
        self.skill_dirs.append(str(path))

    def register_workflow_dir(self, path) -> None:
        self.workflow_dirs.append(str(path))

    def register_goal_verifier(self, name: str, fn, description: str = "") -> None:
        self.verifiers[name] = fn
        self.verifier_meta[name] = {"plugin_id": getattr(self, "plugin_id", ""), "description": description}

    def register_work_provider(self, name: str, fn, label: str = "") -> None:
        self.work_providers[name] = fn
        self.work_provider_meta[name] = {"plugin_id": getattr(self, "plugin_id", ""), "label": label}

    def register_goal_hook(self, *, on_achieved=None, on_failed=None) -> None:
        self.goal_hooks.append((on_achieved, on_failed))

    def register_watch_hook(self, *, on_met=None, on_expired=None, on_stalled=None, on_changed=None) -> None:
        self.watch_hooks.append((on_met, on_expired, on_stalled, on_changed))

    def register_lifecycle_hook(self, *, on_app_loaded=None, on_agent_active=None, on_system_wake=None) -> None:
        self.lifecycle_hooks.append((on_app_loaded, on_agent_active, on_system_wake))

    def register_knowledge_store(self, name: str, factory) -> None:
        self.knowledge_stores[name] = factory

    def register_embedder(self, name: str, factory) -> None:
        self.embedders[name] = factory

    def register_thread_id_resolver(self, fn) -> None:
        self.thread_id_resolver = fn

    def save_media(self, data, mime: str, meta: dict | None = None):
        """Capture a media save (#1929) WITHOUT touching the real instance store —
        stdlib-only, like the rest of the testkit. Returns a MediaRef-shaped
        namespace (``id``/``url``/``path``/``mime``) so a tool that embeds
        ``ref.url`` in its returned markdown runs unchanged; assert against
        ``self.saved_media`` (``(data, mime, meta)`` tuples, in call order)."""
        import mimetypes
        import types as _types

        self.saved_media.append((data, mime, meta))
        media_id = f"fake-media-{len(self.saved_media)}"
        ext = mimetypes.guess_extension(mime or "") or ".bin"
        name = f"{media_id}{ext}"
        return _types.SimpleNamespace(
            id=media_id, url=f"/media/{name}?sig=fake", path=self.plugin_dir / name, mime=mime
        )

    # bus / nav (no-op capture)
    def emit(self, topic: str, data: dict | None = None) -> None:
        """Capture the topic AS THE BUS WOULD PUBLISH IT — namespaced to the plugin.

        The real registry auto-prefixes (``emit("created")`` publishes
        ``"<plugin_id>.created"``), and a fake that recorded the raw string let a plugin
        assert the wrong wire topic and ship green: every subscriber keyed on the
        documented ``<plugin>.<event>`` would then hear nothing. Same reasoning as the
        slugify duplication above — behaviour a plugin asserts against has to match.
        Host-free by contract, so the two lines are duplicated rather than imported."""
        pid = getattr(self, "plugin_id", "") or ""
        if pid and topic != pid and not topic.startswith(f"{pid}."):
            topic = f"{pid}.{topic}"
        self.emitted.append((topic, data or {}))  # the bus publishes {} for a bare emit

    def on(self, topic: str, handler) -> None:
        self.handlers.setdefault(topic, []).append(handler)

    def navigate(self, view: str = "") -> None:
        self.navigations.append(view)
