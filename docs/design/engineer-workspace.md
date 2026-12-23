# Engineer workspace — design spec (v1, approved)

Source: Design System Engineer, artifact a-1797924585920-0130a8 v8; approved preview a-1797924810266-032a78 v106.

Status: **approved by Josh on 2026-12-22** ("approved, start the interface cards"), with the four
decisions in §7. Approved preview: `a-1797924810266-032a78` **version 106**. Later preview versions
add only the keyboard-focus moves listed in §6, the Undo confirm dialog following the preview's theme
setting, and (v117) the "Existing protoAgent chat" label. None changes layout or behaviour you can see.
Design owner: Design System Engineer. Build owner: projectManager. Plan approved by Josh 2026-12-21 ("go").
Covers: the #6003 Code pane screens plus Preview, dev server start, picking, numbered picks,
device sizes, before/after with Undo, and variations.

> **This is not a new chat.** The chat column in the preview stands in for protoAgent's existing
> chat (`apps/web/src/chat`: `ChatSurface`, the current composer, transcript and sessions). It adds
> only three things to that chat:
>
> 1. Picks, as attachments on the existing composer.
> 2. Changed files with Undo, on a turn's result.
> 3. The variations row, above the composer.
>
> Before/after shots and Undo go into the existing message view. There is no second chat, composer,
> transcript or message store, and the chat looks the same otherwise.

The proof passed: Preview stays a streamed image in the console, sharp at 2x. The design still only
needs a page image, a way to hit-test a point to an element, and a screenshot of an element, so it
does not depend on the rendering method.

## 1. The job

One project, one workspace. The operator does four things, in a loop:

1. **Point** — at an element in the running app, or at lines in Code.
2. **Ask** — say what to change, in the chat draft.
3. **See** — the agent edits; Preview and Diff update; the turn ends with before/after.
4. **Undo** — if it's wrong, one click puts the files back, without touching the operator's own work.

Everything else on screen serves that loop or stays out of sight.

## 2. Principles

- **One surface, no new rail tab.** Preview becomes a third view in the existing Code pane bar:
  `File · Diff · Preview`. Terminal and Atlas stay where they are.
- **Controls appear when they have something to act on.**
  - Pick, device size, and Reload exist only while the dev server is running.
  - The picks row exists only when there is at least one pick.
  - Undo exists only on a chat turn that changed files.
  - The variations row exists only while a set is showing.
- **Point works the same from both sides.** A pick and an Ask selection land in the same draft,
  as the same kind of numbered item.
- **The operator's work wins.** Undo never overwrites unsaved drafts or saves made after the turn.
- **Page content is untrusted.** Text read from a picked element goes to the agent marked as page
  content, never as instructions.

## 3. Layout at three widths

