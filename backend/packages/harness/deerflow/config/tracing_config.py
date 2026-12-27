import os
import threading
from urllib.parse import unquote

from pydantic import BaseModel, Field

_config_lock = threading.Lock()


class LangSmithTracingConfig(BaseModel):
    """Configuration for LangSmith tracing."""

    enabled: bool = Field(...)
    api_key: str | None = Field(...)
    project: str = Field(...)
    endpoint: str = Field(...)

    @property
    def is_configured(self) -> bool:
        return self.enabled and bool(self.api_key)

    def validate(self) -> None:
        if self.enabled and not self.api_key:
            raise ValueError("LangSmith tracing is enabled but LANGSMITH_API_KEY (or LANGCHAIN_API_KEY) is not set.")


class LangfuseTracingConfig(BaseModel):
    """Configuration for Langfuse tracing."""

    enabled: bool = Field(...)
    public_key: str | None = Field(...)
    secret_key: str | None = Field(...)
    host: str = Field(...)

    @property
    def is_configured(self) -> bool:
        return self.enabled and bool(self.public_key) and bool(self.secret_key)

    def validate(self) -> None:
        if not self.enabled:
            return
        missing: list[str] = []
        if not self.public_key:
            missing.append("LANGFUSE_PUBLIC_KEY")
        if not self.secret_key:
            missing.append("LANGFUSE_SECRET_KEY")
        if missing:
            raise ValueError(f"Langfuse tracing is enabled but required settings are missing: {', '.join(missing)}")


# Manual mirror of monocle_apptrace's supported exporters, kept local so a typo
# fails at startup with a clear message instead of an opaque upstream error.
# Update this tuple when a monocle_apptrace bump adds or renames an exporter.
_MONOCLE_EXPORTERS = ("file", "console", "okahu", "s3", "blob", "gcs")


class MonocleTracingConfig(BaseModel):
    """Configuration for Monocle telemetry."""

    enabled: bool = Field(...)
    exporters: str = Field(...)
    okahu_api_key: str | None = Field(...)

    @property
    def is_enabled(self) -> bool:
        # Unlike the siblings' is_configured, no credential check here: that is
        # exporter-dependent and lives in validate(), run at Gateway startup.
        return self.enabled

    @property
    def exporter_list(self) -> list[str]:
        """The configured exporters, parsed once so validation and setup agree."""
        return [e.strip() for e in self.exporters.split(",") if e.strip()]

    def validate(self) -> None:
        if not self.enabled:
            return
        selected = self.exporter_list
        unknown = [e for e in selected if e not in _MONOCLE_EXPORTERS]
        if unknown:
            raise ValueError(f"MONOCLE_EXPORTERS has unknown exporter(s): {', '.join(unknown)}. Allowed: {', '.join(_MONOCLE_EXPORTERS)}.")
        if "okahu" in selected and not self.okahu_api_key:
            raise ValueError("Monocle 'okahu' exporter is selected but OKAHU_API_KEY is not set.")


def _parse_otel_headers(raw: str | None) -> dict[str, str]:
    """Parse the OTLP ``key=value,key=value`` header list from the environment.

    Percent-encoded keys and values are decoded and header names lowercased,
    matching ``opentelemetry.util.re.parse_env_headers``. Splitting happens
    before decoding so an encoded comma (``%2C``) stays inside its value.
    """
    headers: dict[str, str] = {}
    if not raw:
        return headers
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        key, separator, value = entry.partition("=")
        key = unquote(key.strip()).strip().lower()
        if not separator or not key:
            raise ValueError(f"OTEL_EXPORTER_OTLP_HEADERS contains a malformed entry {entry!r}; expected comma-separated key=value pairs.")
        headers[key] = unquote(value.strip()).strip()
    return headers


