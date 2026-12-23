- **Flip and compare an agent turn's variations, then keep one.** With the code pane on, when
  the agent saves variations of a turn, a row appears directly above the existing message box:
  `‹ 3 of 6 · Tighter hierarchy ›  Use this  ×`. The position and count come from the
  variations list (the built-in "Original" plus the saved ones). ‹ › and ←/→ write the
  previous or next version into the working tree, and the Diff and open files refresh.
  **Use this** sends a normal chat message asking the agent to keep that version and remove the
  others, so the keep gets its own Undo, then moves focus to the message box. It is hidden on
  "Original". If a file changed after the turn, the flip changes nothing and the row lists the
  conflicting files. At full width, Preview gets a **Compare** toggle that shows every version
  as a labelled grid of frames; choosing one flips to it. Buttons get 44px tap areas on touch
  devices. Builds on the variations routes (ADR 0112).
