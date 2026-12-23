- **Flip and compare an agent turn's variations, then keep one.** With the code pane on, when
  the agent saves variations of a turn, a row appears directly above the existing message box:
  `‹ 3 of 4 · Tighter hierarchy ›  Use this  ×`. The position and count come from the
  variations list (the built-in "Original" plus the saved ones). ‹ › and ←/→ write the
  previous or next version into the working tree, the Diff and open files refresh, and an
  open Preview scrolls the element that turn's message was sent with into view (only on the
  page it was picked on, only if it is out of view; a turn with no pick doesn't scroll).
  **Use this** sends a normal chat message asking the agent to keep that version and remove the
  others, so the keep gets its own Undo, then returns focus to the message box with your draft
  and picks intact. It is hidden on "Original". If a file changed after the turn, the flip
  changes nothing and the row (or the Compare grid) lists the conflicting files, each opening
  in the Diff. At full width, Preview offers
  **Compare** only when every version has a screenshot. Choosing a frame in the labelled grid
  flips to it. Buttons get 44px tap areas on touch devices. Builds on the variations routes
  (ADR 0112).
