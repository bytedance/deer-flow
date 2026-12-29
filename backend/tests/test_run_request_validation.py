"""Contract tests for the LangGraph-compatible run request boundary."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.gateway.routers import runs

SUPPORTED_STREAM_MODES = {
    "values",
    "messages-tuple",
    "updates",
    "debug",
    "tasks",
    "checkpoints",
    "custom",
}


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(runs.router)
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("webhook", "https://example.com/callback"),
        ("stream_resumable", True),
        ("on_completion", "complete"),
        ("on_completion", "continue"),
        ("on_completion", "keep"),
        ("on_completion", "delete"),
        ("after_seconds", 1.5),
        ("if_not_exists", "reject"),
        ("feedback_keys", []),
        ("multitask_strategy", "enqueue"),
    ],
)
def test_run_request_rejects_each_unsupported_option_with_exact_422(
    client: TestClient,
    field: str,
    value: Any,
) -> None:
    response = client.post("/api/runs/stream", json={field: value})

    assert response.status_code == 422
    assert response.json() == {
        "detail": [
            {
                "type": "unsupported_run_option",
                "loc": ["body", field],
                "msg": f"Run option '{field}' is not supported by DeerFlow",
                "input": value,
                "ctx": {"option": field},
            }
        ]
    }


@pytest.mark.parametrize(
    "stream_mode",
    [
        "messages",
        "events",
        "tools",
        ["values", "events"],
        ["events", "tools"],
    ],
)
def test_run_request_rejects_unsupported_stream_modes_with_exact_422(
    client: TestClient,
    stream_mode: str | list[str],
) -> None:
    response = client.post("/api/runs/stream", json={"stream_mode": stream_mode})
    requested = [stream_mode] if isinstance(stream_mode, str) else stream_mode
    unsupported = list(dict.fromkeys(mode for mode in requested if mode not in SUPPORTED_STREAM_MODES))
    mode_list = ", ".join(unsupported)

    assert response.status_code == 422
    assert response.json() == {
        "detail": [
            {
                "type": "unsupported_stream_mode",
                "loc": ["body", "stream_mode"],
                "msg": f"Unsupported stream mode(s): {mode_list}",
                "input": stream_mode,
                "ctx": {"modes": mode_list},
            }
        ]
    }


def _sdk_default_payload(method: str) -> dict[str, Any]:
    """Capture the body a stock ``langgraph_sdk`` client sends for a default run."""
    from langgraph_sdk.client import get_client

    client = get_client(url="http://gateway.invalid")
    captured: dict[str, Any] = {}

    def capture(*_args: Any, json: dict[str, Any] | None = None, **_kwargs: Any) -> None:
        captured.update(json or {})

    async def capture_post(*args: Any, **kwargs: Any) -> dict[str, Any]:
        capture(*args, **kwargs)
        return {}

    if method == "stream":
        client.runs.http.stream = capture  # type: ignore[method-assign]
        # ``stream()`` is a sync factory: the payload is built and handed to the
        # transport before the returned async iterator is consumed.
        client.runs.stream("thread-id", "deerflow", input={"messages": []})
    else:
        client.runs.http.post = capture_post  # type: ignore[method-assign]
        asyncio.run(client.runs.create("thread-id", "deerflow", input={"messages": []}))
    return captured


@pytest.mark.parametrize("method", ["stream", "create"])
def test_gateway_accepts_langgraph_sdk_default_payload(client: TestClient, method: str) -> None:
    """The SDK's own defaults must never be rejected as unsupported options (#4466).

    ``stream_resumable`` defaults to ``False`` rather than ``None``, so the SDK's
    drop-``None`` payload filter always forwards it; every IM channel run goes
    through this path.
    """
    payload = _sdk_default_payload(method)

    assert payload["stream_resumable"] is False, "SDK contract changed; update this test"
    response = client.post("/api/runs/stream", json=payload)

    assert response.status_code != 422, response.text


@pytest.mark.parametrize(
    "payload",
    [
        {"multitask_strategy": []},
        {"stream_mode": [{}]},
    ],
)
def test_malformed_option_types_remain_validation_errors(client: TestClient, payload: dict[str, Any]) -> None:
    response = client.post("/api/runs/stream", json=payload)

    assert response.status_code == 422


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("checkpoint_during", False),
        ("durability", "sync"),
    ],
)
def test_run_request_rejects_unknown_sdk_options_with_exact_422(
    client: TestClient,
    field: str,
    value: Any,
) -> None:
    response = client.post("/api/runs/stream", json={field: value})

    assert response.status_code == 422
    assert response.json() == {
        "detail": [
            {
                "type": "extra_forbidden",
                "loc": ["body", field],
                "msg": "Extra inputs are not permitted",
                "input": value,
            }
        ]
    }


@pytest.mark.parametrize("section", ["configurable", "context"])
@pytest.mark.parametrize("value", [[1], [["k", "v"]], [], "ab", 1, True], ids=["list", "pairs", "empty-list", "string", "int", "bool"])
def test_run_request_rejects_non_object_config_sections_with_exact_422(
    client: TestClient,
    section: str,
    value: Any,
) -> None:
    config = {section: value}
    response = client.post("/api/runs/stream", json={"config": config})

    assert response.status_code == 422
    assert response.json() == {
        "detail": [
            {
                "type": "invalid_run_config_section",
                "loc": ["body", "config"],
                "msg": f"config.{section} must be an object or null",
                "input": config,
                "ctx": {"section": section},
            }
        ]
    }


@pytest.mark.parametrize("section", ["configurable", "context"])
@pytest.mark.parametrize("value", [None, {}, {"model_name": "m"}], ids=["null", "empty", "object"])
def test_run_request_accepts_object_or_null_config_sections(section: str, value: Any) -> None:
    from app.gateway.routers.thread_runs import RunCreateRequest

    body = RunCreateRequest(config={section: value})

    assert body.config == {section: value}
