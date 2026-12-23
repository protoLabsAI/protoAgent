Real project fixtures for `tests/test_agent_browser_text_edit.py` (Preview text edit).

- `vite-react/` — the Vite React starter's `App.tsx`, plus a variable, a translation call,
  a list from data, a repeated component and two identical literals on one line.
- `next-app/` — a Next.js App Router app: `app/page.tsx` is a server component holding the
  starter heading "To get started, edit the <code>page.tsx</code> file." and the starter's
  `{" "}` spacers; `app/counter.tsx` is a client component.

The tests copy a fixture to a temp dir and never install or run it.
