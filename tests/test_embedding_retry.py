"""generate_embeddings_batch retries transient Vertex failures, boundedly
(the class docstring promised retry; the code had none)."""

import time
from types import SimpleNamespace

from app.services import embedding_service


class FlakyModel:
    def __init__(self, failures):
        self.failures = failures
        self.calls = 0

    def get_embeddings(self, inputs):
        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError("503 Service Unavailable")
        return [SimpleNamespace(values=[float(i)] * 3) for i, _ in enumerate(inputs)]


def svc_with(model, monkeypatch):
    svc = object.__new__(embedding_service.EmbeddingService)
    svc.model, svc.task_type = model, "SEMANTIC_SIMILARITY"
    monkeypatch.setattr(embedding_service, "TextEmbeddingInput", lambda text, task_type: text)
    monkeypatch.setattr(time, "sleep", lambda s: None)  # backoff, not under test
    return svc


def test_batch_retries_transient_failure(monkeypatch):
    model = FlakyModel(failures=1)
    out = svc_with(model, monkeypatch).generate_embeddings_batch(["a", "b"])
    assert out == [[0.0] * 3, [1.0] * 3]
    assert model.calls == 2


def test_batch_retry_is_bounded(monkeypatch):
    model = FlakyModel(failures=99)
    out = svc_with(model, monkeypatch).generate_embeddings_batch(["a"])
    assert out == [None]
    assert 1 < model.calls <= 3  # retried, but bounded
