# DeerFlow extensions

Use the [reference extension](deerflow-extension-example/README.md) for backend
contributions and the [conversation bookmarks example](deerflow-extension-bookmarks/README.md)
for full-stack contributions. Both use the public `deerflow-extension-api` contract.

To contribute a new extension, start with an [Extension proposal](https://github.com/bytedance/deer-flow/issues/new?template=extension-proposal.yml).
After discussion, develop the package in an independent repository. See the
[contribution process](../CONTRIBUTING.md#propose-a-new-extension) for hosting and
community support.

## Published extensions

Browse the [Marketplace](https://deer-flow.github.io/deer-flow-registry/) for the
current [Registry](https://github.com/deer-flow/deer-flow-registry) listings.
Only Bookmarks and the reference example remain in this checkout. Run package
tests, including integration and browser tests, in the linked repositories.

Each independent repository documents compatibility, configuration and validation.
Use the version supported by your DeerFlow deployment.

| Repository | PyPI package | What it does |
| --- | --- | --- |
| [agent-teams](https://github.com/deer-flow/deerflow-extension-agent-teams#readme) | [`deerflow-extension-agent-teams`](https://pypi.org/project/deerflow-extension-agent-teams/) | Coordinate independent Custom Agents in teams. |
| [jev-classify](https://github.com/deer-flow/deerflow-extension-jev-classify#readme) | [`deerflow-extension-jev-classify`](https://pypi.org/project/deerflow-extension-jev-classify/) | Classify text lists for agent workflows. |
| [jev-context](https://github.com/deer-flow/deerflow-extension-jev-context#readme) | [`deerflow-extension-jev-context`](https://pypi.org/project/deerflow-extension-jev-context/) | Prune old read-only tool results. |
| [jev-screening](https://github.com/deer-flow/deerflow-extension-jev-screening#readme) | [`deerflow-extension-jev-screening`](https://pypi.org/project/deerflow-extension-jev-screening/) | Flag potentially unsafe instructions in fetched content. |
| [knowledge](https://github.com/deer-flow/deerflow-extension-knowledge#readme) | [`deerflow-extension-knowledge`](https://pypi.org/project/deerflow-extension-knowledge/) | Try a synthetic read-only knowledge provider. |
| [knowledge-center](https://github.com/deer-flow/deerflow-extension-knowledge-center#readme) | [`deerflow-extension-knowledge-center`](https://pypi.org/project/deerflow-extension-knowledge-center/) | Browse authorized knowledge spaces and submit documents. |
| [knowledge-management](https://github.com/deer-flow/deerflow-extension-knowledge-management#readme) | [`deerflow-extension-knowledge-management`](https://pypi.org/project/deerflow-extension-knowledge-management/) | Ingest and manage knowledge documents. |
| [knowledge-platform](https://github.com/deer-flow/deerflow-extension-knowledge-platform#readme) | [`deerflow-extension-knowledge-platform`](https://pypi.org/project/deerflow-extension-knowledge-platform/) | Manage knowledge connections, spaces, policies and sharing. |
| [knowledge-suite](https://github.com/deer-flow/deerflow-extension-knowledge-suite#readme) | [`deerflow-extension-knowledge-suite`](https://pypi.org/project/deerflow-extension-knowledge-suite/) | Combine knowledge extensions in one package. |
| [lightrag](https://github.com/deer-flow/deerflow-extension-lightrag#readme) | [`deerflow-extension-lightrag`](https://pypi.org/project/deerflow-extension-lightrag/) | Retrieve LightRAG documents and entity relations. |
| [office-preview](https://github.com/deer-flow/deerflow-extension-office-preview#readme) | [`deerflow-extension-office-preview`](https://pypi.org/project/deerflow-extension-office-preview/) | Preview Word, Excel and PowerPoint artifacts. |
| [report-sections](https://github.com/deer-flow/deerflow-extension-report-sections#readme) | [`deerflow-extension-report-sections`](https://pypi.org/project/deerflow-extension-report-sections/) | Write and assemble long reports by section. |
| [retrieval](https://github.com/deer-flow/deerflow-extension-retrieval#readme) | [`deerflow-extension-retrieval`](https://pypi.org/project/deerflow-extension-retrieval/) | Try offline scoped retrieval and tool artifacts. |
| [run-postmortem](https://github.com/deer-flow/deerflow-extension-run-postmortem#readme) | [`deerflow-extension-run-postmortem`](https://pypi.org/project/deerflow-extension-run-postmortem/) | Generate reports from completed-run evidence. |
| [skill-evolution](https://github.com/deer-flow/deerflow-extension-skill-evolution#readme) | [`deerflow-extension-skill-evolution`](https://pypi.org/project/deerflow-extension-skill-evolution/) | Evaluate and apply evidence-gated skill changes. |
| [tinyfish](https://github.com/deer-flow/deerflow-extension-tinyfish#readme) | [`deerflow-extension-tinyfish`](https://pypi.org/project/deerflow-extension-tinyfish/) | Search the web and fetch pages with TinyFish. |
| [weknora](https://github.com/deer-flow/deerflow-extension-weknora#readme) | [`deerflow-extension-weknora`](https://pypi.org/project/deerflow-extension-weknora/) | Retrieve from WeKnora with dataset and document scoping. |
| [workflows](https://github.com/deer-flow/deerflow-extension-workflows#readme) | [`deerflow-extension-workflows`](https://pypi.org/project/deerflow-extension-workflows/) | Orchestrate AgentRuns with JavaScript workflows. |
| [workspace-search](https://github.com/deer-flow/deerflow-extension-workspace-search#readme) | [`deerflow-extension-workspace-search`](https://pypi.org/project/deerflow-extension-workspace-search/) | Search visible conversation message text. |

## Install a published extension

From the root of your DeerFlow checkout, use the extension manager with a version
listed on PyPI. For example:

```bash
make extension-install SOURCE="deerflow-extension-report-sections==0.1.1"
make extension-list
```

Follow the independent repository's configuration instructions and restart Gateway.
Rebuild the Gateway image with `make up` when using the production Docker setup.
Use `make extension-upgrade SOURCE="package-name==version"` to install a newer
compatible version. See [extension manager commands](../docs/guide/knowledge-retrieval.md)
for Git and local development sources.

## Describe the extension

Package `deerflow-extension.json` beside the entrypoint's Python module (beside
`__init__.py` for a package). Capability Center renders this public description
without requiring a browser module. Use the full-stack plugin namespace as `id`,
or a unique stable ID for a backend-only extension. A v1 document requires an ID,
at least one locale, and a nonempty **title**, **description** (purpose) and
**usage** list in every supplied locale. `category`, `icon`, `requirements` and
`docs_url` are optional; omit requirements when none apply. Supported `category`
values are `orchestration`, `knowledge`, `workspace`, `governance`, and `examples`
(omitted or unrecognized categories fall back to "Other" in Capability Center),
and `icon` selects a curated icon name from `deerflow.extensions.documentation.ICONS`.
Keep secrets and deployment configuration out
of this file. Names, purposes and instructions are authored by the package;
loaded/enabled state and registered tools come from the host.

```json
{
  "schema_version": 1,
  "id": "company.helper",
  "category": "governance",
  "icon": "wrench",
  "locales": {
    "en-US": {
      "title": "Task statistics",
      "description": "Collect tool-call statistics during tasks.",
      "usage": [
        {"title": "Run a task", "description": "Statistics are collected automatically after activation."}
      ]
    }
  }
}
```

The packaging checker validates this file when present and detects omitted wheel
resources. Older packages without it remain compatible. Invalid optional copy
produces a startup diagnostic while the working extension remains available.
Gateway reads copy at startup only, after successful registration. Disabled and
failed packages are not imported for documentation; a catalog entry alone does
not prove activation. A documented backend extension with actual registrations
appears in discovery even if it supplies no full-stack plugin.

For bundled examples, update their package files and run
`python scripts/sync_extension_documentation.py` from the repository root. The
generated frontend snapshot supplies descriptions before installation; installed
package copy takes precedence. Backend tests check that the snapshot is current.

## Edit, test, check, then install

1. Copy the selected example outside the DeerFlow checkout. Rename its Python
   package, distribution and `deerflow.extensions` entry point. For a full-stack
   plugin, also choose its own namespace and browser module name.
2. Follow the example's README to configure its dependencies and run its tests.
   Keep package behavior tests alongside the extension. For a bundled example
   with a `tests/` directory, CI installs the package with its `dev` extra next
   to this checkout's `deerflow-extension-api`, then runs `pytest`, `ruff check`
   and `ruff format --check`.
3. From the DeerFlow checkout root, prepare the backend environment with
   `make -C backend install`, then check the package:

   ```bash
   uv run --project backend --no-sync python scripts/check_extension.py /absolute/path/to/your-extension
   ```

   To try the checker on an unchanged example:

   ```bash
   uv run --project backend --no-sync python scripts/check_extension.py examples/deerflow-extension-bookmarks
   ```

4. Follow that example's deployment and try-it instructions. Restart Gateway,
   refresh the browser when applicable, and exercise the installed feature.
   Use `make extension-upgrade SOURCE=/absolute/path/to/your-extension` to apply
   later source edits: local installs are snapshots.

## What the checker covers

The script builds a wheel in a temporary directory, checks exactly one extension
entry point and its packaged Python module, parses packaged Python syntax, and
checks that the API dependency range accepts this checkout's contract version.
It validates conventional `ui_manifest.json` resources with the same validator
used by Gateway, including detecting manifests left out of the wheel in flat or
`src/` layouts. A custom manifest filename needs an explicit wheel-relative path:

```bash
uv run --project backend --no-sync python scripts/check_extension.py /absolute/path/to/your-extension --manifest your_package/resources.json
```

The build executes the package's build backend, so check trusted sources. The
checker does not import the extension, call `install()`, install the extension, or
change deployment configuration. Registration/configuration behavior and the
`@extension` version marker are verified when loading the plugin; continue to run
the package tests and the installed feature after packaging checks pass.
