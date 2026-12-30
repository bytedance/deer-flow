import hashlib
import logging
import mimetypes
from collections.abc import Mapping
from pathlib import Path
from stat import S_ISREG
from typing import Annotated

from langchain.tools import InjectedToolCallId
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.types import Command, Overwrite

from deerflow.agents.thread_state import ThreadDataState, ViewedImageData
from deerflow.config.paths import VIRTUAL_PATH_PREFIX
from deerflow.sandbox.download import MAX_IMAGE_BYTES as _MAX_IMAGE_BYTES
from deerflow.tools.types import Runtime
from deerflow.utils.image_format import IMAGE_EXTENSION_TO_MIME, detect_image_mime

logger = logging.getLogger(__name__)

VIEW_IMAGE_SUCCESS_TEXT = "Successfully read image"

_ALLOWED_IMAGE_VIRTUAL_ROOTS = (
    f"{VIRTUAL_PATH_PREFIX}/workspace",
    f"{VIRTUAL_PATH_PREFIX}/uploads",
    f"{VIRTUAL_PATH_PREFIX}/outputs",
)
_ALLOWED_IMAGE_VIRTUAL_ROOTS_TEXT = ", ".join(_ALLOWED_IMAGE_VIRTUAL_ROOTS)


def _is_user_data_image_virtual_path(image_path: str) -> bool:
    return any(image_path == root or image_path.startswith(f"{root}/") for root in _ALLOWED_IMAGE_VIRTUAL_ROOTS)


def _is_allowed_image_virtual_path(image_path: str, *, require_host_exists: bool = True) -> bool:
    if _is_user_data_image_virtual_path(image_path):
        return True
    from deerflow.sandbox.tools import is_custom_mount_virtual_path

    return is_custom_mount_virtual_path(image_path, require_host_exists=require_host_exists)


def _sanitize_image_error(error: Exception, thread_data: ThreadDataState | None) -> str:
    from deerflow.sandbox.tools import mask_custom_mount_paths_in_output, mask_local_paths_in_output

    masked = mask_local_paths_in_output(f"{type(error).__name__}: {error}", thread_data)
    return mask_custom_mount_paths_in_output(masked)


def _get_thread_id(runtime: Runtime) -> str | None:
    """Resolve advisory blob provenance without depending on ambient config."""
    context = getattr(runtime, "context", None)
    if isinstance(context, Mapping):
        thread_id = context.get("thread_id")
        if isinstance(thread_id, str) and thread_id:
            return thread_id
    config = getattr(runtime, "config", None)
    configurable = config.get("configurable") if isinstance(config, Mapping) else None
    thread_id = configurable.get("thread_id") if isinstance(configurable, Mapping) else None
    return thread_id if isinstance(thread_id, str) and thread_id else None


def _is_file_not_found_error(error: BaseException) -> bool:
    """Recognize an explicit missing-file signal through provider wrappers.

    ``Sandbox.download_file`` promises ``OSError`` for read failures, while
    remote SDKs expose missing paths in different explicit forms: builtin or
    provider-defined ``FileNotFoundError`` types, E2B's
    ``FileNotFoundException``, and HTTP-style exceptions carrying
    ``status_code == 404``. Walk only explicit ``raise ... from`` causes so an
    unrelated exception being handled when a transport failure is raised cannot
    accidentally authorize historical host recovery. Error-message strings are
    deliberately never parsed.
    """

    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        error_type = type(current)
        if isinstance(current, FileNotFoundError) or error_type.__name__ == "FileNotFoundError":
            return True
        if error_type.__name__ == "FileNotFoundException" and error_type.__module__.split(".", 1)[0] == "e2b":
            return True
        if getattr(current, "status_code", None) == 404:
            return True
        current = current.__cause__
    return False


def _read_verified_host_copy(
    actual_path: str | Path,
    *,
    expected_size: int,
    expected_sha256: str,
) -> bytes | None:
    """Read a synchronized host image only when it matches prior metadata."""

    path = Path(actual_path)
    try:
        if not path.exists() or not path.is_file():
            return None
        size = path.stat().st_size
        if size != expected_size or size > _MAX_IMAGE_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) != size:
        return None
    if hashlib.sha256(data).hexdigest() != expected_sha256:
        return None
    return data


