- **The agent can be made to ask before it overwrites or edits an existing file.**
  With `filesystem.write_requires_approval` on, `write_file` pauses for operator approval
  before replacing a file that already exists (creating a new file never asks), and
  `edit_file` pauses before it writes. A decline leaves the file unchanged. Off by default,
  so `write: true` projects are still edited without asking. Refs #6070.
