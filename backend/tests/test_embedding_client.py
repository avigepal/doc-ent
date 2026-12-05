import json

import httpx
import pytest

from app.search.embedding_client import EmbeddingClient


def _client_with_transport(handler) -> EmbeddingClient:
    transport = httpx.MockTransport(handler)
    http_client = httpx.Client(transport=transport)
    return EmbeddingClient(base_url="http://llama-embed:8080", http_client=http_client, model="bge-m3")


def test_embed_posts_openai_shaped_request_and_returns_vectors_in_order():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.2, 0.3]},
                    {"index": 0, "embedding": [0.1, 0.1]},
                ]
            },
        )

    client = _client_with_transport(handler)
    vectors = client.embed(["first", "second"])

    assert captured["body"] == {"model": "bge-m3", "input": ["first", "second"]}
    # returned in index order regardless of response order
    assert vectors == [[0.1, 0.1], [0.2, 0.3]]


def test_embed_empty_list_returns_empty_without_request():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"data": []})

    client = _client_with_transport(handler)
    assert client.embed([]) == []
    assert calls == []


def test_embed_truncates_vectors_wider_than_the_pgvector_column():
    # Qwen3-Embedding-4B natively outputs 2560 dims; ChunkRecord.embedding
    # is a fixed Vector(1024) column, so wider vectors must be truncated
    # to a 1024-dim MRL prefix and renormalized before storage.
    wide_vector = [1.0] * 2560

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": wide_vector}]})

    client = _client_with_transport(handler)
    [vector] = client.embed(["text"])

    assert len(vector) == 1024
    norm = sum(x * x for x in vector) ** 0.5
    assert abs(norm - 1.0) < 1e-9


def _limited(limit, seen):
    def handler(request):
        texts = json.loads(request.content)["input"]
        seen.append([len(x) for x in texts])
        if any(len(x) > limit for x in texts):
            return httpx.Response(500, json={"error": {"message": "input (821 tokens) is too large to process"}})
        return httpx.Response(200, json={"data": [{"index": i, "embedding": [float(len(x))]} for i, x in enumerate(texts)]})

    return _client_with_transport(handler)


def test_a_text_longer_than_the_model_takes_is_cut_and_the_others_kept_whole():
    seen = []
    vectors = _limited(1000, seen).embed(["short", "x" * 3000])
    assert vectors[0] == [5.0]
    assert 200 <= vectors[1][0] <= 1000


def test_another_server_error_is_not_hidden():
    client = _client_with_transport(lambda request: httpx.Response(500, json={"error": {"message": "model crashed"}}))
    with pytest.raises(httpx.HTTPStatusError):
        client.embed(["x" * 3000])


def test_a_cut_text_keeps_its_start_and_its_end():
    sent = []

    def handler(request):
        texts = json.loads(request.content)["input"]
        if len(texts[0]) > 1000:
            return httpx.Response(500, json={"error": {"message": "input is too large to process"}})
        sent.append(texts[0])
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0]}]})

    _client_with_transport(handler).embed(["START " + "x" * 5000 + " what is the code word?"])
    assert sent[0].startswith("START ") and sent[0].endswith("what is the code word?")