def _is_remote_sandbox_provider_configured() -> bool:
    """Return True when the configured or initialized sandbox provider is non-local."""
    from deerflow.config.sandbox_config import is_local_sandbox_use
    from deerflow.sandbox.local.local_sandbox_provider import LocalSandboxProvider
    from deerflow.sandbox.sandbox_provider import get_initialized_sandbox_provider

    try:
        from deerflow.config import get_app_config

        sandbox_cfg = getattr(get_app_config(), "sandbox", None)
        sandbox_use = getattr(sandbox_cfg, "use", "")
        if isinstance(sandbox_use, str) and sandbox_use.strip() and not is_local_sandbox_use(sandbox_use):
            return True
    except Exception:
        # Lightweight embeddings and tests may run without an app config loaded;
        # fall through to the initialized-provider check below.
        pass

    initialized = get_initialized_sandbox_provider()
    return initialized is not None and not isinstance(initialized, LocalSandboxProvider)


def _needs_remote_sandbox_acquire(runtime: Runtime, image_path: str) -> bool:
    """Return True when ``view_image`` should acquire or reacquire a remote sandbox."""
    from deerflow.sandbox.local.local_sandbox_provider import LocalSandboxProvider
    from deerflow.sandbox.overwrite import unwrap_sandbox
    from deerflow.sandbox.sandbox_provider import get_sandbox_provider
    from deerflow.sandbox.tools import (
        _reject_path_traversal,
        is_custom_mount_virtual_path,
        is_local_sandbox,
    )

    try:
        _reject_path_traversal(image_path)
    except PermissionError:
        return False

    if _is_user_data_image_virtual_path(image_path):
        # Embedded uploads live in the thread's local directory, which a remote
        # sandbox without a shared mount may not contain. Keep first-call
        # user-data reads on the thread-local path.
        return False
    if not is_custom_mount_virtual_path(image_path, require_host_exists=False):
        return False

    if Path(image_path).suffix.lower() not in IMAGE_EXTENSION_TO_MIME:
        return False

    state = getattr(runtime, "state", None) or {}
    sandbox_state, _ = unwrap_sandbox(state.get("sandbox"))
    sandbox_id = sandbox_state.get("sandbox_id") if isinstance(sandbox_state, dict) else None
    if sandbox_id is None:
        return _is_remote_sandbox_provider_configured()
    if is_local_sandbox(runtime):
        return False

    provider = get_sandbox_provider()
    if provider.get(sandbox_id) is not None:
        return False
    return not isinstance(provider, LocalSandboxProvider) or _is_remote_sandbox_provider_configured()


def _capacity_error_result(runtime: Runtime, error: Exception, tool_call_id: str) -> Command:
    from deerflow.sandbox.tools import _sandbox_capacity_result

    result = _sandbox_capacity_result(runtime, error, "view_image")
    if isinstance(result, ToolMessage):
        message = result if result.tool_call_id == tool_call_id else result.model_copy(update={"tool_call_id": tool_call_id})
    else:
        message = ToolMessage(result, name="view_image", tool_call_id=tool_call_id, status="error")
    return Command(update={"messages": [message]})


def _view_image(
    runtime: Runtime,
    image_path: str,
    tool_call_id: Annotated[str, InjectedToolCallId],
) -> Command:
    """Read an image file.

    Use this tool to read an image file and make it available for display.

    When to use the view_image tool:
    - When you need to view an image file.

    When NOT to use the view_image tool:
    - For non-image files (use present_files instead)
    - For multiple files at once (use present_files instead)

    Args:
        image_path: Absolute virtual path to the image file (under /mnt/user-data or a configured custom mount). Common formats supported: jpg, jpeg, png, webp, gif.
    """
    from deerflow.sandbox.tools import sandbox_authorization_scope

    with sandbox_authorization_scope(runtime):
        return _view_image_authorized(runtime, image_path, tool_call_id)


