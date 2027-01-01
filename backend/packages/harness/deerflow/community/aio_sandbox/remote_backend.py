"""Remote sandbox backend — delegates Pod lifecycle to the provisioner service.

The provisioner dynamically creates per-sandbox-id Pods + NodePort Services
in k3s.  The backend accesses sandbox pods directly via ``k3s:{NodePort}``.

Architecture:
    ┌────────────┐  HTTP   ┌─────────────┐  K8s API  ┌──────────┐
    │ this file  │ ──────▸ │ provisioner │ ────────▸ │   k3s    │
    │ (backend)  │         │ :8002       │           │ :6443    │
    └────────────┘         └─────────────┘           └─────┬────┘
                                                           │ creates
                           ┌─────────────┐           ┌─────▼──────┐
                           │   backend   │ ────────▸ │  sandbox   │
                           │             │  direct   │  Pod(s)    │
                           └─────────────┘ k3s:NPort └────────────┘
"""

from __future__ import annotations

import ipaddress
import json
import logging
import posixpath
import re
import time
from collections.abc import Mapping
from html import escape as html_escape
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
import requests
from pydantic import AnyHttpUrl

from deerflow.config.paths import sandbox_data_thread_id
from deerflow.constants import DEFAULT_SKILLS_CONTAINER_PATH
from deerflow.integrations.lark_cli import (
    PROVISIONER_CAPABILITY_REFRESH_HEADER,
    PROVISIONER_CAPABILITY_REFRESH_LARK_BROKER,
    invalidate_cached_lark_broker_mode,
)
from deerflow.runtime.user_context import get_effective_user_id
from deerflow.sandbox.exceptions import SandboxRecoveryDeferredError
from deerflow.sandbox.recovery import SandboxFailureEvidence
from deerflow.skills.storage import user_should_see_legacy_skills
from deerflow.utils.provider_credentials import REDACTION_MARKER, reject_url_userinfo

from .backend import InstanceProbe, SandboxBackend, SandboxCreationError, compare_generation, probe_endpoint
from .sandbox_info import PendingRecovery, SandboxInfo

logger = logging.getLogger(__name__)

_LARK_CLI_RUNTIME_CONTAINER_PATH = "/mnt/integrations/lark-cli/runtime"
_PROVISIONER_EXTRA_MOUNT_PATHS = {
    "/mnt/acp-workspace",
    "/mnt/integrations/lark-cli/config",
    "/mnt/integrations/lark-cli/config/locks",
    "/mnt/integrations/lark-cli/data",
    _LARK_CLI_RUNTIME_CONTAINER_PATH,
}
_MANAGED_SKILL_CATEGORY_NAMES = (
    "public",
    "custom",
    "legacy",
    "integrations",
)
_RESERVED_SANDBOX_MOUNT_PATHS = (
    "/mnt/user-data",
    "/mnt/acp-workspace",
    "/mnt/integrations/lark-cli",
)

_AIO_DEFAULT_MAX_SHELL_SESSIONS = 10
# Machine-readable ``error_code`` values the provisioner sends on a failed
# GET /api/sandboxes. The Gateway copies an error code into its own error only
# when it is one of these and the sandbox id has a conservative shape; the
# free-form ``detail`` is never copied, because a proxy between the Gateway and
# the provisioner can rewrite the body to echo request headers in any encoding.
_PROVISIONER_LISTING_ERROR_CODES = frozenset(
    {
        "service_list_failed",
        "service_missing_sandbox_id",
        "service_without_endpoint",
        "pod_inspect_failed",
        "pod_metadata_invalid",
    }
)
_PROVISIONER_ERROR_SANDBOX_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_UNICODE_ESCAPE_RE = re.compile(r"\\u[0-9A-Fa-f]{4}")


def _hex_case_pattern(digits: str) -> str:
    """Regex matching the hex *digits* with either case for alphabetic digits."""
    return "".join(digit if digit.isdigit() else f"[{digit.lower()}{digit.upper()}]" for digit in digits)


def _percent_encoded_pattern(value: str) -> str:
    """Regex matching *value* with any characters percent-encoded.

    A proxy error page may encode only some characters (including RFC 3986
    unreserved ones such as ``-``), every byte, or mix hex case per digit, so
    each character matches literally, as its UTF-8 percent escapes in any hex
    case, and a space also as ``+``.
    """
    parts: list[str] = []
    for char in value:
        alternatives = [re.escape(char)]
        if char == " ":
            alternatives.append(r"\+")
        encoded = "".join("%" + _hex_case_pattern(f"{byte:02X}") for byte in char.encode("utf-8"))
        alternatives.append(encoded)
        parts.append("(?:" + "|".join(alternatives) + ")")
    return "".join(parts)


def _unicode_escape_case_pattern(encoded: str) -> str:
    """Regex matching *encoded* with any hex case in its ``\\uXXXX`` escapes."""
    parts: list[str] = []
    index = 0
    for match in _UNICODE_ESCAPE_RE.finditer(encoded):
        parts.append(re.escape(encoded[index : match.start()]))
        parts.append(re.escape("\\u"))
        parts.append(_hex_case_pattern(match.group(0)[2:]))
        index = match.end()
    parts.append(re.escape(encoded[index:]))
    return "".join(parts)


# ``sandbox.environment`` keys the provider composes itself and forwards through
# dedicated request fields. Sending them in the operator map as well would spend
# the provisioner's entry budget on values it already owns, so the map trimmed
# here leaves the published 32-entry limit entirely to the operator.
PROVISIONER_OWNED_ENVIRONMENT_KEYS = frozenset({"AIO_BASH_MAX_SESSIONS", "MAX_SHELL_SESSIONS", "DEERFLOW_LARK_BROKER_URL"})
# The provisioner's own limits for the forwarded map. Checked here so a config
# that cannot be delivered fails at Gateway start-up with the setting named,
# instead of surfacing later as a bare 422 on every sandbox create.
_PROVISIONER_ENVIRONMENT_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_PROVISIONER_MAX_ENVIRONMENT_ENTRIES = 32
_PROVISIONER_MAX_ENVIRONMENT_VALUE_CHARS = 1024


