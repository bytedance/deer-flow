#!/usr/bin/env python3
"""Create a redacted DeerFlow support bundle for community troubleshooting."""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import zipfile
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from typing import Any

try:
    from dotenv import main as dotenv_main
except ImportError:  # A harness that dropped the dependency; callers fall back.
    dotenv_main = None

try:
    import yaml
except Exception:  # pragma: no cover - exercised only in broken environments
    yaml = None


SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|access[_-]?key|private[_-]?key|(?<![a-zA-Z])key(?![a-zA-Z])"
    r"|token|secret|password|passwd|pwd|(?<![a-zA-Z])pass(?!port)"
    r"|authorization|cookie|credential|(?<![a-zA-Z])dsn(?![a-zA-Z]))",
    re.IGNORECASE,
)
# Bare-word coverage above mirrors env_policy.py's *KEY*/*SECRET*/*TOKEN*/*PASS*/
# *CREDENTIAL*/*DSN* sandbox-env denylist (backend/packages/harness/deerflow/sandbox/env_policy.py):
# a fixed keyword allowlist misses a secret stored under an unanticipated key name
# inside an open-ended config dict (e.g. guardrails.provider.config, which is an
# arbitrary dict of provider-specific kwargs). The api_key/access_key/private_key/
# password/passwd/pwd forms predate this and stay for their glued-compound coverage
# (e.g. "apikey" with no separator); the new bare key/pass/dsn alternatives are
# boundary-guarded so they match only their own delimited token and not an
# unrelated word that merely starts with the same letters (keywords, keyboard).
# `pass` only excludes a trailing "port" (passport) rather than any trailing
# letter: excluding any trailing letter also missed genuine secret-bearing
# names like passphrase/passcode, which env_policy.py's *PASS* substring match
# does catch -- `compass`/`bypass` stay excluded via the leading-letter
# lookbehind regardless of the lookahead.
#
# Case-insensitive exact key names that carry a bare credential with no
# distinguishing keyword substring, mirroring env_policy.py's no-flag credential
# sources (GH_PAT/GITHUB_PAT/REDIS_AUTH/REDISCLI_AUTH/PGSERVICEFILE). Matched as a
# full key name, not a substring: a bare "pat"/"auth" wildcard would false-positive
# on unrelated fields (author, authenticated, compatible, pattern, ...). Connection
# strings (DATABASE_URL, REDIS_URL, ...) are deliberately not in this set -- their
# embedded credentials are already stripped in place by URL_USERINFO_RE, which
# preserves the host/port/db-name diagnostic value instead of blanking the field.
NO_FLAG_CREDENTIAL_KEY_NAMES = frozenset({"gh_pat", "github_pat", "redis_auth", "rediscli_auth", "pgservicefile"})
ENV_KEY_RE = re.compile(r"(?i)^env$")
VAR_REFERENCE_RE = re.compile(r"^\$\{?[A-Za-z_][A-Za-z0-9_]*\}?$")
ENV_SECRET_RE = re.compile(r"(?im)^([A-Z0-9_]*(?:API[_-]?KEY|TOKEN|SECRET|PASSWORD|PASSWD|AUTHORIZATION|COOKIE|CREDENTIAL)[A-Z0-9_]*\s*=\s*)(.+)$")
YAML_SECRET_RE = re.compile(r"(?im)^(\s*[\w.-]*(?:api[_-]?key|token|secret|password|passwd|authorization|cookie|credential|private[_-]?key)[\w.-]*\s*:\s*)(.+)$")
BEARER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+")
OPENAI_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")
URL_USERINFO_RE = re.compile(r"([a-zA-Z][\w+.-]*://)([^/?#\s@]+)@")
URL_QUERY_SECRET_RE = re.compile(r"(?i)([?&][\w.-]*(?:api[_-]?key|token|secret|password|passwd|authorization|access[_-]?token|credential)[\w.-]*=)([^&\s#]+)")
CLI_INLINE_SECRET_RE = re.compile(r"(?i)(--?[\w.-]*(?:api[_-]?key|token|secret|password|passwd|authorization|cookie|credential)[\w.-]*=)(\S+)")
SECRET_FLAG_RE = re.compile(r"(?i)^--?[\w.-]*(?:api[_-]?key|token|secret|password|passwd|authorization|cookie|credential)[\w.-]*$")
HEADER_KEY_RE = re.compile(r"(?i)header")
POSIX_HOME_RE = re.compile(r"(?<![\w.-])(/Users|/home)/([^/\s:]+)")
WINDOWS_HOME_RE = re.compile(r"(?i)([A-Z]:\\Users\\)([^\\\s:]+)")
# Must stay byte-identical to deerflow.utils.thread_id.THREAD_ID_PATTERN
# (canonical thread ID contract); pinned by a parity test in backend/tests.
# Kept as a local copy because this script must run even in environments
# where the backend venv is broken.
SAFE_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
DOCTOR_STATUS_RE = re.compile(r"Status:\s*(\d+)\s+error\(s\),\s*(\d+)\s+warning\(s\)", re.IGNORECASE)
ATTENTION_SIGNAL_NAMES = {
    "startup_failed",
    "doctor_failed",
    "config_missing",
    "config_error",
    "models_missing",
    "extensions_config_error",
    "node_missing",
    "node_version_too_old",
    "nginx_missing",
    "dirty_worktree",
}


def _redact_yaml_secret_match(match: re.Match[str]) -> str:
    prefix = match.group(1)
    value = match.group(2)
    if "authorization" in prefix.lower() and value.lstrip().lower().startswith("bearer "):
        return prefix + BEARER_RE.sub(r"\1<redacted>", value)
    return prefix + "<redacted>"


def redact_text(text: str) -> str:
    """Redact common secret patterns from free-form text."""
    text = POSIX_HOME_RE.sub(r"\1/<user>", text)
    text = WINDOWS_HOME_RE.sub(r"\1<user>", text)
    text = URL_USERINFO_RE.sub(r"\1<redacted>@", text)
    text = URL_QUERY_SECRET_RE.sub(r"\1<redacted>", text)
    text = CLI_INLINE_SECRET_RE.sub(r"\1<redacted>", text)
    text = ENV_SECRET_RE.sub(r"\1<redacted>", text)
    text = YAML_SECRET_RE.sub(_redact_yaml_secret_match, text)
    text = BEARER_RE.sub(r"\1<redacted>", text)
    return OPENAI_KEY_RE.sub("sk-<redacted>", text)


def _redact_secret_flag_list(items: list[Any]) -> list[Any]:
    """Mask the value that follows a secret-like CLI flag (e.g. ['--api-key', 'X'])."""
    redacted: list[Any] = []
    mask_next = False
    for item in items:
        if mask_next:
            redacted.append("<redacted>" if isinstance(item, str) else redact_data(item))
            mask_next = False
            continue
        if isinstance(item, str) and SECRET_FLAG_RE.fullmatch(item):
            redacted.append(item)
            mask_next = True
            continue
        redacted.append(redact_data(item))
    return redacted


def _redact_env_value(value: Any) -> Any:
    """Mask env values by default; keep only ``$VAR`` / ``${VAR}`` references visible."""
    if isinstance(value, str) and VAR_REFERENCE_RE.fullmatch(value.strip()):
        return value
    if isinstance(value, (dict, list, tuple)):
        return redact_data(value)
    return "<redacted>"


