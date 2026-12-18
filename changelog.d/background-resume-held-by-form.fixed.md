- **A delegate's reply no longer turns up after the next message you send.**
  When a background delegate finished while a form or question was open in that chat,
  the server's delivery turn was held like a message you had typed. The reply was never
  delivered, so it surfaced inside your next message's turn, after what you wrote, and the
  agent was told a reply was "attached" when it wasn't. Now that delivery waits for the form
  instead: as soon as you answer or dismiss it, the delegate's reply arrives as its own turn.
