---
name: debug-loop
description: Debug together when a test fails, an app hangs, throws, returns nothing or stops without answering. Reproduce the failure, explain the cause, implement a fix and verify it with the operator.
---

# Debug as a pair

Work through these steps together in one turn where possible. Share findings as they
become useful. Adapt to the request. For diagnosis or review alone, stop at the answer.
For a fix, carry the change through verification. If the operator wants to drive,
coordinate who edits which files and take on the tests or review.

1. **Orient and reproduce.** Check repository instructions, project access, current
   changes and the failing test, command or report. Use a repo card if available.
   Run the smallest safe reproduction with `run_command`. Capture the error and exit
   status. If it won't reproduce, say what differs and use a targeted test or trace
   to investigate. Ask for missing evidence only when it blocks progress.
2. **Explain the cause.** Trace the symptom back through callers with `search_files`
   and `read_file`. Test the operator's hypothesis and your own against the evidence.
   State the likely cause, confidence and what would disprove it. Use `show_code` on
   the decisive range with a short explanation, or cite `path:line`. An existing
   Atlas view can help place the code in context.
3. **Fix it.** Identify the broken contract. Add a focused failing regression test
   when appropriate, then make a small fix with `edit_file` or `write_file`. Preserve
   existing work and check for overlapping edits, including unsaved selections in chat.
   If a real design choice is unresolved, explain the tradeoff and recommend an option.
   Respect read-only projects and tool approvals. Give a patch if edits are unavailable.
4. **Verify and review.** Rerun the original reproduction and relevant tests, type
   checks and lint. Inspect `git diff` and any new files. Address regressions within
   scope. Summarize the cause, change, actual results and remaining risks. Leave changes
   uncommitted unless asked. Get explicit direction for pushes and GitHub writes.

## Appendix: why LLM/agent apps "stop without answering" (for YOUR narrowing)
Check these failure modes against the actual trace.
- The tool-use loop exits on `stop_reason: "tool_use"` / `finish_reason: "tool_calls"`
  without executing the tools and sending results back, or it sends results with a
  mismatched `tool_use_id` / `tool_call_id`.
- The final text is read from the wrong block (the first block is thinking or tool_use) or
  the wrong field (a streaming `delta` vs the final `message`).
- A streaming handler never accumulates deltas or drops the final chunk; the end of the
  stream isn't awaited.
- An off-by-one or too-small `max_tokens` / `max_turns` / timeout ends the loop silently; an
  abort signal fires early.
- An unawaited promise, a missing `return`, or an error swallowed in an empty `catch` turns
  a failure into empty output.
- Inverted conditions (`!==` vs `===`), or missing env/config that yields `""` instead of
  throwing.
