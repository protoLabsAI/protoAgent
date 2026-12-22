- **Variations of an agent turn: hold up to four alternate code versions, flip between them, keep one.**
  Built on the per-turn undo journal (`tools/turn_variants.py`): a variation stores the files a
  turn changed exactly as they are on disk, and switching writes another variation into the
  working tree under undo's rules — revision check against the journal's last expected state,
  all-or-nothing with rollback, never over an operator save or an unsaved agent edit, and never
  storing or writing secret-like paths or Git metadata. Keeping a variation discards the others;
  undo of the turn still restores the pre-turn files. New routes extend the undo family:
  `GET/POST /api/fs/undo/variants`, `POST /api/fs/undo/variants/switch` and
  `POST /api/fs/undo/variants/keep` (no console UI yet).
