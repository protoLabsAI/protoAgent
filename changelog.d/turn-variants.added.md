- **Compare up to four variations of one agent turn.** Agents can use `save_variation`
  between edits in a single turn. The `/api/fs/undo/variants` routes let operators
  switch between those versions and Original, the files as they were before the turn.
  The keep route and `keep_variation` tool make a saved version the turn's result
  while preserving undo. Switching checks for intervening edits, skips secret paths
  and Git metadata, and rolls back file changes if a file or journal write fails.