def redact_data(value: Any) -> Any:
    """Recursively redact secret-like mapping keys while preserving structure."""
    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if SECRET_KEY_RE.search(key_str) or key_str.lower() in NO_FLAG_CREDENTIAL_KEY_NAMES:
                redacted[key] = "<redacted>"
            elif ENV_KEY_RE.fullmatch(key_str) and isinstance(item, dict):
                redacted[key] = {k: _redact_env_value(v) for k, v in item.items()}
            elif HEADER_KEY_RE.search(key_str) and isinstance(item, dict):
                redacted[key] = {k: "<redacted>" for k in item}
            else:
                redacted[key] = redact_data(item)
        return redacted
    if isinstance(value, list):
        return _redact_secret_flag_list(value)
    if isinstance(value, tuple):
        return _redact_secret_flag_list(list(value))
    if isinstance(value, str):
        return redact_text(value)
    return value


def _read_yaml(path: Path, error: str | None = None, *, resolution_error: bool = False) -> Any:
    if error is not None:
        return {"present": True, "error": error, "resolution_error": resolution_error}
    if not path.exists():
        return {"present": False}
    if yaml is None:
        return {"present": True, "error": "PyYAML is not available"}
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        return {"present": True, "error": f"{type(exc).__name__}: {exc}"}


def _read_json(path: Path) -> Any:
    if not path.exists():
        return {"present": False}
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        return {"present": True, "error": f"{type(exc).__name__}: {exc}"}


def _run_command(args: list[str], cwd: Path, timeout_s: int = 10, env: dict[str, str] | None = None) -> dict[str, Any]:
    try:
        result = subprocess.run(
            args,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            # Python helpers (doctor, pnpm) must emit the encoding we capture,
            # even when the host or inherited stdio setting is not UTF-8.
            # Escape surrogate characters rather than aborting diagnostics.
            env={**(env if env is not None else os.environ), "PYTHONIOENCODING": "utf-8:backslashreplace"},
            timeout=timeout_s,
            check=False,
        )
        return {
            "ok": result.returncode == 0,
            "returncode": result.returncode,
            "stdout": redact_text((result.stdout or "").strip()),
            "stderr": redact_text((result.stderr or "").strip()),
        }
    except FileNotFoundError:
        return {"ok": False, "error": f"{args[0]} not found"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"{args[0]} timed out after {timeout_s}s"}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _version_command(name: str, args: list[str], cwd: Path) -> dict[str, Any]:
    result = _run_command(args, cwd=cwd, timeout_s=5)
    return {"name": name, **result}


def collect_environment(project_root: Path) -> dict[str, Any]:
    """Collect non-secret environment and toolchain metadata."""
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python": platform.python_version(),
        },
        "commands": [
            _version_command("node", ["node", "--version"], project_root),
            _version_command(
                "pnpm",
                [
                    sys.executable,
                    str(project_root / "scripts" / "pnpm.py"),
                    "--version",
                ],
                project_root / "frontend",
            ),
            _version_command("uv", ["uv", "--version"], project_root),
            _version_command("nginx", ["nginx", "-v"], project_root),
            _version_command("docker", ["docker", "--version"], project_root),
        ],
    }


CONFIG_LOCATION_ENV_VARS = ("DEER_FLOW_CONFIG_PATH", "DEER_FLOW_PROJECT_ROOT")


def _read_dotenv_assignments(env_file: Path, scope: dict[str, str], parse_dotenv: Any) -> list[tuple[str, str]] | None:
    """Return the assignments in one dotenv file, or ``None`` when it is unreadable."""
    try:
        text = env_file.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None
    return parse_dotenv(text, scope)


def _checkout_dotenv_assignments(project_root: Path, environment: dict[str, str], parse_dotenv: Any) -> list[tuple[str, str]] | None:
    """Return the checkout `.env` as the launcher reads it, or ``None``.

    ``environment`` is the process environment captured before the harness was
    imported. Expanding against the live ``os.environ`` would read the
    assignments that import already loaded from this same file, so a variable
    defined later in `.env` would resolve here but not in the launcher.
    """
    env_file = project_root / ".env"
    if not env_file.is_file():
        return []
    # The launcher expands `$PWD`/`$NAME` against the checkout, so stage the same
    # scope: an inherited PWD is wherever the bundle happened to start.
    scope = dict(environment)
    scope["PWD"] = str(project_root)
    return _read_dotenv_assignments(env_file, scope, parse_dotenv)


def _installed_dotenv_module() -> Any:
    """Return ``dotenv.main`` as the Gateway imports it, or ``None``.

    Only called after `deerflow.config.app_config` has been imported, and that
    module imports `dotenv` at module level, so the import normally succeeds;
    the guard covers a harness that dropped the dependency.
    """
    return dotenv_main


def _read_selected_env_file(selected_file: Path, environment: dict[str, str]) -> dict[str, str] | None:
    """Return the assignments the Gateway's dotenv load applies, or ``None``.

    ``load_selected_env_file`` calls ``load_dotenv(stream=..., override=False)``
    after the launcher exported the checkout `.env`. Mirroring that call matters
    for `${NAME}` substitution: python-dotenv resolves ``override=False``
    references against the process environment before the assignments earlier
    in this file, so a launcher export wins over a selected-file assignment of
    the same name. ``dotenv_values`` resolves the other way round and would
    report a path the Gateway never reads.
    """
    # `load_selected_env_file` checks `is_file()` before it opens the selector,
    # so a FIFO or socket is the Gateway's startup error rather than something
    # to read: opening one would block the bundle instead of reporting it.
    if not selected_file.is_file():
        return None
    try:
        text = selected_file.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None
    previous_environment = dict(os.environ)
    os.environ.clear()
    os.environ.update(environment)
    try:
        bindings = dotenv_main.parse_stream(StringIO(text))
        values = dotenv_main.resolve_variables(
            ((binding.key, binding.value) for binding in bindings),
            override=False,
        )
    finally:
        os.environ.clear()
        os.environ.update(previous_environment)
    return {name: str(value) for name, value in values.items() if value is not None}