| Width | Layout | Notes |
|---|---|---|
| **360px** (phone) | Chat is the home screen. The workspace is a pushed full-screen view with `File · Diff · Preview` tabs. | Picking stays in Workspace so you can pick several and use Parent / Child; a bottom bar shows the waiting picks and **Back to message**. No follow mode (matches today's Code pane). Device size menu hidden: the phone *is* the device. |
| **~700px** (beside chat) | Pane bar on top, view below. Device size and Pick collapse to icon buttons with labels in tooltips. | Explorer becomes a drawer opened from the file name, not a column. |
| **Full width** | Explorer column, editor tabs, view. Preview can show a device frame centered on `--pl-color-bg-inset`. | Compare and Diff show side by side when there's room. |

## 4. Screens

### 4.1 Code: File (shipped in #6003)
Explorer (with search), editor tabs, editor with save and conflict check, **Ask** on a selection,
**Compare** against the saved version. Unchanged except:
- Ask adds a numbered item to the draft (the same row picks use, §4.5).
- A pick with a known source opens here at that line, highlighted.
- **Line selection works from the keyboard.** The editor takes focus with Tab; Up/Down move the
  line cursor, Shift+Up/Down extend the selection, and **Ask about line N** appears as soon as a
  line is selected and is reachable with Tab. The real editor must keep this; the prototype shows it.
- Open files use `TabBar`. At 700px and 360px the Explorer opens as a `Drawer` from the file name
  (focus moves in, Esc closes and returns focus).
- **Compare** shows only when the working copy differs from the saved file.

### 4.2 Code: Diff (shipped)
Agent edits and operator saves show in one Diff for the project. Each file row says who changed it
last: `agent · turn 4` or `you · saved 2m ago`. That label is what makes undo-blocked states
explainable (§4.7).

### 4.3 Preview: not started
`Empty` with the project name and the exact command it will run (`pnpm dev` from `package.json`).
One primary button: **Start dev server**. Pressing it is the operator's OK to run the project.
If the script changes (agent or human), this card comes back before the next run.

**Plain HTML folder.** A project with an `index.html` at its root and no usable dev script gets
the same card and the same approval, worded for the case: title **Preview northwind**, text
"Serves this folder's files on this computer only. Pressing Serve is your OK.", one primary
button **Serve this folder**. "What runs" shows `Built-in static server · northwind/ · loopback
only`. If both a dev script and `index.html` exist, the dev script wins and the card is the
usual one. With neither, the card says "No dev script or index.html in northwind" with
**Ask Engineer** and no Start button.

The built-in server binds to loopback only and serves that project folder only: no path outside
it, no symlink that leads out, no dotfiles, and nothing the file tools treat as secret. A refused
request answers 404, like a missing file, and the reason goes to the Terminal log, not the page.
The page reloads when a file in the folder changes. Source lines are unknown for now, so picks
use the existing "Source unknown" chip, and text edit refuses with "Couldn't match this text to
exactly one place in the code." Everything else in Preview (Reload, sizes, Pick, area pick,
before/after, Undo) works as for a dev server.

**What runs:** a disclosure under the command lists every script the package manager runs for
it, by name and full text: `predev` (when present), `dev`, `postdev` (when present). It is
closed by default. When something changed since the last approval (a Retry refused because
package.json changed, or a Start refused for the same reason), it opens on its own and each
changed script carries a `changed` badge (`new` or `removed` when the script appeared or went
away). Retry re-runs only what was approved for that run (the package.json revision the
session reports with the server, also after a reload or when the agent's own approval card
started it), so any edit since brings this card back instead of running unseen text.

### 4.4 Preview: running
Bar: address (read-only URL), Reload, device size (`Fit · Laptop 1440 · Tablet 820 · Phone 390 ·
Custom…`), **Pick**. Pick is a toggle (`aria-pressed`), shortcut shown with `Kbd`.
At 700px the address moves into the size menu and Size is an icon button with a tooltip.

**Loading:** `Spinner` with the server's last log line ("compiling…"). Skeleton over the frame.

**Failed:** `Alert` (error) with the last 6 lines of the server log in a code block and two
actions: **Ask Engineer to fix** (adds the log to the draft) and **Retry**. The Terminal keeps the
full log. Title, log and actions stack in one column at every width; the log scrolls sideways
inside its own box.

### 4.5 Picking
- Pick on: hover outlines the element and names it (`button · HeroCta · 148×40`).
  Click picks it and shows a numbered badge on the page. Click again drops it. Esc exits.
  The outline is two-tone (accent dash on a `--pl-color-bg` ring) so it shows on any page colour.
- **Keyboard picking.** With Pick on, Tab moves focus into the page (focus never moves there on
  its own). Up / Down go to the parent or first child (from Cursor), Left / Right to the previous
  or next sibling, Enter or Space picks or drops, Esc stops. The focused element gets the same
  outline and name tag as hover. Every element on the page is reachable this way, including ones
  with no source line, so keyboard picking is equivalent to pointer picking.
- **Touch picking (phones, any coarse pointer).** The hint bar reads "Tap to pick · Tap a pick
  again to drop · Done to stop"; the Pick button reads **Done** while on. After a tap, the hint
  bar shows "Picked: <name>" with two buttons, **Parent** and **Child**, that move the latest pick
  up or down the tree. Each is disabled when there is no parent or child. The
  keyboard hints show only where a keyboard is likely (fine pointer).
- Page badges and chip numbers use the same style: `--pl-color-accent` fill with
  `--pl-color-fg-on-accent` text (6.73:1 dark, 4.59:1 light).
