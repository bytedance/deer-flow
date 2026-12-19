# Environments

[All guides](../../README.md) · [简体中文](../cn/environments.md)

An experiment selects one reviewed profile for both arms. A task specifies its `sandbox` and optional capabilities in `requires`. For example, [revenue-sql](../../tasks/revenue-sql/task.yaml) requests `sandbox: docker` and `requires: [python.duckdb, python.openpyxl]`. Plan rejects incompatible sandboxes, unknown capabilities and unmet requirements before preflight.

| Profile | Task sandbox | Runtime |
| --- | --- | --- |
| [local-files-v1](../../environments/local-files-v1/profile.yaml) (default) | `local` | LocalSandboxProvider, file tools, no host Bash tool |
| [data-analysis-v1](../../environments/data-analysis-v1/profile.yaml) | `docker` | Local AIO Docker, 2 CPUs, 4 GiB, files, Bash, Python, DuckDB 1.5.2 and OpenPyXL 3.1.5 |
| [data-analysis-small-v1](../../environments/data-analysis-small-v1/profile.yaml) | `docker` | Same images and capabilities, 1 CPU and 2 GiB |

```yaml
environment:
  profile: data-analysis-v1
```

Every task must match that one profile. An experiment cannot set provider classes, mounts, images or container prefixes. For a local profile, `network: none` means no separate container network. The Gateway process can still contact model services when the run mode permits.

## Run the SQL examples

