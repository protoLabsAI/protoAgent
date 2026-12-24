- **A scheduled job no longer repeats itself, and its messages, when its history is compacted.**
  Compacting a long-running job's thread partway through a run removed the prompt that started
  the run and left notes that listed the next run's steps. The agent could then redo the whole job, posting
  its report each time, until it reached the step limit. The run now keeps its prompt, and its notes cover
  only what is left to do. The stall
  guard also notices a repeating cycle of steps, not just one repeated call: it warns the agent after
  3 rounds, and after 5 it ends a scheduled run that keeps sending the same message.
