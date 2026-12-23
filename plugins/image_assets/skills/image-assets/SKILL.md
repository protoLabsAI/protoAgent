---
name: image-assets
description: Keep one or more chat photos as workspace files, organize images, or reuse photos for a project or listing. Use when the user asks to save, rename, move or copy images or a task needs actual files.
---

For a question about what an image shows, use the chat image directly. Keep files
only when requested or needed for the task. If a destination such as Inventory
can save the chat photos directly, use its tool and avoid an extra workspace copy
unless the user wants one. Saving a photo never authorizes publishing it.

1. Call `save_image_assets` for the latest batch, or pass the selected media IDs
   from the user's attached-image refs in the desired order. Use descriptive
   names without extensions and a relative folder. If the intended batch is
   unclear, confirm the selection. If refs expired, ask for the affected photos
   again. Never reconstruct a file from the model's preview.
2. Use the returned project and paths for file-based tasks. Use `find_files`
   and `view_image` to locate and inspect saved files on later turns.
3. Use `organize_image_asset` to copy, move or rename within a project. Preserve
   the extension. For a new version, copy first. Check results for errors and
   report the paths actually saved. Never overwrite a conflicting file.
4. If a tool needs attachment IDs in a later chat, pass the saved original paths
   to `reuse_image_assets` and use the fresh IDs in order. For example, pass
   them as `media_ids` to `inventory_save_photos` with the correct item ID.
   Only unchanged chat originals qualify. Never substitute a stock or edited
   image for the user's original photo.
