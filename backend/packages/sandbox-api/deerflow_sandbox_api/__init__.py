"""Zero-dependency public contracts and shared helpers for DeerFlow sandbox providers.

This package MUST NOT import ``deerflow`` or any third-party dependency.
External sandbox provider packages can depend on ``deerflow-sandbox-api`` alone
to implement and unit-test providers completely offline.
"""

from __future__ import annotations

from deerflow_sandbox_api.acquire_serialization import (
    DEFAULT_MAX_WORKERS,
    AcquireSerializer,
    AcquireSerializerClosed,
)
from deerflow_sandbox_api.command_scope import (
    COMMAND_OWNER_ENV,
    CommandScope,
    CommandScopeCancelled,
    CommandScopes,
    command_lock,
    command_owner,
    current_command_scope,
)
from deerflow_sandbox_api.config_view import (
    ProviderConfigViewResolver,
    SandboxProviderConfigView,
    get_active_provider_config_view,
    register_provider_config_view_resolver,
    use_provider_config_view,
)
from deerflow_sandbox_api.constants import (
    SANDBOX_API_VERSION,
    VIRTUAL_PATH_PREFIX,
)
from deerflow_sandbox_api.download import (
    DEFAULT_DOWNLOAD_LIMIT,
    MAX_IMAGE_BYTES,
    download_limit,
    read_download_stream,
)
from deerflow_sandbox_api.exceptions import (
    RegexSearchTimeoutError,
    SandboxAuthorizationError,
    SandboxCapacityExceededError,
    SandboxCommandError,
    SandboxError,
    SandboxFileError,
    SandboxFileNotFoundError,
    SandboxNotFoundError,
    SandboxPermissionError,
    SandboxRecoveryDeferredError,
    SandboxRuntimeError,
)
from deerflow_sandbox_api.identity import (
    SANDBOX_ID_VERSION,
    derive_sandbox_scope_token,
    is_sandbox_scope_token,
)
from deerflow_sandbox_api.provider import (
    SandboxProvider,
    SkillProjectionPathsProtocol,
    SyncLifecycleOffloader,
    register_sync_lifecycle_offloader,
)
from deerflow_sandbox_api.read_failure import ReadFailureText
from deerflow_sandbox_api.read_file_contract import (
    READ_FILE_EMPTY,
    READ_FILE_EMPTY_RANGE,
    READ_FILE_INVALID_END_LINE,
    READ_FILE_INVALID_RANGE,
    READ_FILE_INVALID_START_LINE,
    READ_FILE_NO_CONTENT_RESULTS,
    READ_FILE_NUMBERED_MAX_LINES,
    READ_FILE_START_LINE_EXCEEDS,
    READ_FILE_TRUNCATION_PREFIX,
    count_file_lines,
    slice_file_lines,
    split_file_lines,
)
from deerflow_sandbox_api.recovery import (
    SandboxFailureEvidence,
    SandboxInstanceRef,
    SandboxRecoveryDrainRequired,
    supports_instance_recovery,
)
from deerflow_sandbox_api.remote_list_dir import (
    parse_remote_find_output,
    parse_remote_list_dir_output,
    remote_list_dir_command,
)
from deerflow_sandbox_api.remote_search import (
    RemoteSearchOutput,
    SearchTool,
    parse_remote_search_output,
    remote_search_command,
)
from deerflow_sandbox_api.sandbox import (
    CommandOutput,
    Sandbox,
    validate_extra_env,
)
from deerflow_sandbox_api.sandbox import (
    _validate_extra_env as _validate_extra_env,
)
from deerflow_sandbox_api.search import (
    DEFAULT_LINE_SUMMARY_LENGTH,
    DEFAULT_MAX_FILE_SIZE_BYTES,
    IGNORE_PATTERNS,
    REPO_IGNORE_PATTERNS,
    STAGING_PATTERNS,
    USER_DATA_IGNORE_PATTERNS,
    USER_DATA_PATTERNS,
    GrepCoverage,
    GrepMatch,
    IgnoreRules,
    find_glob_matches,
    ignore_rules_for,
    is_binary_file,
    is_user_data_path,
    normalize_sandbox_path,
    path_matches,
    search_uses_content_rules,
    should_ignore_name,
    should_ignore_path,
    should_ignore_path_under_root,
    truncate_line,
    user_data_ignore_rules,
)
from deerflow_sandbox_api.warm_pool import (
    DEFAULT_IDLE_TIMEOUT,
    DEFAULT_REPLICAS,
    IDLE_CHECK_INTERVAL,
    WarmPoolLifecycleMixin,
)

