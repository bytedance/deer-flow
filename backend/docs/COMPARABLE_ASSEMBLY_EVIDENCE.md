# Compare agent assemblies across Gateways

The Gateway records a bounded snapshot of the assembled agent before graph
execution. By default, its `version` uses a random process-local key. Leave all
three variables below unset to keep that behavior and the original run schema.

Replicas with the same dedicated key and public key ID also record
`comparable_assembly`. Its HMAC-SHA256 identifiers let you compare runs across
processes and restarts. They cover the effective model and parameters, base
instructions, tools, skills and ordered middleware policy. Only the identifiers,
comparison metadata and names of missing fields are added to the evidence.
Anyone who can read the records can see equality and changes within that group.
The full evidence record has an 8,000-byte JSON limit. It still exposes the
thread and run IDs, agent and model names, and selected numeric or boolean
model parameters. Keep these public fields free of sensitive data.
The projection substitutes `null` for structured agent or model labels in
both modes. Key-loading and projection errors use fixed messages. Treat the
configuration object itself as secret even though its string representation
omits the key.

## Operator setup

Generate a random key once and distribute it to the Gateways that should
compare runs. For example, on POSIX, create a new private file outside the
workspace and mount it read-only on each replica.

```sh
umask 077
python -c "import secrets; print(secrets.token_hex(32))" > assembly-v1.key
export DEER_FLOW_ASSEMBLY_COMPARISON_KEY_FILE=/run/secrets/assembly-v1.key
export DEER_FLOW_ASSEMBLY_COMPARISON_KEY_ID=production-v1
```

Alternatively, inject the key through `DEER_FLOW_ASSEMBLY_COMPARISON_KEY`
from a secret manager and leave the file variable unset. Use exactly one
source and set the ID. Keep the secret out of requests, run metadata and
API-writable configuration. Generate an independent key for this purpose.
Never reuse the credentials key or JWT secret.

- Use at least 32 random bytes. Hex and standard or URL-safe base64 are
  supported. Explicit prefixes are `hex:`, `base64:`, `b64:` and `raw:` (UTF-8).
  Unprefixed even-length hex takes precedence, then valid base64 of at least
  43 characters, then UTF-8. The loader trims surrounding whitespace. Blank or
  incomplete settings and keys that fail the length or basic randomness checks
  stop Gateway startup.
- The public ID must match `[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}`. Choose an
  independent label that reveals no part of the key. The loader rejects an ID
  sharing 16 consecutive characters with the supplied key text, the decoded
  key's ASCII content or its hex encoding, ignoring case. Comparisons between
  public IDs remain case-sensitive.
- Mount a readable, nonempty UTF-8 regular file of at most 4096 bytes. A BOM,
  trailing newline and Kubernetes Secret symlinks are supported. On POSIX
  remove all world permissions. Use `0400` or `0600` for owner access, or
  `0440` or `0640` for group access with `fsGroup`.

For rotation, deploy a fresh key **and a new ID** together and restart all
replicas. The process caches the validated configuration until the environment
settings change or the cache is reset. Replacing a file at the same path alone
does not refresh it. Rotation leaves historical evidence untouched. Different
IDs are `incomparable`. Reusing an ID for a different secret makes every
component appear to have changed.

Gateway startup and the run worker load keys off the event loop. When calling
`project_assembly_evidence` directly, omit `key_config` to use the cached
operator settings, pass `None` to opt out for that call, or pass a
`ComparableAssemblyKeyConfig` from `load_comparable_assembly_key_config()`.
Other explicit values raise `TypeError`. The loader reads a fresh snapshot.
Run file-backed loads off the event loop.

## Compare two recorded runs

Pass the two complete mappings from `AgentRuns.configuration_evidence` to the
harness helper. Reading the stored digests requires no secret.

```python
from deerflow.runtime.assembly_evidence import compare_assembly_evidence

result = compare_assembly_evidence(left, right)
print(result.status, result.reasons, result.changed_components)
```

The helper compares the nested `comparable_assembly` blocks. Schema 1 uses
`hmac-sha256` and 64-character lowercase hex digests for `overall_id` and
the five components `instructions`, `model`, `policy`, `skills` and `tools`.
The overall ID covers the descriptor fingerprint, component digests and sorted
omissions. The result includes public key IDs and the common schema version
when available. Its `reasons`, `changed_components` and `unchanged_components`
are tuples. Use `result.to_dict()` for JSON with lists in those fields.

- `equivalent` requires complete evidence with matching component and overall IDs.
- `different` reports `component_mismatch` if any component changed, or
  `overall_id_mismatch` if only the overall ID changed.
- `incomparable` covers missing, malformed, incompatible or incomplete records.
  The helper checks for mismatched schema versions, algorithms and key IDs
  first. Matching headers with an unsupported schema or algorithm return
  `unsupported_schema_version` or `unsupported_algorithm` with both component
  lists empty, without interpreting component names or digest formats.

Each `omitted_fields` value must be a list of nonempty strings. The helper
compares the lists as sets, ignoring order and duplicates. Any omissions yield
`incomplete_assembly_evidence`, with `omitted_fields_mismatch` first if the sets
differ. Valid component comparisons remain available for incomplete records.

The host reports the following omissions in `omitted_fields`.

- `effective_model` or `base_prompt_hash` means the corresponding value is missing or blank.
- `skill_catalog_hash` means skills are enabled but the catalog digest is missing.
- `skill_content` means the builder could not read at least one enabled
  skill's `SKILL.md` as UTF-8. The catalog can still have a digest. Two runs
  with the same missing instructions remain incomparable. Empty files and
  files with a UTF-8 BOM count as readable.
- `middleware_policy_declaration` means a middleware failed to declare its
  policy. The builder records an explicit failure flag and distinguishes a
  successful policy containing an `error` option, even when it is the only
  field. Without a builder flag, only a single `error` field containing a
  nonempty string counts as a failure marker. Built-ins such as
  `ClarificationMiddleware` remain comparable through best-effort probing.

Tool schemas are best-effort. If neither schema probe succeeds, the builder
hashes an empty schema. This can happen for built-in tools with injected runtime
arguments, so matching tool digests cannot establish that every schema was read.

This compares recorded assembly only. It cannot authenticate a supplied
record, guarantee identical LLM outputs, pin model aliases, make external MCP
servers deterministic or freeze memory and other external state. Build metadata
and the requested model alias are excluded. With duplicate tool names, the
descriptor fingerprint preserves their relative order. Reordering those tools
can therefore change the overall ID while the tools component stays the same.
Agent Bundles (#6862) are separate.
