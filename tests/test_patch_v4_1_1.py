"""tests/test_patch_v4_1_1.py

TDD test suite for Patch v4.1.1:
  - Bug #2a: Zero-cost LLMAdapter when no API key is configured.
  - Bug #2b: summaries_generated counts only genuine persisted LLM summaries.
  - Bug #3: GRAFO_LIGHTWEIGHT_MODE skips embeddings cleanly (0 failures/errors).
  - UX #9: Offline-first SentenceTransformer loading with fallback.
  - UX #4 & UX #1: concierge_wakeup READ_ONLY + core_memory and actionable Access denied hints.
"""

from __future__ import annotations

import logging
import sys
import types
from pathlib import Path
from typing import Any

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _StubEmbedder:
    def __init__(self) -> None:
        from storage.base_backend import EmbeddingTier
        self.tier = EmbeddingTier.FLASH
        self.dimensions = 384

    def embed(self, text: str) -> list[float]:
        return [0.1] * 384

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [[0.1] * 384 for _ in texts]


class _StubVectorStore:
    def __init__(self) -> None:
        self._available = True
        self.BATCH_SIZE = 64
        self._stored: dict[str, dict[str, Any]] = {}

    def health_check(self) -> bool:
        return True

    def get_all_stored_node_ids(self) -> set[int]:
        ids: set[int] = set()
        for doc_id in self._stored:
            if doc_id.startswith("node_"):
                try:
                    ids.add(int(doc_id.split("_", 1)[1]))
                except ValueError:
                    pass
        return ids

    def store_embeddings_batch(self, items: list[dict[str, Any]]) -> int:
        stored = 0
        for item in items:
            if item.get("embedding") is not None:
                self._stored[item["doc_id"]] = item
                stored += 1
        return stored

    def delete(self, doc_id: str) -> None:
        self._stored.pop(doc_id, None)

    def delete_batch(self, doc_ids: list[str]) -> int:
        removed = 0
        for doc_id in doc_ids:
            if self._stored.pop(doc_id, None) is not None:
                removed += 1
        return removed

    def verify_sync(self, valid_node_ids: set[int]) -> list[str]:
        return []


# ---------------------------------------------------------------------------
# Bug #2a — Zero-cost LLMAdapter without API key
# ---------------------------------------------------------------------------

