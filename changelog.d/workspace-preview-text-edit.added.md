- **Preview text edit, server half: save one source literal from a picked element, with one undo.**
  Three operator-gated routes under `/api/plugins/agent_browser/preview/text-edit/` (`resolve`,
  `save`, `undo`) let the Preview fix copy without a chat turn. The unit is one DOM text run, so
  `To get started, edit the <code>page.tsx</code> file.` has two editable runs and `<code>` stays
  its own element. The server re-resolves the picked element through the pick resolvers (Vite,
  Next.js client and server components), aligns the element's live text nodes with its JSX
  children, and saves only when the run is exactly one literal; data, variables, translation
  calls, repeated components, ambiguous matches and files outside the project are refused with a
  plain reason; a run that is only spacing, such as `{" "}`, is listed as not editable so Tab skips
  it. Saves are revision-checked through the Code pane's save path, refuse a dirty
  Code-pane draft with 409 naming the file, write typed text as text (JSX entities, or an escaped
  string expression when edge spaces or zero-width characters would be trimmed), and publish `fs.changed` as an operator save. Undo restores only the latest
  edit, and only while the file is unchanged since that save. The browser never sends a path.
