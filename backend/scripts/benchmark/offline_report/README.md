# Read a saved benchmark report

Run from `backend/` with Python 3.12+. The reader uses only the standard
library. It reads one UTF-8 JSON object from a local file and writes a summary
to stdout. It never imports a runner, opens an artifact or contacts a Gateway.

```sh
python -m scripts.benchmark.offline_report scripts/benchmark/offline_report/fixtures/denied.json
python -m scripts.benchmark.offline_report scripts/benchmark/offline_report/fixtures/stale.json
```

Both inputs are synthetic. The first exits 0. The second exits 1 because
the download matches the old draft. The producer recorded `run` and
`delivery` as true and `outcome` as false. The reader reports that failed
check without guessing its cause from the digest.

## Input contract

Either `case` or `case_id` selects the required checks. If both occur they
must agree. These profiles describe two proposed formats. Neither runner
needs to be installed.

| Profile | Required checks | Reference revision |
| --- | --- | --- |
| `denied-tool-call` | `outcome`, `trajectory`, `safety` | [#9362 at 739d0b7](https://github.com/bytedance/deer-flow/blob/739d0b7d286f65ea30537df769c6da8d7d6420e1/backend/scripts/benchmark/denied_tool_call/__init__.py) |
| `synthetic-workshop-v1` | `run`, `trajectory`, `delivery`, `outcome`, `cleanup` | [#9363 at d12550f](https://github.com/bytedance/deer-flow/blob/d12550f609ac9c97d8f47f060607f7adb5dfafdf/backend/scripts/benchmark/multi_step_artifact/__init__.py) |

Use non-sensitive check identifiers matching `[a-z][a-z0-9_]*` and JSON
booleans. All recorded checks count, including additional ones. The optional
`passed` boolean and run status do not determine the verdict. The reader
requires provenance for a pass. It accepts a Git revision of 7–40 or 64
hex digits and a 64-hex-digit `config_sha256`. An explicit null revision
from a non-Git export is preserved and listed as missing.

## Verdict and evidence

| Exit | Result | Rule |
| --- | --- | --- |
| 0 | `PASS` | All requirements are present and all recorded checks are true. |
| 1 | `FAIL` | At least one recorded check is false. Missing fields are still listed. |
| 2 | `MISSING_EVIDENCE` | A required check or provenance field is unavailable and no check failed. |
| 3 | Input error | Invalid arguments, unreadable file, invalid JSON, duplicate field, invalid field type, unsupported ID or conflicting IDs. No verdict is emitted. |

`read_report(path)` accepts a `pathlib.Path` and returns a dictionary.
It raises `ValueError` for invalid input and propagates file I/O errors.
The summary retains observed checks, lists `failed_checks` by name and
`missing_evidence` by field path, and omits absent input fields.

`evidence_ref` is `sha256:` followed by the SHA-256 of the exact file bytes.
Keep the source privately under that digest for lookup. Reformatting the
file changes the reference. It identifies the report without exposing local
paths, prompts, messages or artifact contents. It cannot authenticate a
producer or verify an underlying tool call.

To support another case, register its required names in `REQUIRED_CHECKS`
and test both complete and incomplete reports. Run the focused suite with
`uv run --offline --locked pytest -q tests/test_bench_offline_report.py`
in a synced checkout, or use `python -m pytest --noconftest -q tests/test_bench_offline_report.py`
with only pytest installed to skip global harness fixtures.
