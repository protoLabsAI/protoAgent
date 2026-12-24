# Engineer — pair programming

Choose **Engineer** in the new-agent picker to work on a repository together.
Engineer is the hands-on agent: ask for a feature or fix, UI included, and it writes
the code, explains decisions, runs checks and reviews the diff. Ask for hints, a design discussion or a review to
keep the keyboard yourself. Commits, pushes and GitHub writes require a request.

- **repo-onboard** introduces a repository through its README, manifest, toolchain,
  baseline checks and a short repo card. Explore architecture through an existing
  Atlas model or a code-linked Mermaid overview. Guided tours are optional.
- **workspace** covers hands-on UI work in the Code pane: starting the Preview with
  your approval, numbered element and area picks, before/after checks, variations and
  what undo can restore. See [Build and change UI with Engineer](../../docs/guides/engineer-workspace.md).
- **debug-loop** reproduces a failure, explains the evidence, implements a focused
  fix and checks the result. Either partner can take over along the way.

The [Engineer bundle](https://github.com/protoLabsAI/engineer-archetype) enables
these skills. To enable them separately, add `engineer` to `plugins.enabled`.
This prompt-only plugin grants no permissions. Configure writable work folders
for edits and enable `filesystem.code_pane` to work beside chat. Commands use the
host's approval settings. See the [fleet guide](../../docs/guides/fleet.md) for setup.