def _is_usable_sandbox_url(url: str) -> bool:
    """Whether *url* can serve as a sandbox base URL.

    The readiness probes build requests/httpx clients from this value. A URL
    that ``urlsplit`` accepts is not enough: an out-of-range or non-numeric
    port, a missing host, an embedded space, an invalid IPv4 literal, a host
    that fails IDNA encoding, an empty or over-long host label, a lone
    surrogate, or an over-long URL makes those clients raise while constructing
    the probe, after a create failure has already left the fenced rollback path.
    A port of 0 is syntactically valid but not a reachable destination, so it is
    rejected too.

    The final checks build the same request each readiness client would build.
    ``httpx.InvalidURL`` and ``idna.IDNAError`` are not ``httpx.RequestError``,
    so the async poll would let them escape instead of returning ``False``.
    """
    try:
        parsed = urlsplit(url)
        port = parsed.port  # Validates the digits and the 0-65535 range.
    except ValueError:
        return False
    hostname = parsed.hostname
    if parsed.scheme not in ("http", "https") or not hostname:
        return False
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in hostname):
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return False
    if port == 0:
        return False
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        try:
            # urllib3 validates the host labels with the "idna" codec only when
            # it opens the connection, after requests' prepare step. Empty or
            # over-long labels raise LocationParseError there, which is not a
            # RequestException and would escape the sync readiness loop.
            # Percent-encoded dots are decoded first so they cannot hide an
            # empty label from the check.
            unquote(hostname).encode("idna")
        except UnicodeError:
            return False
    probe_url = f"{url}/v1/sandbox"
    try:
        httpx.Request("GET", probe_url)
    except (httpx.InvalidURL, UnicodeError, ValueError):
        return False
    try:
        # The sync probe uses requests, whose host parsing is stricter for
        # some forms (for example a leading-dot label). Reject those here
        # rather than stall the readiness budget on an unusable URL.
        requests.Request("GET", probe_url).prepare()
    except (requests.RequestException, UnicodeError, ValueError):
        return False
    return True


def operator_provisioner_environment(environment: Mapping[str, str] | None) -> dict[str, str]:
    """Return the ``sandbox.environment`` entries that actually reach the provisioner.

    Keys the provider fills from dedicated request fields are dropped here, so
    the published entry limit counts operator entries only. Gateway start-up
    and ``RemoteSandboxBackend`` both go through this function; a map that one
    of them publishes and the other trims would drift.
    """
    return {name: value for name, value in (environment or {}).items() if name not in PROVISIONER_OWNED_ENVIRONMENT_KEYS}


def check_provisioner_environment(environment: dict[str, str]) -> None:
    """Raise ``ValueError`` when the provisioner would reject ``sandbox.environment``.

    Messages name the setting and the offending key but never echo a value,
    because these entries commonly carry credentials.
    """
    if len(environment) > _PROVISIONER_MAX_ENVIRONMENT_ENTRIES:
        raise ValueError(f"sandbox.environment carries {len(environment)} entries; the provisioner applies at most {_PROVISIONER_MAX_ENVIRONMENT_ENTRIES}")
    for name, value in environment.items():
        if not _PROVISIONER_ENVIRONMENT_KEY.fullmatch(name):
            raise ValueError(f"sandbox.environment key {name!r} must match [A-Za-z_][A-Za-z0-9_]* and be at most 64 characters")
        if "\x00" in value:
            raise ValueError(f"sandbox.environment value for {name!r} contains a NUL byte")
        if len(value) > _PROVISIONER_MAX_ENVIRONMENT_VALUE_CHARS:
            raise ValueError(f"sandbox.environment value for {name!r} exceeds {_PROVISIONER_MAX_ENVIRONMENT_VALUE_CHARS} characters")


def validate_aio_sandbox_config(sandbox_config: Any, effective_options: Mapping[str, Any]) -> None:
    """Lazy descriptor hook validating AIO remote-provisioner configuration.

    Runs only when ``sandbox.provisioner_url`` selects remote provisioner mode
    and ``sandbox.environment`` is non-empty. Raises ``SandboxConfigValidationError``
    (a ``ValueError`` subclass) whose messages name only setting paths and keys,
    never raw values.
    """
    from deerflow.sandbox.config_validation import SandboxConfigValidationError

    _ = effective_options
    provisioner_url = sandbox_config.get("provisioner_url") if isinstance(sandbox_config, Mapping) else getattr(sandbox_config, "provisioner_url", None)
    # Match AioSandboxProvider._load_config() / _create_backend() and the
    # documented SandboxConfig.provisioner_url contract: any non-empty string
    # selects remote provisioner mode; only None or "" selects local mode.
    if not isinstance(provisioner_url, str) or not provisioner_url:
        return
    raw_environment = sandbox_config.get("environment") if isinstance(sandbox_config, Mapping) else getattr(sandbox_config, "environment", None)
    if raw_environment is None:
        return
    if not isinstance(raw_environment, Mapping):
        raise SandboxConfigValidationError("sandbox.environment must be a mapping")
    if not raw_environment:
        return
    environment: dict[str, str] = {}
    for name, value in raw_environment.items():
        if not isinstance(name, str):
            raise SandboxConfigValidationError("sandbox.environment keys must be strings")
        if not isinstance(value, str):
            raise SandboxConfigValidationError(f"sandbox.environment value for {name!r} must be a string")
        environment[name] = value
    env_error: str | None = None
    try:
        check_provisioner_environment(operator_provisioner_environment(environment))
    except ValueError as exc:
        env_error = str(exc)
    if env_error is not None:
        raise SandboxConfigValidationError(env_error)


