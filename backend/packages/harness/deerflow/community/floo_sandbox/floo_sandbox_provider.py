"""``FlooSandboxProvider`` — DeerFlow :class:`SandboxProvider` backed by Floo.

Integrates `Floo <https://getfloo.com>`_ sandboxes as a DeerFlow sandbox
backend, modeled on ``community/tenki`` and ``community/e2b_sandbox``. Each
sandbox is an isolated Floo sandbox whose files live in a workspace (no
machine is attached until a command runs); the provider creates one per
``(user, thread)`` scope and reuses it within the process until release.

Config is read off :class:`SandboxConfig` (``extra="allow"``), so Floo keys
may appear under ``sandbox:`` in ``config.yaml`` even though they are not
declared on the model — see this package's ``__init__`` docstring for the
full set.

The Floo SDK is imported lazily (``_import_sdk``) so the harness — and every
other provider — installs without ``floo-sandbox``; the dependency is only
needed once this provider is selected. The SDK signs in with the
``FLOO_API_KEY`` environment variable (plus ``FLOO_ORG_ID`` for a person's
key); a key set in config is exported under that name before the first
sandbox is created, and ``FLOO_KEY`` is accepted as an alias when
``FLOO_API_KEY`` is unset.
"""

from __future__ import annotations

import atexit
import logging
import os
import shlex
import threading
import uuid
from typing import Any

from deerflow.config import get_app_config
from deerflow.sandbox.acquire_serialization import AcquireSerializer
from deerflow.sandbox.identity import derive_sandbox_scope_token
from deerflow.sandbox.sandbox import Sandbox, _validate_extra_env
from deerflow.sandbox.sandbox_provider import SandboxProvider

from deerflow.community.provider_credentials import resolve_api_key

from .floo_sandbox import DEFAULT_FLOO_HOME_DIR, FlooSandbox

logger = logging.getLogger(__name__)

_SANDBOX_NAME_PREFIX = "deer-flow-floo-"
DEFAULT_APP_NAME = "deer-flow"
# Floo sandboxes default to a 300 second lifetime in the SDK; a research run
# needs much longer. DeerFlow owns the lifecycle here (release terminates),
# so ask for a lifetime that comfortably outlives a run.
DEFAULT_SANDBOX_TIMEOUT = 4 * 60 * 60
_BOOTSTRAP_TIMEOUT = 30.0


def _bootstrap_script(home_dir: str) -> str:
    """Materialise DeerFlow's virtual path layout inside the sandbox.

    Mirrors ``community/tenki``: create the real backing directories under the
    writable home dir and symlink ``/mnt/user-data`` to it so commands using
    the documented ``/mnt/...`` paths work. Best-effort; the file APIs keep
    working via :meth:`FlooSandbox._resolve_path`'s home remap either way.
    """
    home = shlex.quote(home_dir)
    return (
        f"mkdir -p {home}/workspace {home}/uploads {home}/outputs; "
        f"if [ ! -e /mnt/user-data ] || [ -L /mnt/user-data ]; then "
        f"  ln -sfn {home} /mnt/user-data 2>/dev/null || true; "
        f"fi; "
        f"echo BOOTSTRAP_OK"
    )


def _import_sdk() -> Any:
    """Import the Floo sandbox SDK lazily.

    Kept out of module import so the harness (and every other provider)
    installs without ``floo-sandbox``; the dependency is only needed once
    this provider is selected.
    """
    try:
        import floo_sandbox
    except ImportError as e:  # pragma: no cover - depends on the optional dependency
        raise ImportError("FlooSandboxProvider requires the 'floo-sandbox' package. Install it with: pip install floo-sandbox") from e
    return floo_sandbox


