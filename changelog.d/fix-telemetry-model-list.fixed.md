- **Turns that end before the model answers are recorded again when an agent has a fallback model list.**
  With more than one model set, a stopped or failed turn could be missing from usage, and the blank
  "Test connection" check sent the whole list as one model name. Both now use the first model.
