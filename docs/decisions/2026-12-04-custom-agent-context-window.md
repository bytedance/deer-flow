# Custom agent context budgets and turn retention

## Context

Custom agents sharing a model inherit the same global compaction policy. Model
aliases can change a profile's advertised capacity, but cannot represent two
agent policies independently. Compaction owns checkpoint updates and source
retention in core, so an optional extension cannot supply this behavior for
automatic and manual compaction consistently.

## Decision

An agent can set a total context window in its YAML definition and optionally
retain a number of completed user turns. Resolve the window after model
selection, respect the model's known capacity and reserve completion space.
Keep the model profile and global configuration unchanged. Keep the current
user message and complete tool exchanges through the existing compaction path.
Use the same configured retention policy for automatic and manual compaction.

Count the constructed prompt and tool definitions when estimating the available
space. Check the final model request before dispatch so an oversized protected
input fails explicitly. Token counts are estimates; the provider remains
authoritative about its own limits. The policy affects future compaction and
does not rewrite separately retained evidence or previously compacted history.


## Review follow-up

Automatic compaction uses the lead chain's request context renderer to reserve
space for project instructions, the document shelf, client context, and language
preference before choosing the cutoff. The render is in-memory and its messages
stay outside the checkpoint and summary. The final request check still covers
the assembled messages and tools. A live model's cleared completion cap uses
the default reserve. Manual compaction uses configured limits when it has no
live provider.
