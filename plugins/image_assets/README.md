# Image Assets

In a regular chat with a writable project, attach several images and say
“Save the first and third photos to listings/camera as front and back.”
The agent returns the project and file paths. Without a folder, files go
under `assets/images/` in the `workspace` project. If you only ask what a
photo shows, the agent can examine it without creating a workspace file.

- Ask “Move front.png to listings/camera/cover.png” to rename a file within
  the project. Moves require a filesystem that supports hard links and
  permission to remove the old name. Copies are independent. Existing files
  are never replaced. Turn Undo does not restore image file changes.
- In another chat, ask “Use the saved camera photos for this inventory item.”
  The agent can obtain new media IDs for unchanged originals, including
  renamed copies, even after chat media expires. File-based tools can also
  use edited versions directly by path.
- For an item that only needs Inventory photos, ask the agent to save them
  there directly. No separate workspace copy is needed.

The plugin accepts JPEG, PNG, WebP, GIF and BMP up to 40 MiB each. Individual
tools may accept fewer formats or smaller files. Workspace copies retain
original metadata, including any location information. The plugin keeps a
local content fingerprint of each saved original so it can recognize uploads
after a move. Removing a chat does not remove workspace files or fingerprints.

This bundled plugin runs locally. Disable Image Assets in Plugins to turn it
off. The chat media store still follows the agent's normal retention settings.
