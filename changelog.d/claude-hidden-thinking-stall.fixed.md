- **Claude 5 models are no longer cut off while they are still thinking.** With no thinking or
  effort setting, these models think without sending anything, so a long think looked like a
  stalled connection and was aborted after `model.request_timeout` (120 seconds by default).
  protoAgent now asks for the thinking summary, which keeps the stream active and shows the
  reasoning in chat. It doesn't change how much Claude thinks or what it costs. (#6017)
