import httpx
import pytest

from service.utils.embedding_client import EmbeddingClient, EmbeddingError


def test_openai_orders_response_by_index_and_normalizes(monkeypatch):
    monkeypatch.setenv("MEMORY_EMBEDDING_API_KEY", "test")

    def handler(request):
        assert request.url.path == "/v1/embeddings"
        assert request.headers["authorization"] == "Bearer test"
        return httpx.Response(200, json={"data": [
            {"index": 1, "embedding": [0, 5]}, {"index": 0, "embedding": [3, 4]},
        ]})

    client = EmbeddingClient(
        provider="openai", model="test-model", transport=httpx.MockTransport(handler),
    )
    assert client.embed(["one", "two"]) == [[0.6, 0.8], [0.0, 1.0]]


def test_ollama_only_falls_back_for_missing_batch_endpoint():
    routes = []

    def handler(request):
        routes.append(request.url.path)
        assert "authorization" not in request.headers
        if request.url.path == "/api/embed":
            return httpx.Response(404)
        return httpx.Response(200, json={"embedding": [1, 1]})

    client = EmbeddingClient(
        provider="ollama", model="test-model", api_key="", transport=httpx.MockTransport(handler),
    )
    assert client.embed(["one", "two"])[0] == pytest.approx([2 ** -.5, 2 ** -.5])
    assert routes == ["/api/embed", "/api/embeddings", "/api/embeddings"]


@pytest.mark.parametrize("content", [
    b'{"embeddings":[[]]}',
    b'{"embeddings":[[0,0]]}',
    b'{"embeddings":[[true,1]]}',
    b'{"embeddings":[[NaN,1]]}',
    b'{"embeddings":[[1e309,1]]}',
    b'{"embeddings":[[1],[1,1]]}',
])
def test_rejects_empty_or_malformed_vectors(content):
    client = EmbeddingClient(
        provider="ollama", model="test-model", api_key="",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=content)),
    )
    terms = ["one", "two"] if b"[[1],[1,1]]" in content else ["one"]
    with pytest.raises(EmbeddingError) as info:
        client.embed(terms)
    assert info.value.code == "invalid_response"


def test_classifies_timeout_without_provider_details():
    def timeout(request):
        raise httpx.ReadTimeout("secret provider body", request=request)

    client = EmbeddingClient(
        provider="ollama", model="test-model", api_key="", transport=httpx.MockTransport(timeout),
    )
    with pytest.raises(EmbeddingError) as info:
        client.embed(["one"])
    assert info.value.code == "timeout"
    assert "secret" not in str(info.value)
