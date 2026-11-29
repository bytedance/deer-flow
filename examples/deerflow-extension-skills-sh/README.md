# skills.sh skill-source extension

This bundled example adds **skills.sh** as an optional provider for DeerFlow's custom skill-source flow. It implements only the public `deerflow-extension-api` 0.2.14 provider contract: credential availability and bounded snapshot retrieval. It contributes no routes, services, middleware, plugins, or host-access requests.

## Install and configure

Install the distribution in the Gateway environment:

```bash
pip install ./examples/deerflow-extension-skills-sh
```

Enable the discovered `skills-sh` extension in the Gateway extension configuration. It is enabled by default after installation; set `enabled: false` to disable registration. Any non-boolean `enabled` value is rejected rather than silently interpreted.

Provide `VERCEL_OIDC_TOKEN` through the deployment environment. The provider trims and rereads this variable for every availability check and fetch, so credential rotation does not require recreating the provider. Do not put the token in extension configuration, source references, or logs.

The host must support `registry.skill_source(...)`. Registration fails clearly on older or otherwise unsupported hosts; disabling the extension makes no registration call.

## Retrieval boundary

The provider requests only these fixed HTTPS endpoints:

- API: `https://skills.sh/api/v1/skills/{owner}/{repo}/{slug}`
- Snapshot link: `https://skills.sh/{owner}/{repo}/{slug}`

Each reference segment is URL-quoted. Requests send bearer authorization, `Accept: application/json`, and `Accept-Encoding: identity`; they disable environment proxy/TLS settings and redirects. Connect timeout is 3 seconds, total timeout is 15 seconds, and streamed JSON is capped at 12 MiB. JSON decoding runs off the event loop.

A successful response is checked for matching `source`, `slug`, and `id`, a string-or-null `hash`, a nonempty file list, and string `files[].path` and `files[].contents`. Contents are returned as UTF-8 bytes in a `SkillSourceSnapshot` together with the upstream hash. No `npx`, shell, archive, or downloaded-code execution occurs.

Upstream failures retain the source API's structured categories: missing credentials, authentication failure, not found, rate limited (including validated `Retry-After`), unavailable, and unusable snapshot. Response bodies and credentials are not exposed in errors.

The **host**, not this adapter, owns source-reference grammar, file count and size limits, path/frontmatter validation, snapshot digests, rate limiting, security scans, archive creation, installation, and publication. Keeping these controls in one place prevents extension-specific policy bypasses.

## Isolated tests

The package tests import only `deerflow-extension-api`, HTTPX, and their test dependencies; they do not import the Gateway or harness. From this directory:

```bash
python -m pip install -e '.[dev]'
pytest
ruff check .
```

The fake HTTP transport covers registration, credential rereads, fixed request options, error mapping, retry metadata, streamed bounds, malformed and forged responses, and successful byte-backed snapshots without network access.