- Each pick adds a numbered chip to a **picks row above the composer**: `1 Button · Hero.tsx:42`.
  The operator refers to picks by number in the message ("1 shorter, 2 match 1's color").
- Each chip shows, on hover or focus: screenshot thumbnail, the matching token or component if
  one exists (`Button · primary`, `--pl-color-accent`), and the source line.
- **No known source line:** the chip still adds, with a warning dot and the text
  "Source unknown. Engineer will search for it." Nothing opens in Code.
- **Approximate line:** the file changed after the pick (an agent edit or a save), so the line may
  have moved. The chip reads `Hero.tsx:~9` in the info tone (not warning: the source is known, only
  the position is stale). Clicking it opens Code near that line with a 3-line highlight and an info
  `Alert`: "Approximate: Hero.tsx changed since you picked this." Engineer re-reads the file before
  editing. A fresh pick of the same element clears it.
- Removing a pick moves focus to the next chip's ✕ (or the previous one, or the message box when
  none are left); Clear all moves focus to the message box. Focus never drops to the page.
- Picks clear when the message sends. Delete or Backspace on a focused chip removes it; each chip
  also has a visible ✕. The shortcut is in `aria-keyshortcuts` and a description, not the name.
- Chip names say what activating does: "Pick 1, Button, Hero.tsx line 9. Opens in Code." A chip
  with no source line has nothing to open, so it is not a button: only its ✕ is interactive.
- The picks row is `PromptInput`'s attachment row, not a second chip tray (see §5). Send is
  disabled until the draft has text or at least one pick.

### 4.6 The turn result (chat)
A turn that changed files ends with one result block: before/after of the picked element (side by
side, or a toggle at 360px), the files changed (each opens in Diff), and **Undo**.
For an area pick (§4.10) both pictures crop to that area, at the same page position and size.
Older turns show **Undo to here**, which asks first (`ConfirmDialog`) because it also undoes
later turns. An undone turn shows an `undone` `Badge`, body text in `--pl-color-fg-muted` at full
opacity and a dashed border, with **Redo** at full strength until the next message. (No opacity
fade: it failed contrast on the active Redo.)