def _resolve_otel_trace_endpoint(traces_endpoint: str | None, base_endpoint: str | None) -> str | None:
    """Return the OTLP/HTTP traces URL from the signal-specific or base env var.

    ``OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`` is a complete URL and is used as-is.
    ``OTEL_EXPORTER_OTLP_ENDPOINT`` is the base URL for every signal, so the
    traces path is appended to it, matching the OpenTelemetry specification.
    """
    if traces_endpoint:
        return traces_endpoint
    if not base_endpoint:
        return None
    return f"{base_endpoint.rstrip('/')}/v1/traces"


_OTEL_CONTENT_ON = frozenset({"true", "1", "yes", "on", "span_only"})
_OTEL_CONTENT_OFF = frozenset({"", "false", "0", "no", "off", "no_content"})


class OtelTracingConfig(BaseModel):
    """Configuration for OpenTelemetry GenAI tracing over OTLP/HTTP."""

    enabled: bool = Field(...)
    endpoint: str | None = Field(...)
    service_name: str = Field(...)
    headers_raw: str | None = Field(...)
    protocol: str = Field(...)
    capture_content_raw: str = Field(default="")

    @property
    def is_configured(self) -> bool:
        return self.enabled and bool(self.endpoint)

    @property
    def capture_content(self) -> bool:
        """Whether spans also carry message text, tool arguments and tool results."""
        return self.capture_content_raw.strip().lower() in _OTEL_CONTENT_ON

    @property
    def headers(self) -> dict[str, str]:
        return _parse_otel_headers(self.headers_raw)

    def validate(self) -> None:
        if not self.enabled:
            return
        if not self.endpoint:
            raise ValueError("OpenTelemetry tracing is enabled but OTEL_EXPORTER_OTLP_TRACES_ENDPOINT (or OTEL_EXPORTER_OTLP_ENDPOINT) is not set.")
        if self.protocol != "http/protobuf":
            raise ValueError(f"OpenTelemetry tracing supports only the 'http/protobuf' OTLP protocol; OTEL_EXPORTER_OTLP_PROTOCOL is set to {self.protocol!r}.")
        _parse_otel_headers(self.headers_raw)
        if self.capture_content_raw.strip().lower() not in _OTEL_CONTENT_ON | _OTEL_CONTENT_OFF:
            raise ValueError(f"OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT must be SPAN_ONLY (or true) or NO_CONTENT (or false), because message content is recorded on spans only; it is set to {self.capture_content_raw!r}.")


class TracingConfig(BaseModel):
    """Tracing configuration for supported providers."""

    langsmith: LangSmithTracingConfig = Field(...)
    langfuse: LangfuseTracingConfig = Field(...)
    monocle: MonocleTracingConfig = Field(...)
    otel: OtelTracingConfig = Field(...)

    @property
    def is_configured(self) -> bool:
        return bool(self.enabled_providers)

    @property
    def explicitly_enabled_providers(self) -> list[str]:
        enabled: list[str] = []
        if self.langsmith.enabled:
            enabled.append("langsmith")
        if self.langfuse.enabled:
            enabled.append("langfuse")
        if self.otel.enabled:
            enabled.append("otel")
        return enabled

    @property
    def enabled_providers(self) -> list[str]:
        enabled: list[str] = []
        if self.langsmith.is_configured:
            enabled.append("langsmith")
        if self.langfuse.is_configured:
            enabled.append("langfuse")
        if self.otel.is_configured:
            enabled.append("otel")
        return enabled

    def validate_enabled(self) -> None:
        self.langsmith.validate()
        self.langfuse.validate()
        self.otel.validate()


_tracing_config: TracingConfig | None = None


_TRUTHY_VALUES = {"1", "true", "yes", "on"}


def _env_flag_preferred(*names: str) -> bool:
    """Return the boolean value of the first env var that is present and non-empty."""
    for name in names:
        value = os.environ.get(name)
        if value is not None and value.strip():
            return value.strip().lower() in _TRUTHY_VALUES
    return False


