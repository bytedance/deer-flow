# Skills & Tools

The chat Steps panel also accepts saved tool-call lists and argument objects
encoded as complete JSON strings. Each valid named call remains one step, and
its ID links it to the corresponding result. Malformed JSON lists, non-list
values, and entries without a valid tool name are hidden from Steps. An ID
on a hidden call still counts when checking whether a result or shared
artifact receipt is ambiguous. Only an absent call list or a list that decodes
to an empty array allows assistant text to end a turn or replace an artifact.
This keeps intermediate text with its tool result on reconnect and prevents
Branch and Edit from appearing on an interrupted step. If a named call's
arguments are missing or cannot be read as a JSON object, its step uses the
normal fallback label and empty arguments while retaining the result. This
compatibility handling is for display; it does not repair or execute calls.

**Runtime tool approvals.** HITL approval is **disabled by default**. When it is
disabled, tool calls can execute without runtime human review, and the Gateway
logs a warning at startup. Enable `hitl_approval.enabled` to offer Ask and Auto
independently of reasoning mode. Operators can also enable Full access in
`hitl_approval.allowed_modes`. Ask presents the complete operation before
execution. Auto makes a separate, tool-free review call using
an existing model profile and requests human approval when risk or authorization
is uncertain. Full skips individual reviews within the operator's policy.
Mandatory guardrails and account permissions apply in every mode.

