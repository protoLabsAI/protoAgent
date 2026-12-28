# 0112 — Console code pane: a read-only navigator surface the agent points into

- Status: Proposed
- Date: 2026-09-24
- Amended: 2026-12-22 — the pane is now also where the agent's own edits, the live
  Preview, per-turn undo and variations live; Engineer is the hands-on agent (see
  the Engineer workspace design, `docs/design/engineer-workspace.md`).
- Amended: 2026-12-22 — [per-turn undo of agent edits](#turn-undo) (`GET`/`POST /api/fs/undo`).
- Amended: 2026-12-20 — [pair programming and project edits](#project-edits) supersedes the read-only parts of D1 and D6.
- Amended: 2026-09-25 — the code pane is an **opt-in toolset, off by default**
  (`filesystem.code_pane`); see [Amendment](#amendment-an-opt-in-toolset-off-by-default) (#3613)
- Amended: 2026-09-26 — placement: the pane opens on the dock the operator **keeps** it on and is
  never moved once it has one (not off chat's dock, not off the dock showing the plugin view that
  opened it). Only a hidden/missing Code surface is placed, away from chat. See D1.
- Amended: 2026-10-01 — **live updates**: `fs.changed` on the bus, delegate-aware follow, and a
  `/api/fs/stamp` fallback poll; see [Amendment](#amendment-live-updates)
- Implemented in: the server half (this PR): `tools/fs_secrets.py`, `tools/fs_view.py`,
  `tools/git_read.py`, `operator_api/browse_routes.py` (`GET /api/fs/file`,
  `GET /api/fs/diff`), `tools/fs_tools.py` (`show_code`), `graph/components.py`
  (`code-ref`). The console half ships in a separate PR against the contract below.
- Builds on: [ADR 0007](./0007-directory-aware-operator-agent.md) (the fs fence — every
  path here resolves through its `ProjectRegistry.resolve` chokepoint),
  [ADR 0051](./0051-a2a-realtime-streaming-and-component-rendering.md) (the
  `component-v1` DataPart relay `code-ref` rides, unchanged),
  [ADR 0035](./0035-console-layout-dual-rail-mobile-first.md) and
  [ADR 0056](./0056-unified-dockable-view-model.md) (dual-rail docks; the pane is a
  surface placed on the dock that is NOT holding chat),
  [ADR 0062](./0062-full-screen-document-viewer.md) (the module-level store + imperative
  `open*` pattern the pane's `codeviewer` store copies),
  [ADR 0086](./0086-chat-first-mobile-shell.md) (mobile: chat is the root, other
  surfaces are pushed — the pane never auto-opens there)

## Context

**The operator can't see what the agent is looking at.** An fs-enabled agent reads, greps
and edits files all turn long, but the console shows that work only as tool cards with
truncated previews. When the agent says "the bug is in the retry loop", the operator either
takes it on faith or leaves the console for an editor, finds the file, finds the line.
`open_in_editor` (#3597) and the fs-tool path links help only when the console and the agent
share a filesystem and the operator has a desktop editor — not for a remote fleet member,
not on the web console, not on a phone.

**Watching is not understanding.** Two recent studies make the design constraint concrete:

- Balepur et al., *(Im)Paired Programming: Coding Agents Improve Productivity but Harm
  Understanding* ([arXiv 2607.26375](https://arxiv.org/abs/2607.26375)): 54 students
  building websites with a coding agent vs a chatbot. The agent raised task completion but
  lowered comprehension; low-effort interaction (copy-paste prompts, auto-accepted edits)
  tracked the lowest understanding, and agent users were least prepared to extend the code
  themselves — while still preferring the agent.
- Anthropic, *How AI assistance impacts the formation of coding skills*
  ([anthropic.com/research/AI-assistance-coding-skills](https://www.anthropic.com/research/AI-assistance-coding-skills)):
  a randomized trial (52 developers learning a new Python library). The AI-assisted group
  scored ~17 points lower on comprehension; the high scorers were the ones who asked
  follow-ups and conceptual questions rather than delegating.

The lesson for a UI is not "show more of the agent's activity". A pane that auto-scrolls
through every file the agent touches turns the operator into a spectator, the
low-engagement mode both studies associate with the worst outcomes. The useful model is the
**navigator** of pair programming: the operator decides where to look and why; the agent
points at evidence *with a reason*, and the operator can go back to it.

> The 2026-12-22 amendment naming Engineer the hands-on agent superseded this navigator framing.

**Two server-side hazards shape the API.** A pane that renders file content is a new
display surface (screen shares, screenshots pasted into issues), so a file whose name says
"credential" must not paint just because an agent pointed at it or a diff touched it. And
a diff view needs `git diff`, which is not a passive read: repository config and
`.gitattributes` can make it execute programs — external diff drivers, `textconv`, clean
filters, `core.fsmonitor`, hooks, submodule recursion
([Nesbitt, *Git diff drivers*](https://nesbitt.io/2026/03/30/git-diff-drivers.html)).
`.gitattributes` ships with a clone, and `.git/config` is one `write_file` away for an agent
with a writable project. Unhardened, "open the Diff tab" would give an agent's WRITE
permission a path to the server user's shell even with `filesystem.allow_run` off.

## Decision

### D1 — A read-only code pane is a core console surface

A new core surface `code` shows one file at a time (header: project · path, line range,
the agent's note, "Open in *editor*", copy path; a line-numbered, highlighted view with the
range highlighted and scrolled into view; a **Recent** trail of the last 20 refs to
revisit) with a **File | Diff** tab pair. It is read-only, full stop: no edit, no save, no
staging. Placement rule: it opens on the dock that does **not** hold chat, so pointing never
covers the conversation it came from. It is lazy-loaded.
*Amended 2026-09-26:* that rule now applies only when the Code surface has **no dock yet**
(hidden or missing). Once it sits on a dock it opens there, whatever that dock is showing, and
`railOrder` is never rewritten. The earlier rule moved it off chat's dock and, for a plugin
view's code link, off the dock showing that view, which silently re-homed the Code item (usually
to the bottom dock). A view the pane swaps out comes back through its rail icon.

### D2 — `GET /api/fs/file`: fenced, capped, line-addressed

`GET /api/fs/file?project=P&path=REL[&start=N&end=M]` resolves through
`tools.fs_tools.live_project_registry(cfg).resolve(project, path)`, the same fence as
`read_file` (`..`, absolute, `~` and symlinks out of the root are refused before any I/O),
and runs in `asyncio.to_thread`.

- **200** `{project, path, size, line_count, start, end, truncated, language, binary: false, text}`.
  `path` is the canonical project-relative path of the resolved target. `text` is lines
  `start..end` (1-based, inclusive), UTF-8 with replacement, line endings preserved (a CRLF
  file keeps its `\r\n`).
- **A line ends at `\n`** — what an editor gutter counts — not `str.splitlines`'s wider set
  (`\f`, a lone `\r`, `\x0b`, `\x1c`–`\x1e`, `\x85`, `\u2028`/`\u2029`). This PR moves
  `read_file` and `search_files` onto the same rule (`tools.fs_view.split_lines`; endings kept,
  CRLF still one line), so "line 42" means the same thing to `search_files`' `file:line`,
  `read_file(offset=)`, `show_code`, the pane and the operator's editor. Before, one form feed
  put `search_files`' hit a row below where the pane opened.
- **Caps**, streamed in fixed chunks so a 1 GB log or a one-line minified bundle costs
  bounded memory: 2 MB of returned text, 20,000 lines, 2,000 chars per line (the rest of a
  line is replaced by the marker ` … [line truncated]`, before its newline). At least one
  line always returns. `truncated: true` means a cap withheld part of what was asked for
  (the window, or through EOF when `end` is omitted); `end` is the last line returned, so the
  client pages with `start=end+1`.
- `language` is a Shiki language id guessed from the filename/extension (`"text"` fallback);
  the client may override it.
- **Binary** (a NUL in the first 8 KB, `_is_probably_binary`) → 200 with `binary: true`,
  `text: null`, `line_count`/`start`/`end` null.
- **Errors** are `{"detail": {"code", "reason"}}`: `bad_path` 400 (unknown project, fence
  escape — also what every project reports when `filesystem.enabled` is false), `denied`
  403 (D4), `not_found` 404, `not_a_file` 400 (directory, FIFO, socket, device — the read goes through
one `open_regular` descriptor, verified with `fstat`), `bad_range` 400 (`start` past
  EOF, `end < start`), `unreadable` 400 (other `OSError`).

### D3 — `GET /api/fs/diff`: hardened git, scoped to the project

`GET /api/fs/diff?project=P` → the working tree vs `HEAD`, for the Diff tab.

200 → `{project, is_git: true, head, branch, files, patch, truncated}`, each of `files`
being `{path, status, additions, deletions, binary, denied, old_path?, reason?, too_large?}`
(`reason` on denied entries; `too_large: true` on an untracked text file over 256 KB, whose
content is omitted); `status` is `M | A | D | R | ?`
(`?` = untracked; `old_path` only on `R`). Not a repository →
`{project, is_git: false, files: [], patch: ""}`. The patch is capped at 1 MB — streamed from git, which is killed
at the cap, so a changed multi-GB file is never buffered whole — cut on a line boundary,
`truncated: true`. A 10 s overall deadline → 504 `timeout`; other git failures →
400 `git_error`.

The git primitives live in a new `tools/git_read.py` (not `plugins.delegates`: core must not
import a plugin). Every invocation:

- runs a **fixed argv**, never caller options — the only paths are git's own output, passed
  back after `--` as `:(exclude,literal)` pathspecs;
- passes `--no-ext-diff --no-textconv --no-color --ignore-submodules=all`,
  `-c core.fsmonitor=false`, `-c diff.external=`, `-c core.hooksPath=<devnull>`,
  `-c core.pager=cat`, and **neutralizes every `filter.<name>` driver** the effective config
  defines (`-c filter.<name>.clean= … .smudge= … .process= … .required=false`) — there is no
  flag that turns filters off, and `git status`/`git diff` run a stat-dirty file's clean
  filter to hash it. The names come from `git config --get-regexp '^filter\.'`, which
  executes nothing;
- drops **every inherited `GIT_*` variable** (a superset of `GIT_DIR`/`GIT_WORK_TREE`/
  `GIT_INDEX_FILE`/`GIT_OBJECT_DIRECTORY`/`GIT_ALTERNATE_OBJECT_DIRECTORIES`, which also
  catches `GIT_EXTERNAL_DIFF` and `GIT_CONFIG_PARAMETERS`), then sets
  `GIT_OPTIONAL_LOCKS=0` (never write the index), `GIT_TERMINAL_PROMPT=0`, `GIT_PAGER=cat`.

**Scoped to the fence, not the repository.** A project root can be a subdirectory of a
larger repo; `--relative` plus a `.` pathspec keep sibling changes out, and porcelain paths
(always repo-top-relative) are re-based on `git rev-parse --show-prefix`.

**Untracked files** come from `git status --porcelain=v1 -z --untracked-files=all`. Each
untracked text file ≤ 256 KB gets a synthetic `new file` patch built in Python — no
`git diff --no-index` (another git run over repository attributes, and one that can be aimed
outside the fence). A symlink is shown as git would record it (its target string, mode
`120000`) and never followed — unless it resolves outside the project or onto a
secret-like path, which `/api/fs/file` refuses: then the entry is `denied` (`reason`
"symlink outside the project" / "symlink to secret-like path") and its content omitted. The
same applies to a TRACKED symlink in the working tree, which is also excluded from git's patch. Larger files get a header only; binaries a
`Binary files … differ` line. Only regular files are read, through `tools.fs_view.open_regular` (`O_NONBLOCK | O_NOFOLLOW`,
then `fstat` must say `S_ISREG`, so a FIFO or symlink swapped in after the path checks is
refused rather than blocked on or followed), the untracked loop honors the deadline, and the file list stops at 5,000 entries
(`truncated: true`).

An unborn branch diffs against the empty tree (computed with `git hash-object -t tree`, so it
is right for SHA-1 and SHA-256 repos) and reports `head: null`.

`tests/test_fs_diff_route.py` proves this against a real repository armed with every vector
(`diff.<x>.command`, `diff.<x>.textconv`, `diff.external`, `filter.<x>.clean/smudge` with
`required`, `core.fsmonitor`, `core.pager`, a `post-index-change` hook), first checking that
stock git really does fire them there, then that the route fires none. Removing the filter
neutralization or the fsmonitor override fails it.

### D4 — A secret-like-name deny list for display surfaces

`tools/fs_secrets.py::is_secret_path(rel) -> str | None` (the reason) matches path
components case-insensitively, with `/` and `\` both separators: `.env`, `.env.*` except
`.env.example`/`.env.sample`/`.env.template`, `*.pem`, `*.key`, `*.p12`, `*.pfx`,
`*.keystore`, `id_rsa*`, `id_ed25519*`, anything under `.ssh/`, `secrets.yaml`,
`secrets.yml`, `.netrc`, `.npmrc`, `.pypirc`, `credentials*.json`.

- `/api/fs/file` checks it **before any existence check** (a 403/404 split would be an
  oracle for which secrets exist), on the requested name **and** on the resolved target's
  relative path (`notes.txt -> .env` is denied), and answers 403 `denied`.
- `/api/fs/diff` lists matching paths (either side of a rename) with `denied: true`, zeroed
  counts, and excludes them from the patch; untracked matches are never read.
- `show_code` refuses them (D5).

It is a name policy for **display** surfaces, not a content scanner (a key pasted into
`notes.txt` is not caught) and not an access control on the agent.

**Explicit non-goal: `read_file`'s own access is unchanged by this ADR.** Whether the agent's
fs tools should refuse or redact these names is a separate decision with its own costs (an
agent asked to fix a broken `.env` must be able to read it); it is a follow-up.

### D5 — `show_code` and the `code-ref` component

`show_code(project, path, line, end_line=None, note="")` is bound with the rest of the fs
toolset (read-only; works in `write: false` projects), next to `open_in_editor`. It validates
the fence, that the file exists, is not binary and not secret-like, `1 ≤ line ≤ line_count`,
`end_line ≥ line` (clamped to the file), and `note ≤ 280` chars. It returns a short text for
the model — `Showing <project>/<path>:<line>-<end_line> to the operator.` — followed by
`encode_component("code-ref", {project, path, line, end_line, note})`, which `server/chat.py`
lifts into a `component` frame exactly as it does for `show_component` (ADR 0051); the text
prefix becomes the tool card. The docstring tells the model to use it to point at evidence
**with a one-sentence why**, to prefer it over pasting large code blocks, and that it does not
read the file.

`code-ref` joins `graph/components.COMPONENT_TYPES` with a strict schema
(`validate_component_props`): exactly `project`/`path`/`note` strings (≤ 200 / 4096 / 280
chars, project and path non-empty) and integer `line ≥ 1`, `end_line ≥ line` — `bool` is
not an int here. Any other key (a smuggled `text`), type or length drops the whole component
at extraction. `show_component` refuses to build a `code-ref`; only `show_code` validates
the file first. A ref is a pointer, never content: the console fetches the text through the
fenced, deny-listed `/api/fs/file`, which is also why links work for **remote** fleet
members — no `/api/fs/roots` join, no shared filesystem.

### D6 — Console behavior (built in the console PR)

- **`code-ref` chip.** Renders in chat as a compact chip (`path:line-range` + note);
  clicking opens the pane. On the **live** `onComponent` path only — never on hydration or
  replay — a `code-ref` auto-opens the pane on desktop.
- **Mobile (ADR 0086): never auto-open.** The chip pushes the surface over chat when tapped.
- **Follow mode is opt-in** (a toggle in the pane header, default **off**, desktop only).
  When on, a completed `read_file`/`search_files`/`edit_file`/`write_file` with a parseable
  project+path on the LIVE tool-call path opens that file at `offset..offset+limit`, debounced
  (≥ 800 ms between jumps); a **pinned** state stops it moving away while the operator reads.
  Default-off is the research finding applied: pointing with a reason beats a moving camera.
- **Opening files.** An fs-tool path link opens the **pane** by default; ⌘/Ctrl-click and the
  header ↗ open the external editor. Settings "Open files in" becomes
  `protoAgent (default) | Zed | VS Code | Cursor | Off`.
- **Errors.** `denied` → "Hidden: secret-like file"; binary → metadata only; 404 → "file no
  longer exists".
- **Library.** See *Library decision* below.

### Library decision

**Accepted: `@pierre/diffs` 1.5.0, exact pin**, over reusing the DS's Shiki with a hand-rolled
renderer. The spike met every acceptance criterion:

| Criterion | Result |
|---|---|
| Follows light/dark | `theme: {dark: github-dark, light: github-light}`; `themeType` tracks the console mode live |
| Works inside our CSS | Renders in a Shadow DOM, styled through `--diffs-*` custom properties (console mono font, accent selection) |
| Scroll-to-line + range highlight | `selectedLines`; scrolling goes through the `Virtualizer` instance (a raw `scrollTop` write is undone by its anchor fix). e2e covers line 15,000 of a 20,000-line file |
| ≤ ~250 KB gz lazy chunk | `CodePane` chunk 105.1 KB gz; full static closure 169.8 KB gz, of which 66 KB is Shiki's JS regex engine shared with the chat markdown pipeline. Grammars and themes load on demand |
| No console errors | None from the pane, light or dark |

- **Main bundle:** 494.2 → 497.1 KB gz (+2.9 KB: store, chip, settings, routing).
- **Large files:** the `Virtualizer` plus `tokenizeMaxLength: 5000` brings a 20k-line file from
  7.4 s to ~0.45 s to first paint; files over 5,000 lines render as plain text.
- **One Shiki (the DS's 3.23).** pierre accepts `shiki ^3 || ^4`; left alone npm resolved 4.x
  beside the DS's 3.23 (via `@streamdown/code`) and Rollup emitted a second full set of grammar
  and theme chunks (`dist/assets` 14 MB → 25 MB). `apps/web` pins `shiki`, `@shikijs/themes`
  and `@shikijs/transformers` to 3.23.0 directly, the root `package.json` `overrides` pins
  pierre's copies to the same, and `vite.config.ts` adds `resolve.dedupe` for `shiki` and
  `@shikijs/*` (vitepress's Shiki 2 holds the root `node_modules` slot, so three physical 3.23
  copies still exist on disk). Result: `dist/assets` 15 MB. The Shiki 4 move is tracked
  upstream in protoContent#519.

## Amendment — an opt-in toolset, off by default (2026-09-25) {#amendment-an-opt-in-toolset-off-by-default}

v0.178.0 shipped the pane always-on. Josh, 2026-09-25: *"we need to not have the code and show
code stuff on by default"* — then, on how: *"it can be core and using native react, but it
should be … toggleable as a toolset."* So the pane stays core and native React (D1 — an iframe
plugin view would break the chat ↔ pane loop), and becomes a per-agent toolset like its
siblings under `filesystem.*`:

- **The switch is `filesystem.code_pane`** (bool, default `false`, needs `filesystem.enabled`),
  in **Settings ▸ Capabilities ▸ Tools ▸ Filesystem ▸ Shell & filesystem tools ▸ Code pane**.
  Per agent; hot-reloaded like the other fs toggles (a save
  rebuilds the graph). One predicate — `tools.fs_tools.code_pane_enabled(config)` — answers
  for every consumer below, so they can't disagree.
- **Off:** `show_code` is not built (the model never sees it, so no `code-ref` is emitted);
  `GET /api/fs/file` and `GET /api/fs/diff` answer **404 `{code: "disabled"}`** (checked
  against the live config per request, so a toggle needs no restart; the paths stay
  registered). `/api/fs/roots` and `/api/fs/browse` are unaffected — the external-editor links
  (#3596) and the path pickers use them. `show_component` still refuses `code-ref`.
- **The console learns the state from `/api/runtime/status` `code_pane.enabled`** — the status
  it already polls, per fleet window, so each member's window reads its own agent. A settings
  save invalidates that query, so the pane appears or disappears without a reload. Off, the
  console has **no Code surface** (rail, command palette, desktop launcher), **no "protoAgent"
  choice** under Settings ▸ Chat ▸ Open files in (a stored `protoagent` choice is kept but
  reads as the external editor — Zed by default — until the pane is back), fs path links are
  the plain editor links they were before the pane (#3596), **no follow mode**, and a `code-ref`
  replayed from history renders as inert text (`project/path:lines — note`). Unknown (before
  the first status, or an older server that doesn't report it) reads as off.
- **Unchanged when on:** everything in D1–D6.

The primitives stay core regardless of the toggle — `tools/fs_secrets.py`, `tools/fs_view.py`
(`read_file`/`search_files` use its `split_lines`) and `tools/git_read.py`.

## Amendment — live updates (2026-10-01) {#amendment-live-updates}

Operator feedback: while `@claude-code` edited the registered project, the Diff tab kept saying
"No changes vs HEAD" until Refresh was clicked — *"we shouldn't have to refresh the code panel to
see the code appear"* — and Follow only tracked protoAgent's own fs tools. The pane now updates
itself; Refresh stays as a manual escape hatch.

- **`fs.changed` on the event bus** (`graph/fs_changes.py`), `{project, paths, source, target?}`,
  live-only (`retain=False`), published only while the toolset is on and only for paths inside a
  registered project root. Two producers: a coding delegate's settled tool call whose ACP kind
  is `edit`/`delete`/`move` (or, for a kindless transport such as an A2A peer's tool-call frames,
  a write-named tool), mapped from its `locations` — absolute, or relative to the delegate's
  `workdir` — in `graph.delegate_progress` (`source: "delegate"`); and the agent's own
  `write_file`/`edit_file`/`delete_file` (`source: "agent"`). The console (`CodeChangeWatch`)
  debounces (300 ms, ≤ 1 s under a steady stream) and coalesces them, then re-fetches the
  project's diff and any open file it names.
  *Follow-up (2026-10-01):* writes are announced only by a delegate that writes to THIS
  machine — an ACP subprocess, or an A2A peer on loopback that is not the hub's
  `/agents/<slug>/a2a` proxy (which can front a remote, LAN-paired member). A remote peer's
  `args.path` names a file on its own disk; trusting it let any peer forge `fs.changed` storms
  and Follow jumps in every open console (500 forged frames → 500 events). Its real edits still
  surface through the stamp poll. Each tracker also coalesces its writes to ≤ 2 events/s
  (trailing, flushed when the run finishes).
- **Follow mode follows delegates.** A `delegate` change with Follow on (not pinned, desktop)
  switches the pane to the Diff tab on that project with the file picked, from its first hunk —
  same throttle as the tool-stream follower. `agent` changes don't jump from here: the live tool
  stream already follows them (onto the File tab, as D6 says).
- **Fallback poll for edits nothing reports** (a terminal, an editor, a coder's shell command):
  `GET /api/fs/stamp?project=P[&path=REL]` → `{project, is_git, stamp, elapsed_ms, slow}`, a
  fingerprint of `HEAD` plus three git **plumbing** listings — `diff-files --name-only` (tracked
  files whose STAT differs), `diff-index --cached` (staged vs `HEAD`) and `ls-files --others
  --exclude-standard` (untracked) — and each listed file's `lstat` size + mtime (plus the open
  file's, the only signal in a non-git project; never for a secret-like name). None of these
  hashes content. *Follow-up (2026-10-01):* the first version used porcelain `git status`, which
  re-hashes every stat-dirty tracked file to prove it clean and, under `GIT_OPTIONAL_LOCKS=0`,
  can never save the refreshed stat — so `touch`-ing 4 × 200 MB of tracked files made **every**
  2 s poll take ~2 s (a core per open pane); the plumbing stamp takes ~0.08 s on the same repo,
  and a touched-but-unchanged file simply stays listed with a stable `lstat`. Hardened like D3
  (filters still neutralised, fsmonitor/hooks off, env scrubbed) and it reads no content. The
  console asks every 2 s **only while the pane is mounted and the browser tab visible**, and
  re-fetches the diff/file only when the stamp moves; a stamp past 500 ms comes back `slow` and
  the poll doubles its interval (up to 30 s), resetting on a change or a fast answer; a 404
  stops it, other errors back off to 10 s. Chosen over a server-side watcher: no new dependency
  (neither `watchfiles` nor `watchdog` is in the lock), no watcher threads or subscription
  bookkeeping, zero cost when nobody is looking, and the stamp is far cheaper than the full diff
  it saves re-fetching.

## Amendment — pair programming and project edits (2026-12-20) {#project-edits}

The operator and Engineer can now take turns editing. Keep the existing opt-in
surface, placement, Git hardening and secret-name rules. Use the operator API
and live filesystem registry for all access. No additional shell access is
granted. Terminal opens the installed plugin through its own surface.

- `GET /api/fs/explore` lists a project folder or searches literal paths and text.
  Search skips symlinks, generated trees and secret-like names. Results are bounded
  by count, bytes scanned and time. Directory listings stop at 1,000 entries.
- `GET /api/fs/file` adds a path-and-content revision only to complete editable
  text in writable projects. The existing viewer handles other responses.
  CodeMirror and language packages load on demand. Drafts and undo history live in
  window memory. **Ask** prepares a chat draft from an explicit selection or line.
- `POST /api/fs/file` requires project write permission, a canonical relative path
  and a matching revision under the same process lock as agent edits. The server
  uses the atomic file writer and publishes `fs.changed` with source `operator`.
  Read, explore and save pin the parent directory during I/O. POSIX operations
  walk from the root with no-follow directory descriptors and use relative names.
  Windows holds directory handles without delete sharing and rejects reparse points.
  A stale base returns 409. Explicit creation uses an exclusive empty-file open.
  There is no force save, delete or staging route. An external process can still
  race the final comparison and replacement. Live changes never replace dirty
  buffers. The operator can compare against disk and explicitly discard the draft.

## Amendment — Per-turn undo of agent edits (2026-12-22) {#turn-undo}

The operator can undo what Engineer's own file tools changed in one turn, or in a run of
turns ("undo to here"), without the server ever claiming more was undone than really was.
Journal: `tools/turn_undo.py`; restore: `tools/turn_restore.py`; routes:
`operator_api/browse_routes.py`.

- **Stable turn key.** A turn is the latest operator message's id in the session. Messages
  stamped as steering (`steered`) or room relays (`lc_source: room`, the synthetic messages a
  foreground `delegate_to` appends) don't start a turn, so steering mid-turn keeps the key. A
  message with no id journals nothing rather than borrowing an earlier turn.
- **Journal location, permissions, retention.** `<instance root>/turn-undo/<sha256(session)>/
  <sha256(turn)>/`: a `manifest.json` (metadata) plus one snapshot per path holding its exact
  prior UTF-8 bytes. Directories are `0700`, files `0600`. A journal that would sit inside a
  project (or a project inside it) refuses to record, and links in the journal path are
  refused. Bounded to the newest 20 turns per session and 64 MB in total; the oldest turns go
  first. Only the first touch of a path in a turn keeps a snapshot. Binary, mixed-line-ending
  or over-size files are recorded as **not undoable** with a reason.
- **File permissions.** The manifest records the permission bits before and after each
  file edit, including a command that only runs `chmod`. An absent file has no mode.
  Undo, redo and rollback restore the bits with the bytes. Conflict checks compare
  both across edits, between turns and against disk. When a mode cannot be restored
  (Windows, a filesystem that refuses the change or an older journal without modes),
  the result reports incomplete coverage and names the affected files. Ownership,
  ACLs, extended attributes and timestamps are outside this journal's scope.
  Folder modes are not recorded: when undo, redo or a variation flip recreates a
  folder that no longer exists, the folder gets default permissions (the server
  process's umask, usually `0755`), not the ones it had. A private `0700` folder
  comes back as `0755` and undo still reports complete; the files inside keep their
  own recorded permissions.
- **`changed_during_turn`.** When a file the agent already wrote this turn holds different
  bytes or permission bits at its next agent write, the path is marked. Undoing it is then a
  conflict ("changed during the turn") because the journal can't separate the agent's text
  from the other change.
- **All-or-nothing by default, explicit subsets.** With no `paths`, every path the range
  changed is restored or none is: any conflict writes nothing. With `paths`, only those files
  are restored, and only when none of them conflict; the others come back in `not_restored`
  with a reason.
- **"Undo to here" chain rule.** `turns` is a contiguous newest-first slice of the journal,
  and every newer turn must already be fully undone. Per path, the disk must hold the newest
  recorded revision, and each turn's first prior revision must equal the previous turn's last
  revision. A gap means something else wrote the file between turns, so it is a conflict;
  the result is the bytes before the OLDEST turn in the range.
- **Rollback on partial failure.** Restores re-check every revision under the same per-file
  locks as agent edits and operator saves. If a write fails part way, files already restored
  are put back to the bytes they held a moment before. When a rollback fails too, each file is
  reported as restored, rolled back or unknown by re-reading the disk. A partial restore is
  never reported as success, and only files really restored are marked undone.
- **`incomplete: true`.** A turn that ran writers the journal could not track
  (uncaptured commands, delegates, `execute_code`, plugin devkit writes, coder solves, workflow runs)
  or that failed to record a path is incomplete, with a reason per writer. Undo still restores
  what it recorded but never claims the whole turn was undone.
- **`run_command` capture (bd-kta.18).** `tools/turn_capture.py` stat-scans the project
  before and after each command (code-pane walk rules; 25,000 entries, about 1 s), copies
  prior bytes into a per-session content-addressed pool (32 MiB copy cap per command), and
  journals each created, changed or deleted file, so a fully captured command leaves the
  turn complete. A file that was not copied matters only if the command changes it; then it
  is not undoable with a reason. Code-pane saves during a command are conflicts, and a
  command still running after the tool returns keeps the turn incomplete. Places the scan
  skips are disclosed, never read: each skipped folder (`node_modules`, `dist`, `.venv` …;
  bytecode/tool caches excepted) and each hidden or secret-like entry is compared by the
  stat of the entry and its direct children, and a difference makes the turn incomplete,
  naming the path. **Known gap:** a change several levels down that leaves those stats alone
  (rewriting an existing `node_modules/pkg/lib/x.js` in place) is not detected. Git state
  (branch, commit, stash) is read straight from `HEAD`, loose refs and `packed-refs`,
  following a worktree's `.git` file, without running git or writing under `.git`. A
  command that moves it marks every file it changed not undoable ("This command changed
  the Git branch or commit"); a plain commit reports "This turn made a Git commit, which
  undo does not reverse". Reasons name at most three paths plus a count.
- **Unsaved drafts stay safe.** Undo writes to disk only and publishes `fs.changed` with
  source `undo`; the console's live-change rule already never replaces a dirty buffer, so a
  draft survives and the operator compares or discards it explicitly. There is no force path:
  a stale state is always a conflict.
- **Refused while a turn is running.** Undo is refused while a turn is running in that
  session: a running turn may still be writing the same files and the journal. `POST` answers
  409 `turn_running` ("Engineer is still working in this session. Undo when the turn ends.")
  and writes nothing. The check reuses the session busy signal the console already shows
  (`runtime.turn_activity`, no new tracker), runs in the route before any write and again just
  before the restore, and only looks at the requested session. `GET` stays allowed during a
  turn.
- **Redo.** Before undo writes, it saves the bytes and mode it replaces (or "absent" for a
  missing file) with the revision and mode it writes, as a redo record on the newest turn of
  its range.
  The bytes follow the journal's rules: never for secret-like or `.git` paths, within the
  per-file size limit and the 64 MiB cap, pruned with the turn. A file whose bytes can't be
  saved is still undone and is listed in `not_redoable`. Redo restores the saved bytes and
  mode only when each file still holds exactly what undo wrote (or is still absent); otherwise
  it is a conflict (`<path> changed after the undo`, never naming a writer) and nothing changes.
  It shares undo's write path: all-or-nothing by default, a `paths` subset, the same locks,
  pinned writes, rollback, per-file report, `turn_running` refusal and `fs.changed` (source
  `undo`). Turns undone together are redone together, and repeated undos are redone in
  reverse order. A redone file is no longer undone, so the turn can be undone again. Redo
  is offered until the next operator message in the session: a new message (not an
  unattended turn or a HITL resume) expires every record, and redo then answers 409
  `redo_expired`.
- **Secrets and `.git`.** Secret-like names and Git metadata are never journaled and never
  written by a restore — checked on the requested name, the resolved target and again just
  before the write.
- **Conflicts never name a writer.** The journal can't know who changed a file, so a reason
  says it "changed after the turn" (or "during the turn"), never that the operator did it.
- **Routes** (behind the code pane toolset, 404 `disabled` when it is off — except the
  journal list, undo and redo, which need only the filesystem tools (`filesystem.enabled`)
  so per-turn undo works with the pane off (#6070); errors are `{code, reason}`):
  - `GET /api/fs/undo?session=<id>` → `{session, turns}`, newest first, each
    `{turn, at, project, paths, not_undoable, changed_during_turn, captured_during_command, unrecorded, undone_paths, redoable}`.
    `redoable` is true while an unexpired redo record covers the turn.
    The console can show `captured_during_command` before undo because an outside editor's
    changes during a command are indistinguishable from the command's own edits. The
    listing never includes file content.
  - `POST /api/fs/undo` `{session, turns: [newest first, contiguous], paths?}` → 200
    `{restored, not_restored, captured_during_command, incomplete, incomplete_reasons, already_undone, not_redoable, message}`.
    Here `captured_during_command` lists only selected command captures still pending
    at the start of this restore. Errors include
    409 `turn_running` (`{code, error}`) while a turn runs in the session; 409 `conflict`
    with `conflicts: [{path, reason}]` and nothing changed; 403 `read_only`
    when a project holding a file this request would restore (the `paths` selection, or
    every path) is now read-only, checked after the range is validated and before any write;
    404 `unknown_turn` for an unknown or pruned turn or an unreadable snapshot; 400 for a
    malformed body or a range that isn't "undo to here"; 500 `partial_failure` with the exact per-file state
    (`restored`, `rolled_back`, `unknown`, `not_restored`).
  - `POST /api/fs/undo/redo` `{session, turns, paths?}` → 200
    `{restored, not_restored, incomplete, incomplete_reasons, message}`.
    Errors as for undo, plus 409 `redo_expired` after a new message; 400 `bad_range` when
    the turns were undone together with others or a later undo must be redone first.
  - `GET /api/fs/undo/preview?session=<id>&turn=<id>` → `{before, after}` (JPEG data URLs,
    `after` null until captured) for the chat's turn result. If the agent did not check,
    Preview takes the after shot at turn end once the page settles, without reloading or scrolling.
    With one Preview pick, both shots crop to the element's current box plus 24 CSS pixels
    of margin, clipped to the page. If either lookup fails or the message carries zero or
    multiple picks, both show the whole page. The private pair records `crop` or `page`.
    This read-only endpoint returns `{before: null, after: null}` (200) for an ineligible pair (none
    recorded, pruned, a file of the turn's project undone). Each `GET /api/fs/undo` row says
    whether to ask (`preview`) and names the A2A task that journaled it (`task`, null for turns
    journaled before it was recorded); the chat pairs journal turns with transcript turns by
    that id only (`ChatMessage.taskId`), never by file or tool names.
- **Scope limits.** Undo covers direct file-tool edits and captured command changes.
  Code pane saves are never restored as agent edits, and undo performs no Git operations
  (no checkout, reset or stash).
- **Layering.** `operator_api` may import `tools`; `graph` must not import `operator_api`.
- **Revisit trigger.** When delegate writes are captured,
  revisit `incomplete` and the chain rule for those writers.

## Amendment — Workspace Preview, pick and variations (2026-12-22) {#workspace-preview}

The Engineer workspace gains a live **Preview** of the project being edited, a way to
**pick** an element on it and send it to chat, and **variations** of a change. This
amendment records the agreed design and the proof behind it, so coders and reviewers
build the same thing without re-deriving it.

**Preview.**

- Preview uses the existing `agent_browser` CDP stream
  (`plugins/agent_browser/browser_stream.py`) without a second browser or a native view.
- Preview is a **third tab in the Code pane** (`File · Diff · Preview`), decided with
  Josh's approval of the workspace design on 2026-12-22. There is no new rail tab.
- It follows the current project: switching project switches what Preview shows.
- The project's dev server starts **only with operator approval**; Preview never starts
  one on its own.

**Design decisions (approved by Josh, 2026-12-22).** The full approved spec is
`docs/design/engineer-workspace.md` (a design doc excluded from the published docs build, so
cited as a path rather than a link).

1. **Preview is a third tab in the Code pane:** `File · Diff · Preview`. No new rail tab.
2. **Picks are numbered chips above the existing message box**, not inline markers in the text.
3. **Undo on a file that changed after the turn:** refuse, name the file, and offer to undo
   the other files. Never merge or overwrite.
4. **Variations:** flip one at a time at every width, plus a side-by-side grid at full width
   only.

The chat is protoAgent's existing chat, extended, not duplicated. It gains only picks as
attachments on the existing composer, changed files with Undo on a turn's result, and the
variations row above the composer.

**Step-1 proof (Claude Code, 2026-12-22, corrected).** Real `CDPStream`, headless Chrome on
macOS, against Vite 8 + React 19 and Next.js 16.5 (Turbopack). Latency is measured at the
stream, so the console's own drawing is extra.

| Measure | Result |
|---|---|
| Click to new frame | median 18 ms at 1x; median 33 ms at 2x (p95 36 ms) |
| Animation | 60 fps at 2x |
| Save to updated picture (Vite) | about 106 ms at 1x |
| Pick, including source line (Vite) | under 11 ms |

Decision: **keep the streamed Preview.**

**Sharpness.** `Emulation.setDeviceMetricsOverride`'s `deviceScaleFactor` does **not** raise
screencast resolution in headless Chrome. Launch the browser with
`--force-device-scale-factor=2` through `runtime.launch_flags`; an already-running browser
needs a relaunch to pick it up. Never use CSS zoom to fake sharpness.

**Pick and source mapping.**

- `DOM.getNodeForLocation` takes **page** coordinates: add `scrollX`/`scrollY` to the
  viewport point.
- Vite / React 19: the fiber's `_debugStack`, first frame outside `node_modules`, resolved
  through the inline source map.
- Next.js client components: the chunk's source map.
- Next.js server components: `POST /__nextjs_original-stack-frames`.
- All three are exact on a fresh load. After a **line-shifting hot reload**, both Vite and
  Next.js server components return **stale** lines (old stack positions against the new
  file).
- Rule: **a stale line is never shown as exact.** The resolved line must contain the
  picked JSX tag, and the source file must be unchanged since the page loaded that
  script. If either check fails, treat the line as stale. A changed file can put a
  different element with the same tag at the old line.
  The proof proposed remapping the old line through the load-time source map and a
  diff against the current file. **This remap is untested.** If the line remains
  stale, reload and retry as a fallback because reloading loses page state. If the
  retry fails, label the line **approximate**.
- Library components (for example `next/image`) climb the owner chain to the first
  project frame.

**Pick into chat.** A pick joins the existing **Ask** chat-draft path
(`apps/web/src/codeviewer/CodeEditor.tsx`). The draft carries a screenshot, computed
styles, `file:line` with its line status (exact or approximate), and a design-system
token/component match. Page content in the draft is marked **untrusted**.

**Variations** are real code versions, built on the per-turn undo journal, not mock-ups.

**Ownership.** The Design System Engineer owns tokens and components; Engineer uses the same
design tools rather than its own.

**Licensing.** Code ported from `brijr/gui` keeps its Apache-2.0 notice, both as a file
header and in `NOTICE`.

**Not tested (revisit triggers).** React 18, Next.js with webpack, monorepos, iframes,
portals, Windows. Supporting any of these reopens the proof for that case.

**Out of scope.** An iPhone simulator, a freeform canvas, voice, and a separate app.

## Consequences

- **The operator gets evidence, not a feed.** The agent has a cheap, validated way to put a
  line range and its reason in front of the operator, and the operator can revisit it. Whether
  it is used well is prompt/model behavior; the tool's docstring asks for the note.
- **New read surface over project files.** Bounded by the same fence as `read_file`, the
  existing `/api` operator auth, and D4 — but it is a new way file content leaves the server,
  so any widening (another content route, a write) needs its own decision.
- **Git hardening has a cost.** Neutralizing filter drivers means a stat-dirty file under a
  real filter (e.g. Git LFS) is compared by its raw bytes, so it can show as a modified
  binary until the index is refreshed by a normal `git status` elsewhere. Submodule changes
  are not shown. Both are accepted: the Diff tab is a view, not a source of truth.
- **The deny list will be wrong at the edges** — a project's own secret file with an unusual
  name renders; `id_rsa.pub` (public) is hidden. It is a small, conservative list in one module
  so it can be tuned in one place; content scanning is out of scope.
- **One line model.** `read_file`, `search_files`, `/api/fs/file` and `show_code` all end a
  line at `\n` (`tools.fs_view.split_lines`), so an agent's offsets, a `file:N` hit and the
  pane's gutter agree. `str.splitlines`' extra breaks (`\r`, `\f`, `\x85`, …) are not lines.
- **Revisit triggers:** the follow-up on `read_file` and the deny list (D4 non-goal); a
  second consumer of `tools/git_read.py` (it should then grow, not be forked); a Shiki 4 move
  in the DS (protoContent#519), which lets the console drop its 3.23 pin and overrides.

## Contract notes (server PR vs the shared draft)

Additions over the draft both PRs were built against, none of which change a field the
console reads:

- git hardening adds filter-driver neutralization, `core.hooksPath`, `core.pager`,
  `--ignore-submodules=all`, `-M`, and `--relative` + `.` scoping; the env scrub drops all
  `GIT_*`, not only the five named;
- error `detail` always carries `{code, reason}`, with codes `not_found`, `not_a_file`,
  `bad_range`, `unreadable`, `timeout`, `git_error` beside `bad_path`/`denied`;
- diff `files[]` entries may carry `old_path` (renames); denied entries report zero counts;
- a binary `/api/fs/file` answer has `line_count`/`start`/`end` null; `path` is the canonical
  resolved relative path;
- `show_component` refuses `code-ref`;
- **line numbering (integration finding):** `read_file` and `search_files` now count lines on
  `\n` only (D2), matching the pane — the one behavior change outside the new surfaces;
- diff entries carry `reason` when denied and `too_large: true` for untracked text files past
  256 KB; symlinks resolving outside the project or onto a secret-like path are denied (D3);
- a non-integer `start`/`end` is 400 `bad_range` (parsed by hand), not FastAPI's 422;
- `show_code`'s text part echoes the first and last line of the range
  (``… to the operator. L35: `if (…`  L38: `}` ``, each trimmed to ≤ 80 chars) so the model can
  check it pointed where it meant and re-point; its docstring sends it to `search_files`
  (`file:line`) or `read_file(offset=)` for exact numbers. `read_file`'s output is unchanged.

## References

- [arXiv 2607.26375](https://arxiv.org/abs/2607.26375) — Balepur, Baumler, Chen, Choi,
  Rudinger, Boyd-Graber, *(Im)Paired Programming: Coding Agents Improve Productivity but Harm
  Understanding*.
- [Anthropic — How AI assistance impacts the formation of coding skills](https://www.anthropic.com/research/AI-assistance-coding-skills).
- [Andrew Nesbitt — Git diff drivers](https://nesbitt.io/2026/03/30/git-diff-drivers.html).
- ADRs [0007](./0007-directory-aware-operator-agent.md), [0035](./0035-console-layout-dual-rail-mobile-first.md),
  [0051](./0051-a2a-realtime-streaming-and-component-rendering.md), [0056](./0056-unified-dockable-view-model.md),
  [0062](./0062-full-screen-document-viewer.md), [0086](./0086-chat-first-mobile-shell.md).