### 4.6a Undo incomplete
A turn can also run commands (`pnpm add clsx`, a codegen script). Undo restores only the file
changes it recorded; changes a command made are not recorded. When a turn ran a command, the
result block says so before Undo is pressed ("This turn also ran `pnpm add clsx`. Undo won't
cover what that command changed."). After Undo, a warning `Alert` (`role="status"`) says what it did and
did not do: "Undid 2 files. Not undone: changes made by `pnpm add clsx`, which weren't recorded.
Check Diff for anything left." Actions: **Open in Diff** and **Ask Engineer to revert it**.
The turn is marked `partly undone`, never `undone`. In that state Diff drops the undone file edits
and shows only what the command left (for example `package.json`, `pnpm-lock.yaml`), each with a
warning `Badge` "pnpm add clsx · not undone".

### 4.7 Undo blocked
If a file the turn changed has changed again since (a save, an unsaved draft, a formatter or any
other writer), Undo does not run. The backend often can't tell who made the change, so the copy
never names one: "Can't undo: Hero.tsx changed after this turn."
"Undo would overwrite that later change. Nothing was changed." with **Open in Diff** and
**Undo the other files** (only when some files are unchanged). Nothing is overwritten silently.
The `Alert` appears when Undo is pressed (`role="alert"`); if the history loads already in this
state it uses `role="status"` so it doesn't interrupt. Title, text and actions stack in one
column. The Diff label reads `changed after turn 4` unless the writer is known.

### 4.8 Variations
When the agent shows a set, a row appears above the composer (where picks sit):
`‹ 3 of 6 · Tighter hierarchy ›  Use this  ×`. ‹ › and ← → flip (the arrow handler sits on the
row and is listed in `aria-keyshortcuts`); the name is live text, not a button. The Preview
scrolls the element into view. **Compare** opens the versions as a grid of frames in Preview
(full width only): each cell is an `ImageThumb` screenshot labelled "3 · Bigger call to action";
selected uses an accent border, focus the standard ring, so the two never look the same.
**Use this** sends a normal message (keep this one, remove the others) with its own Undo; it is
hidden on "Original". The row wraps so Send never leaves the column.

### 4.10 Area pick

For "this part of the page" when no single element fits. Pick's visual language, no new component.

**Gesture.** With Pick on, press and drag on the Preview to draw a rectangle; release makes ONE
numbered pick for that area. A movement under 4 CSS pixels (console space) is a click and picks
an element as today. While dragging, the rectangle is the hover style (accent dash on a
`--pl-color-bg` ring) with a live size tag (`Area · 320×180`); after release it is the picked
style (solid accent outline) with its numbered badge at the top-left, like an element pick.
Esc during a drag cancels it and leaves picks unchanged. Clicking an area's badge drops that pick.
The rectangle is stored in page coordinates, so it scrolls with the page; it is clamped to the
visible page. Drawing is suspended while the text editor is open. A drag never starts text
editing, and a double-click is still text edit (§4.9).

**What the pick carries.** A picture of the area taken at release; the smallest element that
contains the whole area, with its source line when known; and the main elements inside it, capped
at 8 (largest first, then "+3 more"). All of it is page content, marked untrusted like every pick.

**Chip.** Reads like the others: `2 Area · Hero.tsx:12` (the line is the containing element's),
`2 Area · source unknown`, or `2 Area · Hero.tsx:~12` when approximate. Activating it opens Code
at that line, as for elements. Its hover or focus detail shows the area picture and "Inside Hero
section: Heading, Paragraph, Button +2". Screen readers hear "Pick 2, area inside Hero section,
Hero.tsx line 12. Opens in Code." In sent messages it appears as the chip showed it (§4.5).

**Touch.** A drag on touch scrolls, so the touch hint bar adds a choice, **Element · Area**
(the existing segmented control). In Area, one finger draws and two fingers scroll; the hint reads
"Drag to mark an area · Tap its number to drop · Done to stop". The choice stays until changed
or Pick ends. Parent, Child and Edit text are disabled for an area pick; draw again to change it.
All controls keep 44px targets.

**Keyboard.** No separate gesture: Up (parent) already selects a containing element, which covers
the same need. The keyboard hint does not mention areas.

**Announcements.** Release: "Pick 2, area inside Hero section." Cancel: "Area cancelled."
Drop: "Pick 2 dropped."

**Acceptance.** A drag under 4px picks an element; a drag makes one pick and one badge; Esc
mid-drag adds nothing; badge click drops; chip, detail and sent-message text as above; cropped
before/after; touch Area mode draws while two fingers scroll; plain HTML folder areas read
"source unknown". At 360px, about 700px and full width, light and dark.

## 5. Design-system mapping

| Need | Use | Status |
|---|---|---|
| File · Diff · Preview switch | `Tabs variant="segmented" ariaLabel="Workspace view"` — a mode group with `aria-pressed`, not a tablist | exists |
| Open files | `TabBar` (`@protolabsai/ui/navigation`) | exists |
| Explorer at 700px / 360px | `Drawer` or `Popover` (`@protolabsai/ui/overlays`) | exists |
| Message box + picks row | `PromptInput` attachments (`@protolabsai/ui/ai`) | exists, needs number/tone (gap 3) |
| Thumbnails, Compare cells, before/after images | `ImageThumb`, `ThumbnailStrip` (`@protolabsai/ui/data`) | exists |
| Status dots | `StatusDot` | exists |
| File links in a turn | `Button` (ghost, sm) | exists |
| Bar buttons, Pick toggle | `Button` `size="sm"`, `variant="ghost"`/`"primary"`, `icon`, `aria-pressed` | exists |
| Device size | `DropdownSelect` (`@protolabsai/ui/forms`) or `Menu` | exists |
| Not started / no file | `Empty` (`@protolabsai/ui/primitives`) | exists |
| Loading | `Spinner`, `Skeleton` (`@protolabsai/ui/data`) | exists |
| Server failed, undo blocked | `Alert` (`@protolabsai/ui/data`), `Banner` for page-level | exists |
| Pick chips | `Chip` (`onClick` renders `button.pl-chip`) with mono meta | exists, needs a number slot (gap 3) |
| Shortcuts | `Kbd`, `Tooltip` | exists |
| Who-changed label | `Badge` | exists |
| Undo-to-here confirm | `ConfirmDialog` (`@protolabsai/ui/overlays`) | exists |

### Real gaps (proposals, not built)
1. **Element-pick overlay** — outline, name tag, numbered badges over a page. Nothing like it.
2. **Device frame** — a framed, scaled viewport with a size label. Build on `InlineFrameCard`,
   which already has frame chrome and a loading state; only scaling and the size label are new.
3. **Numbered attachment** — extend `PromptAttachment` with `number`, `meta` and `tone` (or let
   `PromptInput` render `Chip` with a `number` slot). The number uses the page-badge style. Three
   source states: exact, approximate (info) and unknown (warning).
4. **Before/after layout** — the images are `ImageThumb`; only the side-by-side / toggle layout
   is new.
5. **Stepper row** (‹ n of m · name ›) for variations. Compose from `Button` + text for v1; promote
   to the DS only if a second surface needs it.
6. **Resizable split inside a pane** — lift `AppShell`'s keyboard-resizable column handle
   (app-shell.tsx) rather than design a new one.
7. **Inline markers inside the message text** (Gui's style). `PromptInput` is a textarea, so v1
   uses its attachment chips and numbers in plain text. Inline atoms would need a rich-text composer.
8. **Text-safe success and error colours** — only `status-warning-fg` exists. Diff `+`/`−` signs
   use `--pl-color-fg-muted` and let the 3px bar carry the colour until `status-success-fg` and
   `status-error-fg` exist. Filed separately as a token gap, not part of this epic.
9. **Touch control size** — `Button`, `Tabs` segmented, `Chip` and `Select` have no 44px touch size.
   The preview overrides them locally under a phone class; the DS should own a `size="touch"` (or a
   coarse-pointer rule) instead.
10. **Focus vs selected colour** — in dark, `--pl-color-focus` and `--pl-color-accent` are both
    #9b87f2, so a focused control and a selected one look alike. The preview uses a `--pl-color-fg`
    focus ring; the DS should settle one ring.

## 6. Accessibility

- Pick mode is a toggle button with `aria-pressed`; mode change is announced in a polite live region
  ("Pick on. Click an element, Esc to stop.").
- Picking works with a pointer, a keyboard (§4.5: Tab in, arrows for parent, child and siblings,
  Enter picks) and touch (Parent / Child buttons). Code lines are selectable from the keyboard
  (§4.1). The picks row is focusable; Delete removes a chip.
- **Touch targets are at least 44×44px on phones** (coarse pointer or 360px layout): Back to
  message, Send, Undo, Redo, Pick/Done, Use this, ‹ ›, the segmented tabs, file links, chip ✕
  and the Parent / Child buttons. Desktop keeps `size="sm"`.
- At 360px, while picking in Workspace, a bar at the bottom shows the waiting picks and a
  primary **Back to message** button. The message box always sits at the bottom of Chat.
- Line numbers use `--pl-color-fg-muted` (not `fg-subtle`, which fails AA at xs size), because
  "Ask about line N" depends on reading them.
- On phones the Pick button changes its name (Pick → Done) and is not a pressed toggle; at wider
  widths it keeps one name and uses `aria-pressed`. Never both at once.
- Dialogs opened from the phone layout get the same 44px targets.
- When an action removes the control you used, focus moves to what replaces it (WCAG 2.4.3):
  Undo → Redo; Redo → Undo; Undo that ran a command → "Open in Diff" in the "Partly undone"
  alert; "Undo the other files" → the result alert; "Undo both" → turn 4's Redo; "Use this" →
  the message box. Focus never drops to the page.
- One focus ring everywhere: the DS ring on buttons and chips. No local `--pl-color-focus` rings.
- Text contrast holds in both themes: no opacity fades on text (undone turns), no status colour
  on small text (diff signs).
- Badges on the page and chip numbers match, and the number is in the chip's accessible name
  ("Pick 1, Button, Hero.tsx line 42").
- Undo results and blocked states use `Alert` with `role="status"` / `role="alert"` as fitting.
- Device-frame scale is in text ("Phone 390 · shown at 62%"), not just visual.
- Focus never moves into the preview page on its own.

## 7. Decisions (approved by Josh, 2026-12-22)

1. **Preview is a third tab in the Code pane:** `File · Diff · Preview`. No new rail tab.
2. **Picks are numbered chips above the existing message box**, not inline markers in the text.
3. **Undo on a file that changed after the turn:** refuse, name the file, and offer to undo the
   other files. Never merge or overwrite.
4. **Variations:** flip one at a time at every width, plus a side-by-side grid at full width only.

The chat is protoAgent's existing chat, extended, not duplicated (see the note at the top).

## 8. Out of scope
iPhone simulator, freeform canvas, voice notes, drawing markup on the page, CSS property editor,
double-click text edit (plan step 5, specified later).

## 9. Build notes for cards

### 9.1 Where each piece lands in protoAgent
- **Picks:** the existing `PromptInput` in `apps/web/src/chat/ChatSessionSlot.tsx` (about line 2204).
  Picks join its `attachments`, next to the files from `useAttachments` (line 412). No new composer.
- **Variations row:** rendered by `ChatSessionSlot` directly above that `PromptInput`, in the same
  place as the picks row.
- **Turn result (before/after, changed files, Undo, Redo, Undo to here):** a block on the
  assistant turn inside the existing message view (`ChatMessageView.tsx`).
- **Preview tab:** the existing Code pane bar in `apps/web/src/codeviewer/` (`CodePane.tsx`).
- The "Existing protoAgent chat" badge in the preview is a label for reviewers. Do not build it.

### 9.2 What the interface needs from the backend
| Data | Used in |
|---|---|
| Dev server: command it will run, state (not started, starting, running, failed), last log lines, URL | §4.3, §4.4 |
| Pick: tag, name, component, size, element screenshot, source file and line, an `approximate` flag, matching token or component | §4.5 |
| Turn: changed files with +/− counts, before/after screenshots, commands it ran | §4.6, §4.6a |
| Per file: whether it changed after the turn (and who, only if known) | §4.2, §4.7 |
| Undo result: files undone, files kept, commands not covered | §4.6a, §4.7 |
| Variation set: count, names, current index, a screenshot per version | §4.8 |

### 9.3 Design-system work that comes first
Gap 3 (a numbered attachment: add `number`, `meta` and `tone` to `PromptAttachment`, which today has
only `id`, `name`, `kind`, `size` and `thumbnail`) and gap 9 (a 44px touch size) are changes to
`@protolabsai/ui` in protoContent. Design System Engineer builds them there. Console cards that use
them wait for the published package that contains the change, not for the merge. Gaps 1, 2, 4, 5 and
6 stay local to the console in v1. Gaps 7, 8 and 10 are outside this epic.

### 9.4 States every card must cover
Each card shows its states at 360px, about 700px and full width, in light and dark. The preview's
State menu has each one: not started (no file), loading, dev server failed, running, picking,
pick with no source line, pick with an approximate line, turn result with Undo, Undo blocked
(then "Undo the other files" → partly undone), Undo incomplete (a command ran), and variations.

### 9.5 Copy
Use these strings as written:
- "Start dev server"; "Pressing Start is your OK to run the project."
- "The dev server stopped" · "Ask Engineer to fix" · "Retry"
- "Tap to pick · Tap a pick again to drop · Done to stop"
- "Source unknown. Engineer will search for it."
- "Approximate: Hero.tsx changed since you picked this."
- "Can't undo: Hero.tsx changed after this turn." · "Undo would overwrite that later change. Nothing was changed." · "Open in Diff" · "Undo the other files"
- "This turn also ran `pnpm add clsx`. Undo won't cover what that command changed."
- "Partly undone" · "Undid 2 files. Not undone: changes made by `pnpm add clsx`, which weren't recorded. Check Diff for anything left." · "Ask Engineer to revert it"
- "Undo turns 3 and 4?" · "This also undoes turn 4, which came after it. Files you saved yourself are not touched." · "Undo both"
- "Back to message" · "Use this" · "3 of 6 · Tighter hierarchy"

File names, turn numbers and commands are sample values; the real ones come from the backend.
