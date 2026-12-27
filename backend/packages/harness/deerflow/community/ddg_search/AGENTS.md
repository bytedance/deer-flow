# DuckDuckGo search (`deerflow/community/ddg_search/`)

Shared provider rules are in the [community guide](../AGENTS.md).

- **A search that matched nothing differs from a search that never ran.** Keep
  three states distinct: `_search_text` failures return a structured error;
  without domain filters, an empty upstream result returns `No results found`;
  with either domain filter enabled, an empty upstream result or a fully
  filtered result set returns a successful empty envelope. The exact SDK
  "No results found." sentinel becomes an empty list inside `_search_text`;
  rate limits, timeouts, blocked HTML, other SDK errors and a missing `ddgs`
  package remain errors.
- **Keep the exception type and message in the error text.** The tool-result
  classifier reads them. An outage reported as "No results found" tells the model
  to rewrite the query, when the right recovery is a retry or a config fix.
- **Client construction stays inside the same `try`**, so a proxy or setup
  failure returns the same structured error.
- **SDK and client error tests replace `sys.modules["ddgs"]` with a fake SDK**
  whose constructor or `text()` raises.
- **Filter and post-processing tests may replace `_search_text` and
  `get_app_config`**, but must still invoke the real `web_search_tool` and its
  real normalization/output path. Never patch the normalizer or final output.
