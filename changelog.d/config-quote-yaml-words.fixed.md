- **A setting saved as "off", "on", "yes" or "no" is read back as that word.**
  Settings wrote the word without quotes and protoAgent read it back as true or false. A plugin
  that didn't recognise the result could fall back to its default: choosing **off** for the
  terminal plugin's **Agent access** left the agent able to run commands. Times and dates typed
  into text settings are kept as text too. If you set a plugin option to **off** before this
  release, choose it again and save.