def _dotenv_config_location(project_root: Path, environment: dict[str, str]) -> dict[str, str]:
    """Return the config-location variables the launcher resolves.

    ``environment`` is the process environment captured before the harness was
    imported.

    The launcher exports the checkout `.env`, and the import then loads its
    ``DEER_FLOW_ENV_FILE`` on top without overriding what is already set.
    `load_selected_env_file` rejects an unusable selector and the Gateway fails
    to start, so such a selector is returned as the startup error instead of
    being skipped.
    """
    try:
        from dotenv_exports import parse_dotenv
    except ImportError:
        return {}
    assignments = _checkout_dotenv_assignments(project_root, environment, parse_dotenv)
    if assignments is None:
        # Diagnostics must still work with a broken environment or unreadable .env.
        return {}
    # The launcher exports the checkout `.env` over the environment it inherited,
    # so this is the environment the Gateway starts with before it imports.
    base = dict(environment)
    base["PWD"] = str(project_root)
    for name, value in assignments:
        base[name] = value
    if not base.get("DEER_FLOW_PROJECT_ROOT"):
        # `serve.sh` fills an empty runtime root with the checkout before it
        # starts the Gateway, so this value reaches the selected file's
        # `${DEER_FLOW_PROJECT_ROOT}` references ahead of any assignment there.
        base["DEER_FLOW_PROJECT_ROOT"] = str(project_root)
    selected = dict(base)
    selector = base.get("DEER_FLOW_ENV_FILE")
    resolved_env_file: str | None = None
    # `load_selected_env_file` checks the switch in the environment the
    # launcher handed the Gateway, before it reads the file.
    gateway_disabled = base.get("PYTHON_DOTENV_DISABLED", "").casefold() in {"1", "true", "t", "yes", "y"}
    # Only an absent selector leaves `load_selected_env_file` to the default
    # discovery; an inherited empty one names no file and stops the Gateway.
    if selector is not None:
        if not selector:
            return {"DEER_FLOW_CONFIG_PATH": "DEER_FLOW_ENV_FILE is set but empty; the Gateway fails startup"}
        if gateway_disabled:
            return {"DEER_FLOW_CONFIG_PATH": ("DEER_FLOW_ENV_FILE cannot be used while PYTHON_DOTENV_DISABLED disables dotenv loading; the Gateway fails startup")}
        selected_file = Path(selector)
        # A relative selector uses the Gateway's working directory, `backend/`.
        if not selected_file.is_absolute():
            selected_file = project_root / "backend" / selected_file
        # The launcher's shell expansion already replaced `$PWD` and any
        # `$NAME` in the selector; python-dotenv's own reader would hand the
        # Gateway the literal text. Carry the resolved absolute path so a
        # child (the bundled doctor) loads this file, not the unexpanded one.
        resolved_env_file = str(selected_file)
        # The Gateway imports the selected file from `backend/`, so its `$PWD`
        # is that directory rather than the checkout the launcher used.
        gateway_environment = {**base, "PWD": str(project_root / "backend")}
        loader = _installed_dotenv_module()
        if loader is None:
            try:
                text = selected_file.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError):
                return {"DEER_FLOW_CONFIG_PATH": f"DEER_FLOW_ENV_FILE must name a readable file: {selected_file}"}
            for name, value in parse_dotenv(text, gateway_environment):
                selected.setdefault(name, value)
        else:
            # `load_selected_env_file` loads with `override=False`, so a variable
            # the launcher already exported keeps its value over the file's.
            assignments = _read_selected_env_file(selected_file, gateway_environment)
            if assignments is None:
                return {"DEER_FLOW_CONFIG_PATH": f"DEER_FLOW_ENV_FILE must name a readable file: {selected_file}"}
            for name, value in assignments.items():
                selected.setdefault(name, value)
    location = {name: selected[name] for name in CONFIG_LOCATION_ENV_VARS if name in selected}
    # Carry the resolved selector too: a child that re-reads the checkout `.env`
    # would otherwise hand the harness the literal `$PWD` python-dotenv keeps.
    if resolved_env_file is not None:
        location["DEER_FLOW_ENV_FILE"] = resolved_env_file
        # `load_selected_env_file` reads this switch alongside the selector, so
        # forward the launcher's effective value too. A child that keeps an
        # inherited value cannot load the file the bundle resolved.
        location["PYTHON_DOTENV_DISABLED"] = base.get("PYTHON_DOTENV_DISABLED", "")
    # The Gateway resolves a relative runtime root and config path from its own
    # working directory, `backend/`, not from wherever the bundle was started.
    # Normalize both here so every consumer reads the same file the Gateway would.
    project_root_value = location.get("DEER_FLOW_PROJECT_ROOT")
    if project_root_value and not Path(project_root_value).is_absolute():
        location["DEER_FLOW_PROJECT_ROOT"] = str(project_root / "backend" / project_root_value)
    config_path = location.get("DEER_FLOW_CONFIG_PATH")
    if config_path and not Path(config_path).is_absolute():
        location["DEER_FLOW_CONFIG_PATH"] = str(project_root / "backend" / config_path)
    return location


def resolve_config_path(project_root: Path) -> tuple[Path, str | None, bool, dict[str, str]]:
    """Resolve the config.yaml the Gateway would load.

    Delegates to the harness resolver so a bundle inspects the same file the
    Gateway reads. An explicit ``DEER_FLOW_CONFIG_PATH`` naming a missing file
    is the Gateway's own startup error, so it is reported in the bundle instead
    of silently falling back to the checkout ``config.yaml``.

    The third element says whether ``error`` came from resolving the location
    (a missing target or a rejected dotenv selector) rather than from reading
    the file, so the triage steps name the file that actually needs fixing. The
    fourth is the launcher environment the lookup ran under, so the bundled
    doctor can read the same file with the same resolution.
    """
    # Importing the harness runs `load_selected_env_file` and the default
    # `load_dotenv` against whatever `os.environ` holds at that instant, so a
    # stale inherited `DEER_FLOW_ENV_FILE` fails the import before the staging
    # below can replace it. The launcher stages the checkout `.env` before it
    # starts the Gateway, so suppress the inherited selector for the import
    # only. Snapshot the starting environment and restore it afterwards so a
    # fresh import leaves later diagnostics with the environment this process
    # started with, including on the error paths.
    previous = dict(os.environ)
    launcher: dict[str, str] = {}
    try:
        os.environ.pop("DEER_FLOW_ENV_FILE", None)
        try:
            from deerflow.config.app_config import AppConfig
        except Exception as exc:
            return project_root / "config.yaml", f"cannot import the DeerFlow harness to resolve it ({type(exc).__name__}: {exc})", True, launcher

        # The harness reads the process environment, so stage the launcher's view
        # for the duration of the lookup only: the checkout `.env` wins for these
        # two variables, and the checkout stands in for an unset runtime root.
        launcher = _dotenv_config_location(project_root, previous)
        os.environ.update(launcher)
        if not os.environ.get("DEER_FLOW_PROJECT_ROOT"):
            os.environ["DEER_FLOW_PROJECT_ROOT"] = str(project_root)
        launcher["DEER_FLOW_PROJECT_ROOT"] = os.environ["DEER_FLOW_PROJECT_ROOT"]
        try:
            return AppConfig.resolve_config_path(), None, False, launcher
        except FileNotFoundError as exc:
            config_env = os.environ.get("DEER_FLOW_CONFIG_PATH")
            if not config_env:
                # Nothing at the default locations: a plain missing config.
                return project_root / "config.yaml", None, False, launcher
            return Path(config_env), str(exc), True, launcher
        except ValueError as exc:
            # `DEER_FLOW_PROJECT_ROOT` naming a non-existent or non-directory
            # path is rejected here too; the fix is that variable, not YAML.
            return project_root / "config.yaml", str(exc), True, launcher
    finally:
        os.environ.clear()
        os.environ.update(previous)


