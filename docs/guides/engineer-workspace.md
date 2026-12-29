# Build and change UI with Engineer

Engineer is the hands-on agent: it writes and changes the code itself, UI included. This
guide covers the workspace it shares with you in the console: the **Code** pane, its live
**Preview** of your app, numbered picks, before/after pictures, variations and **Undo**.
Set up an Engineer agent first with the [fleet guide](/guides/fleet#the-engineer-archetype).

The loop is always the same:

1. **Pick** an element in the running app.
2. **Ask** for a change in the chat, referring to the pick by number.
3. Engineer **changes** the files.
4. You **see** the result in Preview, with a before/after picture on the chat turn.
5. **Undo** the turn if it is wrong.

## Before you start

- Enable `filesystem.code_pane` (see [Code pane settings](/reference/configuration#filesystem))
  and register the project as a writable work folder.
- Enable the **Agent browser** plugin. Preview streams the same browser session the agent
  uses, so Engineer can read and check the page you are looking at.
- The project needs a `dev` script in `package.json` that runs Vite or Next.js, or an
  `index.html` at its root.
- Text editing, area picks and plain HTML folders need protoAgent 0.274.0 or later.

## Start the Preview

Open **Code**, choose the project, then the **Preview** tab (`File · Diff · Preview`). Press
**Start dev server**: the tab shows the exact command first, and pressing Start is your
approval. Or ask Engineer to start the preview. It calls `browser_preview_start`, which
shows you the same command in an approval card and runs it only after you approve.
Engineer never starts a dev server any other way. If you decline, nothing runs.

**A plain HTML folder** has no dev script to run, so the button reads **Serve this folder**.
protoAgent serves the files itself, to this computer only, and reloads the page when one
changes. Hidden files and anything that looks like a secret are never served. Everything else
in this guide works the same, except that picks read "source unknown" and text can't be edited
in the page: there are no components to trace an element back to.

Choose a device size (`desktop`, `laptop`, `tablet`, `phone` or `fit`) from the Preview bar
or ask Engineer to switch. Ask it to stop the preview when you are done; the dev server
stops with it.

## Pick, ask, change, see, undo on a Vite app

Take a Vite + React app with a hero section in `src/Hero.tsx`.

1. **Pick.** Turn on **Pick**, hover the call-to-action button and click it. A numbered
   badge appears on the page and a chip appears above the message box:
   `1 Button · Hero.tsx:42`. Pick the heading too; it becomes pick 2. With the keyboard,
   Tab into the page, move with the arrow keys and press Enter to pick.
2. **Ask.** Write the request using the numbers: "Make 1 shorter and give 2 the same color
   as 1." Each pick reaches Engineer as numbered, fenced context with its file, line,
   computed styles, a screenshot and any matching design-system token or component.
3. **Change.** Engineer opens `src/Hero.tsx` at the picked lines, edits them and puts the
   changed lines beside chat with `show_code`.
4. **See.** Vite hot-reloads the page. Engineer calls `browser_preview_check`, which reloads
   the Preview and compares this turn's before and after screenshots, then tells you what
   changed. The chat turn shows the before/after picture (cropped to the element when the
   message had one pick) and the files it changed. Each file opens in **Diff**. Because
   the check reloads the page (resetting a filled form, an open dialog or a step you
   navigated to), Engineer skips it when the change only shows in such a state or you are
   mid-task, says the change isn't checked yet and tells you what to look at; the turn's
   own before/after picture is taken without a reload.
5. **Undo.** If it is wrong, press **Undo** on the turn. The files go back and the page
   reloads with the old version. **Redo** stays available until your next message.

Picks clear when the message sends. A chip with a warning dot reads "Source unknown":
Engineer searches for the component and tells you which file it matched.

### Pick an area

When no single element fits, drag a rectangle with **Pick** on. It becomes one numbered pick,
such as `2 Area · Hero.tsx:12`. Engineer gets a picture of it, the element around it and the
main elements inside. Press Esc while dragging to cancel. Click the area's number on the page
to drop it.

### Design-system hints

If the [design system plugin](https://github.com/protoLabsAI/design-system-plugin) is on **and**
your project depends on that design system's package, a pick also carries the nearest design
tokens. They are based on the final colors and sizes on the page, so the code may already use
them; Engineer reads the source before changing anything. Other projects get no hints. This
needs protoAgent 0.274.1.

### Approximate picks

If a file changes after you pick (Engineer's edit, your save or a hot reload that shifts
lines), the chip reads `Hero.tsx:~9` and is marked **Approximate**. The element is still
known, but the line may have moved. Engineer re-reads the file before editing. Pick the
element again to get an exact line.

## Fix text yourself

For a typo or a word you'd rather choose yourself, skip the chat. With **Pick** on:

1. **Double-click** the text, or outline its element with the arrow keys and press **F2**. A small editor opens next to it.
2. Type, then press **Enter** to save or **Esc** to cancel.
3. The page updates, and the change shows in **Diff** like any other save of yours. **Undo**
   in the Preview bar takes back the last text edit.

A heading with a link or code inside it has several pieces of text. You edit one at a time:
**Tab** moves to the next until you start typing. After that, save or cancel first.

Some text can't be edited this way, because it isn't written out once in your code: it comes
from data, a variable or a translation, or it's repeated by a list. The editor says which, and **Ask Engineer**
adds the element to your message so you can ask for the change instead.

Your work is never overwritten. If the file changed while you were typing, or has unsaved
changes in **Code**, nothing is saved and your text is kept for you to copy.

## On a phone or tablet

Turn on **Pick** and tap an element. The bar above the page has the rest:

- **Element · Area** switches between tapping elements and drawing a rectangle. In **Area**, one finger draws and two fingers scroll.
- **Parent** and **Child** move the last pick outwards or inwards.
- **Edit text** opens the text editor for that element.
- **Done** stops picking.

## The same loop on a Next.js app

Picks resolve to source lines in both kinds of Next.js component:

- **Client components** (`'use client'`) resolve through the page chunk's source map, the
  same way as Vite.
- **Server components** resolve through the Next.js dev server's stack-frame lookup. They
  are exact on a fresh load. After an edit that shifts lines, a server-component pick is
  more likely to come back approximate; pick again after the reload for an exact line.

A pick on a library component (for example `next/image`) lands on the first component in
your project that renders it. The rest of the loop is unchanged: ask by number, Engineer
edits, Next.js refreshes the page, Engineer checks the after picture, and Undo restores the
files. Preview has been tested on Vite with React 19 and on Next.js with Turbopack. Next.js
with webpack, React 18, monorepos, iframes and portals are not yet verified.

## Variations and Compare

When you ask for options ("show me three takes on this hero"), or the right answer is a
matter of taste, Engineer makes real code versions instead of mock-ups. It builds version
one, saves it with `save_variation`, edits the next version, saves again, up to four.

A row appears above the message box: `‹ 2 of 4 · Tighter hierarchy ›  Use this  ×`.

- Flip between versions with **‹** and **›** (or the arrow keys on the row). Each flip
  writes that version's files, so Preview shows it live.
- **Compare** opens all versions side by side as a grid of screenshots in Preview. It is
  available at full width.
- **Use this** keeps the version on screen and discards the others. It is a normal message
  with its own Undo. Engineer calls `keep_variation` when you choose one in the chat.

With the **Swarms** plugin on, ask for a swarm to build the versions at the same time. They arrive in
the same row. A swarm can also [change files in your project](/guides/swarms#change-an-existing-project)
or build a new one, then open it here in Preview.

## What undo restores

Every turn that changed files ends with **Undo**. Older turns show **Undo to here**, which
asks first because it also undoes the later turns.

Undo restores:

- every file Engineer changed with its file tools, byte for byte, with its permission bits;
- files that a command run inside the project changed, when the command was captured.

Undo cannot restore, and says so:

- **Uncaptured command changes.** Files outside the project, generated or skipped folders
  (`node_modules`, `dist`, build output), and anything a background process or a command
  still running after it returned changed. The turn is marked `partly undone`, and
  **Diff** shows what is left. Engineer tells you after running such a command what undo
  can and cannot put back.
- **Git operations.** Undo never checks out, resets or stashes. A commit or branch switch
  made during the turn stays.
- **Later changes.** If a file changed again after the turn (your save, a formatter, an
  unsaved draft), Undo refuses, names the file and offers to undo the other files. It never
  overwrites your work.
- **Folder permissions.** File permissions are restored, but folder permissions are not
  recorded. When undo, redo or a variation flip recreates a folder that no longer exists,
  the folder gets default permissions (usually `0755`), not the ones it had. See
  [ADR 0112](/adr/0112-console-code-pane#turn-undo).

Undo is refused while Engineer is still working in that chat; wait for the turn to end.
Engineer never edits `.git`, reads or writes `.env` files, keys or credentials, and does not
commit or push unless your latest message asks.

## Engineer and Design System Engineer

Two agents work on UI, with a clear split:

- **Design System Engineer** owns the shared design library: its tokens and components. A
  new token, a component variant or a fix inside the library is its job.
- **Engineer** builds the app with that library. It uses the existing tokens and
  components; picks tell it which ones an element already matches. When a change needs
  something the library lacks, it says so rather than forking the component locally.

Give both agents the [design system plugin](https://github.com/protoLabsAI/design-system-plugin)
and a token or component means the same thing to each. It comes with the Design System Engineer;
add it to Engineer yourself.

## If something goes wrong

| You see | What to do |
|---|---|
| "Preview needs the Browser plugin" | Turn on **Agent Browser** in **Settings → Plugins → Installed** |
| "No dev script or index.html" | Press **Ask Engineer**, or add one yourself. Preview runs Vite and Next.js |
| "The dev server stopped" | Read the last lines of its log on the same screen, then **Ask Engineer to fix** |
| "The browser stopped drawing after the display slept." | Press **Reopen browser**. Preview usually does this by itself; it asks first when other pages are open, because reopening closes them |
| A pick says "Source unknown" | Ask anyway. Engineer searches for the component and tells you which file it found |
| "Can't undo: … changed after this turn" | Choose **Undo the other files**, or look at that file in **Diff** first |

## Related

- [Create and manage a fleet](/guides/fleet#the-engineer-archetype): set up an Engineer
  agent and the Code pane editor.
- [ADR 0112: Console code pane](/adr/0112-console-code-pane): the contract behind Preview,
  picks, undo and variations.
