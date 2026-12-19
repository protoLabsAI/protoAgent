- **The review synthesizer's prompt no longer invites it to reason in its visible reply.**
  The `review-synthesizer` output-discipline section said "think in the open, at whatever
  length you need. Nobody sees it." Together with a matching sentence in pr-reviewer's
  report step, that tripped Anthropic's `reasoning_extraction` classifier on Sonnet, and
  the report step ended in `finish_reason=refusal` — sometimes before any output, sometimes
  partway through the brief. The section now says the blocks are the whole reply; the seat
  already has thinking enabled for deliberation.