def test_bug2a_llm_adapter_zero_cost_without_api_key(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Cloud providers without API key must initialize disabled at zero cost."""
    from ingestion.summarizer import LLMAdapter, ZoomSummarizer

    for var in (
        "GRAFO_LLM_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "GRAFO_LLM_PROVIDER",
        "GRAFO_LLM_BASE_URL",
    ):
        monkeypatch.delenv(var, raising=False)

    with caplog.at_level(logging.INFO, logger="grafo-concierge.summarizer"):
        gemini = LLMAdapter(model_name="gemini-2.0-flash")

    assert gemini.is_enabled is False
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert any(
        r.levelno == logging.INFO and "zero-cost" in r.getMessage().lower()
        for r in caplog.records
    )
    assert ZoomSummarizer(gemini).is_enabled is False

    # OpenAI and OpenRouter without API keys also stay disabled
    openai_adapter = LLMAdapter(model_name="gpt-4o-mini", provider="openai")
    assert openai_adapter.is_enabled is False

    openrouter_adapter = LLMAdapter(model_name="anthropic/claude-3-haiku", provider="openrouter")
    assert openrouter_adapter.is_enabled is False

    # With explicit key or GEMINI_API_KEY env var -> enabled
    assert LLMAdapter(model_name="gemini-2.0-flash", api_key="AIzaFakeKey123456").is_enabled is True
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaFakeEnvKey123456")
    assert LLMAdapter(model_name="gemini-2.0-flash").is_enabled is True

    # OpenAI-compatible local gateway (base_url set, no key) -> enabled
    local_compat = LLMAdapter(
        model_name="llama3-local",
        api_key=None,
        base_url="http://127.0.0.1:11434/v1",
        provider="openai-compatible",
    )
    assert local_compat.is_enabled is True

    # Custom call_fn -> provider="custom", enabled
    custom = LLMAdapter(model_name="none", call_fn=lambda prompt, max_tokens: "{}")
    assert custom.provider == "custom"
    assert custom.is_enabled is True


# ---------------------------------------------------------------------------
# Bug #2b — summaries_generated counts only genuine summaries
# ---------------------------------------------------------------------------

def test_bug2b_summaries_generated_counts_only_genuine_summaries(tmp_path: Path) -> None:
    """Fallback [DUMB] summaries must not increment summaries_generated or persist to SQLite."""
    from ingestion.orchestrator import IngestionManager
    from ingestion.summarizer import LLMAdapter, ZoomSummarizer
    from storage.store import SqliteStore

    proj_dumb = tmp_path / "proj_dumb"
    proj_dumb.mkdir()
    (proj_dumb / "alpha.py").write_text(
        "def alpha_fn(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )

    proj_real = tmp_path / "proj_real"
    proj_real.mkdir()
    (proj_real / "beta.py").write_text(
        "def beta_fn(x: int) -> int:\n    return x * 2\n",
        encoding="utf-8",
    )

    store = SqliteStore(str(tmp_path / "bug2b.db"))
    try:
        # Case A: LLM returns invalid JSON -> [DUMB] fallback -> summaries_generated == 0
        store.create_project("uuid-dumb", "proj-dumb")
        dumb_llm = LLMAdapter(model_name="custom", call_fn=lambda p, m: "not-valid-json")
        mgr_dumb = IngestionManager(
            sqlite_store=store,
            vector_store=_StubVectorStore(),
            embedding_manager=_StubEmbedder(),
            summarizer=ZoomSummarizer(llm_adapter=dumb_llm, sqlite_store=store),
        )
        res_dumb = mgr_dumb.mine("uuid-dumb", str(proj_dumb), summarize=True)
        assert res_dumb.nodes_created > 0
        assert res_dumb.summaries_generated == 0
        chunk_nodes_dumb = [
            n for n in store.get_nodes_by_project("uuid-dumb") if n.get("type") != "directory"
        ]
        assert len(chunk_nodes_dumb) > 0
        assert all(n.get("summary") is None for n in chunk_nodes_dumb)

        # Case B: LLM returns genuine JSON summary -> summaries_generated == persisted chunk count
        store.create_project("uuid-real", "proj-real")
        real_llm = LLMAdapter(
            model_name="custom",
            call_fn=lambda p, m: '{"summary": "Genuine summary.", "tags": ["python"]}',
        )
        mgr_real = IngestionManager(
            sqlite_store=store,
            vector_store=_StubVectorStore(),
            embedding_manager=_StubEmbedder(),
            summarizer=ZoomSummarizer(llm_adapter=real_llm, sqlite_store=store),
        )
        res_real = mgr_real.mine("uuid-real", str(proj_real), summarize=True)
        chunk_nodes_real = [
            n for n in store.get_nodes_by_project("uuid-real") if n.get("type") != "directory"
        ]
        assert len(chunk_nodes_real) > 0
        assert res_real.summaries_generated == len(chunk_nodes_real)
        assert all(n.get("summary") == "Genuine summary." for n in chunk_nodes_real)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Bug #3 — Lightweight mode mine() skips vectors without false errors
# ---------------------------------------------------------------------------

def test_bug3_lightweight_mode_mine_skips_embeddings_without_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In GRAFO_LIGHTWEIGHT_MODE=true, mine() must report 0 embeddings_failed and errors == []."""
    from ingestion.orchestrator import IngestionManager
    from storage.base_backend import EmbeddingTier
    from storage.store import SqliteStore
    from storage.vector_store import ChromaVectorStore, EmbeddingManager

    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "true")

    proj_dir = tmp_path / "lw_proj"
    proj_dir.mkdir()
    (proj_dir / "service.py").write_text(
        "def compute_total(items: list[int]) -> int:\n    return sum(items)\n",
        encoding="utf-8",
    )

    store = SqliteStore(str(tmp_path / "bug3_lw.db"))
    try:
        store.create_project("uuid-lw", "lw-proj")
        embedder = EmbeddingManager(tier=EmbeddingTier.FLASH)
        vector_store = ChromaVectorStore(
            persist_dir=str(tmp_path / "chroma_lw"),
            embedding_manager=embedder,
        )
        mgr = IngestionManager(
            sqlite_store=store,
            vector_store=vector_store,
            embedding_manager=embedder,
            summarizer=None,
        )
        res = mgr.mine("uuid-lw", str(proj_dir))
        assert res.nodes_created > 0
        assert res.embeddings_stored == 0
        assert res.embeddings_failed == 0
        assert res.errors == []
    finally:
        store.close()


# ---------------------------------------------------------------------------
# UX #9 — Offline-first SentenceTransformer loading with fallback
# ---------------------------------------------------------------------------

