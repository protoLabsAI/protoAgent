- **Undo and Redo on a chat turn that changed files.** With the code pane on, an agent turn
  that edited files ends with one result block inside the existing message: the Preview
  before/after (side by side, or a Before/After toggle in a narrow column), the changed files
  (each opens in Diff) and **Undo**. Older turns offer **Undo to here**, which asks first
  ("Undo turns 3 and 4?"). An undone turn shows an `undone` badge with **Redo** until the next
  message. A turn that ran a command says so before Undo, and an undo that could not cover the
  command's changes is marked "Partly undone", never "undone". If a file changed after the turn,
  Undo changes nothing, names the file and offers **Undo the other files**. Each undo-journal
  turn now records the A2A task it belongs to (`task` on `GET /api/fs/undo`), and the block
  lands only on the chat turn with that task id, so it stays on the right turn after a reload,
  on another device and around steered messages; turns journaled earlier get no block. New
  read-only `GET /api/fs/undo/preview` serves the turn's before/after pair, asked only for
  turns the list marks `preview` (ADR 0112).
