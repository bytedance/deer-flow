import json

import httpx
import pytest

from deerflow.community.ragflow.client import (
    RAGFlowAPIError,
    RAGFlowClient,
    RAGFlowConnectionError,
    RAGFlowProtocolError,
)


@pytest.mark.anyio
@pytest.mark.parametrize("dataset_id", ["", ".", "..", "../other", "a/../../other", "a/b", "a\\b", "%2e%2e", "%252f", "a%2fb", "a?x=y", "a#fragment", "a b", " a", "a\n", "资料"])
async def test_list_documents_rejects_unsafe_path_ids_without_http_request(dataset_id):
    requests = []

    async def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"code": 0, "data": {"docs": []}})

    client = RAGFlowClient(base_url="http://ragflow.test", api_key="secret", transport=httpx.MockTransport(handler))
    with pytest.raises(ValueError, match="Invalid RAGFlow dataset ID") as exc:
        await client.list_documents(dataset_id, params=[])
    assert str(exc.value) == "Invalid RAGFlow dataset ID."
    assert requests == []


@pytest.mark.anyio
@pytest.mark.parametrize("dataset_id", ["dataset-1", "kb_ABC123", "0123456789abcdef0123456789abcdef"])
async def test_list_documents_keeps_valid_ids_in_one_path_segment(dataset_id):
    requests = []

    async def handler(request):
        requests.append(request)
        assert request.url.path == f"/api/v1/datasets/{dataset_id}/documents"
        assert dict(request.url.params) == {"page": "1"}
        return httpx.Response(200, json={"code": 0, "data": {"docs": []}})

    client = RAGFlowClient(base_url="http://ragflow.test", api_key="secret", transport=httpx.MockTransport(handler))
    assert await client.list_documents(dataset_id, params=[("page", "1")]) == {"code": 0, "data": {"docs": []}}
    assert len(requests) == 1


@pytest.mark.anyio
async def test_list_datasets_filters_by_bound_id_in_one_request() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.method == "GET"
        assert request.url == httpx.URL("http://ragflow.test/api/v1/datasets?ids=dataset-1")
        assert request.headers["Authorization"] == "Bearer ragflow-secret"
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": [{"id": "dataset-1", "name": "HR Policies"}],
                "total": 1,
            },
        )

    client = RAGFlowClient(
        base_url="http://ragflow.test/",
        api_key="ragflow-secret",
        timeout=12,
        transport=httpx.MockTransport(handler),
    )

    assert await client.list_datasets(dataset_id="dataset-1") == [{"id": "dataset-1", "name": "HR Policies"}]
    assert len(requests) == 1


@pytest.mark.anyio
async def test_list_datasets_without_id_fetches_every_page() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        page = int(request.url.params["page"])
        assert request.url.params["page_size"] == "100"
        if page == 1:
            data = [{"id": f"dataset-{index}", "name": f"Dataset {index}"} for index in range(100)]
        elif page == 2:
            data = [{"id": "dataset-100", "name": "Dataset 100"}]
        else:
            pytest.fail(f"unexpected page {page}")
        return httpx.Response(200, json={"code": 0, "data": data, "total": 101})

    client = RAGFlowClient(
        base_url="http://ragflow.test",
        api_key="ragflow-secret",
        transport=httpx.MockTransport(handler),
    )

    datasets = await client.list_datasets()

    assert len(datasets) == 101
    assert [request.url.params["page"] for request in requests] == ["1", "2"]


