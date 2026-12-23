- **Undo and Redo on a chat turn that changed files.** With the code pane on, an agent turn
  that edited files ends with one result block inside the existing message: the Preview
  before/after (side by side, or a Before/After toggle in a narrow column), the changed files
  (each opens in Diff) and **Undo**. Older turns offer **Undo to here**, which asks first
  ("Undo turns 3 and 4?"). An undone turn shows an `undone` badge with **Redo** until the next
  message. A turn that ran a command says so before Undo, and an undo that could not cover the
  command's changes is marked "Partly undone", never "undone". If a file changed after the turn,
  Undo changes nothing, names the file and offers **Undo the other files**. New read-only
  `GET /api/fs/undo/preview` serves the turn's before/after pair (ADR 0112).