def test_ux9_sentence_transformer_offline_first_with_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EmbeddingManager._load_model tries local_files_only=True first, falling back if needed."""
    import storage.vector_store as vs
    from storage.base_backend import EmbeddingTier
    from storage.vector_store import EmbeddingManager

    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "false")
    monkeypatch.setattr(vs, "SENTENCE_TRANSFORMERS_AVAILABLE", True)

    # Case A: Local cache hit -> only 1 call with local_files_only=True
    calls_hit: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    class _CachedSentenceTransformer:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            calls_hit.append((args, kwargs))

    mod_hit = types.ModuleType("sentence_transformers")
    mod_hit.SentenceTransformer = _CachedSentenceTransformer  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", mod_hit)

    emb_hit = EmbeddingManager(tier=EmbeddingTier.FLASH)
    emb_hit._load_model()
    assert len(calls_hit) == 1
    assert calls_hit[0] == (("all-MiniLM-L6-v2",), {"local_files_only": True})
    assert emb_hit._model is not None

    # Case B: Cache miss or incompatible signature -> retries without local_files_only
    calls_miss: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    class _OnlineFallbackSentenceTransformer:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            calls_miss.append((args, kwargs))
            if kwargs.get("local_files_only"):
                raise OSError("Model not found in local HuggingFace cache")

    mod_miss = types.ModuleType("sentence_transformers")
    mod_miss.SentenceTransformer = _OnlineFallbackSentenceTransformer  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", mod_miss)

    emb_miss = EmbeddingManager(tier=EmbeddingTier.FLASH)
    emb_miss._load_model()
    assert len(calls_miss) == 2
    assert calls_miss[0] == (("all-MiniLM-L6-v2",), {"local_files_only": True})
    assert calls_miss[1] == (("all-MiniLM-L6-v2",), {})
    assert emb_miss._model is not None


# ---------------------------------------------------------------------------
# UX #4 & UX #1 — concierge_wakeup READ_ONLY + core_memory & Access denied hints
# ---------------------------------------------------------------------------

def test_ux4_wakeup_read_only_includes_core_memory_and_ux1_access_denied_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """concierge_wakeup is READ_ONLY and returns core_memory read-only; Access denied adds hints."""
    from core.mcp_governor import MCPToolGovernor, SecurityException
    from core.middleware import GrafoConcierge
    from ingestion.orchestrator import IngestionManager
    from storage.store import SqliteStore

    gov = MCPToolGovernor(default_state="PLANNING", max_state="MAINTENANCE")
    assert gov.TOOL_CLASSIFICATION["concierge_wakeup"] == "READ_ONLY"
    assert gov.validate_tool_execution("s1", "concierge_wakeup") is True
    filtered = gov.filter_tools("s1", [{"name": "concierge_wakeup"}, {"name": "concierge_commit"}])
    assert [t["name"] for t in filtered] == ["concierge_wakeup"]

    # UX #1 hints in PLANNING and for DANGEROUS tools
    with pytest.raises(SecurityException) as exc_local:
        gov.validate_tool_execution("s1", "concierge_commit")
    msg_local = str(exc_local.value)
    assert msg_local.startswith(
        "Access denied: tool 'concierge_commit' (category 'LOCAL_MUTATION') "
        "is blocked during state 'PLANNING' for session 's1'."
    )
    assert "GRAFO_DEFAULT_STATE=EXECUTION" in msg_local

    with pytest.raises(SecurityException) as exc_danger_plan:
        gov.validate_tool_execution("s1", "delete_project")
    assert "GRAFO_DEFAULT_STATE=MAINTENANCE" in str(exc_danger_plan.value)

    gov.set_session_state("s1", "EXECUTION")
    with pytest.raises(SecurityException) as exc_danger_exec:
        gov.validate_tool_execution("s1", "delete_project")
    assert "GRAFO_DEFAULT_STATE=MAINTENANCE" in str(exc_danger_exec.value)

    # UX #4 core_memory inclusion + zero SQLite writes during wake_up
    store = SqliteStore(str(tmp_path / "ux4_wakeup.db"))
    try:
        vec = _StubVectorStore()
        emb = _StubEmbedder()
        gc = GrafoConcierge(
            sqlite_store=store,
            vector_store=vec,  # type: ignore[arg-type]
            embedding_manager=emb,  # type: ignore[arg-type]
            ingestion_manager=IngestionManager(store, vec, emb),  # type: ignore[arg-type]
        )
        proj_uuid = gc.register_project("wakeup-proj", wing="core/test")
        gc.set_core_memory("user", "wakeup-proj", "arch", "hexagonal")
        gc.set_core_memory("user", proj_uuid, "goal", "v4.1.1")

        write_calls: list[Any] = []

        def _forbid_write(*args: Any, **kwargs: Any) -> Any:
            write_calls.append((args, kwargs))
            raise AssertionError("wake_up must not write to SQLite")

        monkeypatch.setattr(store._conn_mgr, "write", _forbid_write)

        res = gc.wake_up(proj_uuid)
        assert write_calls == []
        assert "core_memory" in res
        blocks = res["core_memory"]
        labels_by_scope = {(b["scope_type"], b["scope_id"], b["block_label"]): b["content"] for b in blocks}
        assert labels_by_scope[("user", "wakeup-proj", "arch")] == "hexagonal"
        assert labels_by_scope[("user", proj_uuid, "goal")] == "v4.1.1"
        assert len(blocks) == 2
    finally:
        store.close()