def _first_env_value(*names: str) -> str | None:
    """Return the first non-empty environment value from candidate names."""
    for name in names:
        value = os.environ.get(name)
        if value and value.strip():
            return value.strip()
    return None


def get_tracing_config() -> TracingConfig:
    """Get the current tracing configuration from environment variables."""
    global _tracing_config
    if _tracing_config is not None:
        return _tracing_config
    with _config_lock:
        if _tracing_config is not None:
            return _tracing_config
        _tracing_config = TracingConfig(
            langsmith=LangSmithTracingConfig(
                enabled=_env_flag_preferred("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING"),
                api_key=_first_env_value("LANGSMITH_API_KEY", "LANGCHAIN_API_KEY"),
                project=_first_env_value("LANGSMITH_PROJECT", "LANGCHAIN_PROJECT") or "deer-flow",
                endpoint=_first_env_value("LANGSMITH_ENDPOINT", "LANGCHAIN_ENDPOINT") or "https://api.smith.langchain.com",
            ),
            langfuse=LangfuseTracingConfig(
                enabled=_env_flag_preferred("LANGFUSE_TRACING"),
                public_key=_first_env_value("LANGFUSE_PUBLIC_KEY"),
                secret_key=_first_env_value("LANGFUSE_SECRET_KEY"),
                host=_first_env_value("LANGFUSE_BASE_URL") or "https://cloud.langfuse.com",
            ),
            monocle=MonocleTracingConfig(
                enabled=_env_flag_preferred("MONOCLE_TRACING"),
                exporters=_first_env_value("MONOCLE_EXPORTERS") or "file",
                okahu_api_key=_first_env_value("OKAHU_API_KEY"),
            ),
            otel=OtelTracingConfig(
                enabled=_env_flag_preferred("OTEL_TRACING"),
                endpoint=_resolve_otel_trace_endpoint(
                    _first_env_value("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"),
                    _first_env_value("OTEL_EXPORTER_OTLP_ENDPOINT"),
                ),
                service_name=_first_env_value("OTEL_SERVICE_NAME") or "deer-flow",
                headers_raw=_first_env_value("OTEL_EXPORTER_OTLP_TRACES_HEADERS") or _first_env_value("OTEL_EXPORTER_OTLP_HEADERS"),
                protocol=(_first_env_value("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL") or _first_env_value("OTEL_EXPORTER_OTLP_PROTOCOL") or "http/protobuf").lower(),
                capture_content_raw=_first_env_value("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT") or "",
            ),
        )
        return _tracing_config


def get_enabled_tracing_providers() -> list[str]:
    """Return the configured tracing providers that are enabled and complete."""
    return get_tracing_config().enabled_providers


def get_explicitly_enabled_tracing_providers() -> list[str]:
    """Return tracing providers explicitly enabled by config, even if incomplete."""
    return get_tracing_config().explicitly_enabled_providers


def validate_enabled_tracing_providers() -> None:
    """Validate that any explicitly enabled providers are fully configured."""
    get_tracing_config().validate_enabled()


def is_tracing_enabled() -> bool:
    """Check if any tracing provider is enabled and fully configured."""
    return get_tracing_config().is_configured


def is_monocle_tracing_enabled() -> bool:
    """Whether Monocle OTel observability is enabled (via ``MONOCLE_TRACING``).

    Kept separate from :func:`get_enabled_tracing_providers` because Monocle is a
    process-global instrumentor activated at startup, not a per-run LangChain
    callback.
    """
    return get_tracing_config().monocle.is_enabled


def reset_tracing_config() -> None:
    """Discard the cached :class:`TracingConfig` so the next call rebuilds it.

    Public API so that tests do not have to reach into the private
    ``_tracing_config`` module attribute. A future internal rename would
    silently break callers that mutate the attribute directly.
    """
    global _tracing_config
    with _config_lock:
        _tracing_config = None
