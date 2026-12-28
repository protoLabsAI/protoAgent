- **The agent can tell which model is serving a chat.** Asked "which model are you?" in a chat
  with its own model pick, the agent read the instance default and answered wrongly.
  `show_config(section="model.effective")` now returns the default, this chat's pick and
  effort, the model serving the turn, and the name the provider reported. (#5985)