def _normalize_skills_container_path(container_path: str) -> str:
    """Return a canonical skills root that cannot overlap platform mounts."""
    candidate = container_path
    if not candidate or not candidate.startswith("/") or candidate.startswith("//"):
        raise ValueError("The skills container path must be an absolute non-root path")

    normalized = posixpath.normpath(candidate)
    if normalized != candidate:
        raise ValueError("The skills container path must not contain redundant separators, '.' or '..'")

    root = PurePosixPath(normalized)
    for reserved_path in _RESERVED_SANDBOX_MOUNT_PATHS:
        reserved = PurePosixPath(reserved_path)
        if root == reserved or root.is_relative_to(reserved) or reserved.is_relative_to(root):
            raise ValueError(f"The skills container path {normalized!r} overlaps reserved sandbox path {reserved_path!r}")
    return normalized


def _managed_skill_category_mount_paths(
    skills_container_path: str = DEFAULT_SKILLS_CONTAINER_PATH,
) -> set[str]:
    root = _normalize_skills_container_path(skills_container_path)
    return {posixpath.join(root, category) for category in _MANAGED_SKILL_CATEGORY_NAMES}


def _provisioner_extra_mounts_payload(
    extra_mounts: list[tuple[str, str, bool]] | None,
    *,
    skills_container_path: str = DEFAULT_SKILLS_CONTAINER_PATH,
    provision_lark_cli_runtime: bool = False,
    provision_lark_cli_broker: bool = False,
) -> list[dict[str, object]]:
    """Return only extra mounts the provisioner knows how to recreate safely.

    When ``provision_lark_cli_runtime`` is set, the provisioner supplies the
    lark-cli runtime via an init container + emptyDir, so the runtime extra mount
    is dropped here to avoid a colliding hostPath/PVC mount at the same path. The
    per-user config/locks/data mounts are still forwarded (they are mounted into
    the sandbox in Pattern A). The config root remains read-only while its
    nested locks mount is writable for lark-cli's coordination files.

    When ``provision_lark_cli_broker`` is set (Pattern B, issue #4338), the
    provisioner runs a broker sidecar that holds the credentials, so the
    config/locks/data mounts are **forwarded** (the provisioner wires them into
    the sidecar, not the sandbox) while the runtime mount is dropped. Nothing
    changes in this payload beyond keeping those credential-related mounts
    available for the provisioner to place; the runtime entry is dropped in
    both modes.
    """
    allowed_paths = _PROVISIONER_EXTRA_MOUNT_PATHS | _managed_skill_category_mount_paths(skills_container_path)
    if not extra_mounts:
        return []

    drop_runtime = provision_lark_cli_runtime or provision_lark_cli_broker

    payload: list[dict[str, object]] = []
    for host_path, container_path, read_only in extra_mounts:
        if container_path not in allowed_paths:
            continue
        if drop_runtime and container_path == _LARK_CLI_RUNTIME_CONTAINER_PATH:
            continue
        payload.append(
            {
                "host_path": host_path,
                "container_path": container_path,
                "read_only": read_only,
            }
        )
    return payload


