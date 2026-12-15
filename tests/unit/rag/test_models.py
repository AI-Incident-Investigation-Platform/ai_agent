import httpx
import pytest

from ai_agent.rag.models import LocalModels


def test_query_instruction_and_reranker_keep_source_order_mapping():
    def respond(request):
        if request.url.path == "/v1/embeddings":
            assert b"Instruct:" in request.content
            return httpx.Response(
                200,
                json={
                    "model": "qwen3-embedding",
                    "data": [{"embedding": [0.25, 0.75]}],
                },
            )
        assert request.url.path == "/v1/rerank"
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 1, "relevance_score": 0.8},
                    {"index": 0, "relevance_score": -2.0},
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        models = LocalModels(http, "qwen3-embedding")
        assert models.embed("pool", query=True) == [0.25, 0.75]
        assert models.rerank("pool", ["cpu", "db"]) == [1, 0]


def test_encoder_identity_cannot_silently_change():
    def respond(request):
        return httpx.Response(
            200, json={"model": "other", "data": [{"embedding": [1, 0]}]}
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(ValueError):
            LocalModels(http, "bge-m3").embed("query")
