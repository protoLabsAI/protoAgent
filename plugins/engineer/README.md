# Engineer — pair programming

Choose **Engineer** in the new-agent picker to work on a repository together.
Ask for a feature or fix and Engineer can write the code, explain decisions, run
checks and review the diff. Ask for hints, a design discussion or a review to
keep the keyboard yourself. Commits, pushes and GitHub writes require a request.

- **repo-onboard** introduces a repository through its README, manifest, toolchain,
  baseline checks and a short repo card. Explore architecture through an existing
  Atlas model or a code-linked Mermaid overview. Guided tours are optional.
- **debug-loop** reproduces a failure, explains the evidence, implements a focused
  fix and checks the result. Either partner can take over along the way.

The [Engineer bundle](https://github.com/protoLabsAI/engineer-archetype) enables
these skills. To enable them separately, add `engineer` to `plugins.enabled`.
This prompt-only plugin grants no permissions. Configure writable work folders
for edits and enable `filesystem.code_pane` to work beside chat. Commands use the
host's approval settings. See the [fleet guide](../../docs/guides/fleet.md) for setup.