def _doctor_environ(launcher: dict[str, str], config_path: Path, resolution_error: bool) -> dict[str, str]:
    """Return the environment the bundled doctor runs under.

    The doctor resolves the config itself, so give it the same launcher view the
    bundle resolved with. That pins the expanded selectors: the doctor's own
    `.env` load would otherwise reintroduce the unexpanded `$PWD` the resolver
    already expanded.

    The launcher overlay goes on top of the inherited environment, not in place
    of it: the doctor probes `PATH` for node/pnpm/uv and reads shell-only model
    credentials, and a doctor env built from the two selectors alone reports
    every host tool missing.

    ``DEER_FLOW_LAUNCHER_VIEW_RESOLVED`` tells the doctor the selectors are
    already final, so it must not re-expand the checkout `.env` over them: doing
    so resolves ``${DEER_FLOW_PROJECT_ROOT:-profile}`` against the runtime root
    the bundle just defaulted and picks a different file than the archive. An
    explicit ``--config`` pins that file in ``launcher`` for the same reason, so
    the doctor reads the file the archive summarized rather than the checkout
    selector ``--config`` overrode.
    """
    env = {**os.environ, **launcher}
    if launcher:
        env["DEER_FLOW_LAUNCHER_VIEW_RESOLVED"] = "1"
    env.setdefault("PWD", str(config_path.parent))
    if resolution_error:
        env["DEER_FLOW_CONFIG_PATH"] = str(config_path)
    return env


def collect_config_summary(config_path: Path, error: str | None = None, *, resolution_error: bool = False) -> Any:
    return redact_data(_read_yaml(config_path, error=error, resolution_error=resolution_error))


def collect_extensions_summary(extensions_config_path: Path) -> Any:
    return redact_data(_read_json(extensions_config_path))


def collect_git_summary(project_root: Path) -> dict[str, Any]:
    """Collect best-effort git metadata without requiring a git checkout."""
    commands = {
        "branch": ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        "head": ["git", "rev-parse", "HEAD"],
        "upstream": ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
        "status_short": ["git", "status", "--short", "--branch"],
        "diff_stat": ["git", "diff", "--stat"],
    }
    return {name: _run_command(command, cwd=project_root) for name, command in commands.items()}


def _validate_thread_id(thread_id: str) -> None:
    if not thread_id or thread_id in {".", ".."} or ".." in thread_id or not SAFE_THREAD_ID_RE.fullmatch(thread_id):
        raise ValueError(f"Invalid thread_id: {thread_id!r}")


def _expand_launcher_variables(value: str, environment: dict[str, str]) -> str:
    """Expand simple shell references in one pass, without executing shell syntax."""

    def replace(match: re.Match[str]) -> str:
        if match[0] == "\\$":
            return "$"
        if match[0] == "$$":
            # One token, as in the shell: its second `$` never starts a reference.
            return "$$"
        name = match[1] or match[3]
        resolved = environment.get(name, "")
        return match[2] if match[2] is not None and not resolved else resolved

    return re.sub(r"\\\$|\$\$|\$(?:\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}|([A-Za-z_][A-Za-z0-9_]*))", replace, value)


def _thread_data_roots(project_root: Path) -> list[tuple[Path, str]]:
    """Resolve launcher-relative runtime paths without exporting .env secrets."""
    env_file = project_root / ".env"
    names = ("DEER_FLOW_HOME", "DEER_FLOW_PROJECT_ROOT")
    values = {name: os.environ.get(name) for name in names}
    if env_file.is_file():
        try:
            from dotenv.parser import parse_stream

            contents = env_file.read_text(encoding="utf-8-sig")
        except (ImportError, OSError, UnicodeError):
            # Diagnostics must still work with a broken environment or unreadable .env.
            pass
        else:
            # serve.sh changes to the checkout before sourcing .env. Keep its
            # assignment order in a private mapping; never export parsed secrets.
            environment = {**os.environ, "PWD": str(project_root.resolve())}
            with StringIO(contents) as stream:
                for binding in parse_stream(stream):
                    if not binding.key or binding.value is None or binding.error:
                        continue
                    quote = binding.original.string.split("=", 1)[-1].lstrip()[:1]
                    value = binding.value
                    if quote != "'":
                        if quote != '"':
                            value = os.path.expanduser(value)
                        value = _expand_launcher_variables(value, environment)
                    environment[binding.key] = value
                    if binding.key in names:
                        # Even an empty .env assignment overrides inherited exports.
                        values[binding.key] = value
    home = values["DEER_FLOW_HOME"]
    runtime_project = values["DEER_FLOW_PROJECT_ROOT"]
    if home:
        return [((project_root / home).resolve(), "{DEER_FLOW_HOME}")]
    if runtime_project:
        # The local launcher pins this home independently of the project root.
        # Keep the standalone harness location as a second candidate.
        return [
            (project_root / "backend" / ".deer-flow", ""),
            (
                (project_root / runtime_project).resolve() / ".deer-flow",
                "{DEER_FLOW_PROJECT_ROOT}/.deer-flow",
            ),
        ]
    return [
        (project_root / ".deer-flow", ""),
        (project_root / "backend" / ".deer-flow", ""),
    ]


def _candidate_thread_data_dirs(project_root: Path, thread_id: str) -> list[tuple[str, Path]]:
    _validate_thread_id(thread_id)
    # Keep this standalone script usable before the harness is installed.
    directory = thread_id if thread_id == thread_id.lower() else "~" + thread_id.encode("ascii").hex()
    roots = _thread_data_roots(project_root)
    candidates = []
    for root, _ in roots:
        base = root / "users"
        if base.exists():
            buckets = [user_dir / "threads" for user_dir in base.iterdir() if user_dir.is_dir()]
            candidates.extend(("user", bucket / directory / "user-data") for bucket in buckets)
            if directory != thread_id and not (root / ".user-thread-directories-v1").is_file():
                candidates.extend(("legacy-user", bucket / thread_id / "user-data") for bucket in buckets if not (bucket / directory).exists())
        global_bucket = root / "threads"
        host_upgraded = (global_bucket / ".host-thread-user-data-v1").is_file()
        if directory != thread_id or host_upgraded:
            candidates.append(("host-path", global_bucket / directory / "user-data"))
        if not host_upgraded:
            candidates.append(("legacy-global", global_bucket / thread_id / "user-data"))
    return candidates


def _display_path(path: Path, project_root: Path) -> str:
    try:
        return path.resolve().relative_to(project_root.resolve()).as_posix()
    except (OSError, ValueError):
        for root, marker in _thread_data_roots(project_root):
            if marker:
                try:
                    return marker + "/" + path.resolve().relative_to(root.resolve()).as_posix()
                except (OSError, ValueError):
                    pass
        return redact_text(path.as_posix())


