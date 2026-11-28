"""Free embeddings (Ollama) for memory and thread search."""

import math
import random

import httpx
import pytest

from core.memory import embedding_service as es


def cosine(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    return dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


def test_padding_preserves_cosine_similarity():
    rng = random.Random(0)
    a = [rng.uniform(-1, 1) for _ in range(768)]
    b = [rng.uniform(-1, 1) for _ in range(768)]
    pa, pb = es.fit_to_db_dimension(a), es.fit_to_db_dimension(b)
    assert len(pa) == len(pb) == es.EMBEDDING_DIM == 1536
    assert cosine(pa, pb) == pytest.approx(cosine(a, b), abs=1e-12)


def test_padding_is_noop_for_openai_size_and_rejects_larger():
    v = [0.1] * 1536
    assert es.fit_to_db_dimension(v) == v
    with pytest.raises(ValueError):
        es.fit_to_db_dimension([0.0] * 2048)


@pytest.fixture
def fake_ollama(monkeypatch):
    seen = []

    def handler(request):
        import json
        body = json.loads(request.content)
        seen.append((str(request.url), body))
        return httpx.Response(200, json={"embeddings": [[float(i + 1)] * 768 for i, _ in enumerate(body["input"])]})

    real = httpx.AsyncClient

    class MockClient(real):
        def __init__(self, *a, **kw):
            kw["transport"] = httpx.MockTransport(handler)
            super().__init__(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)
    return seen


async def test_ollama_provider_through_service(fake_ollama, monkeypatch):
    monkeypatch.setattr(es.config, "OLLAMA_API_BASE", "http://ollama:11434")
    monkeypatch.setattr(es.config, "OLLAMA_EMBEDDING_MODEL", "nomic-embed-text")
    svc = es.EmbeddingService(provider="ollama")
    assert isinstance(svc.provider, es.OllamaEmbeddingProvider)

    one = await svc.embed_text("hello")
    many = await svc.embed_texts(["a", "b"])

    assert len(one) == 1536 and one[:768] == [1.0] * 768 and one[768:] == [0.0] * 768
    assert [len(v) for v in many] == [1536, 1536]
    url, body = fake_ollama[0]
    assert url == "http://ollama:11434/api/embed"
    assert body == {"model": "nomic-embed-text", "input": ["hello"]}


def test_thread_search_configured_without_openai(monkeypatch):
    from core.threads import thread_search
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(es.config, "MEMORY_EMBEDDING_PROVIDER", "ollama")
    monkeypatch.setattr(thread_search.ThreadSearchService, "_instance", None)
    monkeypatch.setattr(thread_search.ThreadSearchService, "_initialized", False)
    svc = thread_search.ThreadSearchService()
    assert svc.is_configured  # was off without OPENAI_API_KEY
