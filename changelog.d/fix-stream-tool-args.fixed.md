- **Claude can write long files without the turn being stopped as stalled.**
  On a Claude subscription, a long file write looked like two minutes of silence and was cancelled. Its
  progress now streams. If a reply runs out of room partway through a tool call, that call is refused with
  a clear message instead of running on half its input.