@pytest.mark.anyio
async def test_list_datasets_without_id_has_a_hard_page_cap() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        data = [{"id": f"dataset-{index}", "name": f"Dataset {index}"} for index in range(100)]
        return httpx.Response(200, json={"code": 0, "data": data})

    client = RAGFlowClient(
        base_url="http://ragflow.test",
        api_key="ragflow-secret",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(RAGFlowProtocolError, match="exceeded 100 pages"):
        await client.list_datasets()

    assert len(requests) == 100


@pytest.mark.anyio
async def test_list_datasets_accepts_reported_total_at_the_page_cap() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        page = int(request.url.params["page"])
        start = (page - 1) * 100
        data = [{"id": f"dataset-{index}", "name": f"Dataset {index}"} for index in range(start, start + 100)]
        return httpx.Response(200, json={"code": 0, "data": data, "total": 10_000})

    client = RAGFlowClient(
        base_url="http://ragflow.test",
        api_key="ragflow-secret",
        transport=httpx.MockTransport(handler),
    )

    datasets = await client.list_datasets()

    assert len(datasets) == 10_000
    assert len(requests) == 100


@pytest.mark.anyio
async def test_retrieve_always_sends_nonempty_dataset_ids() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url == httpx.URL("http://ragflow.test/api/v1/retrieval")
        assert json.loads(request.content) == {
            "question": "annual leave",
            "dataset_ids": ["dataset-1"],
            "page_size": 8,
            "similarity_threshold": 0.2,
            "vector_similarity_weight": 0.3,
            "top_k": 256,
        }
        return httpx.Response(200, json={"code": 0, "data": {"chunks": [], "doc_aggs": [], "total": 0}})

    client = RAGFlowClient(
        base_url="http://ragflow.test",
        api_key="ragflow-secret",
        transport=httpx.MockTransport(handler),
    )

    result = await client.retrieve(
        "annual leave",
        dataset_ids=["dataset-1"],
        page_size=8,
        similarity_threshold=0.2,
        vector_similarity_weight=0.3,
        top_k=256,
    )

    assert result["total"] == 0


@pytest.mark.anyio
async def test_retrieve_rejects_empty_dataset_ids_before_request() -> None:
    called = False

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    client = RAGFlowClient(
        base_url="http://ragflow.test",
        api_key="ragflow-secret",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(ValueError, match="dataset_ids must contain at least one dataset ID"):
        await client.retrieve("fallback search", dataset_ids=[])

    assert called is False


@pytest.mark.anyio
async def test_retrieve_sends_nonempty_document_filter_and_rejects_empty_filter() -> None:
    requests: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={"code": 0, "data": {"chunks": [], "doc_aggs": [], "total": 0}},
        )

    client = RAGFlowClient(
        base_url="http://ragflow.test",
        api_key="ragflow-secret",
        transport=httpx.MockTransport(handler),
    )

    await client.retrieve(
        "annual leave",
        dataset_ids=["dataset-1"],
        document_ids=["document-1"],
    )
    assert requests[0]["document_ids"] == ["document-1"]

    with pytest.raises(ValueError, match="document_ids must be omitted or non-empty"):
        await client.retrieve(
            "annual leave",
            dataset_ids=["dataset-1"],
            document_ids=[],
        )
    assert len(requests) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("status", [200, 401, 503])
async def test_nonzero_api_code_is_normalized_and_redacts_api_key(status: int) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            json={"code": 102, "message": "invalid credential ragflow-secret"},
        )

    client = RAGFlowClient(
        base_url="http://ragflow.test",
        api_key="ragflow-secret",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(RAGFlowAPIError) as exc_info:
        await client.list_datasets(dataset_id="dataset-1")

    assert exc_info.value.code == 102
    assert exc_info.value.status_code == (status if status >= 400 else None)
    assert "invalid credential" in str(exc_info.value)
    assert "ragflow-secret" not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


@pytest.mark.anyio
@pytest.mark.parametrize("error_type", [httpx.ReadTimeout, httpx.ConnectError])
async def test_connection_failure_is_english_and_does_not_leak_api_key(caplog: pytest.LogCaptureFixture, error_type: type[httpx.RequestError]) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise error_type("failed with ragflow-secret", request=request)

    client = RAGFlowClient(
        base_url="http://ragflow.test",
        api_key="ragflow-secret",
        timeout=2,
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(RAGFlowConnectionError) as exc_info:
        await client.list_datasets(dataset_id="dataset-1")

    assert exc_info.value.status_code is None
    expected = "RAGFlow request timed out after 2 seconds." if error_type is httpx.ReadTimeout else "ConnectError: failed with [REDACTED]"
    assert str(exc_info.value) == expected
    assert "ragflow-secret" not in str(exc_info.value)
    assert "ragflow-secret" not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("status", [401, 503])
async def test_http_error_body_cannot_echo_api_key(status: int) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="unauthorized: ragflow-secret")

    client = RAGFlowClient(
        base_url="http://ragflow.test",
        api_key="ragflow-secret",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(RAGFlowProtocolError) as exc_info:
        await client.list_datasets(dataset_id="dataset-1")

    assert exc_info.value.status_code == status
    assert str(exc_info.value) == f"RAGFlow request failed (HTTP {status})."
    assert "ragflow-secret" not in str(exc_info.value)


@pytest.mark.anyio
async def test_invalid_json_response_is_normalized_in_english() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not-json")

    client = RAGFlowClient(
        base_url="http://ragflow.test",
        api_key="ragflow-secret",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(RAGFlowProtocolError, match="RAGFlow returned invalid JSON") as exc_info:
        await client.list_datasets(dataset_id="dataset-1")
    assert exc_info.value.status_code is None


@pytest.mark.anyio
async def test_list_datasets_rejects_unexpected_data_shape_in_english() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 0, "data": {"id": "not-a-list"}})

    client = RAGFlowClient(
        base_url="http://ragflow.test",
        api_key="ragflow-secret",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(RAGFlowProtocolError, match="invalid dataset list") as exc_info:
        await client.list_datasets(dataset_id="dataset-1")
    assert exc_info.value.status_code is None
