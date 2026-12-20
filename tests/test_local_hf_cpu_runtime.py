"""Local HuggingFace embeddings on CPU: float32, bounded threads, two lanes.

Measured on a 16-core host on 2026-12-20: transformers 5 loaded
Qwen/Qwen3-Embedding-0.6B in bfloat16 on CPU. One 5,200-character memory
took 78 s on 4 cores (float32: 23 s), and concurrent encodes each started
their own 8-thread team until the 16-core host sat at 100 % for hours.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import types

import pytest

from nexus_memory import embeddings as emb


class _Vec:
    def __init__(self, values):
        self._values = list(values)

    def tolist(self):
        return list(self._values)

    def __len__(self):
        return len(self._values)


def test_local_hf_threads_default_and_env(monkeypatch):
    monkeypatch.delenv("NEXUS_HF_THREADS", raising=False)
    monkeypatch.setattr(emb.os, "cpu_count", lambda: 16)
    assert emb._local_hf_threads() == 4

    monkeypatch.setattr(emb.os, "cpu_count", lambda: 2)
    assert emb._local_hf_threads() == 1

    monkeypatch.setenv("NEXUS_HF_THREADS", "6")
    assert emb._local_hf_threads() == 6

    monkeypatch.setenv("NEXUS_HF_THREADS", "kaputt")
    monkeypatch.setattr(emb.os, "cpu_count", lambda: 16)
    assert emb._local_hf_threads() == 4


class _FakeST:
    captured: dict = {}

    def __init__(self, name, device=None, model_kwargs=None, **kwargs):
        _FakeST.captured = {
            "name": name,
            "device": device,
            "model_kwargs": model_kwargs,
        }

    def encode(self, text, **kwargs):
        return _Vec([0.0] * 8)


def _install_fake_st(monkeypatch):
    module = types.ModuleType("sentence_transformers")
    module.SentenceTransformer = _FakeST
    monkeypatch.setitem(sys.modules, "sentence_transformers", module)
    for name in ("OPENAI_API_KEY", "GOOGLE_API_KEY", "JINA_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("NEXUS_HF_DEVICE", raising=False)
    monkeypatch.setenv("NEXUS_EMBEDDING_PROVIDER", "sentence-transformers")


def test_cpu_load_forces_float32_and_bounded_threads(monkeypatch):
    torch = pytest.importorskip("torch")
    _install_fake_st(monkeypatch)
    monkeypatch.setattr(emb, "_local_hf_is_cpu", lambda device: True)
    monkeypatch.setenv("NEXUS_HF_THREADS", "4")
    called = []
    monkeypatch.setattr(torch, "set_num_threads", lambda n: called.append(n))

    provider = emb.EmbeddingProvider(preferred="sentence-transformers")

    assert provider.available
    assert called == [4]
    assert _FakeST.captured["model_kwargs"]["torch_dtype"] is torch.float32


def test_non_cpu_device_keeps_library_dtype_and_threads(monkeypatch):
    torch = pytest.importorskip("torch")
    _install_fake_st(monkeypatch)
    monkeypatch.setenv("NEXUS_HF_DEVICE", "cuda")
    called = []
    monkeypatch.setattr(torch, "set_num_threads", lambda n: called.append(n))

    provider = emb.EmbeddingProvider(preferred="sentence-transformers")

    assert provider.available
    assert called == []
    assert _FakeST.captured["device"] == "cuda"
    assert _FakeST.captured["model_kwargs"] is None


class _BlockingModel:
    def __init__(self):
        self.started: dict[str, threading.Event] = {}
        self.release: dict[str, threading.Event] = {}
        self.running = 0
        self.max_running = 0
        self._guard = threading.Lock()

    def event(self, text):
        self.started.setdefault(text, threading.Event())
        self.release.setdefault(text, threading.Event())
        return self.started[text], self.release[text]

    def encode(self, text):
        started, release = self.event(text)
        with self._guard:
            self.running += 1
            self.max_running = max(self.max_running, self.running)
        started.set()
        assert release.wait(3), f"test release for {text!r} timed out"
        with self._guard:
            self.running -= 1
        return _Vec([1.0, 2.0, 3.0, 4.0])


def _bare_provider(model):
    provider = emb.EmbeddingProvider.__new__(emb.EmbeddingProvider)
    provider._backend = "sentence-transformers"
    provider._model = model
    provider._name = "fake"
    provider._dim = 4
    provider._query_encode_lock = threading.Lock()
    provider._doc_encode_lock = threading.Lock()
    return provider


def test_document_encode_is_serialized_but_query_lane_runs(monkeypatch):
    async def scenario():
        model = _BlockingModel()
        provider = _bare_provider(model)
        doc1_started, doc1_release = model.event("doc1")
        query_started, query_release = model.event("query")
        doc2_started, doc2_release = model.event("doc2")

        doc1 = asyncio.create_task(provider.embed("doc1", is_query=False))
        assert await asyncio.to_thread(doc1_started.wait, 1)
        # A short recall query must not wait behind a long document encode.
        query = asyncio.create_task(provider.embed("query", is_query=True))
        assert await asyncio.to_thread(query_started.wait, 1)
        assert model.max_running == 2
        # A second document waits for the first document slot.
        doc2 = asyncio.create_task(provider.embed("doc2", is_query=False))
        await asyncio.sleep(0.1)
        assert not doc2_started.is_set()

        doc1_release.set()
        query_release.set()
        assert await asyncio.to_thread(doc2_started.wait, 1)
        doc2_release.set()
        results = await asyncio.gather(doc1, query, doc2)
        assert results == [[1.0, 2.0, 3.0, 4.0]] * 3

    asyncio.run(scenario())
