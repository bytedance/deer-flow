# Knowledge Suite example

One entry point composes the four internal layers. Keep the original namespace,
resource and credential boundaries; installing the package is not authorization.

- Browser code uses the host request bridge. Do not ship credentials, runtime
  fixture data or direct provider access in browser assets.
- All management still requires the platform and management admissions, the
  host administrator check and the existing resource/tenant/provider policy.
  Keep management explicitly opt-in; never substitute retrieval credentials.
- Chat scope is fail-closed. Do not broaden stale library/file IDs or retry
  writes. Preserve the native rerank diagnostic distinction.
- Use a disposable PostgreSQL database and fixture transport for test writes.
  Run `bash tests/run-isolated.sh /path/to/wheel`, then run the browser module
  suites with `node --test tests/browser/*.test.mjs`.