class RemoteSandboxBackend(SandboxBackend):
    """Backend that delegates sandbox lifecycle to the provisioner service.

    All Pod creation, destruction, and discovery are handled by the
    provisioner.  This backend is a thin HTTP client.

    Typical config.yaml::

        sandbox:
          use: deerflow.community.aio_sandbox:AioSandboxProvider
          provisioner_url: http://provisioner:8002
          provisioner_api_key: $PROVISIONER_API_KEY
    """

    def __init__(
        self,
        provisioner_url: str,
        api_key: str = "",
        max_shell_sessions: int | None = None,
        *,
        required_shell_sessions: int = 0,
        max_bash_sessions: int | None = None,
        environment: dict[str, str] | None = None,
    ):
        """Initialize with the provisioner service URL and optional API key.

        Args:
            provisioner_url: URL of the provisioner service
                             (e.g., ``http://provisioner:8002``).
            api_key: Value sent as ``X-API-Key`` header on every request.
                     Leave empty to send no authentication header.
            max_shell_sessions: Optional AIO shell-session capacity forwarded
                                to each provisioned sandbox Pod.
            required_shell_sessions: Minimum usable capacity, even when new Pods use the image default.
            max_bash_sessions: Bash capacity to provision and attest before admission.
            environment: Operator ``sandbox.environment`` forwarded to the
                sandbox Pod so optional AIO services can be disabled per
                deployment (for example ``DISABLE_JUPYTER``). Keys the
                provider sets from dedicated fields are dropped before the
                request is sent.
        """
        self._provisioner_url = provisioner_url.rstrip("/")
        # The provisioner is a standalone service whose image carries only
        # app.py, so it cannot import provider_credentials: a shared rule that
        # only one side can run would compare asymmetric values. Both sides
        # therefore strip this symmetric secret inline. resolve_api_key would
        # also read the .env.example placeholder as unset, breaking a
        # deployment that configures the same placeholder on both sides.
        # A Secret mounted through envFrom keeps its trailing newline; the raw
        # value would make requests refuse the header with an error that quotes
        # the whole key.
        self._api_key = (api_key or "").strip()
        self._max_shell_sessions = max_shell_sessions
        self._max_bash_sessions = max_bash_sessions
        self._required_shell_sessions = max(required_shell_sessions, max_shell_sessions or 0)
        self._environment = operator_provisioner_environment(environment)
        check_provisioner_environment(self._environment)

    @property
    def provisioner_url(self) -> str:
        return self._provisioner_url

    @property
    def api_key(self) -> str:
        """Return the provisioner API key as normalized for request headers."""
        return self._api_key

    def _auth_headers(self) -> dict[str, str]:
        return {"X-API-Key": self._api_key} if self._api_key else {}

    def _safe_error_text(self, exc: object) -> str:
        """Error text with every spelling of the configured key scrubbed out.

        Transport errors from requests quote the offending header value, and
        ``raise_for_status()`` splices the server- or proxy-chosen reason phrase
        into its message, so the error text can echo the key in the encodings a
        proxy or HTML error page uses: raw, repr- or JSON-escaped (including
        ``\\/`` and ``\\uXXXX`` in any hex case), HTML-escaped, with any or all
        characters percent-encoded in any hex case (including unreserved ones
        and spaces as ``+``), or with whitespace collapsed to one line. These
        messages reach the error log and the model-visible tool result, so
        every such spelling is scrubbed in one pass; the marker itself is never
        re-scanned when the key is a substring of it. The validated listing
        field copied from an error body passes through here for the same
        reason.
        """
        return self._redact_secrets(str(exc))

    def _redact_secrets(self, text: str) -> str:
        """Replace every known spelling of the configured key with the marker.

        All spellings are matched in a single regex pass, longest first, so a
        replacement cannot create a new match and the marker is never rewritten.
        """
        if not self._api_key:
            return text
        key = self._api_key
        variants = {
            key,
            repr(key)[1:-1],
            html_escape(key),
            html_escape(key, quote=False),
        }
        json_spellings = {json.dumps(key)[1:-1], json.dumps(key, ensure_ascii=False)[1:-1]}
        # Some JSON encoders escape ``/`` as ``\/``; include that spelling too.
        json_spellings |= {dumped.replace("/", "\\/") for dumped in json_spellings if "/" in dumped}
        variants |= json_spellings
        # A log line may have collapsed the key's interior whitespace already.
        # Include the normalized form of every spelling so an escaped variant
        # such as ``a\t  b`` cannot survive as ``a\t b``.
        variants |= {self._normalize_error_body(variant) for variant in variants}
        variants.discard("")
        alternatives = [(variant, re.escape(variant)) for variant in variants]
        # A proxy may percent-encode any subset of characters, in any hex case.
        # Skip the pattern for a spelling this key cannot encode (a lone
        # surrogate from a bad config) rather than fail the error path itself.
        for variant in variants:
            try:
                alternatives.append((variant, _percent_encoded_pattern(variant)))
            except UnicodeEncodeError:
                continue
        alternatives.extend((dumped, _unicode_escape_case_pattern(dumped)) for dumped in json_spellings if _UNICODE_ESCAPE_RE.search(dumped))
        ordered = sorted(alternatives, key=lambda item: len(item[0]), reverse=True)
        pattern = re.compile("|".join(alternative for _, alternative in ordered))
        return pattern.sub(REDACTION_MARKER, text)

    @staticmethod
    def _normalize_error_body(text: str) -> str:
        """Printable single-line form: non-printable characters become spaces."""
        printable = "".join(ch if ch.isprintable() else " " for ch in text)
        return " ".join(printable.split())

    def _provisioner_listing_error_fields(self, response: object) -> str:
        """Validated machine-readable fields from a failed provisioner listing.

        Only a known ``error_code`` and a conservatively shaped ``sandbox_id``
        are copied. The free-form ``detail`` is not: a proxy in front of the
        provisioner can rewrite the body to echo the request headers in any
        encoding, and anticipating every echo is not tractable. The sandbox id
        comes from that same untrusted body, and the characters it allows are
        the ones a generated API key uses, so it is scrubbed of the configured
        key before it is copied. The error code needs no scrubbing: it is
        matched against a closed set.
        """
        try:
            payload = response.json()
        except Exception:
            # A deeply nested body raises RecursionError, and an exception
            # escaping this helper would replace the composed RuntimeError.
            return ""
        if not isinstance(payload, dict):
            return ""
        fields: list[str] = []
        error_code = payload.get("error_code")
        if isinstance(error_code, str) and error_code in _PROVISIONER_LISTING_ERROR_CODES:
            fields.append(f"error_code={error_code}")
        sandbox_id = payload.get("sandbox_id")
        if isinstance(sandbox_id, str) and _PROVISIONER_ERROR_SANDBOX_ID_RE.fullmatch(sandbox_id):
            fields.append(f"sandbox_id={self._safe_error_text(sandbox_id)}")
        return ", ".join(fields)

    def _requires_shell_capacity_replacement(self, payload: dict[str, object]) -> bool:
        if self._required_shell_sessions == 0:
            return False
        reported = payload.get("max_shell_sessions", _AIO_DEFAULT_MAX_SHELL_SESSIONS)
        try:
            return int(reported) < self._required_shell_sessions
        except (TypeError, ValueError):
            return True

    def _requires_bash_capacity_replacement(self, payload: dict) -> bool:
        if self._max_bash_sessions is None:
            return False
        reported = payload.get("max_bash_sessions")
        if type(reported) is not int or reported <= 0:
            # Unknown metadata is not proof that a healthy Pod needs deletion.
            raise RuntimeError("Provisioner did not report valid max_bash_sessions; upgrade the provisioner before admitting Bash commands")
        return reported < self._max_bash_sessions

    def _sandbox_info(self, payload: dict, sandbox_id: str, *, check_bash_capacity: bool = True) -> SandboxInfo:
        bash_replacement = check_bash_capacity and self._requires_bash_capacity_replacement(payload)
        broker = payload.get("lark_cli_broker")
        generation = payload.get("container_id")
        return SandboxInfo(
            sandbox_id=sandbox_id,
            sandbox_url=payload["sandbox_url"],
            container_id=generation if isinstance(generation, str) and generation else None,
            lark_cli_broker=broker if isinstance(broker, bool) else None,
            requires_replacement=self._requires_shell_capacity_replacement(payload) or bash_replacement,
        )

    # ── SandboxBackend interface ──────────────────────────────────────────

    def create(
        self,
        thread_id: str | None,
        sandbox_id: str,
        extra_mounts: list[tuple[str, str, bool]] | None = None,
        *,
        user_id: str | None = None,
        skills_container_path: str = DEFAULT_SKILLS_CONTAINER_PATH,
        provision_lark_cli_runtime: bool = False,
        provision_lark_cli_broker: bool = False,
    ) -> SandboxInfo:
        """Create a sandbox Pod + Service via the provisioner.

        Calls ``POST /api/sandboxes`` which creates a dedicated Pod +
        NodePort Service in k3s.
        """
        return self._provisioner_create(
            thread_id,
            sandbox_id,
            extra_mounts,
            user_id=user_id,
            skills_container_path=skills_container_path,
            provision_lark_cli_runtime=provision_lark_cli_runtime,
            provision_lark_cli_broker=provision_lark_cli_broker,
        )

    def destroy(self, info: SandboxInfo) -> None:
        """Destroy a sandbox Pod + Service via the provisioner."""
        self._provisioner_destroy(info.sandbox_id)

    def destroy_generation(self, info: SandboxInfo) -> None:
        """Delete a verified Pod and only the Service bound to that Pod UID."""
        if not info.generation:
            raise SandboxRecoveryDeferredError(info.sandbox_id, "could not verify the Pod UID for deletion")
        try:
            response = requests.delete(
                f"{self._provisioner_url}/api/sandboxes/{info.sandbox_id}/recovery",
                params={"pod_uid": info.generation},
                headers=self._auth_headers(),
                timeout=15,
                allow_redirects=False,
            )
            if response.status_code == 404:
                raise SandboxRecoveryDeferredError(info.sandbox_id, "requires an updated provisioner for generation-fenced recovery")
            if response.status_code == 409:
                raise SandboxRecoveryDeferredError(info.sandbox_id, "Pod or Service identity changed during recovery")
            response.raise_for_status()
            if not 200 <= response.status_code < 300:
                raise RuntimeError(f"Provisioner recovery delete returned unconfirmed HTTP {response.status_code} for sandbox {info.sandbox_id}")
        except requests.RequestException as exc:
            raise RuntimeError(f"Provisioner recovery delete failed for {info.sandbox_id}: {self._safe_error_text(exc)}") from None

    def is_alive(self, info: SandboxInfo) -> bool | None:
        """Check whether the sandbox Pod is running and its container is healthy."""
        return self._provisioner_is_alive(info.sandbox_id)

    def is_absent(self, sandbox_id: str) -> bool:
        """Require a Pod-presence attestation independent of Service readiness."""
        return self.inspect_runtime(sandbox_id) is None

    def wait_for_pod_removal(self, sandbox_id: str, *, expected_uid: str, timeout: float = 35.0) -> bool:
        """Wait until the name is absent, or the specified Pod has been replaced."""
        if not isinstance(expected_uid, str) or not expected_uid.strip():
            raise ValueError("An expected Pod UID is required before waiting for removal")
        deadline = time.monotonic() + timeout
        while True:
            current = self.inspect_runtime(sandbox_id)
            removed = current is None or (current.generation is not None and current.generation != expected_uid)
            if removed:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.5, remaining))

    def probe_instance(self, info: SandboxInfo) -> InstanceProbe:
        data = self._read_provisioner_status(info.sandbox_id)
        if data is None:
            # The Service may have vanished while the Pod is still running.
            pod = self.inspect_runtime(info.sandbox_id)
            return "gone" if pod is None else compare_generation(info, pod.container_id) or "unknown"
        if data.get("sandbox_id") != info.sandbox_id:
            return "unknown"
        identity = compare_generation(info, data.get("container_id"))
        if identity is not None:
            return identity
        phase = data.get("status")
        if phase in ("Failed", "Succeeded") or (phase == "Running" and data.get("sandbox_crash_looping") is True):
            return "stopped"
        if phase != "Running" or data.get("sandbox_url") != info.sandbox_url:
            return "unknown"
        return probe_endpoint(info)

    def inspect_runtime(self, sandbox_id: str) -> SandboxInfo | None:
        """Inspect Pod identity even when its Service is missing or unready."""
        try:
            response = requests.get(
                f"{self._provisioner_url}/api/sandboxes/{sandbox_id}/presence",
                headers=self._auth_headers(),
                timeout=10,
                allow_redirects=False,
            )
            response.raise_for_status()
            if response.status_code != 200:
                raise RuntimeError(f"Provisioner presence check returned unconfirmed HTTP {response.status_code} for sandbox {sandbox_id}")
            payload = response.json()
            if not isinstance(payload, dict) or payload.get("sandbox_id") != sandbox_id or not isinstance(payload.get("exists"), bool):
                raise RuntimeError(f"Provisioner did not attest Pod presence for sandbox {sandbox_id}")
            generation = payload.get("container_id")
            if generation is not None and (not isinstance(generation, str) or not generation):
                raise RuntimeError(f"Provisioner did not attest a valid Pod generation for sandbox {sandbox_id}")
            if payload["exists"] is False:
                if generation is not None:
                    raise RuntimeError(f"Provisioner reported a generation for absent sandbox {sandbox_id}")
                return None
            return SandboxInfo(sandbox_id, "", container_id=generation, lark_cli_broker=None)
        except (requests.RequestException, ValueError) as exc:
            # from None: the cause keeps the unredacted transport text, and
            # upstream logger.exception calls print the whole chain.
            raise RuntimeError(f"Could not inspect runtime for sandbox {sandbox_id}: {self._safe_error_text(exc)}") from None

    def discover(self, sandbox_id: str) -> SandboxInfo | None:
        """Discover an existing sandbox via the provisioner.

        A confirmed absence permits creation. An uncertain status defers
        acquisition. The provider checks policy before probing a candidate.
        """
        return self._provisioner_discover(sandbox_id)

    def probe_discovered(self, info: SandboxInfo) -> None:
        """Check the data plane before taking ownership from the previous Gateway."""
        if probe_endpoint(info) != "ready":
            raise SandboxRecoveryDeferredError(info.sandbox_id, "the sandbox endpoint is not ready")

    def recheck_discovered(self, info: SandboxInfo) -> None:
        """Verify the probed Pod and Service again under the new owner's lease."""
        current = self.discover(info.sandbox_id)
        if current is None:
            changed_fields = ["presence"]
        else:
            changed_fields = []
            if current.requires_replacement:
                changed_fields.append("requires_replacement")
            if current.generation != info.generation:
                changed_fields.append("generation")
            if current.sandbox_url != info.sandbox_url:
                changed_fields.append("sandbox_url")
            if current.lark_cli_broker is not info.lark_cli_broker:
                changed_fields.append("lark_cli_broker")
        if changed_fields:
            logger.debug("Cold adoption recheck deferred for sandbox %s after changes to %s", info.sandbox_id, tuple(changed_fields))
            raise SandboxRecoveryDeferredError(info.sandbox_id, "the Pod or its Service changed during the readiness probe")

    def list_running(self) -> list[SandboxInfo]:
        """Return all sandboxes currently managed by the provisioner.

        Calls ``GET /api/sandboxes`` so that ``AioSandboxProvider._reconcile_orphans()``
        can adopt pods that were created by a previous process and were never
        explicitly destroyed.
        Without this, a process restart silently orphans all existing k8s Pods —
        they stay running forever because the idle checker only
        tracks in-process state.

        Returns an empty list only after a successful enumeration that found no
        sandbox. A transport failure or an untrustworthy response raises
        ``RuntimeError`` so reconciliation does not read it as an empty fleet.
        """
        return self._provisioner_list()

    # ── Provisioner API calls ─────────────────────────────────────────────

    def _provisioner_list(self) -> list[SandboxInfo]:
        """GET /api/sandboxes → list running sandboxes.

        Returns an empty list only when the provisioner confirmed an empty
        sandbox list with HTTP 200. A transport failure, an unparseable body,
        an untrustworthy top-level shape, a ``count`` that does not match the
        returned entries, or any unusable entry raises ``RuntimeError``; callers
        must not read those as an empty fleet. A partial list is not a complete
        enumeration either: an entry that dropped out here would lose its
        reconciliation grace timer while its sibling kept the tick alive.
        """
        try:
            # requests follows redirects by default and would forward the
            # custom X-API-Key header to the redirect target; only a direct
            # 200 from the provisioner confirms the listing.
            resp = requests.get(
                f"{self._provisioner_url}/api/sandboxes",
                headers=self._auth_headers(),
                timeout=10,
                allow_redirects=False,
            )
            resp.raise_for_status()
            if resp.status_code != 200:
                raise RuntimeError(f"Provisioner list_running returned HTTP {resp.status_code}, not a confirmed 200 listing")
            data = resp.json()
            if not isinstance(data, dict):
                raise RuntimeError(f"Provisioner list_running returned non-dict payload: {type(data).__name__}")
            if "sandboxes" not in data:
                raise RuntimeError("Provisioner list_running response has no sandboxes field")

            sandboxes = data["sandboxes"]
            if not isinstance(sandboxes, list):
                raise RuntimeError(f"Provisioner list_running returned non-list sandboxes: {type(sandboxes).__name__}")
            if "count" not in data:
                raise RuntimeError("Provisioner list_running response has no count field")
            if type(data["count"]) is not int or data["count"] != len(sandboxes):
                raise RuntimeError("Provisioner list_running count does not match the sandboxes returned")

            infos: list[SandboxInfo] = []
            for index, sandbox in enumerate(sandboxes):
                if not isinstance(sandbox, dict):
                    raise RuntimeError(f"Provisioner list_running entry {index} is not an object: {type(sandbox).__name__}")

                sandbox_id = sandbox.get("sandbox_id")
                sandbox_url = sandbox.get("sandbox_url")
                if not (isinstance(sandbox_id, str) and sandbox_id and isinstance(sandbox_url, str) and sandbox_url):
                    raise RuntimeError(f"Provisioner list_running entry {index} is missing a usable sandbox_id or sandbox_url")
                infos.append(self._sandbox_info(sandbox, sandbox_id))

            logger.info("Provisioner list_running: %d sandbox(es) found", len(infos))
            return infos
        except requests.RequestException as exc:
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None)
            if status_code is not None and status_code != 200:
                message = f"Provisioner list_running failed: HTTP {status_code}"
                fields = self._provisioner_listing_error_fields(response)
                if fields:
                    message = f"{message} ({fields})"
            else:
                message = f"Provisioner list_running failed: {self._safe_error_text(exc)}"
            raise RuntimeError(message) from None
        except ValueError as exc:
            # A plain decode error carries no response object to classify; scrub
            # the error text on its own. A requests JSONDecodeError arrives
            # through the RequestException branch above with no status to use.
            raise RuntimeError(f"Provisioner list_running failed: {self._safe_error_text(exc)}") from None

    def _provisioner_create(
        self,
        thread_id: str | None,
        sandbox_id: str,
        extra_mounts: list[tuple[str, str, bool]] | None = None,
        *,
        user_id: str | None = None,
        skills_container_path: str = DEFAULT_SKILLS_CONTAINER_PATH,
        provision_lark_cli_runtime: bool = False,
        provision_lark_cli_broker: bool = False,
    ) -> SandboxInfo:
        """POST /api/sandboxes → create Pod + Service."""
        effective_user_id = user_id or get_effective_user_id()
        include_legacy_skills = user_should_see_legacy_skills(effective_user_id)
        normalized_skills_container_path = _normalize_skills_container_path(skills_container_path)
        payload = {
            "sandbox_id": sandbox_id,
            "thread_id": sandbox_data_thread_id(thread_id) if thread_id is not None else None,
            "user_id": effective_user_id,
            "include_legacy_skills": include_legacy_skills,
            "skills_container_path": normalized_skills_container_path,
            "provision_lark_cli_runtime": provision_lark_cli_runtime,
            "provision_lark_cli_broker": provision_lark_cli_broker,
        }
        if self._max_shell_sessions is not None:
            payload["max_shell_sessions"] = self._max_shell_sessions
        if self._max_bash_sessions is not None:
            payload["max_bash_sessions"] = self._max_bash_sessions
        if self._environment:
            payload["environment"] = dict(self._environment)
        provisioner_extra_mounts = _provisioner_extra_mounts_payload(
            extra_mounts,
            skills_container_path=normalized_skills_container_path,
            provision_lark_cli_runtime=provision_lark_cli_runtime,
            provision_lark_cli_broker=provision_lark_cli_broker,
        )
        if provisioner_extra_mounts:
            payload["extra_mounts"] = provisioner_extra_mounts
        try:
            resp = requests.post(
                f"{self._provisioner_url}/api/sandboxes",
                json=payload,
                headers=self._auth_headers(),
                timeout=30,
                allow_redirects=False,
            )
            resp.raise_for_status()
            # raise_for_status() accepts 1xx/3xx. A final response that is not
            # a confirmed 2xx means the provisioner may not have created the
            # Pod, so it stays on the ordinary failure path with no rollback.
            if not 200 <= resp.status_code < 300:
                logger.error(f"Provisioner create returned unconfirmed HTTP {resp.status_code} for {sandbox_id}")
                raise RuntimeError(f"Provisioner create returned unconfirmed HTTP {resp.status_code} for sandbox {sandbox_id}")
            # A confirmed 2xx response means the provisioner may already have
            # created the Pod. If the body is read completely but its JSON or
            # shape is unusable, roll back through SandboxCreationError
            # (ownership-fenced cleanup by sandbox_id) instead of letting it
            # escape as an ordinary error that skips rollback or waits out the
            # readiness timeout before rolling back. Body-read failures
            # surface inside requests.post() and keep the existing transport
            # and HTTP-status failure path, which deliberately does not roll
            # back: the outcome is unknown there, so the provisioner-side
            # idempotent create and orphan sweep own the cleanup.
            try:
                data = resp.json()
            except ValueError as exc:
                # requests raises JSONDecodeError, which is also a
                # RequestException; catch it before the outer handler below
                # turns a possibly-created sandbox into a plain RuntimeError.
                raise SandboxCreationError(
                    f"Provisioner returned HTTP {resp.status_code} for sandbox {sandbox_id} with invalid JSON: {self._safe_error_text(exc)}",
                    info=SandboxInfo(sandbox_id, ""),
                ) from None
            if not isinstance(data, dict):
                raise SandboxCreationError(
                    f"Provisioner returned HTTP {resp.status_code} for sandbox {sandbox_id} with a non-object payload ({type(data).__name__})",
                    info=SandboxInfo(sandbox_id, ""),
                )
            sandbox_url = data.get("sandbox_url")
            if not isinstance(sandbox_url, str) or not sandbox_url or sandbox_url != sandbox_url.strip():
                raise SandboxCreationError(
                    f"Provisioner returned HTTP {resp.status_code} for sandbox {sandbox_id} without a usable sandbox_url",
                    info=SandboxInfo(sandbox_id, ""),
                )
            if not _is_usable_sandbox_url(sandbox_url):
                raise SandboxCreationError(
                    f"Provisioner returned HTTP {resp.status_code} for sandbox {sandbox_id} with an invalid sandbox_url",
                    info=SandboxInfo(sandbox_id, ""),
                )
            info = self._sandbox_info(data, sandbox_id, check_bash_capacity=False)
            try:
                insufficient_bash = self._requires_bash_capacity_replacement(data)
            except RuntimeError as exc:
                raise SandboxCreationError(str(exc), info=info) from exc
            if insufficient_bash:
                raise SandboxCreationError(f"Provisioner returned sandbox {sandbox_id} with insufficient Bash-session capacity", info=info)
            if self._max_shell_sessions is not None and "max_shell_sessions" not in data:
                raise SandboxCreationError("Provisioner did not report max_shell_sessions; Gateway/provisioner version skew prevents shell-capacity validation", info=info)
            if self._requires_shell_capacity_replacement(data):
                raise SandboxCreationError(f"Provisioner returned sandbox {sandbox_id} with insufficient shell-session capacity", info=info)
            if provision_lark_cli_runtime or provision_lark_cli_broker:
                if data.get("lark_cli_broker") is not provision_lark_cli_broker:
                    raise SandboxCreationError(
                        f"Provisioner returned sandbox {sandbox_id} with unverified or incompatible Lark broker mode",
                        info=info,
                    )
            logger.info(f"Provisioner created sandbox {sandbox_id}: sandbox_url={data['sandbox_url']}")
            return info
        except requests.RequestException as exc:
            self._drop_cached_lark_broker_mode_on_conflict(exc)
            logger.error(f"Provisioner create failed for {sandbox_id}: {self._safe_error_text(exc)}")
            raise RuntimeError(f"Provisioner create failed: {self._safe_error_text(exc)}") from None

    def _drop_cached_lark_broker_mode_on_conflict(self, exc: requests.RequestException) -> None:
        """Honor the provisioner's capability-refresh marker on create conflicts.

        A 409/503 carrying the marker means the requested lark provisioning mode
        conflicts with the provisioner's *current* configuration (e.g. the broker
        image was added or removed after this process cached its capability
        observation). Dropping that observation makes the next acquire re-probe
        instead of repeating the same failure until the cache TTL — up to 300s
        for a confirmed non-broker — expires. Coordination 409s (capacity,
        incompatible existing Pod, still terminating) carry no marker and leave
        the cache untouched.
        """
        response = getattr(exc, "response", None)
        if response is None:
            return
        try:
            marked = response.headers.get(PROVISIONER_CAPABILITY_REFRESH_HEADER) == PROVISIONER_CAPABILITY_REFRESH_LARK_BROKER
        except Exception:
            return
        if marked:
            invalidate_cached_lark_broker_mode(self._provisioner_url, self._api_key)

    def _provisioner_destroy(self, sandbox_id: str) -> None:
        """DELETE /api/sandboxes/{sandbox_id} → destroy Pod + Service."""
        try:
            resp = requests.delete(
                f"{self._provisioner_url}/api/sandboxes/{sandbox_id}",
                headers=self._auth_headers(),
                timeout=15,
                allow_redirects=False,
            )
            if resp.status_code != 404:
                resp.raise_for_status()
                if not 200 <= resp.status_code < 300:
                    raise RuntimeError(f"Provisioner destroy returned unconfirmed HTTP {resp.status_code} for sandbox {sandbox_id}")
            logger.info(f"Provisioner destroyed sandbox {sandbox_id}")
        except requests.RequestException as exc:
            raise RuntimeError(f"Provisioner destroy failed for {sandbox_id}: {self._safe_error_text(exc)}") from None

    def _provisioner_is_alive(self, sandbox_id: str) -> bool | None:
        data = self._read_provisioner_status(sandbox_id)
        if data is None:
            # A missing Service does not attest that the Pod is gone.
            if self.is_absent(sandbox_id):
                return False
            raise SandboxRecoveryDeferredError(sandbox_id, "has a Pod but no ready Service")
        phase = data.get("status")
        if phase in ("Pending", "Terminating"):
            raise SandboxRecoveryDeferredError(sandbox_id, f"Pod is {phase.lower()}")
        if phase == "Running":
            return data.get("sandbox_crash_looping") is not True
        if phase in ("Failed", "Succeeded"):
            return False
        return None

    def _read_provisioner_status(self, sandbox_id: str) -> dict | None:
        try:
            resp = requests.get(
                f"{self._provisioner_url}/api/sandboxes/{sandbox_id}",
                headers=self._auth_headers(),
                timeout=10,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise RuntimeError(f"Provisioner health check failed for {sandbox_id}: {self._safe_error_text(exc)}") from None

        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            # The upstream body can echo request headers or proxy diagnostics,
            # and this error is logged by _check_tracked_sandbox_alive; report
            # the operation and status without copying it.
            raise RuntimeError(f"Provisioner health check failed for {sandbox_id}: HTTP {resp.status_code}")

        data = resp.json()
        if not isinstance(data, dict):
            raise RuntimeError(f"Invalid provisioner status for sandbox {sandbox_id}")
        return data

    def _provisioner_discover(self, sandbox_id: str) -> SandboxInfo | None:
        """Return a candidate, or None only when the Pod is confirmed absent."""
        try:
            data = self._read_provisioner_status(sandbox_id)
            if data is None:
                if self.is_absent(sandbox_id):
                    return None
                raise SandboxRecoveryDeferredError(sandbox_id, "the Pod still exists without a usable Service")
        except (RuntimeError, ValueError) as exc:
            logger.debug("Provisioner discovery failed for %s: %s", sandbox_id, self._safe_error_text(exc))
            raise SandboxRecoveryDeferredError(sandbox_id, "could not verify Pod status or presence") from None

        missing = [field for field in ("pod_ready", "service_pod_uid") if field not in data]
        if missing:
            raise SandboxRecoveryDeferredError(sandbox_id, f"provisioner is missing cold-adoption fields ({', '.join(missing)}); upgrade the provisioner before the Gateway")
        phase = data.get("status")
        if phase not in ("Running", "Failed", "Succeeded"):
            raise SandboxRecoveryDeferredError(sandbox_id, "the Pod is not running")
        uid = data.get("container_id")
        if data.get("sandbox_id") != sandbox_id or not isinstance(uid, str) or not uid.strip():
            raise SandboxRecoveryDeferredError(sandbox_id, "Pod identity is unverified; check the provisioner response for this sandbox")
        if data.get("service_pod_uid") != uid:
            raise SandboxRecoveryDeferredError(sandbox_id, "Service binding is unverified. Check its creation-time Pod UID, deletion state, managed labels and selector. Missing or stale proof requires operator-coordinated replacement")
        url = data.get("sandbox_url")
        if not isinstance(url, str) or not _is_usable_sandbox_url(url):
            raise SandboxRecoveryDeferredError(sandbox_id, "invalid sandbox endpoint")
        try:
            reject_url_userinfo(AnyHttpUrl(url))
        except ValueError:
            raise SandboxRecoveryDeferredError(sandbox_id, "expected a sandbox Service origin") from None
        origin = urlsplit(url)
        if origin.path not in ("", "/") or origin.query or origin.fragment:
            raise SandboxRecoveryDeferredError(sandbox_id, "expected a sandbox Service origin")
        # Unknown capacity is neither permission to reuse nor proof of a
        # policy mismatch. Only demand capacities the Gateway enforces.
        for field, required in (("max_shell_sessions", self._required_shell_sessions > 0), ("max_bash_sessions", self._max_bash_sessions is not None)):
            value = data.get(field)
            if required and (type(value) is not int or value <= 0):
                raise SandboxRecoveryDeferredError(sandbox_id, f"invalid or missing {field}. Check the Pod capacity and upgrade the provisioner before the Gateway")
        info = self._sandbox_info(data, sandbox_id)
        if phase in ("Failed", "Succeeded") or data.get("sandbox_crash_looping") is True:
            # Discovery is read-only. The provider rechecks this observation
            # under the ownership lease before retiring this specific UID.
            info.pending_recovery = PendingRecovery(SandboxFailureEvidence.SUSPECT)
            info.requires_replacement = True
        elif data.get("pod_ready") is not True or data.get("sandbox_crash_looping") is not False:
            raise SandboxRecoveryDeferredError(sandbox_id, "Pod is not ready; wait for its sandbox container and Pod readiness conditions")
        return info