class FlooSandboxProvider(SandboxProvider):
    """Run each DeerFlow sandbox as a Floo sandbox."""

    uses_thread_data_mounts = False
    needs_upload_permission_adjustment = True

    @staticmethod
    def _sandbox_id(thread_id: str, user_id: str) -> str:
        """Deterministic sandbox ID from user/thread scope (as in tenki/e2b)."""
        return derive_sandbox_scope_token(user_id=user_id, thread_id=thread_id)

    # ── Provider lifecycle ───────────────────────────────────────────────

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sandboxes: dict[str, FlooSandbox] = {}
        self._thread_sandboxes: dict[tuple[str, str], str] = {}
        self._acquire_serializer: AcquireSerializer[str] = AcquireSerializer(thread_name_prefix="floo-acquire-wait")
        self._shutdown_called = False
        self._config = self._load_config()
        atexit.register(self._shutdown_at_exit)

    def _load_config(self) -> dict[str, Any]:
        sandbox_config = get_app_config().sandbox

        def _opt(name: str, default: Any = None) -> Any:
            return getattr(sandbox_config, name, default)

        environment = dict(_opt("environment") or {})
        _validate_extra_env(environment)
        timeout = _opt("sandbox_timeout")
        return {
            # None → the SDK falls back to FLOO_API_KEY (or the FLOO_KEY alias).
            "api_key": resolve_api_key(_opt("api_key")),
            "org_id": _opt("org_id"),
            "app_name": _opt("app_name") or DEFAULT_APP_NAME,
            "image": _opt("image"),  # None → the SDK's default Debian slim image
            "home_dir": _opt("home_dir") or DEFAULT_FLOO_HOME_DIR,
            "sandbox_timeout": int(timeout) if timeout is not None else DEFAULT_SANDBOX_TIMEOUT,
            "environment": environment,
        }

    def _prepare_sdk_auth(self) -> None:
        """Export the configured key under the name the Floo SDK reads.

        The SDK reads ``FLOO_API_KEY`` (and ``FLOO_ORG_ID`` for a person's
        key) from the environment at call time; there is no client object to
        hand a token to. A config key wins over the environment; ``FLOO_KEY``
        is honoured as an alias when ``FLOO_API_KEY`` is unset.
        """
        api_key = self._config["api_key"] or os.environ.get("FLOO_API_KEY") or os.environ.get("FLOO_KEY")
        if api_key:
            os.environ["FLOO_API_KEY"] = api_key
        org_id = self._config["org_id"] or os.environ.get("FLOO_ORG_ID")
        if org_id:
            os.environ["FLOO_ORG_ID"] = str(org_id)

    @staticmethod
    def _thread_key(thread_id: str, user_id: str | None) -> tuple[str, str]:
        return (user_id or "", thread_id)

    @classmethod
    def _sandbox_name(cls, sandbox_id: str) -> str:
        return f"{_SANDBOX_NAME_PREFIX}{sandbox_id}"

    def _invalidate_sandbox(self, sandbox_id: str, reason: str, *, expected_sandbox: FlooSandbox | None = None) -> None:
        """Destroy and deregister a sandbox after a terminal failure."""
        to_close: FlooSandbox | None = None
        with self._lock:
            current = self._sandboxes.get(sandbox_id)
            if expected_sandbox is not None and current is not expected_sandbox:
                logger.debug("Ignoring late terminal failure from replaced Floo sandbox %s: %s", sandbox_id, reason)
                return
            to_close = self._sandboxes.pop(sandbox_id, None)
            for key in [k for k, sid in self._thread_sandboxes.items() if sid == sandbox_id]:
                self._thread_sandboxes.pop(key, None)
        if to_close is None:
            logger.warning("Floo sandbox %s failed terminally but was not tracked: %s", sandbox_id, reason)
            return
        logger.warning("Invalidating Floo sandbox %s after terminal failure: %s", sandbox_id, reason)
        try:
            to_close.close()
        except Exception as e:
            logger.warning("Error closing Floo sandbox %s: %s", sandbox_id, e)

    # ── Acquire / release ────────────────────────────────────────────────

    def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
        if thread_id is None:
            sandbox_id = str(uuid.uuid4())[:8]
            sandbox = self._create_sandbox(sandbox_id)
            with self._lock:
                self._sandboxes[sandbox.id] = sandbox
            return sandbox.id

        key = self._thread_key(thread_id, user_id)
        sandbox_id = self._sandbox_id(thread_id, user_id or "")
        with self._acquire_serializer.hold(sandbox_id):
            with self._lock:
                existing = self._thread_sandboxes.get(key)
                if existing is not None and existing in self._sandboxes:
                    return existing
            sandbox = self._create_sandbox(sandbox_id)
            with self._lock:
                self._sandboxes[sandbox.id] = sandbox
                self._thread_sandboxes[key] = sandbox.id
            return sandbox.id

    def _create_sandbox(self, sandbox_id: str) -> FlooSandbox:
        self._prepare_sdk_auth()
        sdk = _import_sdk()
        app = sdk.App.lookup(self._config["app_name"], create_if_missing=True)
        image_tag = self._config["image"]
        image = sdk.Image.from_registry(image_tag) if image_tag else sdk.Image.debian_slim()
        remote = sdk.Sandbox.create(
            app=app,
            name=self._sandbox_name(sandbox_id),
            image=image,
            env=self._config["environment"] or None,
            timeout=self._config["sandbox_timeout"],
        )

        sandbox = FlooSandbox(
            sandbox_id,
            remote,
            default_env=self._config["environment"],
            home_dir=self._config["home_dir"],
            on_terminal_failure=lambda failed_id, reason: self._invalidate_sandbox(failed_id, reason, expected_sandbox=sandbox),
        )
        # Materialise DeerFlow's virtual path layout under the writable home.
        # Best-effort: on failure the file APIs still work via the home remap.
        try:
            result = sandbox.execute_command(_bootstrap_script(self._config["home_dir"]), timeout=_BOOTSTRAP_TIMEOUT)
            if "BOOTSTRAP_OK" not in result:
                logger.warning("Floo bootstrap for %s did not confirm: %s", sandbox_id, result)
        except Exception as e:
            logger.warning("Floo bootstrap for %s raised: %s", sandbox_id, e)
        logger.info("Created Floo sandbox %s (name=%s)", sandbox_id, self._sandbox_name(sandbox_id))
        return sandbox

    def get(self, sandbox_id: str) -> Sandbox | None:
        with self._lock:
            return self._sandboxes.get(sandbox_id)

    def get_scoped(
        self,
        sandbox_id: str,
        *,
        thread_id: str,
        user_id: str,
    ) -> Sandbox | None:
        """Return the sandbox only when it belongs to this (user, thread)."""
        with self._lock:
            if self._thread_sandboxes.get(self._thread_key(thread_id, user_id)) != sandbox_id:
                return None
            return self._sandboxes.get(sandbox_id)

    def release(self, sandbox_id: str) -> None:
        """Release a sandbox: terminate it and drop it from the registry.

        Unlike tenki/e2b there is no warm pool in this first version: Floo
        sandboxes keep their files in the workspace, but a terminated
        sandbox's live session cannot be reattached by name through the
        provider contract modelled here, so release is a full teardown and
        the next acquire for the scope creates a fresh sandbox.
        """
        with self._lock:
            sandbox = self._sandboxes.pop(sandbox_id, None)
            for key in [k for k, sid in self._thread_sandboxes.items() if sid == sandbox_id]:
                self._thread_sandboxes.pop(key, None)
        if sandbox is None:
            return
        try:
            sandbox.close()
        except Exception as e:
            logger.warning("Error closing Floo sandbox %s on release: %s", sandbox_id, e)
        logger.info("Released Floo sandbox %s (terminated)", sandbox_id)

    def reset(self) -> None:
        """Terminate tracked sandboxes so config changes take effect cleanly."""
        with self._lock:
            sandboxes = list(self._sandboxes.values())
            self._sandboxes.clear()
            self._thread_sandboxes.clear()
            self._acquire_serializer.close()
        for sandbox in sandboxes:
            try:
                sandbox.close()
            except Exception as e:
                logger.warning("Error closing Floo sandbox %s on reset: %s", sandbox.id, e)

    def _shutdown_at_exit(self) -> None:
        try:
            self.shutdown()
        except Exception as e:
            logger.warning("Floo provider shutdown at exit failed: %s", e)

    def shutdown(self) -> None:
        with self._lock:
            if self._shutdown_called:
                return
            self._shutdown_called = True
            sandboxes = list(self._sandboxes.values())
            self._sandboxes.clear()
            self._thread_sandboxes.clear()
            self._acquire_serializer.close()
        for sandbox in sandboxes:
            try:
                sandbox.close()
            except Exception as e:
                logger.warning("Error closing Floo sandbox %s on shutdown: %s", sandbox.id, e)
