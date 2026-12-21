# Bundles — install, update, and publish plugin sets

Install, update, or remove a pinned set of plugins as one bundle. Its
`protoagent.bundle.yaml` lists the plugins and their default configuration.
An optional `archetype:` block also adds a starter agent type to the new-agent
picker. See [Fleet](/guides/fleet) for creating an agent from one.

For installation and updates, go to [the bundle procedures](#install-one).
For authoring, start with the manifest below and follow [Publish a plugin](/guides/publish-a-plugin)
for distribution practices. To create an agent from a bundle's archetype, use the
[Fleet new-agent flow](/guides/fleet#create-an-agent-in-the-console).

## The manifest

The full annotated reference lives at
[`examples/bundles/template/protoagent.bundle.yaml`](https://github.com/protoLabsAI/protoAgent/blob/main/examples/bundles/template/protoagent.bundle.yaml).
The shape:

```yaml
id: my-archetype
name: My Archetype
description: One line on what the set does together.
verified_against: 0.135.0        # core version the pins were last verified on (ADR 0049)
plugins:
  - { id: delegates, builtin: true }                       # ships with protoAgent — no fetch
  - { id: my_board,  url: https://github.com/o/board-plugin,  ref: v0.3.0 }
  - { id: my_view,   url: https://github.com/o/view-plugin,   ref: v0.1.2 }
enabled: [delegates, my_board]   # curated turn-on subset (empty = all members)
config:                          # DEFAULTS for plugin AND core sections — operator values always win
  my_board: { columns: 4 }
  chat: { show_starter_prompts: false }   # a core section, seeded the same way
mcp:                             # MCP servers to seed, catalog-shaped (#2011)
  - template: { name: github, transport: http, url: "https://api.githubcopilot.com/mcp/",
                headers: { Authorization: "Bearer ${token}" } }
    inputs:
      - { key: token, env: GITHUB_MCP_TOKEN, required: true, secret: true }
secrets:                         # standalone secrets to prompt for / seed (#2041)
  - { key: acme_api_key, label: "Acme API key", secret: true }
config_inputs:                   # set-up-step prompts at create time (#2934)
  - { key: my_board.repo,  label: "Repo this board manages", type: path, required: true, project: true,
      help: "The local checkout the board works in — registered as a managed project." }
  - { key: my_board.coder, label: "Coder delegate",          type: delegate, required: true }
  - { key: my_board.loop,  label: "Start the loop now",      type: boolean, default: false,
      help: "Off = the board waits until you start it from the Board view." }
archetype:                       # optional: appear in the new-agent picker (ADR 0100)
  label: My Archetype
  icon: Boxes
  blurb: One-line pitch on the archetype card.
  soul_preset: my-archetype      # or inline `soul:` markdown
```

Every member is installed exactly as a direct install would be — allowlist-checked and
SHA-pinned in `plugins.lock` — and the bundle itself is recorded in the lock's
`bundles:` section (that row powers provenance chips, the update check, and uninstall).
Unknown `archetype:` keys warn at install rather than vanishing.

A member listed by a URL that a bundled plugin **supersedes** (the plugin moved into
core, see [When a plugin moves into core](/guides/publish-a-plugin#when-a-plugin-moves-into-core-supersedes))
is skipped like `builtin: true`, with nothing fetched, and it's still turned on by the
bundle's `enabled:` list. Keep listing it by URL: that is what older hosts need.

**`config_inputs:`** are the questions the Setup Wizard / New Agent panel asks *before*
the agent exists — on the **set-up step** that follows picking the archetype — written
into its config at the declared dotted keys (`type`: `string` · `path` (a folder picker
browsing the agent's machine; add `multiple: true` for a list of folders, answered as one
`\n`-joined string like a plugin's `multiple` path setting) · `delegate` · `boolean` (a switch)). Keep `label` a short
name ("Allow GitHub writes") and put the explanation in the optional **`help:`** line,
which renders under the field in regular text (core ≥ the release carrying it; older
cores ignore `help` and show the label alone, so a long self-explaining `label` still
works everywhere). The step says "optional — leave blank to use this host's environment"
once for the group, so don't repeat it per prompt. `required: true` is a hard gate — a create
(or a host install) with a required answer missing is refused with the prompt's label,
rather than shipping an agent that boots green and fails at first use. A `delegate`
answer does more than write the name: the picked delegate's entry is **copied from
the host into the new member's own registry**, because a member resolves delegates
from its own config (ADR 0025). A delegate the hub marked **Share with fleet** (ADR
0105) is already on every member's bench and is *not* copied — the pick resolves live
and a rotated key propagates. An agent-scoped pick is copied as a one-time
**snapshot**: a later host edit (rotated key, new `command`/`workdir`) does not propagate. The copy needs the host config
(`inherit_config: true`, the default); a required delegate answer the host doesn't
have — or can't be copied because inheritance is off — refuses the create rather than
shipping a member with a name and no entry. A `path` input flagged `project: true`
makes the answered checkout a **managed project** — an ADR 0095 `projects:` entry
(with its GitHub `owner/name` parsed from the `origin` remote; read-only unless
`onboarding.write_default` says otherwise) that the filesystem fence, the GitHub
plugin's repo picker and the board all read. Note the fence consequence, same as a
tool-driven `onboard_project`: once `projects:` is non-empty it *is* the fence, so the
agent's default writable workspace entry no longer applies. When the operator hasn't
configured `onboarding:` at all and a GitHub remote was found, onboarding is enabled
rooted at the checkout's parent with `allow: [github.com/<owner>/<name>]` — exactly
the typed repo, so `onboard_project` resolves it idempotently and nothing wider is
clonable until the operator widens the allowlist. Keys under core sections (`model`,
`plugins`, `projects`, `egress`, …) can't be declared as inputs at all.

**`config:`** is a map of top-level config sections to recommended defaults. It seeds
**core sections** (such as `chat:`) as well as plugin sections (keyed by plugin id).
On a new agent, every section is applied as defaults only, leaf by leaf. A key the
operator has already set is never overwritten, so operator values always win.

### Default chat suggestions

An empty chat shows "Try one of these" starter suggestions. A bundle can turn them
off or replace them with its own list through the core `chat:` section.

Turn them off:

```yaml
config:
  chat:
    show_starter_prompts: false
```

Replace them with your own:

```yaml
config:
  chat:
    starter_prompts:
      - { label: "Triage the board", prompt: "Walk the board and tell me what's blocked." }
      - label: "Draft a release note"
        prompt: "Summarise what merged since the last tag as a release note."
        note: "Reads the git history"   # optional
```

- Each entry needs a `label` and a `prompt`. `note` is optional. Entries missing a
  `label` or `prompt` are dropped with a warning.
- The list is capped at **8** entries; extra entries are dropped.
- An empty list (`starter_prompts: []`) shows no suggestions. Leave the key out to
  keep the built-in defaults.
- These are defaults: operator values always win, and the operator can change both
  later in **Settings ▸ Behavior ▸ Starter prompts**.

## Install one

Where you install from decides what happens (ADR 0040, as amended):

- **Console** (Settings ▸ Plugins ▸ install by URL, the setup wizard's archetype pick,
  or Settings ▸ Fleet ▸ new agent) — **installs, enables the curated set, seeds
  `config:`/`mcp:`/`secrets:`, and hot-reloads.** Installing is the consent
  (trust-by-default, [ADR 0071](/adr/0071-plugin-permissions-trust-model)). The wizard
  and new-agent picker collect the declared `${input}`s and secrets under **Advanced**
  on the set-up step; skipping falls back to the environment.
- **CLI** — fetch-only, never enables:

```sh
python -m server plugin install https://github.com/protoLabsAI/cowork-archetype
# → members pinned in plugins.lock; enable list + config printed as suggestions
```

An install that partially fails leaves the completed members in place — re-running
with `--force` converges (members are independently pinned; ADR 0040 records the
tradeoff).

## Keep it fresh

A bundle pins its members, so nothing moves until you say so. The update check covers
bundles alongside plugins (`GET /api/plugins/updates` → `bundles[]`): **behind** means
the bundle *repo's manifest* moved — its member pins may have moved with it.

Updating re-resolves the whole set (#2718):

```sh
python -m server plugin update-bundle my-archetype            # code + lock; live after reload
python -m server plugin update-bundle my-archetype --ref v2.0 # explicit target ref
```

or `POST /api/plugins/bundles/{id}/update` (what the console uses), which also
hot-reloads. Shared semantics:

- The bundle repo re-installs at its recorded ref — a **release-tag** pin moves to the
  newest semver tag (tags are immutable; re-installing the recorded one would be a
  no-op forever), a branch ref pulls its head, a SHA pin stays put. An explicitly
  passed ref is a pin request and is never replaced.
- Member pins re-resolve exactly as a fresh install; the lock row is rewritten.
- Members the new manifest **dropped** are retired when they belong only to this
  bundle; a member another bundle lists, or one you re-installed directly, is left
  alone.

**Console/API only** (the CLI is code + lock, out-of-process — a running server picks
the new code up on its next restart/reload): the declared enable set and
`config:`/`mcp:` defaults re-apply — **without undoing an operator's explicit
disable**, and never clobbering operator values — and retired members unload live.

## Uninstall one

```sh
python -m server plugin uninstall-bundle my-archetype           # members + lock row
python -m server plugin uninstall-bundle my-archetype --purge   # also config + secrets
```

or `DELETE /api/plugins/bundles/{id}` (hot-reloads so tools/routes actually leave the
running agent). Only the bundle's **exclusively-owned** members are removed — shared
and re-owned members stay, and the report says which. The CLI, being out-of-process,
warns when a running server keeps removed members live until its next reload.

## Publish an archetype repo

1. **Scaffold**: `python -m server plugin new-bundle "My Archetype" --member my_board=https://github.com/o/board-plugin@v0.3.0 --builtin delegates`
   (or the devkit's `scaffold_bundle` tool from chat).
2. **Pin + verify**: pins mean *"last verified working together"*
   ([ADR 0049](/adr/0049-bundle-pin-lifecycle)). Copy the reference CI at
   `examples/bundles/template/.github/workflows/verify-bundle.yml` — it smoke-installs
   the set against `verified_against`'s core and runs the scheduled **pin-bump** job
   that maintains one always-current candidate PR per archetype repo (#2645/#2669).
3. **Ship the archetype block** so installing your bundle puts a starter card in the
   new-agent picker ([ADR 0100](/adr/0100-agent-archetypes) has the full field set) —
   see [Fleet — bundles & archetypes](/guides/fleet#bundles-and-archetypes).
4. **Register it** (first-party repos): add a row to `archetype_repos:` in
   `config/plugin-directory.yaml`. A guard test cross-checks the shipped archetype
   catalog against this registry, so a renamed or retired repo can't drift unnoticed.

## Related

[ADR 0040](/adr/0040-plugin-bundles) (the mechanism) ·
[ADR 0049](/adr/0049-bundle-pin-lifecycle) (pin lifecycle) ·
[ADR 0100](/adr/0100-agent-archetypes) (archetypes) ·
[Install & publish plugins](/guides/plugin-registry) (single-plugin lifecycle) ·
[Fleet](/guides/fleet) (bundles as agent starters)