Approval cards support allow, reject, edited arguments, and exact-operation chat
grants that can be revoked from Tool permissions. Root approvals survive restart
through checkpoints. A delegated call waits in its original execution; stopping
its run, timing out, or restarting the worker invalidates that child approval.
Unattended runs cannot wait for a human. The feature is disabled by default.
Missing, empty or duplicate tool-call IDs are rejected before execution so an
unanswerable approval cannot block the chat.
See [HITL Tool Approval](../../backend/docs/CONFIGURATION.md#hitl-tool-approval) for
configuration and safety semantics.
Optional desktop automation (`computer_use`) relies on HITL approval (`always_ask_tools`) for session consent and host driver installation; see [Computer Use](computer-use.md).

When a sandbox provider rejects a tool call because capacity is unavailable,
the tool tells the agent how long to wait before retrying. If capacity remains
unavailable, the result asks the agent to tell the user to try again later.

Agents can call the read-only `inspect_run_status` tool to inspect visible run
token usage, message and tool-call counts, an approximate context-window fill,
and whether a summary or unfinished to-dos exist. It returns counts only, not
conversation or to-do text. Token counts depend on provider usage metadata;
compaction can remove earlier messages, and context fill is unavailable when
the model has no configured `context_window` or its latest response reports no
input usage. It is also unavailable after a subagent dispatch because subagent
usage may be attributed to that response. The result identifies whether a
current-run boundary is known.

Open **Capability Center** from the workspace sidebar to manage **Plugins**
(MCP servers and Lark/Feishu integration) and **Skills**. Both catalogs support
search; skill cards show concise descriptions with full descriptions in a detail
view. Built-in and user-created/imported skills are listed separately. The
Community tab supports importing `.skill` archives into My skills.
General preferences remain in Settings.

Failed skill requests retain their HTTP error status and a readable fallback
when the server returns an unusable error body.

The **ppt-generation** skill accepts UTF-8 presentation plans with or without a
byte order mark (BOM). It applies photo EXIF orientation before fitting and
embedding slide images, so rotated or mirrored photos retain their displayed
orientation.

The **ppt-generation** skill preserves transparent slide images when composing a presentation, including grayscale and palette PNG transparency.

The **data-analysis** skill reads legacy Excel 97–2003 (`.xls`) workbooks with
optional `pandas` and `xlrd` packages. It preserves literal text such as `NA`
and leading-zero identifiers while importing cell values into DuckDB. See the
[data-analysis setup instructions](../../skills/public/data-analysis/SKILL.md)
for the additional dependencies. Legacy `.xls` and CSV input do not require
DuckDB extensions and can be analyzed offline with an empty extension cache.
CSV paths passed to `--files` select individual files. For example, quote
`'orders[1].csv'` in the shell to import that file even beside `orders1.csv`.
A missing input, unsupported file format, or CSV import failure stops the
analysis without exporting partial results or caching that import. Older cache
entries are rebuilt on demand.
CSV input must be UTF-8, with or without a BOM. A CSV in another encoding, such
as GBK from Excel on Chinese Windows, stops with a message that asks you to
convert it, for example by saving it as "CSV UTF-8" in Excel.
The `.xlsx` reader continues to use the spatial extension. Legacy workbooks that
cannot be opened are reported and skipped while other input files continue;
analysis fails if no tables can be loaded.
If the reader skips an unreadable workbook or a failed sheet, `query` and
`summary` can still use the readable tables. The next run retries the import.
Because a recovered sheet can change which table a SQL name refers to,
`inspect` stops before listing tables. If a query fails or a summary cannot
find its table during a partial import, the error directs you to run
`inspect` again after fixing the input or with only the readable files.

The data-analysis console displays carriage returns and line feeds as `\r`
and `\n` in table and column names, sample rows (`inspect`), query results
(`query`), and top values (`summary`). Literal `\r` and `\n` text looks the same.
Export to CSV or JSON to preserve the original line breaks.

When stdout uses a limited encoding, such as a Windows code page in a pipe,
the CLI escapes only characters it cannot print (for example, `茶` as `\u8336`).
Exported files keep the original Unicode text.

If a SQL query fails, the CLI reports the error on stderr and exits with
status 1. Any existing file at `--output-file` keeps its previous contents.

Administrators can see **Could not load** warnings in Capability Center > Skills
when their own custom skill's `SKILL.md` contains invalid YAML. Warnings show the
package-relative file and, when available, its line and column, with a quoting
hint for unquoted colon values. Fix the file on disk and select **Reload skills**
to refresh the list and invalidate skill prompt caches for subsequent runs;
active runs retain their existing snapshot. This covers caller-owned custom
skills only, excluding legacy/global, public, integration, and external linked
packages. These warnings cover YAML syntax errors only: missing frontmatter,
non-mapping metadata, missing/invalid name or description, invalid allowed-tools
or required-secrets declarations, non-UTF-8 files, and file-read failures
(including permission denied) are not reported. A missing warning does not
establish that a package is valid or readable. The scope note remains visible
even when there are no YAML warnings; check Gateway logs for other load failures.
Parsing remains strict and invalid skills stay unavailable to agents.

## Request a file in Web chat

If an agent needs a missing file, it can call `ask_clarification` with a
`file` field. For example, an order-processing skill can ask for its input
after the user has already started a conversation.

```json
{
  "question": "Please upload the orders JSON file.",
  "clarification_type": "missing_info",
  "fields": [
    {
      "name": "orders",
      "label": "Orders JSON",
      "type": "file",
      "required": true,
      "accept": [".json"]
    }
  ]
}
```

Choose or drop one file per field. Wait for the card to show **Uploaded**,
then select **Submit**. You can cancel an upload in progress or choose a
replacement. Removing an attachment from the card leaves any completed
upload in the thread. Uploading alone never resumes the agent.

The Gateway accepts UTF-8 JSON, CSV, Markdown and plain text, PDF, PNG,
JPEG, DOCX and XLSX. Use `accept` to narrow that list. Both `json` and
`.json` work. An invalid filter turns only that field into a text field.
The thread's upload limits apply across the submitted fields. The agent receives ordinary
thread attachments and their stored filenames, so it can distinguish
`orders_1.json` from an earlier `orders.json`.

Regular Web chat supports file requests when you have thread write access.
Managed workers and messaging channels ask for a description instead.
If the required files exceed `uploads.max_files` (10 by default), the form
also asks for text. You can ask the agent to request files in smaller groups.

If the worker fails to start, you can retry the open card or replace the
upload first. Once processing starts, the card accepts only the original
answer. Ask for a fresh card to submit a different file.
After the agent responds, **Regenerate** reuses the original files. If a file
has changed or is no longer available, ask for a new card and upload it again.

## Read-only knowledge sources

Three retrieval tools can be configured independently in `tools[]`: document
`knowledge_search`, published `knowledge_entries_search` through the
[WeKnora plugin](https://github.com/deer-flow/deerflow-extension-weknora#readme), and
`entity_relations_search` through the optional
[LightRAG plugin](https://github.com/deer-flow/deerflow-extension-lightrag#readme). Remove a tool
entry to disable it. They share scope admission, source validation, budgets and
citation rendering. Wiki queries that return no pages retry up to four individual
keywords within the same authorized base. Unsupported filters fail closed;
multiple providers with different resource namespaces support only all/disabled scope. The new adapters
have offline coverage and [local live validation](https://github.com/deer-flow/deerflow-extension-lightrag/blob/main/VALIDATION.md)
with bge-m3 and GLM-5.3; see that record for coverage limits.

Configure `knowledge_search` with either
`deerflow.community.ragflow.tools:knowledge_search_tool` or
`deerflow.community.lightrag.tools:knowledge_search_tool` in `config.yaml`.
Both support attributable retrieval evidence. Both clients load HTTP client
TLS trust in a worker thread before asynchronous requests, keeping synchronous
certificate loading off the event loop. LightRAG and RAGFlow responses
without complete provider locators use the shared DeerFlow source contract;
complete RAGFlow responses retain their existing citation snapshots and scope
controls. Knowledge citations show the
provider, document title, and retrieved excerpt in chat, including after reload
and when a subagent performed the retrieval. Missing page numbers and public
URLs remain absent; sources without a URL are readable as local evidence.
Inline citations remain readable after Markdown sanitization, and supplied page
numbers use the selected interface language.
Shared knowledge results skip entries that exceed the remaining output budget
and retain later fitting entries in provider order. Retained citations stay
paired with their visible evidence.
Copying a source reference produces a Markdown link that escapes brackets in the
visible title and wraps a URL containing parentheses in angle brackets, so the
copied reference stays a valid link. New providers use the shared
envelope; existing RAGFlow citation histories remain supported.
Expand a completed subtask card to inspect its report's forwarded knowledge
sources, including when reopening a saved conversation.
Shortened mixed-provider task reports remove dangling citation fragments
without flattening retained shared-source links.
Existing web citations and the text-only Python `knowledge_search(query)` APIs
remain supported. No knowledge management service or page is required.
See [the knowledge contract guide](../../backend/docs/KNOWLEDGE.md).

Knowledge scope selection also works with operator-installed read-only Provider
extensions. The shared selector shows only the filters a Provider supports:
knowledge-base selection requires a catalog and dataset filtering; file
selection additionally requires document listing and document filtering.
Unsupported or inaccessible filters fail without expanding the search scope.
Choosing no knowledge search stops retrieval before loading the Provider.
Provider resource IDs are preserved up to 256 Unicode code points; longer IDs
are rejected without truncation.
RAGFlow keeps its existing configuration and citations, and search-only
Providers remain usable without a catalog or management page. See the
[offline Provider example](https://github.com/deer-flow/deerflow-extension-knowledge#readme)
for extension registration and configuration. The installable
[WeKnora read-only extension](https://github.com/deer-flow/deerflow-extension-weknora#readme)
targets WeKnora v0.8.3 and adds knowledge-base/document selection and shared
retrieval citations. Configure explicit user-to-workspace credential bindings,
or opt into shared read-only access for authenticated users without maintaining
a user-ID list. Resource authorization remains with WeKnora. Follow the independent
repository's configuration guide after installing its PyPI package.

The optional [knowledge platform extension](https://github.com/deer-flow/deerflow-extension-knowledge-platform#readme)
adds connection policies, hierarchical spaces, members and explicit resource sharing.
Space-routed management retains existing administrator and Provider grants. It is
disabled by default and includes no management page or global chat retrieval ACL.

The optional [knowledge center extension](https://github.com/deer-flow/deerflow-extension-knowledge-center#readme)
adds an independently enabled workspace page for authorized spaces, file/URL/text
ingestion and document processing snapshots. It consumes the platform and management
APIs; it does not grant permissions or add entry editing, versions, graph browsing,
complete document/task directories or Trace. Retrieval works without it.

The optional [knowledge management extension](https://github.com/deer-flow/deerflow-extension-knowledge-management#readme)
adds administrator-authorized file, URL and manual ingestion, processing status,
reprocessing and cancellation through WeKnora. Parsing, indexing and optional
Wiki/graph generation remain upstream. It is disabled by default, requires
explicit resource/operation grants, and installs no management page. Its
provider-independent API is covered by offline contract tests. Real ingestion,
GLM-5.3/BGE integration, browser citation replay and observed limitations are
recorded in the [acceptance report](https://github.com/deer-flow/deerflow-extension-knowledge-management/blob/main/VALIDATION.md).

Install the knowledge packages needed for your deployment from the DeerFlow
checkout root. For a Knowledge Center deployment with document management:

```bash
make extension-install SOURCE="deerflow-extension-knowledge-management==0.1.0"
make extension-install SOURCE="deerflow-extension-knowledge-platform==0.1.0"
make extension-install SOURCE="deerflow-extension-knowledge-center==0.1.0"
```

Configure connections and grants using each repository's deployment instructions,
then restart Gateway. WeKnora and LightRAG retrieval providers are installed
separately when needed.

Skills are what make DeerFlow do *almost anything*.

A standard Agent Skill is a structured capability module — a Markdown file that defines a workflow, best practices, and references to supporting resources. DeerFlow ships with built-in skills for research, report generation, slide creation, web pages, image and video generation, and more. But the real power is extensibility: add your own skills, replace the built-in ones, or combine them into compound workflows.

**Deep-research evidence mapping.** For substantial research reports with
important numerical, disputed or multi-source claims, or when you need traceable
evidence, ask the built-in deep-research Skill to
map each key claim to the evidence. For example, attach your weekly reports and
ask for exact supporting passages and their locations, contradictory evidence,
and remaining gaps. The optional [claim-to-evidence workflow](../../skills/public/deep-research/references/claim-evidence.md)
separates observations, calculations and inferences. If the supplied documents
suffice, no web search is needed. Ordinary short answers do not need an evidence
table, extra tool calls or an extra review round.

The Skill's optional offline percentage-change helper checks signed changes from
a positive baseline against the supplied values. For example, a decrease from
10 to 8 minutes is -20%, so a claim of -40% returns `mismatch` and -20% returns
`match`. Both input units must match (normalize compatible units first). Missing
inputs, a zero or negative baseline, or incompatible units return `not_checkable`.
A `match` means only that the arithmetic agrees at the reported precision; it is
not proof that the inputs were copied accurately, the source is authentic or the
claim is supported. Malformed command-line arguments also return `not_checkable`
JSON with a diagnostic on stderr and exit code 2. For repository-only prompts
and grading instructions, see the [evaluation walkthrough](../../skills/public/deep-research/evals/acceptance.md).
The runnable CLI examples are in the claim-to-evidence workflow above.

For BytePlus Agent Plan, the [video-generation skill](../../skills/public/video-generation/SKILL.md)
accepts `BYTEPLUS_AGENTPLAN_API_KEY` (auto-selected when neither Gemini nor
MiniMax keys are set, or forced with `VIDEO_GENERATION_PROVIDER=byteplus_agentplan`)
and submits Seedance 2.5 tasks to `https://ark.ap-southeast.bytepluses.com/api/plan/v3/contents/generations/tasks`
(default model `dreamina-seedance-2.5`; override with `BYTEPLUS_AGENTPLAN_VIDEO_MODEL`,
`BYTEPLUS_AGENTPLAN_VIDEO_RESOLUTION`, `BYTEPLUS_AGENTPLAN_VIDEO_DURATION` in
`4..30` or `-1`, and `BYTEPLUS_AGENTPLAN_GENERATE_AUDIO`). All `--reference-images`
are forwarded as `role: "reference_image"` data URLs. Video downloads trust
BytePlus Ark TOS storage endpoints by default (`tos-ap-southeast-1.volces.com`,
`tos-ap-southeast-1.bytepluses.com`, `tos-cn-beijing.volces.com`) and honor
exact extra hostnames listed in `BYTEPLUS_AGENTPLAN_VIDEO_DOWNLOAD_HOSTS`.
Seedance 2.5 video generation requires BytePlus Agent Plan Large, Max, or
Enterprise Shared Package; HTTP 403 tier rejections surface an upgrade hint.

For MiniMax, the [video-generation skill](../../skills/public/video-generation/SKILL.md)
accepts `MINIMAX_VIDEO_RESOLUTION` and `MINIMAX_VIDEO_DURATION` (integer seconds).
Unset overrides use the provider defaults. Invalid duration strings fail before
the script submits a request.

MiniMax submission, status polling, and file lookup each follow up to five
HTTP 307 or 308 redirects within the configured API origin (scheme, hostname,
and effective port). Each redirect preserves the request method and body.

Generated videos download over HTTPS on port 443. The skill checks the
provider's download-host allowlist before the first request and after each
redirect, up to five redirects. Gemini sends its API key only to its API host
and drops it when a download moves to storage. For a MiniMax deployment using
another CDN, set `MINIMAX_VIDEO_DOWNLOAD_HOSTS` in the runtime environment to
the comma-separated, exact DNS names of trusted file hosts. Each entry grants
download access to that entire host. If the custom API endpoint set in
`MINIMAX_API_HOST` also serves video files, include its hostname in
`MINIMAX_VIDEO_DOWNLOAD_HOSTS` as well.

The video-generation skill derives reference-image MIME metadata from `.png`,
`.jpg`, `.jpeg`, `.webp`, and `.gif` filename extensions (case-insensitive). A
submitted reference with a missing or unrecognized extension raises a clear error
before API submission. Filenames must match their contents; image bytes are not
validated or converted, and provider-specific format restrictions still apply.

The [image-generation skill](../../skills/public/image-generation/SKILL.md#output-handling)
decodes Gemini base64 image data before opening the output file,
preserving an existing image when decoding fails. For OpenAI-compatible providers,
the CLI rejects an empty download or empty data URL before creating the output
directory or opening the file. The default MiniMax H3 path does the same. With
`MINIMAX_IMAGE_MODEL=image-01`, the legacy MiniMax `/v1/image_generation` endpoint is
used, and a decode failure can still erase an existing output image. Use a fresh
`--output-file` path to keep the previous image.

The [music-generation skill](../../skills/public/music-generation/SKILL.md#output-handling) preserves existing output when the provider returns malformed, empty or unrecognized audio.
Its optional `is_instrumental` field accepts the JSON booleans `true` and `false`. For other values, the CLI prints the error to stderr and exits with status 1 before sending a request to MiniMax.
If `MINIMAX_API_KEY` is missing, the CLI prints the error to stderr, exits with status 1, and preserves any existing output file.

The bundled skill-creator trigger evaluator drains CLI output through EOF, so a completed subprocess does not turn a recorded skill trigger into a false negative.
The skill-creator optimizer requires unique query text in `--eval-set` so the same prompt cannot appear in both training and held-out scores. Use `--runs-per-query` for repeated trials.

The bundled skill-creator description optimizer reads YAML frontmatter consistently with skill validation, preserving quoted strings and multiline descriptions. Its scripts require PyYAML, as does the skill package validator. Invalid skill metadata is reported on stderr with a nonzero exit status rather than a traceback.

Skills are loaded progressively — only when the task needs them, not all at once. This keeps the context window lean and makes DeerFlow work well even with token-sensitive models.

The bundled video-generation command reports failures on stderr and exits with
status 1, including when the selected provider has no API key. Callers can check
the exit status before presenting an output file. A zero-byte video download
fails before the command opens the output file, preserving any previous video.

The bundled podcast-generation command returns a nonzero exit status and writes
diagnostics to stderr when generation fails. Callers can check the status before
presenting audio; an existing MP3 or generated transcript is not proof of success.

The bundled chart-visualization command does the same for an unknown chart tool,
a spec missing `tool`, or a chart-service HTTP failure. Successful chart URLs,
including spreadsheets (`generate_spreadsheet`), stay on stdout. A mixed batch
still prints URLs for the charts that succeeded, then exits with status 1.
The `tool` field must be a string naming a registered chart tool. The CLI rejects
inherited names like `constructor` and arrays like `["generate_spreadsheet"]`
before making a request.

When deferred skill discovery is enabled, `describe_skill` ranks installed skills by bounded, Unicode-normalized intent-term coverage across names and descriptions. Natural multi-term requests can therefore find a relevant skill without requiring one exact phrase, while exact `select:` and required-name `+prefix` lookups remain available. Ranked searches use up to 256 characters and return up to five results; exact `select:` lists are not truncated and return all requested catalog matches.

A skill directory is a package boundary: once DeerFlow finds its `SKILL.md`, nested `SKILL.md` files under that package (for example evaluation fixtures) remain supporting data and are not registered as runtime skills. This applies to managed integration packs as well as public and custom skills. Namespace directories without their own `SKILL.md` can still group nested skills.

Discovery follows operator-managed directory symlinks, but skips links back to an ancestor directory so a cyclic namespace does not repeatedly rescan the same tree. Independent links to the same external skill tree remain supported.

Skill Markdown and bundled text resources use UTF-8. Skill-creator CLI and review utilities read and write text explicitly as UTF-8 so localized skills behave consistently across operating systems.

For standalone skill creation, `scripts/init_skill.py <skill-name> --path <directory>` creates a new direct child of the chosen directory. Names can be up to 40 characters long and consist of lowercase ASCII letters and digits, optionally grouped with single hyphens (for example, `data-analyzer`). The initializer rejects Windows reserved device names, such as `nul` and `com1`, on every platform before creating files. The creator and packager write progress to stdout and report errors on stderr.

For standalone skill exports, the bundled skill creator's `scripts/package_skill.py` can be run by file path from any directory, or as `python -m scripts.package_skill` from the skill-creator directory. Both entry points validate the skill before writing a `.skill` archive. The packager requires a regular `SKILL.md` file and skips symbolic links to files and directories in the skill. Copy any linked resources the skill needs into its directory before packaging.

Custom-skill writes and security-scan staging preserve submitted line endings
on every platform, so the scanner checks the bytes that will be stored.

The skill-creator benchmark accepts a run only when `grading.json` contains a numeric
`summary.pass_rate` between 0 and 1 inclusive. In both flat and numbered run directories,
the aggregator warns and skips invalid grades. A recorded zero still counts as a score.
If any runs are skipped, the Markdown report lists their counts by configuration
and the JSON report records them in `metadata.skipped_runs_by_configuration`.
Only accepted runs contribute to the reported run counts and scores.

Skill-creator benchmark aggregation uses recorded `timing.json` token counts even
when `grading.json` already contains the run duration. Recorded zero counts are
preserved; output character counts remain a legacy proxy only when token data is missing.
Unreadable, non-UTF-8, malformed, or non-object `timing.json` data emits a warning
and is treated as missing measurements. Its token and duration fields accept finite,
non-negative numbers (including zero); invalid fields emit a warning naming the file
and field and use the existing fallback independently, preserving valid measurements
and other runs.

`SKILL.md` YAML frontmatter must open and close with `---` on its own line (trailing spaces or tabs are allowed). A line such as `---suffix` is not a closing delimiter.

Custom skill history preserves Unicode line separators inside saved content and metadata, keeping those revisions readable for history inspection and rollback. Malformed JSON history records are still rejected. Each record is appended whole under the history file's lock, so concurrent edits from the agent, the skill API or several Gateway workers cannot join two records on one line. History reads take the same lock, so they never see a record that is still being written.

The bundled `github-deep-research` API client also works without `requests`, using
Python's standard-library HTTP client. Its fallback preserves spaces, Unicode, and
reserved characters in search queries and label filters.
File reads accept raw repository-relative paths and preserve spaces, Unicode,
`#`, `?`, and literal percent signs with either HTTP client.
Directory listings ask for the repository's own default branch, so a repository that
uses neither `main` nor `master` reports its current tree instead of a stale branch.
They indicate when GitHub or the local output limit truncates the listing.
The tree view quotes names containing nonprintable characters or backslashes
and escapes them so each entry stays on one line. Use the original path for file reads.
The `issues` command excludes pull requests and follows additional pages to fill
its requested issue limit; the `prs` command remains available for pull requests.

Users can explicitly activate an enabled skill for a single turn by starting the request with `/skill-name`, for example `/data-analysis analyze uploads/foo.csv`. DeerFlow loads that skill's `SKILL.md` as hidden current-turn context while leaving the base prompt limited to skill metadata. Slash activation respects disabled skills, custom-agent skill whitelists, and existing channel commands such as `/new` and `/help`.

Data-analysis Markdown exports escape table delimiters, inline Markdown syntax, and HTML in column names and values so the preview preserves the original text. Actual cell line breaks render as `<br>` so multiline data stays within its table cell.

Data-analysis CSV and Markdown exports and the printed query table write nested LIST, STRUCT and MAP values as JSON text, with dates, times and timestamps as text and BLOBs as hex, instead of Python reprs. Non-finite floats inside those values are written as the strings `"NaN"`, `"Infinity"` and `"-Infinity"`, so every nested cell is valid JSON. Top-level BLOB columns are also written as hex, matching the JSON export (`'ab'::BLOB` is `6162`, not `b'ab'`), and a top-level NaN or infinity cell keeps DuckDB's plain text (`nan`, `inf`). NULL is an empty cell in both exports and `NULL` in the printed table. In Markdown the nested JSON text gets the same escaping as any other cell (for example `[` becomes `&#91;`), so it renders as the literal text.

Data-analysis JSON exports require unique result column names. For joins that
return repeated names such as `id`, use SQL aliases (`AS left_id`, `AS right_id`)
before exporting. Duplicate names cause an error before the output file is opened,
preserving any existing file.
The CLI names the repeated columns in a short stderr error and exits nonzero,
so callers can correct their aliases without reading a traceback.
JSON exports likewise reject non-finite numbers (`NaN` and infinities), including
values nested in lists or structs, before opening the destination. Filter them
or replace them with `NULL` in SQL; the CLI reports an error and preserves any
existing output rather than writing invalid JSON.
DECIMAL results, such as `qty * 1.1` or `CAST(price AS DECIMAL(10,2))`, are
exported as JSON numbers rather than strings when the shortest float text equals
the value. Otherwise an integer that a double holds exactly, such as
`-9223372036854775808`, is exported as a JSON integer. A DECIMAL value with more digits
than a double-precision number holds exactly stops the export before the output
file is opened; cast it to `DOUBLE` to accept rounding or to `VARCHAR` to keep
every digit as text.
JSON exports write DATE, TIME and TIMESTAMP values as ISO 8601 text and BLOB
values as hex text, also inside lists, structs and maps. A MAP key that is a
date, timestamp, decimal, or blob is written as its text form, because JSON
object keys are text. JSON export stops before opening the output file if a MAP
at any depth has UNION, TIMESTAMP_NS or TIMETZ (TIME WITH TIME ZONE) keys.
The DuckDB Python client can silently merge distinct keys, such as a DECIMAL
`1.50` and a DOUBLE `1.5` in a UNION, or the times `12:00+01` and `11:00+00`.
Ordinary finite DATE and TIMESTAMP MAP keys export normally; when one is
`infinity` or `-infinity`, the export stops before opening the output file
because DuckDB maps it to the same Python boundary value as a finite date or
timestamp. Use `map_entries(<column>)` to export key-value pairs as a list, or
CAST the keys to one plain type, such as `VARCHAR`, to keep both entries. Two
keys that would be written as the same JSON text also stop the export. Every
result-producing statement is checked, including RETURNING and the final
statement of multi-statement SQL, and ROW columns without a checked MAP keep
exporting; on DuckDB 1.x non-SELECT results with DATE/TIMESTAMP MAP columns are
rejected before fetching.

The **data-analysis** skill preserves each CSV file or Excel sheet when names collide across inputs. [Prepare its Python environment](../../skills/public/data-analysis/SKILL.md#environment-setup) explicitly with DuckDB and openpyxl; missing packages report setup instructions instead of installing themselves during analysis. Use the SQL names printed by `inspect` (such as `report`, `report_1`) for queries and summaries. Its cache follows ordered input basenames and contents, so renaming or reordering inputs rebuilds their table map instead of silently selecting a different source. Cache publication uses complete immutable generations: import writers close before their database and table map become visible together, so overlapping processes can read the same snapshot. Interrupted private builds are removed and damaged entries rebuild; legacy flat caches rebuild once. Complete generations remain available to active readers, so stop analyses before manually clearing `.data-analysis-cache/`. Automatic cache garbage collection is not provided. Quoted original names also resolve without rewriting query text; apostrophes in upload paths and double quotes in column names are preserved through loading, inspection, queries, and summaries. CSV, JSON, and Markdown exports accept bare filenames such as `report.csv` in the current working directory as well as nested relative and absolute paths.

After an answer loads skills, its toolbar includes **Skills used**. Hover over or click the icon to see the skills and their sources; hovering a skill name underlines it. Select a skill to inspect its `SKILL.md` in the resizable side panel (a drawer on mobile). The view uses snapshots captured during successful configured read-tool loads or explicit slash activation, so later edits or removal of a skill do not rewrite its history. Repeated loads appear once per run, in first-load order. Range reads and bounded snapshots are labeled as partial; older conversations without captured evidence do not show this menu. Copy returns the captured Markdown, including YAML frontmatter. Package-relative links and images remain readable references rather than navigating away from the conversation. Skill loads performed through other tools, such as shell commands, are not inferred from answer text.

By default, a skill's `allowed-tools` frontmatter is compatibility metadata carried for interop with other agent frameworks: DeerFlow parses, validates, exports, and describes it, but it never filters model-visible tool schemas, refuses tool calls, or rewrites tool-search promotions. Merely enabling, advertising, or listing a skill in a custom agent or subagent `skills` allowlist never changes an agent's toolset either. Real tool authority lives in Agent configuration and authorization: assembly-time provider filtering, runtime Guardrail enforcement, guardrail allowlists, and the deferred-promotion catalog own the permission ceiling. Skill visibility and activation remain independently enforced: slash activation honors disabled skills and custom-agent whitelists, and the `skill:activate` authorization decision still gates both explicit slash activation and autonomous `SKILL.md` loads.

A multi-step workflow skill can opt in to enforcement with `tool-policy: strict`:

```yaml
---
name: publish-report
description: Render a report, upload it and publish it after approval
allowed-tools: [read_file, bash, reports_upload, reports_publish]
tool-policy: strict
---
```

When a user explicitly activates this skill with `/publish-report` or the skill picker, the turn is limited to the listed tools. DeerFlow offers the model only those schemas, `tool_search` returns and promotes only listed MCP tools, and any other call is refused before it runs with a structured `skill_policy.tool_not_allowed` error that names the allowed tools. The rules are:

- **The list only narrows.** A listed tool still has to be configured for the agent and pass authorization. List `read_file` if the skill loads supporting files.
- **Three host tools stay available without being listed:** `ask_clarification`, `tool_search` and `write_todos`. They let the workflow ask the user, find a listed MCP tool and complete a plan.
- **The policy lasts for the activated turn.** It covers every model and tool call of the run, including messages that the user sends while the run is active and a run that resumes after a tool approval. The next user message without the slash command gets the full tool set back.
- **Several activated skills combine their strict lists.** Skills without a strict policy add nothing to the result.
- **Only explicit activation applies the policy.** A skill that the model loads by reading `SKILL.md` stays advisory.
- **A listed tool keeps its full power.** Arguments are not inspected, so listing `bash` allows any command, and listing `task` lets a subagent work with its own tools. Leave both out when the workflow must not reach other systems.

`tool-policy` accepts `advisory` (the default) and `strict`. A strict skill needs an `allowed-tools` list of plain tool names. Installation, review and loading reject a strict skill without a list or with a scoped entry such as `Bash(git *)`, because DeerFlow cannot enforce it as written.

When you install `.skill` archives through the Gateway, DeerFlow accepts standard space-separated `allowed-tools`, optional frontmatter metadata, and the Claude-compatible `argument-hint` field instead of rejecting otherwise valid external skills. YAML lists remain supported for `allowed-tools` and preserve exact runtime names. Exact portable spellings such as `WebFetch`, `WebSearch`, `Glob`, `Grep`, and `Read` map to DeerFlow's `web_fetch`, `web_search`, `glob`, `grep`, and `read_file` tools; lowercase or otherwise unknown scalar names remain unchanged so custom and MCP tools keep their exact runtime spelling. Parenthesized entries such as `Bash(tvly *)` are tokenized as one literal entry, including spaces, quoted text, and escaped parentheses; such scoped declarations remain literal compatibility metadata and do not authorize or restrict commands — DeerFlow's Agent configuration and authorization, not tool arguments, decide what may run.

Disabling a skill also removes it from the sandbox filesystem view, so shell commands and structured file tools follow the same enabled state. Local, Docker/AIO, hostPath provisioner, and newly created E2B sandboxes source `/mnt/skills` from enabled-only projections that update when public, custom, legacy, or managed integration skills are toggled, edited, created, deleted, or installed. Structured `read_file` calls (including line ranges and read-before-write checks) use the sandbox provider's mount mapping, so the user identity captured when the sandbox was acquired remains authoritative. Managed integration packages remain shared, while their projected filesystem visibility follows each user's enabled state. Multi-worker Gateways re-read on-disk enable state while rebuilding user projections, so a toggle handled by one worker is honored by another worker's next sandbox acquire. Existing E2B sandboxes retain their creation-time snapshot until they are recreated. PVC-backed provisioner skills keep their configured PVC snapshot/layout for now; dynamic PVC materialization is tracked separately.

Chat-specific skill views used by an Agent's skill allowlist verify copied file
contents before sandbox reuse. Edited instructions, missing or injected files,
and changed links are repaired from the canonical skills on the next acquire;
inode and timestamp drift on shared storage does not force a rebuild. Integrity
checks read the projected files, so larger packages increase acquire-time read I/O.

Skill projection manifest saves preserve the original error or interruption even if temporary-file cleanup or its logging also fails. Manifest files retain their private filesystem permissions.

```
# Paths inside the sandbox container
/mnt/skills/public
├── research/SKILL.md
├── report-generation/SKILL.md
├── slide-creation/SKILL.md
├── web-page/SKILL.md
└── image-generation/SKILL.md

/mnt/skills/custom
└── your-custom-skill/SKILL.md      ← yours

/mnt/skills/integrations
└── lark-cli/lark-doc/SKILL.md      ← managed, read-only
```

The built-in `image-generation` skill supports Gemini, MiniMax,
OpenAI-compatible Images APIs, and BytePlus Agent Plan (Seedream). Select
OpenAI-compatible with `IMAGE_GENERATION_PROVIDER=openai`, then configure
`IMAGE_GENERATION_API_KEY`, `IMAGE_GENERATION_BASE_URL`, and
`IMAGE_GENERATION_MODEL`. For BytePlus Agent Plan, set
`BYTEPLUS_AGENTPLAN_API_KEY` (and optionally `IMAGE_GENERATION_PROVIDER=byteplus_agentplan`,
`BYTEPLUS_AGENTPLAN_IMAGE_MODEL` defaulting to `dola-seedream-5.0-pro`, and
`BYTEPLUS_AGENTPLAN_IMAGE_SIZE`) — the same key also powers `ppt-generation`
slide rendering. If the explicitly selected provider's API key is missing,
the CLI reports the missing key on stderr and exits with status 1.
Run the skill's script in an isolated sandbox such as
Docker/AIO, the Kubernetes provisioner, E2B, or veFaaS, and pass the variables
through `sandbox.environment`. Sandbox commands do not inherit API keys from
the Gateway process.

The local provider applies the skill view through its workspace file tools.
Script-based skills require an isolated sandbox provider on Windows as well.

Managed integrations install shared read-only skill packs without mixing them
into custom skills. The Lark/Feishu CLI integration is available under
`Capability Center → Plugins → Lark / Feishu`; an administrator installs or
upgrades the official `lark-*` pack once under
`{DEER_FLOW_HOME}/integrations/skills/lark-cli`, and every user discovers that
same pack with an independent enabled state. Each user's app configuration and
OAuth data remain isolated under
`{DEER_FLOW_HOME}/users/{user_id}/integrations/lark-cli/{config,data}`. These
secret directories are restricted to `0700`, regular credential files to
`0600`, and symlinks are rejected.
On Windows, waiting for another process's integration file lock retries for up
to 15 minutes; other file-lock errors are reported immediately.

After installation, users can click **Connect Lark** to open a browser
authorization link; no terminal authorization is required. The same UI can
request additional permission domains such as Calendar, Docs, or Drive, or a
specific OAuth scope reported by `lark-cli`. A cheap status refresh only
inspects the local credential tree, so the UI reports **Credentials configured
(not live-verified)** until an explicit browser completion performs live token
verification. The action then remains **Reconnect Lark** so users can replace
or extend authorization. If an agent hits missing Lark authorization during a
conversation, the managed `lark-shared` guidance points the user back to the
same plugin configuration with `/workspace/capabilities?tab=plugins&plugin=lark`.

Browser authorization continues across polling timeouts; repeated polls share
the same attempt, including when Gateway runs multiple workers. Starting a new
flow or changing the app cancels the previous attempt. If DeerFlow cannot
confirm the outcome of a finished attempt, restart authorization for a new link.

Once configured, **Change Lark app** lets a user point their DeerFlow account at
a different Lark/Feishu app without a reinstall — either by pasting an existing
app's App ID / App Secret or by re-registering an app in the browser. Switching
is per-user (it never touches another user's credentials), validates the new
credentials through the official CLI's live tenant-token probe before replacing
the active app, and revokes/removes the previous app's OAuth tokens. A rejected
credential change does not supersede an in-progress setup or authorization flow.
The previous OAuth data is cleared before the CLI stores the replacement app,
so the new file-backed keychain secret remains available during reconnection.
DeerFlow then immediately opens browser authorization for the newly bound app so
the switch ends in a usable connection.

Installing the Lark skill pack resolves the latest official `larksuite/cli`
release from GitHub and downloads that version's skills at install time, so the
Gateway needs outbound internet access for that step (it falls back to a
bottom-line pinned version if the release lookup fails). The settings page shows
the installed version and, when available, the newest published version so an
admin can reinstall to upgrade. Air-gapped deployments can pre-stage the archive
and point `DEER_FLOW_LARK_CLI_SKILLS_ARCHIVE` at the local file.

For online installs, the Gateway checks the archive against the selected CLI's
`lark-cli skills list` output. A failed listing or a mismatched pack stops the
install. For offline installs, the administrator supplies the trusted archive.
The Gateway reads its top-level `lark-*` skills without contacting GitHub.
Both paths require `lark-shared`, validate each skill's name and declared
`metadata.requires.skills` dependencies, and save the inventory in the
installation manifest. Settings uses this inventory for the expected count
and checks the installed files and each user's enabled state separately.

Integrity does not depend on a pinned archive byte hash (GitHub does not guarantee stable
source-archive bytes); instead the download is restricted to the official GitHub
host, every archive member passes structural safety guards, and a content hash
of the effective installed skill tree (including DeerFlow's injected shared
guidance) is recorded so content changes are auditable across reinstalls.

The Gateway serializes installs across workers. It stages the managed CLI,
skill pack and any required local AIO runtime before publishing the skill
manifest last. If preparation fails, the old installation stays in place.
If publication fails, the installer rolls back earlier changes. Separate
renames do not protect against a process or machine crash. An offline skill
archive leaves the Gateway CLI under operator control.

When `sandbox.use` selects the local AIO provider, the same install also downloads the
official Linux amd64 and arm64 CLI release archives, verifies their published
SHA-256 checksums, safely extracts one executable per architecture, and mounts
the resulting runtime read-only at `/mnt/integrations/lark-cli/runtime`. An
architecture-selecting launcher in that mount makes `lark-cli` available in the
sandbox `PATH`. Air-gapped AIO deployments can pre-stage a symlink-free runtime
tree containing `bin/lark-cli` plus both `linux-{amd64,arm64}/lark-cli` files and
set `DEER_FLOW_LARK_CLI_SANDBOX_RUNTIME_DIR` to that directory. The source
can be read-only. On POSIX the Gateway temporarily grants owner write access
to its managed directories during the update and restores their permissions
after success or rollback. The source tree and the sandbox's read-only
mount remain unchanged.

Local AIO sandboxes that already mount the runtime can use an upgraded or
downgraded CLI without restarting. The installer keeps the mounted directory
in place and replaces each executable atomically. A running CLI process can
finish on its original binary. The files switch individually, so concurrent
commands can see different versions during an upgrade.

If the first install fails during publication, the installer can leave an
empty mount point. The runtime reports that it is unavailable until a retry
succeeds. Sandboxes that mounted the directory during the failed install
pick up the CLI on retry.

If an older Gateway version left a sandbox with an empty mount after a
successful upgrade, wait for active tasks to finish and restart that Docker
container. Recreate sandboxes that started before the runtime directory
existed so they can mount it.

> **Sandbox trust boundary:** the browser never receives the Lark app secret, but
> agent conversations run `lark-cli` inside the sandbox, so the per-user
> credential directories are mounted into it: `config` (holding the long-lived
> `appSecret`) is mounted **read-only**, its otherwise empty `config/locks`
> subdirectory is over-mounted writable for `lark-cli` coordination files, and
> `data` (refreshable OAuth tokens) is writable. The credential-bearing config
> and data mounts remain *readable* by any process the agent runs there, so code
> reached via prompt injection in a tool result could read them. Treat the
> sandbox as inside the Lark credential trust boundary until the sidecar
> credential-broker follow-up removes these mounts from sandbox execution.

For remote/Kubernetes deployments (the provisioner backend), the sandbox
`lark-cli` runtime can instead be supplied by an optional init container that
copies the binaries into a shared `emptyDir` — no install-time GitHub download and
no hostPath/PVC runtime mount. Publish the image under
[`docker/lark-cli-init`](../../docker/lark-cli-init/README.md) and set
`LARK_CLI_INIT_IMAGE` on the provisioner (with the Helm chart,
`provisioner.larkCliInitImage` / `provisioner.larkCliBrokerImage`); it stays off
(legacy behavior) when unset. The Lark integration status
(`GET /api/integrations/lark/status`) reports `sandbox_runtime_mode`,
`sandbox_runtime_probed`, and `sandbox_runtime_ready`.
`sandbox_runtime_probed` marks whether runtime readiness was actually
evaluated; responses from older backends may omit the flag, in which case the
Settings mutation cache keeps the last probed runtime fields instead of
overwriting them with an unevaluated fallback — so the Settings UI shows
whether `lark-cli` will actually be present in the sandbox at chat time, rather
than a green status hiding a later `command not found`.

The optional [Lark CLI broker image](../../docker/lark-cli-broker/README.md) bundles
its required Python helper modules, so the sidecar runs without a separate
DeerFlow harness installation.

In Lark broker mode, AIO's fresh Bash runs close inherited pipe stdin. Persistent
terminal commands keep their input; the shim ignores terminal stdin. Explicit
pipelines, heredocs, and file redirections still supply input normally, and the
shim forwards that input only after EOF. A stdin idle timeout aborts without
executing the command, and broker execution logs omit argument values. See the
[broker image guide](../../docker/lark-cli-broker/README.md) for timeout settings and
image rebuild requirements.

If a trusted operator manages the configured skills directory through an external mount such as MinIO, NFS, or CSI, an administrator can call `POST /api/skills/reload` after changing files. This invalidates skill prompt caches in the handling Gateway process, waits up to the bounded refresh timeout, and then advances a durable reset marker (`.extensions_config.json.skills-cache-reset.json`) in the writable config directory. Every Gateway worker or Pod mounting that directory notices the marker within about a second of its next prompt build and rescans the latest files, so one call reaches every replica sharing the volume; the response reports `scope: shared_config`, or `scope: process` when no extensions config path is available. Running tasks are unchanged. Skill installs, edits, deletions, rollbacks and enable/disable toggles made through the API publish the same marker, so a change made on one replica takes effect on the others without a restart. A loader-level filesystem failure returns a generic server error and preserves the last successfully loaded process cache rather than publishing an empty catalog. Replicas with independent filesystems are not covered. Direct mount writes bypass the validation, SkillScan, and history applied by DeerFlow's install/edit APIs, so only operator-controlled systems should have write access.

After a successful `DeerFlowClient.install_skill()`, the embedded client rebuilds
its agent on the next turn and publishes a reset for the installing user when
an extensions config is available. Other processes sharing the config and skill
files pick up the reset on a subsequent catalog lookup. Existing graphs in
other clients keep their current tools until rebuilt. If local cache invalidation
or publication fails, the client logs a warning and returns the successful
install result. If local invalidation fails but publication succeeds, the
installing process retries invalidation when it next observes the reset.

Agent assembly already in progress may use the catalog snapshot its scan read.
After a Gateway applies a user-scoped cache reset, either locally or after
polling the shared marker, subsequent assemblies for that user use a fresh scan
or its cached result. Earlier scans cannot refill that user's catalog cache.

Skill installs and agent-managed skill edits run through **SkillScan**, a native deterministic safety scanner before the LLM-based skill scanner. Phase 1 runs offline with no Semgrep/OpenGrep dependency, blocks high-confidence `CRITICAL` findings such as private keys or shell execution, and passes warning findings to the LLM scanner for contextual review. Code files (anything under `scripts/`, a script suffix such as `.py`, `.sh`, or `.js`, or an extensionless file starting with `#!`) that are not NUL-free UTF-8 text raise a warning and are still analyzed over a lossy decode, so a single stray byte cannot hide them from `CRITICAL` checks. The moderation adapter normalizes both plain-text model responses and LangChain Responses API text blocks before parsing the required JSON decision. Python instance-client exfiltration checks follow a minimal same-scope evidence chain: a simple name bound to a known client constructor, optional name-to-name aliases, and an actual outbound method or context-manager use supported by that constructor. Constructor roots must be proven imports; bare canonical-looking names are not inferred as modules. Nested scopes do not inherit client handles and inherit only constructor import aliases that are never rebound in the enclosing scope. Comprehensions, walrus-bearing statements, annotations, complex binding targets, unsupported operations, and ambiguous branch flows produce no finding from this signal; skipped constructs conservatively invalidate every name they may bind so stale client state cannot create a finding. A deterministic work budget or recursion limit reached by this best-effort analysis does not discard findings already collected for the file. Set `skill_scan.enabled: false` in `config.yaml` to disable only the deterministic analyzers; safe archive extraction and the LLM scanner still run.

Windows scripts (`.bat`, `.cmd`, `.ps1`, `.psm1`, `.js`, `.jse`, `.vbs`, `.vbe`, `.wsf`), HTML applications (`.hta`), and scriptlets (`.sct`) count as code even outside `scripts/`, regardless of filename case. They receive both SkillScan analysis and the installer's executable-code policy.

SkillScan also inspects text for Python and shell code when the file has an unfamiliar name or no shebang.
Shell terminology in a reference document can go to the model for contextual review. A critical shell finding in inferred code needs command evidence.
For inferred Python, the sensitive-read and network rule requires evidence of a file read and an outbound network operation. Configuration values can contain a path and a help URL without triggering this rule.
For text over 131,072 characters without a Python filename or shebang, it reports a Python analysis limit and continues the other checks.
During archive installation, NUL-free UTF-8 files outside the usual script and prompt paths go to the configured review model and require an explicit `allow`.
The installer rejects additional files containing recognized credentials or sensitive configuration before sending their contents to the model.
Before the first model call, the installer checks that each additional text file is at most 128 KiB and that the package contains at most 32 of these files totaling at most 1 MiB. Exceeding any limit stops installation.
These model-review safeguards also apply when `skill_scan.enabled` is false.

SkillScan warns about remote downloads piped into common shells, including `env` launchers, sudo, interpreter paths, and shell line continuations. It distinguishes environment dumps from `env` commands, including assignments and GNU split-string escapes. Shell parsing and split expansion are bounded; reaching a limit preserves critical findings already detected. Pipes to non-shell tools such as `jq` and `tee` do not trigger this warning.

SkillScan treats HTTP/HTTPS scheme spellings and HTTP hostnames case-insensitively and recognizes bracketed IPv6
loopback (`[::1]`) hosts as local. Raw brackets in the URL's userinfo make it count as outbound for
exfiltration checks. External IPv6 endpoints still trigger network findings,
and cloud-metadata hostname detection is case-insensitive.

SkillScan recognizes unquoted integer model-usage counters such as `total_tokens` and `input_tokens` in skill examples as measurements. Benchmark token statistics and signed deltas are also recognized; credential fields and other string values remain subject to secret detection.

For Python credential mappings, SkillScan checks literal values while treating ordinary dictionary keys as labels. A mapping such as `tokens = {"access_token": os.getenv("ACCESS_TOKEN")}` does not report a hardcoded credential. Keys matching a recognized cloud or API token format are still checked as embedded credentials.

SkillScan blocks embedded legacy and modern `sk-` API tokens, including OpenAI project, service-account, and admin keys and Anthropic keys, even in Bearer headers without a secret assignment. Token bodies may contain `-` and `_`; finding evidence is fully redacted. Placeholder examples do not suppress detection of later credentials in the same file. Scheduled-task notification summaries also redact these key formats before sending them to external IM platforms.

DeerFlow also ships with **skill-reviewer**, a public skill for read-only skill quality review. It uses the built-in `review_skill_package` tool to inspect installed skills, local packages, archives, or pasted `SKILL.md` content without activating the target skill, binding its secrets, executing its scripts, or installing it. The tool returns a compact, tag-neutralized JSON payload to the model context and keeps the full raw review payload in the tool artifact for programmatic consumers. The deterministic review core reuses DeerFlow parsing and SkillScan facts, emits versioned JSON contracts under `contracts/skill_review/`, and can be run from the backend CLI:

```bash
cd backend
uv run python -m deerflow.skills.review.cli ../skills/public/data-analysis --format text --fail-on error --fail-on-incomplete
```

Invalid YAML dates or timestamps in frontmatter produce a `structure.invalid-frontmatter` blocker in the review report. Quote a date-like metadata value if it is intended as literal text.

Public-skill CI waivers are exact, expiring exceptions in `.github/skill-review-waivers.v1.json`. Because only the trusted base manifest can suppress a finding, a file-changing pull request can be preauthorized safely by first merging a manifest-only change that lists the reviewed future full-file SHA-256 in `preapproved_file_sha256s`; the file change can then land in a later pull request.

Tools follow the same philosophy. DeerFlow comes with a core toolset — web search, web fetch, rendered web capture, file operations, bash execution — and supports custom tools via MCP servers and Python functions. The bundled DDG, Brave, Tavily, SearXNG, Serper, and You.com search providers accept an optional `time_range` of `day`, `week`, `month`, or `year`; omitting it preserves existing search behavior. For DDG recency searches, DeerFlow excludes DDGS backends that ignore time limits. Swap anything. Add anything.

For DDG web search and DDG image search, `max_results` in `config.yaml` can be a positive integer or an environment-variable reference such as `max_results: $DDG_MAX_RESULTS` with `DDG_MAX_RESULTS=5`. The configured value takes precedence over the tool call's `max_results` argument. Invalid values (for example, `abc`, an empty string, or `3.5`), zero, and negative counts produce a warning and fall back to the default of 5 results. DDG, Brave, and Serper image search share one result-URL screen that omits non-HTTP(S), localhost, cloud-metadata hostnames, and non-public address literals, including multicast and IPv6 spellings embedding private IPv4 addresses. The screen does not resolve DNS; downloaders must validate the resolved address when connecting. A result with neither a safe full image URL nor a safe thumbnail is omitted.

Image result screening also recognizes Unicode hostname separators (`。`, `．`,
`｡`) as dots, matching IDNA client normalization before classifying local/private
hosts. Accepted result URLs retain their original spelling.

DDG image search reports timeouts, rate limits, and setup failures as search errors with the original query. `No images found` is reserved for a returned empty result set. The SDK's `No results found.` exception remains a search error because it can also hide an unfinished backend request; this conservatively includes SDK exceptions from genuinely empty searches whose completion cannot be confirmed.

Stdio MCP servers can set `cwd` in `extensions_config.json` when their entrypoint
or data files depend on a specific working directory. The setting applies to
both discovery and tool calls; see [MCP configuration](../../backend/docs/MCP_SERVER.md#stdio-working-directory).
Omitted, `null`, or empty values keep the default working directories.

Tavily `web_search` also accepts optional `include_domains` and `exclude_domains`
lists in its `config.yaml` tool entry to control search sources. Non-empty
`include_domains` uses Tavily's `filter` mode to restrict results to those domains.
These are deployment settings; the model still supplies only `query` and optional
`time_range`. Omitted filters preserve the existing SDK request; an explicit
empty list is forwarded and imposes no restriction of that kind. See the
[tool configuration example](../../backend/docs/CONFIGURATION.md#tools).

DDG `web_search` also supports deployment-level `include_domains` and
`exclude_domains`. It post-filters returned URL hosts and subdomains without
rewriting the query with `site:` operators; inclusion only removes rows and can
return zero results. Exclusion wins, there are no refill requests, and
`max_results` remains an upstream count rather than a new local result slice.
With filtering enabled, empty or fully filtered results return a successful
empty envelope; provider failures remain errors. Omitted or empty lists preserve
existing behavior. Model arguments and DDG image search are unchanged. See
[DuckDuckGo source filters](../../backend/docs/CONFIGURATION.md#duckduckgo-source-filters)
for validation and the source-selection security boundary.

For You.com `web_search`, set `include_domains` and `exclude_domains` in
`config.yaml` to filter both web and news results locally. For example, include
`example.com` and exclude `ads.example.com` to keep other subdomains. This works
with or without an API key. See
[You.com source filters](../../backend/docs/CONFIGURATION.md#youcom-source-filters)
for limits and empty results.

For Serply `web_search`, set `include_domains` and `exclude_domains` in
`config.yaml` to filter `search`, `news` and `scholar` results before applying
`max_results`. Each list accepts up to 10 domains. Omit it or use `[]` for
no restriction. Exclusions take priority and cover subdomains. Scholar keeps
matching articles even when it must clear an out-of-scope PDF link. See
[Serply source filters](../../backend/docs/CONFIGURATION.md#serply-source-filters)
for an example and details on empty results.

Serper web and image search can use another Serper-compatible provider through
`SERPER_BASE_URL` and that provider's `SERPER_API_KEY`. Each tool can instead set
its own `base_url` and `api_key` in `config.yaml`; each request reads them from
one configuration snapshot. Use an absolute HTTP(S) base URL with a host,
without `/search`, `/images`, a query string or a fragment. Invalid overrides
return a configuration error before HTTP; blank environment values keep
Serper's default unless a tool overrides them. See
[Serper endpoints](../../backend/docs/CONFIGURATION.md#serper-endpoints) for precedence
and how the provider receives the API key.

Serper `web_search` supports deployment-level `include_domains` and
`exclude_domains` too. It checks returned URL hosts (including subdomains), with
exclusion taking precedence. Filters can return fewer results, including zero;
there are no refill requests. This selects sources, not factual accuracy or a
global URL-access policy. The model arguments and image search are unchanged.
See [Serper configuration](../../backend/docs/CONFIGURATION.md#serper-source-filters)
for validation and query-length limits.

Serper web and image search support opt-in transient recovery with
`max_retries: 1` (default `0`, maximum `3`) in each tool's configuration.
`retry_budget_seconds` bounds retry scheduling, not active synchronous requests.
Budget exhaustion is logged separately while the tool returns the last error.
Extra requests may consume quota or incur cost. See
[Serper retries](../../backend/docs/CONFIGURATION.md#serper-retries).

When using Tavily for `web_fetch`, extracted pages without a title use their URL
as the heading; their content remains available to the agent.
For providers that use the shared Readability extractor, Readability.js is
optional. DeerFlow caches an unavailable Node.js toolchain or failed process
launch and uses the existing Python fallback for later fetches instead of
repeatedly starting a missing toolchain. A non-zero extraction exit falls back
only for that document, because malformed or oversized input can fail while
the toolchain remains healthy. The fallback keeps resolved article links in
the returned Markdown.
When extraction returns a whole document, the fallback parses the source HTML
and uses its body with or without a source URL. Calls without a source URL
retain relative link destinations and do not repeat the document title.
Only explicit document-level wrappers trigger that fallback. An inline SVG
chart's title or a document-tag example in a comment or script leaves the
successfully extracted article intact.
Chat tool-step titles accept leading blank lines and up to three spaces before
a page's first H1 heading. Indented code, including mixed spaces and tabs, is
not used as a title; the tool step falls back to the URL.
Tavily search and fetch each read `api_key` from their own tool entry in
`config.yaml`, falling back to `TAVILY_API_KEY` when omitted. Fetch does not
reuse the search entry's key, so search can use a different provider. If you
previously configured a shared Tavily key only under `web_search`, also set it
under `web_fetch` or use `TAVILY_API_KEY` for both.

For news-focused research, select **Webz.io News Search** in `make setup`, or
replace the `web_search` tool's `use` with
`deerflow.community.webz.tools:web_search_tool` and set `WEBZ_API_KEY`.
An explicit tool `api_key` takes precedence over the environment variable.
An explicit call's `max_results` overrides the configured default; omission
uses configuration or 5 (clamped to 1–100). Invalid configured counts, including
booleans and fractional numbers, fall back to 5. Results include the matching
passage, title, URL, publication date, and source metadata. The chat search step
displays source titles and links, including after reloading a conversation, and
skips malformed source entries without losing valid links. `returned_results`
counts the returned page, not all matching news articles. Malformed entries are
skipped with a warning while valid entries are retained; invalid responses or
pages with no valid entries return an error. Empty result lists remain valid. The tool accepts
language, country, source-domain, sentiment, category, and publication-date
filters. Its `time_range` maps to a UTC lower date bound of 1, 7, 30, or 365
days; an explicit `published_from` overrides that bound. Webz searches recent
news rather than the general web: date filters cannot extend the provider's
[documented 30-day coverage](https://docs.webz.io/docs/webz/news-search-api-response-format).

## Exporting Custom Skills

Administrators can export their own custom skills from **Capability Center → Skills → My skills → View details → Export**. Review the file list and declared environment requirements, then choose **Download .skill**. The archive contains the currently saved skill, including supporting files and empty directories; disabled skills can also be exported. If the skill changes after preview, refresh the file list before downloading. Import the archive on another DeerFlow instance with **Install .skill**; existing-name conflicts and normal installation security checks still apply.

Account settings, conversations and history outside the skill folder are excluded. Files inside the folder are preserved unchanged, including any credentials an author placed there; filename notices are advisory. Configure dependencies and credentials on the destination. Linked folders/files, hard links, unsupported executable binaries, nested `SKILL.md` files and nonportable paths cannot be exported. Export supports hosts with descriptor-relative no-follow filesystem APIs (Linux/macOS); unsupported hosts fail explicitly. Limits: 4096 ZIP entries, 64 MiB per file, 100 MiB total content/archive and 1 MiB frontmatter. YAML aliases and excessively complex declarations are not supported. Ordinary script executable semantics are preserved on POSIX import, without restoring special permissions. See [the export API contract](../../backend/docs/API.md#export-a-custom-skill).

## Claude Code Integration

The `claude-to-deerflow` skill lets you interact with a running DeerFlow instance directly from [Claude Code](https://docs.anthropic.com/en/docs/claude-code). Send research tasks, check status, manage threads — all without leaving the terminal.

**Install the skill**:

```bash
npx skills add https://github.com/bytedance/deer-flow --skill claude-to-deerflow
```

Then make sure DeerFlow is running (default at `http://localhost:2026`) and use the `/claude-to-deerflow` command in Claude Code.

**What you can do**:
- Send messages to DeerFlow and get streaming responses
- Choose execution modes: flash (fast), standard, pro (planning), ultra (sub-agents)
- Check DeerFlow health, list models/skills/agents
- Manage threads and conversation history
- Upload files for analysis

**Environment variables** (optional, for custom endpoints):

```bash
DEERFLOW_URL=http://localhost:2026            # Unified proxy base URL
DEERFLOW_GATEWAY_URL=http://localhost:2026    # Gateway API
DEERFLOW_LANGGRAPH_URL=http://localhost:2026/api/langgraph  # LangGraph API
DEERFLOW_TOKEN=dfp_...                        # Personal access token, needed when authentication is on
export DEERFLOW_TOKEN
```

Export these variables before starting Claude Code or running the skill's scripts; a plain
shell assignment is not passed on to them.

See [`skills/public/claude-to-deerflow/SKILL.md`](../../skills/public/claude-to-deerflow/SKILL.md) for the full API reference.

## Script workflows (optional extension)

From the DeerFlow checkout root, install the published package, then apply the
operator configuration and restart Gateway.

```bash
make extension-install SOURCE="deerflow-extension-workflows==0.4.0"
```

The [script workflows extension](https://github.com/deer-flow/deerflow-extension-workflows#readme)
adds inspectable JavaScript orchestration through full AgentRuns, background launch,
bounded parallel execution, progress, retained results and cancellation. It is
disabled by default and requires a POSIX Gateway and operator-authorized Agent
references. Versioned definitions, retained step outputs, live-process pause/resume
and authenticated human checkpoints support staged inspection reports. Confirmation
binds the exact retained output or captured file version (SHA-256); preview and
downstream reads use the same immutable bytes. Each child retains host-generated
assembly evidence for its resolved instructions, model, tools and Skills.
Cancelling a recoverable workflow continues child cleanup even if the requesting browser disconnects.
After a Gateway restart, sign in and select **Recover workflow** to recover a compatible run using retained results and exact-version approvals. Uncertain child admissions require reconciliation; they are never automatically retried. Recovery requires unchanged runtime/configuration and durable Gateway storage. The optional PostgreSQL mode supports cross-Gateway controls and session-authorized takeover after lease expiry, with fenced child admission and shared limits; see the extension deployment contract. Expired cancellations can be taken over for cleanup even at workflow admission limits. Definitive pre-admission permission/configuration rejection releases child capacity; uncertain admissions retain their reservations. SQLite remains single-Gateway. The [deployed acceptance and delivery boundary](https://github.com/deer-flow/deerflow-extension-workflows/blob/main/README.md#deployed-acceptance-and-delivery-boundary) documents real two-Gateway fault tests, session-authorized takeover, and the still-open reconciliation API/UI. There is no hard monetary budget. Workflow deadlines and child-observation timeouts are
reported separately from uncertain admission. Accepted launches retain their request
identity across inspection refresh failures, with a separate inspection retry action. A runnable example, installation steps
and QuickJS source-build prerequisites for other Python/CPU combinations are included.

## InfoQuest HTTP timeouts

InfoQuest reader, web search, and image search use a 30-second HTTP connect/read
inactivity timeout. The crawl `timeout` and `navigation_timeout` settings remain
separate server-side options; they do not control the local HTTP timeout.