def _file_manifest(root: Path, *, max_files: int = 500) -> list[dict[str, Any]]:
    if not root.exists():
        return []
    entries: list[dict[str, Any]] = []
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        if len(entries) >= max_files:
            entries.append({"path": "<truncated>", "reason": f"file limit {max_files} reached"})
            break
        try:
            stat = path.stat()
        except OSError as exc:
            entries.append(
                {
                    "path": redact_text(path.relative_to(root).as_posix()),
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            continue
        entries.append(
            {
                "path": redact_text(path.relative_to(root).as_posix()),
                "size_bytes": stat.st_size,
                "mtime": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
            }
        )
    return entries


def collect_thread_summary(project_root: Path, thread_id: str) -> dict[str, Any]:
    """Collect a thread file manifest without reading user file contents."""
    candidates = _candidate_thread_data_dirs(project_root, thread_id)
    for layout_kind, data_dir in candidates:
        thread_dir = data_dir.parent
        if data_dir.is_dir() and any(entry.name == thread_dir.name for entry in thread_dir.parent.iterdir()):
            return {
                "thread_id": thread_id,
                "found": True,
                "layout": _display_path(data_dir, project_root),
                "layout_kind": layout_kind,
                "workspace": _file_manifest(data_dir / "workspace"),
                "uploads": _file_manifest(data_dir / "uploads"),
                "outputs": _file_manifest(data_dir / "outputs"),
            }
    return {
        "thread_id": thread_id,
        "found": False,
        "checked_layouts": [_display_path(path, project_root) for _, path in candidates],
    }


def collect_doctor_output(
    project_root: Path,
    env: dict[str, str] | None = None,
    *,
    startup_mode: str | None = None,
    startup_host: str | None = None,
    startup_port: int = 2026,
) -> dict[str, Any]:
    backend_dir = project_root / "backend"
    cwd = backend_dir if backend_dir.exists() else project_root
    args = [sys.executable, str(project_root / "scripts" / "doctor.py")]
    if startup_mode is not None:
        args.extend(["--startup-mode", startup_mode])
        if startup_host is not None:
            args.extend(["--startup-host", startup_host])
        args.extend(["--startup-port", str(startup_port)])
    return _run_command(args, cwd=cwd, timeout_s=60, env=env)


def _command_output(command: dict[str, Any] | None) -> str | None:
    if not command:
        return None
    for key in ("stdout", "stderr", "error"):
        value = command.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _environment_versions(environment: dict[str, Any]) -> dict[str, str | None]:
    platform_info = environment.get("platform", {})
    python_version = platform_info.get("python") if isinstance(platform_info, dict) else None
    versions: dict[str, str | None] = {"python": python_version if isinstance(python_version, str) else None}
    for command in environment.get("commands", []):
        if isinstance(command, dict) and isinstance(command.get("name"), str):
            versions[command["name"]] = _command_output(command)
    return versions


def _parse_major_version(version_text: str | None) -> int | None:
    if not version_text:
        return None
    match = re.search(r"v?(\d+)(?:\.\d+)?", version_text)
    return int(match.group(1)) if match else None


def _git_stdout(git_summary: dict[str, Any], key: str) -> str | None:
    value = git_summary.get(key)
    return _command_output(value) if isinstance(value, dict) else None


def _doctor_counts(doctor: dict[str, Any] | None) -> tuple[int | None, int | None]:
    if not doctor:
        return (None, None)
    output = "\n".join(value for value in (_command_output(doctor), doctor.get("stdout"), doctor.get("stderr")) if isinstance(value, str))
    match = DOCTOR_STATUS_RE.search(output)
    if not match:
        return (None, None)
    return (int(match.group(1)), int(match.group(2)))


def _enabled_mapping_keys(value: Any) -> list[str]:
    if not isinstance(value, dict):
        return []
    keys: list[str] = []
    for key, item in value.items():
        if isinstance(item, dict) and item.get("enabled") is False:
            continue
        keys.append(str(key))
    return sorted(keys)


def _config_summary(config_summary: Any) -> dict[str, Any]:
    if not isinstance(config_summary, dict):
        return {"present": True, "shape": type(config_summary).__name__}
    present = config_summary.get("present", True)
    if present is False:
        return {"present": False, "models": 0, "tools": [], "channels": []}
    models = config_summary.get("models")
    tools = config_summary.get("tools")
    channels = config_summary.get("channels")
    return {
        "present": True,
        "config_version": config_summary.get("config_version"),
        "error": config_summary.get("error"),
        # A resolution error names a config file the Gateway could not locate or
        # a dotenv selector it refused; `config.yaml` syntax is not the fix.
        "resolution_error": bool(config_summary.get("resolution_error")),
        "models": len(models) if isinstance(models, list) else 0,
        "tools": sorted(str(tool.get("name")) for tool in tools if isinstance(tool, dict) and tool.get("name")) if isinstance(tools, list) else [],
        "channels": _enabled_mapping_keys(channels),
    }


def _extensions_summary(extensions_summary: Any) -> dict[str, Any]:
    if not isinstance(extensions_summary, dict):
        return {"present": True, "shape": type(extensions_summary).__name__}
    present = extensions_summary.get("present", True)
    if present is False:
        return {"present": False, "mcp_servers": [], "skills": []}
    return {
        "present": True,
        "error": extensions_summary.get("error"),
        "mcp_servers": _enabled_mapping_keys(extensions_summary.get("mcpServers")),
        "skills": _enabled_mapping_keys(extensions_summary.get("skills")),
    }


def _dirty_worktree(status_short: str | None) -> bool:
    if not status_short:
        return False
    return any(line and not line.startswith("##") for line in status_short.splitlines())


def _status_from_signals(signals: dict[str, bool]) -> str:
    if signals["config_missing"] or signals["config_error"] or signals["models_missing"] or signals["extensions_config_error"]:
        return "needs_user_setup"
    if signals["node_missing"] or signals["node_version_too_old"] or signals["nginx_missing"] or signals.get("startup_failed"):
        return "environment_mismatch"
    if not signals["doctor_included"]:
        return "insufficient_evidence"
    if signals["doctor_failed"]:
        return "likely_runtime_issue"
    return "ok"


def _active_signal_names(signals: dict[str, bool]) -> list[str]:
    return [name for name, enabled in signals.items() if enabled and name in ATTENTION_SIGNAL_NAMES]


def _maintainer_next_steps(status: str, signals: dict[str, bool], resolution_hint: str | None = None) -> list[str]:
    steps: list[str] = []
    # A resolution error names a file the Gateway never read, so setup guidance
    # would send the reporter to the wrong file; the hint below replaces it.
    if status == "needs_user_setup" and resolution_hint is None:
        steps.append("Ask the reporter to complete local setup with `make setup`, then rerun `make doctor` and `make support-bundle`.")
    if signals["node_missing"] or signals["node_version_too_old"]:
        steps.append("Ask the reporter to install Node.js 22+ before treating this as an application bug.")
    if (signals["config_missing"] or signals["models_missing"]) and resolution_hint is None:
        steps.append("Do not triage model/runtime behavior until `config.yaml` exists and at least one model is configured.")
    if signals["config_error"]:
        if resolution_hint:
            # The resolution error names the file and selector that actually
            # stopped startup; `config.yaml` syntax would be the wrong fix.
            steps.append(f"Ask the reporter to resolve the config location the Gateway failed on: {resolution_hint}")
        else:
            steps.append("Ask the reporter to fix `config.yaml` syntax or regenerate it with `make setup`.")
    if signals["extensions_config_error"]:
        steps.append("Ask the reporter to fix `extensions_config.json` syntax before triaging MCP/skill behavior.")
    if signals["doctor_failed"] and status == "likely_runtime_issue":
        steps.append("Use `doctor.json` plus the reproduction steps in the issue body to identify the failing subsystem.")
    if signals["thread_summary_included"]:
        steps.append("Use `thread-summary.json` to inspect workspace/upload/output file shape; raw file contents are intentionally absent.")
    if not steps:
        steps.append("Use the issue reproduction steps and evidence JSON files to continue triage.")
    return steps


def _reporter_next_steps(status: str, signals: dict[str, bool], resolution_hint: str | None = None) -> list[str]:
    steps: list[str] = []
    # A resolution error names a file the Gateway never read, so setup guidance
    # would send the reporter to the wrong file; the hint below replaces it.
    if status == "needs_user_setup" and resolution_hint is None:
        steps.append("Run `make setup`, then rerun `make doctor` and `make support-bundle` before filing the issue if the problem changes.")
    if signals["node_missing"] or signals["node_version_too_old"]:
        steps.append("Install Node.js 22+ and rerun `make doctor`.")
    if (signals["config_missing"] or signals["models_missing"]) and resolution_hint is None:
        steps.append("Create or repair `config.yaml` with `make setup`; model/runtime issues cannot be triaged until at least one model is configured.")
    if signals["config_error"]:
        if resolution_hint:
            steps.append(f"Fix the config location the Gateway failed on before filing: {resolution_hint}")
        else:
            steps.append("Fix `config.yaml` syntax or regenerate it with `make setup`.")
    if signals["doctor_failed"] and status == "likely_runtime_issue":
        steps.append("Paste the generated issue summary into the GitHub issue. Attach the zip if a maintainer asks for the evidence bundle.")
    if not steps:
        steps.append("Paste the generated issue summary into the GitHub issue if the issue still reproduces. Attach the zip if a maintainer asks for the evidence bundle.")
    return steps


def _evidence_files(*, include_doctor: bool, include_thread_summary: bool) -> list[dict[str, str]]:
    files = [
        ("README.md", "Human-readable entrypoint for the support bundle."),
        ("issue-summary.md", "Markdown summary intended to be pasted into a GitHub issue."),
        ("ai-issue-draft.md", "GitHub issue draft for AI-assisted filing with required placeholders for unknown user facts."),
        ("triage.json", "Stable machine-readable summary for AI or script-assisted triage."),
        ("manifest.json", "Bundle schema, generation time, and privacy declaration."),
        ("environment.json", "OS, Python, and toolchain version probes."),
        ("config-summary.json", "Redacted config.yaml structure."),
        ("extensions-summary.json", "Redacted extensions_config.json structure."),
        ("git.json", "Branch, commit, upstream, status, and diff-stat metadata."),
    ]
    if include_thread_summary:
        files.append(("thread-summary.json", "Optional thread workspace/upload/output file manifests only."))
    if include_doctor:
        files.append(("doctor.json", "Redacted make doctor output."))
    return [{"path": path, "description": description} for path, description in files]


def build_triage_report(
    *,
    manifest: dict[str, Any],
    environment: dict[str, Any],
    config_summary: Any,
    extensions_summary: Any,
    git_summary: dict[str, Any],
    doctor: dict[str, Any] | None,
    thread_summary: dict[str, Any] | None,
    startup: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the stable machine-readable summary that maintainers and AI read first."""
    versions = _environment_versions(environment)
    config = _config_summary(config_summary)
    extensions = _extensions_summary(extensions_summary)
    node_major = _parse_major_version(versions.get("node"))
    status_short = _git_stdout(git_summary, "status_short")
    doctor_errors, doctor_warnings = _doctor_counts(doctor)
    signals = {
        "startup_failed": bool(startup and any(item["status"] == "fail" for item in startup["checks"])),
        "doctor_included": doctor is not None,
        "doctor_failed": bool(doctor and not doctor.get("ok")),
        "config_missing": config.get("present") is False,
        "config_error": bool(config.get("error")),
        "models_missing": bool(config.get("present") is True and config.get("models") == 0),
        "extensions_config_missing": extensions.get("present") is False,
        "extensions_config_error": bool(extensions.get("error")),
        "node_missing": versions.get("node") is not None and "not found" in versions["node"].lower(),
        "node_version_too_old": node_major is not None and node_major < 22,
        "nginx_missing": versions.get("nginx") is not None and "not found" in versions["nginx"].lower(),
        "dirty_worktree": _dirty_worktree(status_short),
        "thread_summary_included": thread_summary is not None,
        "thread_summary_found": bool(thread_summary and thread_summary.get("found")),
    }
    if startup is not None and startup["mode"] == "docker":
        # The Docker stack supplies these tools, so host versions are evidence only.
        signals.update(node_missing=False, node_version_too_old=False, nginx_missing=False)
    status = _status_from_signals(signals)
    resolution_hint = config.get("error") if config.get("resolution_error") else None
    report = {
        "schema_version": 1,
        "generated_at": manifest["generated_at"],
        "status": status,
        "active_signals": _active_signal_names(signals),
        "signals": signals,
        "versions": versions,
        "platform": environment.get("platform", {}),
        "config": config,
        "extensions": extensions,
        "git": {
            "branch": _git_stdout(git_summary, "branch"),
            "head": _git_stdout(git_summary, "head"),
            "upstream": _git_stdout(git_summary, "upstream"),
            "dirty_worktree": signals["dirty_worktree"],
        },
        "doctor": {
            "included": doctor is not None,
            "ok": bool(doctor and doctor.get("ok")),
            "returncode": doctor.get("returncode") if doctor else None,
            "errors": doctor_errors,
            "warnings": doctor_warnings,
        },
        "thread": {
            "included": thread_summary is not None,
            "found": bool(thread_summary and thread_summary.get("found")),
        },
        "reporter_next_steps": _reporter_next_steps(status, signals, resolution_hint),
        "maintainer_next_steps": _maintainer_next_steps(status, signals, resolution_hint),
        "evidence_files": _evidence_files(include_doctor=doctor is not None, include_thread_summary=thread_summary is not None),
        "privacy": manifest["privacy"],
    }
    if startup is not None:
        report["startup"] = startup
        report["evidence_files"].append(
            {
                "path": "startup.json",
                "description": "Structured startup probes; no raw Docker endpoints or process command lines.",
            }
        )
        findings = [item for item in startup["checks"] if item["status"] in {"warn", "fail"}]
        report["reporter_next_steps"] = list(dict.fromkeys([item["fix"] for item in findings if item["fix"]] + report["reporter_next_steps"]))
        report["maintainer_next_steps"].insert(
            0,
            "Read startup.json for the selected launch mode and probe targets; an occupied port may belong to an already running DeerFlow service.",
        )
    return report


def _markdown_list(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items) if items else "- None"


def render_issue_summary(triage: dict[str, Any]) -> str:
    """Render Markdown that users can paste into the GitHub issue body."""
    git = triage["git"]
    doctor = triage["doctor"]
    versions = triage["versions"]
    lines = [
        "## DeerFlow support bundle summary",
        "",
        f"- Triage status: {triage['status']}",
        f"- Active signals: {', '.join(triage['active_signals']) or 'none'}",
        f"- Doctor: included={doctor['included']}, ok={doctor['ok']}, errors={doctor['errors']}, warnings={doctor['warnings']}",
        f"- Git: branch={git['branch'] or 'unknown'}, head={git['head'] or 'unknown'}, dirty_worktree={git['dirty_worktree']}",
        f"- Versions: python={versions.get('python') or 'unknown'}, node={versions.get('node') or 'unknown'}, pnpm={versions.get('pnpm') or 'unknown'}, uv={versions.get('uv') or 'unknown'}, nginx={versions.get('nginx') or 'unknown'}",
        "",
        "### Reporter next steps",
        _markdown_list(triage["reporter_next_steps"]),
        "",
        "### Upload guidance",
        "Paste this summary into the GitHub issue. Attach the zip if a maintainer asks for the evidence bundle, or if the summary alone is not enough to diagnose the issue.",
        "",
        "### Maintainer next steps",
        _markdown_list(triage["maintainer_next_steps"]),
        "",
        "### Evidence files in the attached zip",
        _markdown_list([f"`{item['path']}` - {item['description']}" for item in triage["evidence_files"]]),
        "",
        "Privacy: this bundle excludes `.env`, raw conversation messages, and user file contents.",
        "",
    ]
    if "startup" in triage:
        startup = triage["startup"]
        codes = ", ".join(item["code"] for item in startup["checks"] if item["status"] != "ok") or "none"
        startup_lines = [f"- Startup: mode={startup['mode']}, bind={startup['host']}:{startup['port']}, findings={codes}"]
        startup_lines.extend(f"- {item['label']}: {item['detail']}" for item in startup["checks"] if item["status"] != "ok")
        next_steps = lines.index("### Reporter next steps")
        lines[next_steps:next_steps] = startup_lines + [""]
    return "\n".join(lines)


def _os_label(platform_info: dict[str, Any]) -> str:
    system = platform_info.get("system")
    if system == "Darwin":
        return "macOS"
    if system == "Linux":
        return "Linux"
    if system == "Windows":
        return "Windows"
    return "Other"


def _platform_details(platform_info: dict[str, Any]) -> str:
    details = [platform_info.get("machine"), platform_info.get("system"), platform_info.get("release")]
    return ", ".join(str(item) for item in details if item) or "_No response_"


def _draft_affected_areas(triage: dict[str, Any]) -> list[str]:
    signals = triage["signals"]
    areas: list[str] = []
    if signals["config_missing"] or signals["config_error"] or signals["models_missing"] or signals["node_missing"] or signals["node_version_too_old"] or signals["nginx_missing"]:
        areas.append("Config / setup (make, config.yaml, env)")
    if signals["extensions_config_error"]:
        areas.extend(["MCP", "Skills"])
    if not areas:
        areas.append("Not sure")
    return areas


def _doctor_excerpt(doctor: dict[str, Any] | None, *, max_lines: int = 80, max_chars: int = 12000) -> str:
    output = _command_output(doctor) if doctor else None
    if not output:
        return "<REQUIRED: paste key log lines. Do not invent if unknown.>"
    output = redact_text(output)
    lines = output.splitlines()
    truncated = False
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        truncated = True
    excerpt = "\n".join(lines)
    if len(excerpt) > max_chars:
        excerpt = excerpt[:max_chars].rstrip()
        truncated = True
    if truncated:
        excerpt += "\n<support bundle doctor output truncated>"
    return excerpt


def render_ai_issue_draft(triage: dict[str, Any], issue_summary: str, doctor: dict[str, Any] | None) -> str:
    """Render a GitHub issue body scaffold for AI-assisted reporters."""
    versions = triage["versions"]
    git = triage["git"]
    platform_info = triage["platform"]
    lines = [
        "# AI issue draft",
        "",
        "Use this when a coding agent or AI assistant files a DeerFlow bug report.",
        "Do not file this issue until every REQUIRED placeholder is replaced.",
        "Do not invent if unknown; ask the reporter for missing reproduction facts instead.",
        "",
        "## Issue title",
        "",
        "[bug] <REQUIRED: one-line problem summary>",
        "",
        "### Before you start",
        "",
        "- [ ] I searched [existing issues](https://github.com/bytedance/deer-flow/issues?q=is%3Aissue) and this is not a duplicate.",
        "- [ ] I can reproduce this on the latest `main`.",
        "",
        "### Problem summary",
        "",
        "<!-- REQUIRED: One sentence describing the bug. Do not invent if unknown. -->",
        "<REQUIRED: one sentence problem summary>",
        "",
        "### Affected area(s)",
        "",
        "\n".join(_draft_affected_areas(triage)),
        "<!-- AI hint: derived from support bundle signals; adjust only if the reporter's reproduction proves a better area. -->",
        "",
        "### What happened?",
        "",
        "<!-- REQUIRED: Actual behavior and key error lines. Do not invent if unknown. -->",
        "<REQUIRED: describe what happened>",
        "",
        "### Expected behavior",
        "",
        "<!-- REQUIRED: What should have happened instead. Do not invent if unknown. -->",
        "<REQUIRED: describe expected behavior>",
        "",
        "### Steps to reproduce",
        "",
        "<!-- REQUIRED: Exact commands and sequence. Do not invent if unknown. -->",
        "1. <REQUIRED: first command or action>",
        "2. <REQUIRED: next command or action>",
        "",
        "### Relevant logs",
        "",
        "<!-- Include additional gateway/frontend/sandbox logs if the reporter has them. Keep secrets redacted. -->",
        "```shell",
        _doctor_excerpt(doctor),
        "```",
        "",
        "### How are you running DeerFlow?",
        "",
        "<REQUIRED: choose Local, Docker, CI, or Other>",
        "",
        "### Operating system",
        "",
        _os_label(platform_info),
        "",
        "### Platform details",
        "",
        _platform_details(platform_info),
        "",
        "### Python version",
        "",
        versions.get("python") or "_No response_",
        "",
        "### Node.js version",
        "",
        versions.get("node") or "_No response_",
        "",
        "### pnpm version",
        "",
        versions.get("pnpm") or "_No response_",
        "",
        "### uv version",
        "",
        versions.get("uv") or "_No response_",
        "",
        "### Git state",
        "",
        f"branch: {git['branch'] or 'unknown'}",
        f"commit: {git['head'] or 'unknown'}",
        f"upstream: {git['upstream'] or 'unknown'}",
        f"dirty_worktree: {git['dirty_worktree']}",
        "",
        "### Support bundle summary",
        "",
        issue_summary.rstrip(),
        "",
        "### Additional context",
        "",
        "Attach the zip only if a maintainer asks for the evidence bundle, or if the summary alone is not enough.",
        "",
    ]
    return "\n".join(lines)


def render_bundle_readme(triage: dict[str, Any]) -> str:
    """Render the support bundle README."""
    lines = [
        "# DeerFlow Support Bundle",
        "",
        "## Start here",
        "",
        "Paste `issue-summary.md` into the GitHub issue body.",
        "If an AI assistant is filing the issue, start from `ai-issue-draft.md` and replace every REQUIRED placeholder first.",
        "Maintainers or AI triage tools should read `triage.json` first, then inspect the evidence JSON files only as needed.",
        "",
        "## Triage Summary",
        "",
        f"- Status: {triage['status']}",
        f"- Active signals: {', '.join(triage['active_signals']) or 'none'}",
        "",
        "## Reporter next steps",
        "",
        _markdown_list(triage["reporter_next_steps"]),
        "",
        "## Upload guidance",
        "",
        "Paste `issue-summary.md` into the GitHub issue. Attach the zip if a maintainer asks for the evidence bundle, or if the summary alone is not enough to diagnose the issue.",
        "",
        "## Maintainer next steps",
        "",
        _markdown_list(triage["maintainer_next_steps"]),
        "",
        "## Files",
        "",
        _markdown_list([f"`{item['path']}` - {item['description']}" for item in triage["evidence_files"]]),
        "",
        "## Privacy",
        "",
        "- `.env` is not included.",
        "- Raw conversation messages are not included.",
        "- Thread workspace/upload/output file contents are not included; optional thread data is a file manifest only.",
        "",
    ]
    return "\n".join(lines)


def _default_out_path(project_root: Path) -> Path:
    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return project_root / ".deer-flow" / "support-bundles" / f"deer-flow-support-bundle-{timestamp}.zip"


def _write_json(zf: zipfile.ZipFile, name: str, data: Any) -> None:
    zf.writestr(f"{name}.json", json.dumps(data, indent=2, sort_keys=True) + "\n")


def _write_text(zf: zipfile.ZipFile, name: str, text: str) -> None:
    zf.writestr(name, text)


def _issue_summary_sidecar_path(out_path: Path) -> Path:
    return out_path.with_name(f"{out_path.stem}-issue-summary.md")


def _issue_draft_sidecar_path(out_path: Path) -> Path:
    return out_path.with_name(f"{out_path.stem}-issue-draft.md")


def create_support_bundle(
    *,
    project_root: Path,
    out_path: Path | None = None,
    config_path: Path | None = None,
    extensions_config_path: Path | None = None,
    thread_id: str | None = None,
    include_doctor: bool = False,
    startup_mode: str | None = None,
    startup_host: str | None = None,
    startup_port: int = 2026,
) -> Path:
    """Create a redacted support bundle and return the zip path."""
    project_root = project_root.resolve()
    launcher: dict[str, str] = {}
    if config_path is not None:
        config_path = config_path.resolve()
        config_error = None
        config_error_is_resolution = False
        # `--config` bypasses launcher resolution, so there is no dotenv view to
        # hand the doctor. Pin the explicit file as the resolved selector
        # instead: the doctor must read the file the archive summarized, not the
        # checkout `.env` selector `--config` was meant to override.
        launcher = {"DEER_FLOW_CONFIG_PATH": str(config_path)}
    else:
        config_path, config_error, config_error_is_resolution, launcher = resolve_config_path(project_root)
    extensions_config_path = (extensions_config_path or project_root / "extensions_config.json").resolve()
    out_path = (out_path or _default_out_path(project_root)).resolve()
    # `--out` names the zip, so a directory there would only fail inside
    # zipfile with a raw PermissionError/IsADirectoryError.
    if out_path.is_dir():
        raise ValueError(f"--out must be a file path, not a directory: {out_path}")
    startup = None
    if startup_mode is None and (startup_host is not None or startup_port != 2026):
        raise ValueError("select --startup-mode before overriding startup probe targets")
    if startup_mode is not None:
        from startup_diagnostics import collect_startup_diagnostics

        startup = redact_data(collect_startup_diagnostics(startup_mode, host=startup_host, port=startup_port))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if thread_id:
        _validate_thread_id(thread_id)

    manifest = {
        "schema_version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "project": project_root.name,
        "includes": {
            "doctor": include_doctor,
            "thread_summary": thread_id is not None,
        },
        "privacy": {
            "redacted_secret_fields": True,
            "raw_thread_messages": False,
            "raw_user_files": False,
            "raw_env_file": False,
        },
    }

    environment = collect_environment(project_root)
    if startup is not None:
        manifest["includes"]["startup"] = True
    config_summary = collect_config_summary(config_path, error=config_error, resolution_error=config_error_is_resolution)
    extensions_summary = collect_extensions_summary(extensions_config_path)
    git_summary = collect_git_summary(project_root)
    thread_summary = collect_thread_summary(project_root, thread_id) if thread_id else None
    doctor = None
    if include_doctor:
        doctor_env = _doctor_environ(launcher, config_path, config_error_is_resolution)
        if startup_mode is None:
            doctor = collect_doctor_output(project_root, doctor_env)
        else:
            doctor = collect_doctor_output(
                project_root,
                doctor_env,
                startup_mode=startup_mode,
                startup_host=startup_host,
                startup_port=startup_port,
            )
    triage = build_triage_report(
        manifest=manifest,
        environment=environment,
        config_summary=config_summary,
        extensions_summary=extensions_summary,
        git_summary=git_summary,
        doctor=doctor,
        thread_summary=thread_summary,
        startup=startup,
    )

    issue_summary = render_issue_summary(triage)
    issue_draft = render_ai_issue_draft(triage, issue_summary, doctor)
    with zipfile.ZipFile(out_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        _write_text(zf, "README.md", render_bundle_readme(triage))
        _write_text(zf, "issue-summary.md", issue_summary)
        _write_text(zf, "ai-issue-draft.md", issue_draft)
        _write_json(zf, "triage", triage)
        _write_json(zf, "manifest", manifest)
        _write_json(zf, "environment", environment)
        _write_json(zf, "config-summary", config_summary)
        _write_json(zf, "extensions-summary", extensions_summary)
        _write_json(zf, "git", git_summary)
        if startup is not None:
            _write_json(zf, "startup", startup)
        if thread_summary is not None:
            _write_json(zf, "thread-summary", thread_summary)
        if doctor is not None:
            _write_json(zf, "doctor", doctor)

    _issue_summary_sidecar_path(out_path).write_text(issue_summary, encoding="utf-8")
    _issue_draft_sidecar_path(out_path).write_text(issue_draft, encoding="utf-8")
    return out_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    from startup_diagnostics import add_startup_arguments

    parser = argparse.ArgumentParser(description=__doc__)
    repo_root = Path(__file__).resolve().parents[1]
    parser.add_argument("--project-root", type=Path, default=repo_root, help="DeerFlow project root")
    parser.add_argument("--config", type=Path, default=None, help="Path to config.yaml")
    parser.add_argument(
        "--extensions-config",
        type=Path,
        default=None,
        help="Path to extensions_config.json",
    )
    parser.add_argument(
        "--thread-id",
        default=None,
        help="Optional thread id to include file manifests for",
    )
    parser.add_argument("--out", type=Path, default=None, help="Output zip file path")
    parser.add_argument(
        "--include-doctor",
        action="store_true",
        help="Include redacted make doctor output",
    )
    add_startup_arguments(parser)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        bundle_path = create_support_bundle(
            project_root=args.project_root,
            out_path=args.out,
            config_path=args.config,
            extensions_config_path=args.extensions_config,
            thread_id=args.thread_id,
            include_doctor=args.include_doctor,
            startup_mode=args.startup_mode,
            startup_host=args.startup_host,
            startup_port=args.startup_port,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    with zipfile.ZipFile(bundle_path) as zf:
        triage = json.loads(zf.read("triage.json").decode("utf-8"))
    print(f"Support bundle: {bundle_path}")
    print(f"Issue summary: {_issue_summary_sidecar_path(bundle_path)}")
    print(f"Issue draft: {_issue_draft_sidecar_path(bundle_path)}")
    print("Suggested next steps:")
    for step in triage["reporter_next_steps"]:
        print(f"- {step}")
    print("If you still file an issue, paste the issue summary.")
    print("If an AI assistant files the issue, start from the issue draft and replace every REQUIRED placeholder.")
    print("Attach the zip if a maintainer asks for the evidence bundle, or if the summary alone is not enough.")
    print("Maintainers or AI triage tools should read triage.json first.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
