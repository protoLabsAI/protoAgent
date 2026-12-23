- **The desktop console can sign in on first launch against a token-protected server.**
  The webview can now read the server’s 401 and request the shell’s token instead of
  getting stuck on “Starting protoAgent…”. Refs #6048.