def _missing_image_result(image_path: str, tool_call_id: str) -> Command:
    return Command(
        update={"messages": [ToolMessage(f"Error: Image file not found: {image_path}", tool_call_id=tool_call_id, status="error")]},
    )


def _view_image_authorized(
    runtime: Runtime,
    image_path: str,
    tool_call_id: str,
    *,
    preacquired_sandbox: object | None = None,
    acquired_on_demand: bool = False,
    previous_sandbox_id: str | None = None,
    preserve_fork_wrapper: bool = False,
) -> Command:
    """Read image bytes only after the sandbox execution gate has passed."""
    from deerflow.sandbox.exceptions import (
        SandboxAuthorizationError,
        SandboxCapacityExceededError,
        SandboxError,
        SandboxRuntimeError,
    )
    from deerflow.sandbox.local.local_sandbox import LocalSandbox
    from deerflow.sandbox.local.local_sandbox_provider import LocalSandboxProvider
    from deerflow.sandbox.overwrite import unwrap_sandbox
    from deerflow.sandbox.sandbox_provider import get_sandbox_provider
    from deerflow.sandbox.tools import (
        _reject_path_traversal,
        ensure_sandbox_initialized,
        get_thread_data,
        is_custom_mount_virtual_path,
        is_local_sandbox,
        resolve_and_validate_custom_mount_path,
        resolve_and_validate_user_data_path,
        validate_local_tool_path,
    )

    thread_data = get_thread_data(runtime)
    state = runtime.state or {}
    sandbox_state, fork_restored = unwrap_sandbox(state.get("sandbox"))
    fork_restored = fork_restored or preserve_fork_wrapper
    sandbox_id = sandbox_state.get("sandbox_id") if isinstance(sandbox_state, dict) else None
    if not acquired_on_demand and previous_sandbox_id is None:
        previous_sandbox_id = sandbox_id
    sandbox = preacquired_sandbox
    sandbox_looked_up = preacquired_sandbox is not None
    if sandbox is not None and (sandbox_id is None or (acquired_on_demand and fork_restored)):
        candidate_id = getattr(sandbox, "id", None)
        if isinstance(candidate_id, str) and candidate_id:
            sandbox_id = candidate_id

    def _result(update: dict) -> Command:
        if acquired_on_demand and sandbox_id and not fork_restored and "sandbox" not in update:
            sandbox_value: object = {"sandbox_id": sandbox_id}
            if previous_sandbox_id is not None and sandbox_id != previous_sandbox_id:
                sandbox_value = Overwrite(sandbox_value)
            update = {**update, "sandbox": sandbox_value}
        return Command(update=update)

    def _missing_result() -> Command:
        if acquired_on_demand and sandbox_id and not fork_restored:
            return _result({"messages": [ToolMessage(f"Error: Image file not found: {image_path}", tool_call_id=tool_call_id, status="error")]})
        return _missing_image_result(image_path, tool_call_id)

    try:
        _reject_path_traversal(image_path)
    except PermissionError as e:
        return _result(
            {"messages": [ToolMessage(f"Error: {str(e)}", tool_call_id=tool_call_id)]},
        )

    is_user_data = _is_user_data_image_virtual_path(image_path)
    is_custom_mount_configured = not is_user_data and is_custom_mount_virtual_path(image_path, require_host_exists=False)
    if not is_user_data and not is_custom_mount_configured:
        return _result(
            {
                "messages": [
                    ToolMessage(
                        f"Error: Only image paths under {_ALLOWED_IMAGE_VIRTUAL_ROOTS_TEXT}, or configured custom mounts are allowed",
                        tool_call_id=tool_call_id,
                    )
                ]
            },
        )

    image_suffix = Path(image_path).suffix.lower()
    expected_mime_type = IMAGE_EXTENSION_TO_MIME.get(image_suffix)
    actual_path = ""

    if is_user_data:
        try:
            validate_local_tool_path(image_path, thread_data, read_only=True)
            actual_path = resolve_and_validate_user_data_path(image_path, thread_data)
        except (PermissionError, SandboxRuntimeError) as e:
            return _result(
                {"messages": [ToolMessage(f"Error: {str(e)}", tool_call_id=tool_call_id)]},
            )

    provider = None
    remote_provider_configured: bool | None = None
    if is_custom_mount_configured:
        if sandbox is None and sandbox_id is not None and not sandbox_looked_up:
            provider = get_sandbox_provider()
            sandbox = provider.get(sandbox_id)
            sandbox_looked_up = True
        if sandbox is None and sandbox_id is None:
            remote_provider_configured = _is_remote_sandbox_provider_configured()
        if sandbox is None and expected_mime_type is not None:
            if sandbox_id is not None and provider is None:
                provider = get_sandbox_provider()
            is_remote_custom_mount = (sandbox_id is None and bool(remote_provider_configured)) or (
                sandbox_id is not None and not is_local_sandbox(runtime) and (not isinstance(provider, LocalSandboxProvider) or _is_remote_sandbox_provider_configured())
            )
            if is_remote_custom_mount:
                try:
                    sandbox = ensure_sandbox_initialized(runtime)
                except SandboxAuthorizationError:
                    raise
                except SandboxCapacityExceededError as e:
                    return _capacity_error_result(runtime, e, tool_call_id)
                except SandboxError as e:
                    return Command(
                        update={"messages": [ToolMessage(f"Error: {e}", tool_call_id=tool_call_id, status="error")]},
                    )
                except Exception as e:
                    return Command(
                        update={
                            "messages": [
                                ToolMessage(
                                    f"Error: Unexpected error initializing sandbox: {_sanitize_image_error(e, thread_data)}",
                                    tool_call_id=tool_call_id,
                                    status="error",
                                )
                            ]
                        },
                    )
                sandbox_looked_up = True
                acquired_on_demand = True
                state = runtime.state or {}
                sandbox_state, updated_fork_restored = unwrap_sandbox(state.get("sandbox"))
                fork_restored = fork_restored or updated_fork_restored
                sandbox_id = sandbox_state.get("sandbox_id") if isinstance(sandbox_state, dict) else None
                if sandbox_id is None or fork_restored:
                    candidate_id = getattr(sandbox, "id", None)
                    if isinstance(candidate_id, str) and candidate_id:
                        sandbox_id = candidate_id
                actual_path = ""

        is_remote_sandbox = (sandbox is not None and not isinstance(sandbox, LocalSandbox)) or (sandbox is None and ((bool(sandbox_id) and not is_local_sandbox(runtime)) or (sandbox_id is None and bool(remote_provider_configured))))
        if is_remote_sandbox:
            # Remote/container sandboxes own their own mount table and symlink
            # namespace; keep custom-mount paths virtual instead of resolving
            # them against the Gateway filesystem.
            actual_path = ""
        elif is_custom_mount_virtual_path(image_path, require_host_exists=True):
            try:
                validate_local_tool_path(image_path, thread_data, read_only=True)
                actual_path = resolve_and_validate_custom_mount_path(image_path)
            except (PermissionError, SandboxRuntimeError) as e:
                return _result(
                    {"messages": [ToolMessage(f"Error: {str(e)}", tool_call_id=tool_call_id)]},
                )
        else:
            return _result(
                {
                    "messages": [
                        ToolMessage(
                            f"Error: Only image paths under {_ALLOWED_IMAGE_VIRTUAL_ROOTS_TEXT}, or configured custom mounts are allowed",
                            tool_call_id=tool_call_id,
                        )
                    ]
                },
            )

    if expected_mime_type is None:
        return _result(
            {"messages": [ToolMessage(f"Error: Unsupported image format: {image_suffix}. Supported formats: {', '.join(IMAGE_EXTENSION_TO_MIME)}", tool_call_id=tool_call_id)]},
        )

    mime_type, _ = mimetypes.guess_type(image_path)
    if mime_type is None:
        mime_type = expected_mime_type

    if not sandbox_looked_up:
        sandbox = get_sandbox_provider().get(sandbox_id) if sandbox_id else None
    viewed_images = state.get("viewed_images")
    previous_view = viewed_images.get(image_path) if isinstance(viewed_images, dict) else None
    previous_source_id = previous_view.get("source_sandbox_id") if isinstance(previous_view, dict) else None
    read_source_sandbox_id: str | None = None

    if sandbox is not None:
        try:
            image_data = sandbox.download_file(image_path, max_bytes=_MAX_IMAGE_BYTES)
            read_source_sandbox_id = sandbox_id
        except IsADirectoryError:
            return _result(
                {"messages": [ToolMessage(f"Error: Path is not a file: {image_path}", tool_call_id=tool_call_id)]},
            )
        except Exception as e:
            # A replacement sandbox may be live without containing files from
            # the earlier generation. Recover only from an explicitly missing
            # file and only when the synchronized host copy matches the exact
            # metadata of the previously viewed image. Other live-client
            # failures stay fail-closed so a stale mirror cannot mask them.
            if _is_file_not_found_error(e) and isinstance(previous_view, dict) and previous_source_id != sandbox_id:
                previous_size = previous_view.get("size")
                previous_sha256 = previous_view.get("sha256")
                if actual_path and isinstance(previous_size, int) and isinstance(previous_sha256, str):
                    recovered = _read_verified_host_copy(
                        actual_path,
                        expected_size=previous_size,
                        expected_sha256=previous_sha256,
                    )
                    if recovered is not None:
                        image_data = recovered
                    else:
                        return _missing_result()
                else:
                    return _missing_result()
            elif _is_file_not_found_error(e):
                return _missing_result()
            else:
                return _result(
                    {"messages": [ToolMessage(f"Error reading image file: {_sanitize_image_error(e, thread_data)}", tool_call_id=tool_call_id, status="error")]},
                )
        image_size = len(image_data)
    else:
        if not actual_path:
            return _missing_result()
        try:
            metadata = Path(actual_path).stat()
        except (FileNotFoundError, NotADirectoryError):
            return _missing_result()
        except OSError as e:
            return _result(
                {
                    "messages": [ToolMessage(f"Error reading image metadata: {_sanitize_image_error(e, thread_data)}", tool_call_id=tool_call_id, status="error")],
                },
            )

        if not S_ISREG(metadata.st_mode):
            return _result(
                {"messages": [ToolMessage(f"Error: Path is not a file: {image_path}", tool_call_id=tool_call_id)]},
            )
        image_size = metadata.st_size
        if image_size > _MAX_IMAGE_BYTES:
            return _result(
                {"messages": [ToolMessage(f"Error: Image file is too large: {image_size} bytes. Maximum supported size is {_MAX_IMAGE_BYTES} bytes", tool_call_id=tool_call_id)]},
            )

        try:
            with open(actual_path, "rb") as f:
                image_data = f.read()
        except (FileNotFoundError, NotADirectoryError):
            return _missing_result()
        except Exception as e:
            return _result(
                {"messages": [ToolMessage(f"Error reading image file: {_sanitize_image_error(e, thread_data)}", tool_call_id=tool_call_id, status="error")]},
            )

        if len(image_data) != image_size:
            return _result(
                {"messages": [ToolMessage("Error: Image file changed during read", tool_call_id=tool_call_id)]},
            )

    if image_size > _MAX_IMAGE_BYTES:
        return _result(
            {"messages": [ToolMessage(f"Error: Image file is too large: {image_size} bytes. Maximum supported size is {_MAX_IMAGE_BYTES} bytes", tool_call_id=tool_call_id)]},
        )

    detected_mime_type = detect_image_mime(image_data)
    if detected_mime_type is None:
        return _result(
            {"messages": [ToolMessage("Error: File contents do not match a supported image format", tool_call_id=tool_call_id)]},
        )
    if detected_mime_type != expected_mime_type:
        return _result(
            {"messages": [ToolMessage(f"Error: Image contents are {detected_mime_type}, but file extension indicates {expected_mime_type}", tool_call_id=tool_call_id)]},
        )
    mime_type = detected_mime_type

    image_metadata: ViewedImageData = {
        "mime_type": mime_type,
        "size": image_size,
        "actual_path": str(actual_path),
        "sha256": hashlib.sha256(image_data).hexdigest(),
    }
    from deerflow.storage import get_blob_store_if_enabled

    try:
        blob_store = get_blob_store_if_enabled()
        if blob_store is not None:
            blob_ref = blob_store.put_bytes(
                image_data,
                kind="viewed-image",
                content_type=mime_type,
                thread_id=_get_thread_id(runtime),
            )
            image_metadata["blob_ref"] = blob_ref.model_dump(mode="json", exclude_none=True)
    except Exception:
        logger.warning("Failed to persist viewed image in shared blob storage", exc_info=True)
        return _result(
            {
                "messages": [
                    ToolMessage(
                        "Error: Failed to persist image in shared blob storage",
                        tool_call_id=tool_call_id,
                    )
                ]
            },
        )
    if read_source_sandbox_id is not None:
        image_metadata["source_sandbox_id"] = read_source_sandbox_id
    # Persist the actual successful read's turn before compaction can discard
    # its tool-call/result pair. A failed read never advances this marker.
    from deerflow.agents.middlewares.message_utils import genuine_user_turn_id

    turn_id = genuine_user_turn_id(list((runtime.state or {}).get("messages") or []))
    if turn_id is not None:
        image_metadata["viewed_turn_id"] = turn_id
    new_viewed_images = {image_path: image_metadata}

    return _result(
        {"viewed_images": new_viewed_images, "messages": [ToolMessage(VIEW_IMAGE_SUCCESS_TEXT, tool_call_id=tool_call_id)]},
    )


