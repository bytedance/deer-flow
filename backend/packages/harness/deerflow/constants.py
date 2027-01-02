"""Shared runtime protocol constants."""

DEFAULT_SKILLS_CONTAINER_PATH = "/mnt/skills"

# Framework-owned placeholder the tool-output budget middleware substitutes for
# an elided ``write_file`` payload in the model-bound request (issue #5328), and
# which ``write_file`` refuses to write back out (issue #7319). The model
# occasionally imitates its own elided history and submits the placeholder as
# content, leaving a ~200-byte deliverable; a rejection the model can act on is
# better than a silent empty file. Rendering and rejection both derive from this
# one string so the wording cannot drift out of sync with the guard.
WRITE_ELISION_PLACEHOLDER_TEMPLATE = "[content elided: {chars} chars; this write_file call succeeded and the file was read or modified again afterwards, so the on-disk file is the current version; call read_file on its path to see it]"

# Framework-owned placeholder the read-before-write gate substitutes for the
# payload of a call it just blocked, in the model-bound request only. Same
# imitation hazard as the tool-output placeholder above, and the same consequence
# if the model copies it back: a real deliverable replaced by one line of
# framework text (issue #8832). It lives here rather than beside the middleware
# that renders it because the write tools must reject it too, and importing the
# middleware from the sandbox package would be circular.
READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE = "[payload elided: {chars} chars; this {tool_name} call was blocked by the read-before-write gate and nothing was written]"

# Host-only per-run capability. Keep this dependency-free: the runtime worker
# must not initialize the tool/subagent packages while importing this key.
CONVERSATION_READER_CONTEXT_KEY = "__conversation_reader"
CONVERSATION_TOOL_USE = "deerflow.tools.conversation:read_conversation"
# The Gateway sizes reader pages by this tool's tool-output budget entry.
CONVERSATION_TOOL_NAME = "read_conversation"

# Only these tools' successful presentation paths count as verified delivery in
# worker receipts and Gateway archive downloads. Keep the tuple ordered for
# stable receipt projections.
INTERMEDIATE_ARTIFACTS_KEY = "deerflow_intermediate_artifacts"
DELIVERY_PRESENTATION_TOOL_NAMES = ("present_files", "present_shared_artifact")

# Internal top-level RunnableConfig marker set by Gateway ``build_run_config``:
# whether the caller supplied a valid explicit ``recursion_limit``. The run
# worker pops it before invoking the graph and uses it to decide whether the
# Lead Agent's turn-budget resolution may supply the run budget. Admission
# always overwrites it, so a client copy cannot spoof it.
RECURSION_LIMIT_EXPLICIT_CONFIG_KEY = "__deerflow_recursion_limit_explicit"

# Hidden subdirectory (under a thread's outputs dir) that holds the browser
# tools' per-step screenshots. These are transient live-progress frames, not
# deliverables, so the workspace-changes scanner excludes this directory. Both
# the browser tools (which write here) and the scanner (which ignores it) import
# this single source of truth so the name cannot drift between them.
BROWSER_FRAMES_DIRNAME = ".browser-frames"

# Default subdirectory (under a thread's outputs dir) where the tool-output
# budget middleware persists oversized tool outputs. These are process
# feedback the model reads back via ``read_file`` (the budget preview carries
# the reference), not deliverables, so the workspace-changes scanner excludes
# this directory and run delivery verification never counts it as a produced
# artifact. Both the budget middleware's default ``storage_subdir`` and the
# scanner import this single source of truth so the name cannot drift between
# them; a custom configured ``storage_subdir`` is threaded through the
# snapshot capture as an extra excluded dir name.
TOOL_RESULTS_DIRNAME = ".tool-results"

# Hidden directory under a thread workspace owned by stdio MCP runtimes. The
# default subprocess temp directory lives at ``.mcp/tmp``; these files are
# process-internal state rather than workspace deliverables, so the
# workspace-changes scanner excludes the whole reserved namespace. MCP launch
# paths and the scanner share this name so writes and filtering cannot drift.
MCP_INTERNAL_DIRNAME = ".mcp"

# Default subprocess temp subdirectory pinned into stdio MCP environments
# (``TMPDIR``/``TMP``/``TEMP``). Both stdio launch paths (persistent sessions
# and background task calls) import this instead of composing the suffix
# themselves. Pinning the process temp dir here (alongside its cwd) makes
# tools that write to ``os.tmpdir()`` / ``tempfile.gettempdir()`` land inside
# the mounted user-data tree, where their output is resolvable by the
# sandbox/artifact API — instead of on an unreachable host temp path.
MCP_TMP_SUBDIR = f"{MCP_INTERNAL_DIRNAME}/tmp"

# Default timeout (seconds) for MCP server bring-up: tool discovery (subprocess
# spawn + initialize + tools/list) and persistent-session initialization. A hung
# stdio server (e.g. npx blocked on a package download or a server that never
# answers initialize) would otherwise block agent construction forever — and on
# the Gateway event loop, the whole process. Per-server override is
# ``mcpServers.<name>.session_init_timeout``; ``None`` disables the timeout.
DEFAULT_MCP_SESSION_INIT_TIMEOUT = 60.0

# Durable MCP task storage/protocol limits. The runtime validators and ORM use
# the same constants so SQLite cannot accept values that PostgreSQL later
# rejects at its VARCHAR boundaries.
MCP_TASK_SERVER_NAME_MAX_LENGTH = 128
MCP_TASK_REMOTE_ID_MAX_LENGTH = 255
MCP_TASK_NAME_MAX_LENGTH = 255
MCP_TASK_RESULT_ARTIFACT_MAX_BYTES = 65_536
MCP_TASK_POLL_AFTER_MAX_SECONDS = 86_400

# Persisted run-event envelope limits. Runtime definitions and the ORM both
# import these from this dependency-free module so lower layers never need to
# initialize deerflow.runtime just to validate storage constraints.
RUN_EVENT_TYPE_MAX_LENGTH = 32
RUN_EVENT_CATEGORY_MAX_LENGTH = 16
# ``run_events.seq`` maps to a 32-bit INTEGER on PostgreSQL, so larger cursor
# or reference values fail at the driver instead of returning an empty page.
# Widen this together with the column if the sequence ever becomes BIGINT.
MAX_EVENT_SEQ = 2**31 - 1

# Workspace changes are produced below the runtime layer, so their persisted
# event identity also lives here rather than in the runtime event catalog.
WORKSPACE_CHANGES_EVENT_TYPE = "workspace_changes"
WORKSPACE_CHANGES_EVENT_CATEGORY = "workspace"

# Run-event store backend names. The core builds the built-ins itself; any
# other name matching the pattern is an extension-provided store. Config
# validation, the registry and the store factory share these so they cannot
# drift.
BUILTIN_RUN_EVENT_BACKENDS = ("memory", "db", "jsonl")
RUN_EVENTS_BACKEND_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"

# Memory backend short names. Built-ins live under deerflow/agents/memory/backends/;
# any other name matching MEMORY_BACKEND_NAME_PATTERN may be registered by a loaded extension.
BUILTIN_MEMORY_BACKENDS = ("deermem", "honcho", "mem0", "noop", "openviking")
MEMORY_BACKEND_NAME_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