From `backend/`, complete [setup](quick-start.md) and verify the two Skill revisions used by [#9194](../../experiments/data-dictionary-guidance.yaml). Prepare any missing Git history up front. Execution and grading do not fetch it.

```sh
git cat-file -e '56c5587d97642e2adecab7acf131454703cdf5c1^{commit}'
git cat-file -e '460ff9870b84d72bc22dcb0e7c239617b27a6444^{commit}'
```

The [file-only example](skills.md) checks answers and delivery. Both SQL examples also execute the mounted Skill script. Each experiment fixes resources and changes only the Skill body. Expect two pairs and two passes per arm in each. Timing differences between independent experiments cannot be attributed to Skill wording.

### Prepare images once

Use Docker Engine 28 or later via a local Unix socket. Let Docker Desktop share the temporary directory. Skip this block when the images are available. The following commands can access registries and PyPI.

```sh
env_dir=scripts/benchmark/agent_tasks/environments/data-analysis-v1
proxy=$(awk '$1 == "proxy_image:" {print $2}' "$env_dir/profile.yaml")
docker pull "$proxy"
docker build -t deerflow-bench-data-analysis:v1 "$env_dir"
```

For an offline build, cache the base and proxy images first. Put the Dockerfile, requirements.lock and CPython 3.10 Linux wheels matching the lockfile hashes into a separate temporary build directory. Build there with `docker build --network none` and the same tag. Packages are installed at build time. Trials use the resolved local image IDs.

### Run offline

Verify both images first. Preflight checks versions and capabilities. With dependencies, images and Git objects already present, these commands need no model key.

```sh
env_dir=scripts/benchmark/agent_tasks/environments/data-analysis-v1
proxy=$(awk '$1 == "proxy_image:" {print $2}' "$env_dir/profile.yaml")
docker version --format '{{.Server.Version}}'
docker image inspect --format '{{.Id}}' deerflow-bench-data-analysis:v1 "$proxy"
SQL_ARCHIVE=$(mktemp -d)
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks pipeline data-dictionary-sql --batch smoke --archive "$SQL_ARCHIVE"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks pipeline data-dictionary-sql-small --batch smoke --archive "$SQL_ARCHIVE"
```

Open `$SQL_ARCHIVE/index.md`. Follow stage events to the frozen resource limits, capabilities and versions in each report. Older records show only available fields. Keep partial runs for diagnosis. Append grade and report separately if those stages were skipped. A new execution requires a new design ID.

The [script](../../scripted/revenue-sql.yaml) reads the mounted `SKILL.md`, inspects table structure with `scripts/analyze.py`, reads the dictionary, writes SQL and exports JSON via DuckDB. Its first shell call exclusively creates a temporary directory. Its second call requires that directory and a nonempty inspection record. Verify both files were delivered. Check the query template and both net amounts, 192 and 144 yuan, totaling 336. The [grader](../../tasks/revenue-sql/probe.py) accepts divisors `100`, `100.0` and `100.00`. It compares the template and exported rows without running submitted SQL on the host. Wrong columns, filters or amounts should fail. Tool calls and SQL are scripted. Usage counts are simulated.

Missing Git objects, a missing image or an unavailable daemon can stop Plan. If a trial exists, read `environment.json`. Check `isolation_verified`, `cleanup.status` and `cleanup.recovered`. Failed cleanup or a wrong environment invalidates the comparison. Keep the archive before trying a new design.

## Add a profile

Add a complete `environments/<name>/profile.yaml` for a resource variant. Use [the small profile](../../environments/data-analysis-small-v1/profile.yaml) and [its experiment](../../experiments/data-dictionary-sql-small.yaml) as a starting point. Names match `^[a-z0-9][a-z0-9-]{0,62}$`.

The registry and new plans use `contract: 2`. The provider determines the sandbox. Capabilities are deduplicated and sorted. Offline readers need no registry. Profiles without `contract` retain the version 1 name and capability order checks.

- `local` exposes only `files` and uses `network: none`. `aio-docker` requires at least `files` and `shell`, isolated networking, both images and CPU and memory limits.
- Preinstall dependencies in AIO. Copy the small profile under a new name and adjust these fields as needed. A task asks for the subset it uses. It cannot trigger arbitrary imports.

```yaml
capabilities: [files, shell, python, python.duckdb, python.openpyxl, python.PIL, python.et_xmlfile]
versions: {python.duckdb: "1.5.2", python.openpyxl: "3.1.5", python.et_xmlfile: "2.0.0"}
```

Use a case-sensitive public top-level import name after `python.` and include `python`. Start with an ASCII letter, then use ASCII letters, digits or underscores up to 128 characters total. Exclude Python keywords. Ordinary dependencies need only profile changes. Extend the probe for new kinds of checks.

Preflight runs the image's Python in a temporary container with networking disabled and resource limits applied. A fixed program treats imports and versions as data from the reviewed profile. Imports run initialization code. Trust the image and profile. No runtime package installation or host-side dependency import is needed for preflight or grading.

- Without a version pin, an ordinary module must import. Version pins require Python 3.10+ distribution metadata. For example, `python.PIL` checks Pillow. Absent, ambiguous or unequal versions are refused.
- `python` checks the interpreter version. DuckDB, OpenPyXL and SQLite retain functional query or workbook checks. SQLite uses `sqlite3.sqlite_version`.
- Replay checks both image IDs before probing. On timeout, cleanup uses a dedicated label. Preflight tests basic commands and dependencies. Run a full task with a new image to test AIO startup, tools and mounts.

## Lifecycle and receipts

1. Plan resolves the environment, checks engine and images and probes selected capabilities in one network-disabled container. It freezes the profile and both image IDs. Assembly previews cannot allocate a trial instance. Replay checks the profile and images again. Offline grading needs no Docker.
2. Each trial gets a worker, home, thread and random attempt ID. The ID determines resource names and labels. The parent writes `environment/attempt.json` before launch. The worker writes `intent.json` before creation and `instance.json` after initial verification. These diagnostics omit proxy tokens. Only trusted execution processes should access the Docker socket.
3. The AIO provider owns creation, network, shell, files and normal cleanup. The adapter rejects external discovery and a second creation. It verifies images, main container, proxy, network, mounts and limits before exposing a client. Skills are read-only. The trial has private writable workspace, uploads and outputs. Reacquiring the same instance is allowed.
4. After worker exit the parent verifies daemon, ownership labels and full physical IDs before removing leftovers. Recovered cleanup counts as an infrastructure error. Pending ownership or cleanup stops later trials. If the parent was killed, use its records to identify exact resources. Never delete by generic prefix.
5. Grade uses sealed `environment.json`. It matches execution, task, arm and repetition, required conditions and cleanup. Repeated instance or network IDs exclude affected trials. Older archives without environment fields keep their earlier rules.

Prefer an existing adapter. A new backend implements preflight, worker configuration, binding, verification and cleanup from [the runtime contract](../../runtime/environments/base.py). Register the trusted profile and provider adapter and check actual resource identities. AIO uses internal Harness creation and connection methods. Repeat isolation tests after Harness upgrades.

## Verify Docker isolation

The default benchmark suite requires no Docker. This opt-in regression creates four real trials. It needs the images and Docker access to the pytest temporary directory.

```sh
AGENT_TASKS_TEST_DOCKER=1 PYTHONPATH=. uv run --offline python -m pytest -q tests/test_bench_agent_tasks_run.py::test_data_dictionary_sql_in_isolated_docker
```

---

[Public Skills](skills.md) · [Archives and regrading](archive.md) · [Troubleshooting and privacy](operations.md)