__all__ = [
    "COMMAND_OWNER_ENV",
    "DEFAULT_DOWNLOAD_LIMIT",
    "DEFAULT_IDLE_TIMEOUT",
    "DEFAULT_LINE_SUMMARY_LENGTH",
    "DEFAULT_MAX_FILE_SIZE_BYTES",
    "DEFAULT_MAX_WORKERS",
    "DEFAULT_REPLICAS",
    "IDLE_CHECK_INTERVAL",
    "IGNORE_PATTERNS",
    "MAX_IMAGE_BYTES",
    "READ_FILE_EMPTY",
    "READ_FILE_EMPTY_RANGE",
    "READ_FILE_INVALID_END_LINE",
    "READ_FILE_INVALID_RANGE",
    "READ_FILE_INVALID_START_LINE",
    "READ_FILE_NO_CONTENT_RESULTS",
    "READ_FILE_NUMBERED_MAX_LINES",
    "READ_FILE_START_LINE_EXCEEDS",
    "READ_FILE_TRUNCATION_PREFIX",
    "REPO_IGNORE_PATTERNS",
    "SANDBOX_ID_VERSION",
    "SANDBOX_API_VERSION",
    "STAGING_PATTERNS",
    "USER_DATA_IGNORE_PATTERNS",
    "USER_DATA_PATTERNS",
    "VIRTUAL_PATH_PREFIX",
    "AcquireSerializer",
    "AcquireSerializerClosed",
    "CommandOutput",
    "CommandScope",
    "CommandScopeCancelled",
    "CommandScopes",
    "GrepCoverage",
    "GrepMatch",
    "IgnoreRules",
    "ProviderConfigViewResolver",
    "ReadFailureText",
    "RegexSearchTimeoutError",
    "RemoteSearchOutput",
    "Sandbox",
    "SandboxAuthorizationError",
    "SandboxCapacityExceededError",
    "SandboxCommandError",
    "SandboxError",
    "SandboxFailureEvidence",
    "SandboxFileError",
    "SandboxFileNotFoundError",
    "SandboxInstanceRef",
    "SandboxNotFoundError",
    "SandboxPermissionError",
    "SandboxProvider",
    "SandboxProviderConfigView",
    "SandboxRecoveryDeferredError",
    "SandboxRecoveryDrainRequired",
    "SandboxRuntimeError",
    "SearchTool",
    "SkillProjectionPathsProtocol",
    "SyncLifecycleOffloader",
    "WarmPoolLifecycleMixin",
    "command_lock",
    "command_owner",
    "count_file_lines",
    "current_command_scope",
    "derive_sandbox_scope_token",
    "download_limit",
    "find_glob_matches",
    "get_active_provider_config_view",
    "ignore_rules_for",
    "is_binary_file",
    "is_sandbox_scope_token",
    "is_user_data_path",
    "normalize_sandbox_path",
    "parse_remote_find_output",
    "parse_remote_list_dir_output",
    "parse_remote_search_output",
    "path_matches",
    "read_download_stream",
    "register_provider_config_view_resolver",
    "register_sync_lifecycle_offloader",
    "remote_list_dir_command",
    "remote_search_command",
    "search_uses_content_rules",
    "should_ignore_name",
    "should_ignore_path",
    "should_ignore_path_under_root",
    "slice_file_lines",
    "split_file_lines",
    "supports_instance_recovery",
    "truncate_line",
    "use_provider_config_view",
    "user_data_ignore_rules",
    "validate_extra_env",
]