async def _aview_image(
    runtime: Runtime,
    image_path: str,
    tool_call_id: Annotated[str, InjectedToolCallId],
) -> Command:
    """Run the blocking image read without letting cancellation outlive it."""
    from deerflow.sandbox.exceptions import (
        SandboxAuthorizationError,
        SandboxCapacityExceededError,
        SandboxError,
    )
    from deerflow.sandbox.lease import run_sync_lifecycle_operation
    from deerflow.sandbox.overwrite import unwrap_sandbox
    from deerflow.sandbox.tools import (
        ensure_sandbox_initialized_async,
        get_thread_data,
        sandbox_authorization_scope_async,
    )

    async with sandbox_authorization_scope_async(runtime):
        state = getattr(runtime, "state", None) or {}
        prev_sandbox_state, prev_fork_restored = unwrap_sandbox(state.get("sandbox"))
        previous_sandbox_id = prev_sandbox_state.get("sandbox_id") if isinstance(prev_sandbox_state, dict) else None
        preacquired_sandbox = None
        acquired_on_demand = False
        if await run_sync_lifecycle_operation(_needs_remote_sandbox_acquire, runtime, image_path):
            try:
                preacquired_sandbox = await ensure_sandbox_initialized_async(runtime)
                acquired_on_demand = True
            except SandboxAuthorizationError:
                raise
            except SandboxCapacityExceededError as e:
                return _capacity_error_result(runtime, e, tool_call_id)
            except SandboxError as e:
                return Command(
                    update={"messages": [ToolMessage(f"Error: {e}", tool_call_id=tool_call_id, status="error")]},
                )
            except Exception as e:
                detail = await run_sync_lifecycle_operation(_sanitize_image_error, e, get_thread_data(runtime))
                return Command(
                    update={
                        "messages": [
                            ToolMessage(
                                f"Error: Unexpected error initializing sandbox: {detail}",
                                tool_call_id=tool_call_id,
                                status="error",
                            )
                        ]
                    },
                )
        return await run_sync_lifecycle_operation(
            _view_image_authorized,
            runtime,
            image_path,
            tool_call_id,
            preacquired_sandbox=preacquired_sandbox,
            acquired_on_demand=acquired_on_demand,
            previous_sandbox_id=previous_sandbox_id,
            preserve_fork_wrapper=prev_fork_restored,
        )


view_image_tool = StructuredTool.from_function(
    func=_view_image,
    coroutine=_aview_image,
    name="view_image",
    parse_docstring=True,
)
