- **An agent whose stored Claude sign-in can no longer refresh now uses your Claude Code login instead of the backup model**
  If the Claude sign-in saved in protoAgent stopped refreshing, every request carried the dead
  token. The agent then ran on its backup model until someone noticed: three days on the desktop
  fleet in December. Now it uses the Claude Code login on the machine, logs a warning that says
  to sign in again, and reports the original error only when there is no login to use.
