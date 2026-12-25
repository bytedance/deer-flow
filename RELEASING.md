# Releasing DeerFlow

DeerFlow releases are **tag-driven**: pushing a `v*` git tag triggers the
publishing workflows. There is no separate release script that bumps versions —
the maintainer bumps the version sources, updates the changelog, commits, and
tags. The helper scripts below keep the version sources in lockstep, and CI
gates the release on them agreeing with the tag.

## Version sources

A release version must appear, identically, in five places:

| File                                   | Field                |
| -------------------------------------- | -------------------- |
| `backend/pyproject.toml`               | `version = "X.Y.Z"`  |
| `backend/packages/harness/pyproject.toml` | `version = "X.Y.Z"` |
| `frontend/package.json`                | `"version": "X.Y.Z"` |
| `deploy/helm/deer-flow/Chart.yaml`     | `version: X.Y.Z`     |
| `deploy/helm/deer-flow/Chart.yaml`     | `appVersion: "X.Y.Z"`|

Plus the git tag `vX.Y.Z` itself, which is the canonical release identifier.

Container images are tagged from the git tag (not from these files), and the
Helm chart version is validated against the tag — so if any source lags the
tag, the release is blocked (see [Version gate](#version-gate)).

The frontend's in-app About page (Settings ▸ About) is a *derived* consumer, not
a fifth source: it reads `frontend/package.json`'s version at build time, so it
tracks the table above automatically with no bump needed. Nightly builds override
it with the chart's nightly string (`<base>-nightly.<YYYYMMDD>-<short_sha>`) via
the `APP_VERSION` build-arg in `nightly.yaml`, so a nightly image's About page
distinguishes it from a release.

## Helper scripts

- `scripts/bump_version.sh <version>` — set all five fields at once, refresh
  `backend/uv.lock`, then self-verify. Tolerates a leading `v` (e.g. `v2.1.0`).
  Needs `uv` on `PATH` (`backend/uv.lock` pins the root package version too, and
  lint CI runs `uv lock --check`); the script fails before editing anything when
  `uv` is missing.
  ```bash
  scripts/bump_version.sh 2.1.0
  ```
- `scripts/verify_versions.sh [version]` — check that all sources agree. With
  no argument it requires mutual equality; with an argument it requires every
  source to equal it. It also runs `uv lock --check` in `backend/`, so it needs
  `uv` on `PATH` too. Exits non-zero on mismatch. Run it locally before tagging
  to catch drift early:
  ```bash
  scripts/verify_versions.sh 2.1.0
  ```

## Release procedure

1. **Bump the version** across all sources (this refreshes
   `backend/uv.lock` too):
   ```bash
   scripts/bump_version.sh 2.1.0
   ```
2. **Update `CHANGELOG.md`**: rename the `## [Unreleased]` section to
   `## [2.1.0] — YYYY-MM-DD` (note the em dash `—`), and add a link reference
   at the bottom of the file:
   ```
   [2.1.0]: https://github.com/bytedance/deer-flow/releases/tag/v2.1.0
   ```
   Start a fresh `## [Unreleased]` section above it for the next cycle.
3. **Commit** the version + changelog changes:
   ```bash
   git add -A
   git commit -m "release: v2.1.0"
   ```
4. **Tag and push**:
   ```bash
   git tag v2.1.0
   git push origin v2.1.0
   ```
   Pushing the tag triggers the publishing workflows (below).

### Release candidates

Release-candidate tags must include the same prerelease suffix in all five
version fields. For example, before tagging `v2.1.0-rc0`, run
`bash scripts/bump_version.sh 2.1.0-rc0` and run
`bash scripts/verify_versions.sh 2.1.0-rc0` from the repository root. Commit
the version and lockfile changes before creating the tag. Python lockfiles
normalize this version to `2.1.0rc0` — `bump_version.sh` leaves the normalizing
to `uv lock` — while the source version fields checked by the release gate
retain `2.1.0-rc0`. Re-running a failed workflow on an unchanged tag does not
pick up a later version-fix commit.

## What CI publishes on a `v*` tag

- `.github/workflows/container.yaml` — builds and pushes `backend`,
  `frontend`, and `provisioner` images to `ghcr.io`, tagged with the release
  version (and `latest` on the default branch).
- `.github/workflows/chart.yaml` — packages the Helm chart and pushes it as an
  OCI artifact to `ghcr.io`. Users install with:
  ```bash
  helm install deer-flow oci://ghcr.io/<owner>/charts/deer-flow --version 2.1.0
  ```

## Nightly builds

`.github/workflows/nightly.yaml` runs on a schedule (and `workflow_dispatch`)
to publish the same three images plus the chart from unreleased `main`. It is
**not** gated by the version check (there is no `v*` tag) and it does **not**
touch the `latest` tag, which stays pinned to the last `v*` release. Every job
is gated on `github.repository == 'bytedance/deer-flow'`, so it only runs on
the upstream repo - a scheduled run or manual dispatch on a fork skips all jobs.

Artifacts (under the running repo's owner, where `<date>` is `YYYYMMDD`):

- Images: `ghcr.io/<owner>/deer-flow-{backend,frontend,provisioner}:nightly`
  (rolling, overwritten each run) and `:nightly-<date>` (pinned to a day, but
  mutable within it - a same-day re-dispatch overwrites it). For a truly
  immutable pin, use `:sha-<short>`.
- Chart: `oci://ghcr.io/<owner>/charts/deer-flow`, version `<base>-nightly.<date>-<sha>`
  (e.g. `2.1.0-nightly.20260710-77a3652`). The short SHA makes each dispatch's
  chart version unique, so a same-day re-dispatch re-publishes cleanly (OCI
  chart versions are immutable and otherwise can't be overwritten). The
  packaged chart defaults `image.registry=ghcr.io/<owner>` and
  `image.tag=nightly`, so installing it pulls the matching nightly images with
  no values overrides:
  ```bash
  helm install deer-flow oci://ghcr.io/<owner>/charts/deer-flow \
    --version 2.1.0-nightly.20260710-77a3652
  ```

The chart version is patched in-workflow only - `Chart.yaml` and `values.yaml`
in the repo are never modified.

## lark-cli sandbox images

The two optional Lark sandbox runtime images — `lark-cli-init` (Pattern A) and
`lark-cli-broker` (Pattern B) — are **not** part of the `v*` release. They track
the upstream `larksuite/cli` version, so they publish independently via
`.github/workflows/lark-cli-images.yaml`:

- Trigger with `workflow_dispatch` (a `lark_cli_version` input, e.g. `v1.0.65`)
  or by pushing a `lark-cli-v*` tag (the version is read from after the prefix).
- Builds multi-arch (`linux/amd64,linux/arm64`) and pushes
  `ghcr.io/<owner>/deer-flow-{lark-cli-init,lark-cli-broker}:<lark-cli-version>`.
- Gated on `github.repository == 'bytedance/deer-flow'`; not tied to the
  `verify-versions` gate (its version is the lark-cli release, not the DeerFlow
  release), and it never touches `latest`.

Both features stay opt-in: the provisioner ignores them until
`LARK_CLI_INIT_IMAGE` / `LARK_CLI_BROKER_IMAGE` point at a published tag.

## Independent `deerflow-sandbox-api` releases

`deerflow-sandbox-api` (`backend/packages/sandbox-api/`) is a standalone,
zero-dependency workspace package with its own SemVer cadence. It is **not**
coupled to DeerFlow's `v*` version sources (`scripts/bump_version.sh` and
`scripts/verify_versions.sh` intentionally do not touch it), and it publishes
independently via `.github/workflows/publish-sandbox-api.yml`:

- **One-time setup:** Configure a PyPI Trusted Publisher for
  `deerflow-sandbox-api` targeting `bytedance/deer-flow`, workflow
  `publish-sandbox-api.yml`, and GitHub environment `pypi-sandbox-api`.
- **Dry run:** Trigger `publish-sandbox-api.yml` via `workflow_dispatch` with
  `publish: false` (default) to verify version consistency, run `uv lock --check`
  and `tests/test_sandbox_api_contract.py`, build the sdist/wheel, and run the
  isolated `--no-deps` smoke test without uploading to PyPI. Manual
  `workflow_dispatch` with `publish: true` is restricted to `refs/heads/main`
  and `refs/tags/sandbox-api-v*` refs.
- **Release:** Bump `version` in `backend/packages/sandbox-api/pyproject.toml`,
  `SANDBOX_API_VERSION` in
  `backend/packages/sandbox-api/deerflow_sandbox_api/constants.py`, and (if
  adopted by the harness) the exact `deerflow-sandbox-api==X.Y.Z` pin in
  `backend/packages/harness/pyproject.toml` plus `backend/uv.lock`. Commit, then
  push a matching `sandbox-api-vX.Y.Z` tag. The `build` job verifies that the
  tag matches both `pyproject.toml` and `SANDBOX_API_VERSION` before the
  `publish` job uploads to PyPI via OIDC.
- **Publish-before-pin ordering:** Always publish `deerflow-sandbox-api` `X.Y.Z`
  to PyPI **before** tagging a DeerFlow `v*` release whose `deerflow-harness`
  exact-pins `deerflow-sandbox-api==X.Y.Z`, so PyPI/downstream installs of
  `deerflow-harness` can resolve the pinned contract wheel.

## Version gate

Both publishing workflows call `.github/workflows/verify-versions.yml` as their
first job. It runs `scripts/verify_versions.sh` against the tag (minus the
`v`). If any of the five version sources doesn't match the tag, or
`backend/uv.lock` is stale, the verify job fails and **all** publish jobs are
skipped — no images, no chart.

The lock records the root package version in uv's PEP 440 form, so the gate
checks it with `uv lock --check` (the job installs the same pinned uv as the
backend image) rather than comparing strings. Without that check, a lock left on
the previous version would pass the gate and then fail the backend image's
`uv sync --locked`, after the chart and the other images had already published.

When it fails, the job annotation names the offending file and suggests the
fix:

```
::error::frontend/package.json is '2.0.0' but expected '2.1.0'.
Tip: run scripts/bump_version.sh 2.1.0 to align all sources.
```

## Pre-releases (RCs)

Pre-release tags like `v2.1.0-rc1` are valid `v*` tags and trigger the same
workflows. The version sources must equal the full pre-release string
(`2.1.0-rc1`) — the gate compares exact strings. Use the same procedure with
the rc version:

```bash
scripts/bump_version.sh 2.1.0-rc1
# update CHANGELOG, commit, tag v2.1.0-rc1, push
```

## Recovering from a failed gate

If the gate failed because a source was forgotten:

1. Run `scripts/bump_version.sh <version>` to align the sources.
2. Amend or add a follow-up commit.
3. Delete and re-create the tag, then push it:
   ```bash
   git tag -d v2.1.0
   git tag v2.1.0
   git push origin :refs/tags/v2.1.0
   git push origin v2.1.0
   ```

Re-pushing the tag re-triggers the workflows. Because the gate blocks **all**
artifacts when it fails, nothing was published under the bad tag, so re-tagging
is safe — no images or chart were pushed to overwrite.

## Post-release

Optionally draft a **GitHub Release** from the tag, pasting the corresponding
`CHANGELOG.md` section as the release notes. The changelog link references
point at these release URLs.

For the 2.1.0 chart release (the first chart release), pre-`charts/` nightly
builds remain at the legacy bare `ghcr.io/<owner>/deer-flow` package. That
package receives no new versions after 2.1.0; delete it or revoke its
visibility once nothing still pulls from it.
