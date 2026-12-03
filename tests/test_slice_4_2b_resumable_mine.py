"""tests/test_slice_4_2b_resumable_mine.py — TDD suite for Slice 4.2-B.

Covers:
  T1: Local-first default (summarize=False) vs explicit summarize=True + IngestionResult fields.
  T2: Resumable batched embedding and repair with time_budget_seconds.
  T3: concierge_mine MCP schema defaults (time_budget_seconds=90.0, summarize=False) & forwarding.
  T4: IngestionManager.summarize_project() + CLI `concierge summarize` & `mine` flags.
  T5: EmbeddingManager.embed_batch([]) fast short-circuit & show_progress_bar=False with TypeError fallback.
  T6: GRAFO_LIGHTWEIGHT_MODE=true regression & real embedder failure honest accounting.
"""

from __future__ import annotations

import hashlib
import inspect
from pathlib import Path
from typing import Optional

import pytest

import core.mcp_governor as _gov_mod
import interface.mcp_server as _mcp_mod
from core.mcp_governor import MCPToolGovernor
from core.middleware import GrafoConcierge
from ingestion.orchestrator import IngestionManager, IngestionResult
from ingestion.parser import ParsedChunk
from ingestion.summarizer import LLMAdapter, SummaryResult, ZoomLevel
from interface.cli import COMMAND_MAP, build_parser
from interface.mcp_server import GrafoConciergeServer
from storage.base_backend import EmbeddingTier
from storage.store import SqliteStore
from storage.vector_store import ChromaVectorStore, EmbeddingManager


class _StubEmbedder:
    """Deterministic stub embedder with optional controlled clock step and failure injection."""

    def __init__(
        self,
        *,
        fail_all: bool = False,
        on_batch: Optional[callable] = None,
    ) -> None:
        self.tier = EmbeddingTier.FLASH
        self.dimensions = 384
        self.fail_all = fail_all
        self.on_batch = on_batch
        self.batch_calls: int = 0
        self.batch_sizes: list[int] = []

    def embed(self, text: str) -> Optional[list[float]]:
        if self.fail_all or not text or not text.strip():
            return None
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        return [b / 255.0 for b in (digest * 12)[:384]]

    def embed_batch(self, texts: list[str]) -> list[Optional[list[float]]]:
        self.batch_calls += 1
        self.batch_sizes.append(len(texts))
        if self.on_batch is not None:
            self.on_batch(texts)
        if self.fail_all:
            return [None] * len(texts)
        return [self.embed(t) for t in texts]


class _SpySummarizer:
    """Spy ZoomSummarizer that counts every call and produces genuine/dumb summaries."""

    def __init__(
        self,
        *,
        is_enabled: bool = True,
        dumb_symbols: Optional[set[str]] = None,
    ) -> None:
        self.is_enabled = is_enabled
        self.dumb_symbols = dumb_symbols or set()
        self.calls: list[str] = []

    def summarize_l0(self, chunk: ParsedChunk) -> SummaryResult:
        self.calls.append(chunk.symbol_name)
        if chunk.symbol_name in self.dumb_symbols:
            return SummaryResult(
                level=ZoomLevel.L0,
                summary=f"[DUMB] {chunk.content[:20]}",
                source_label=chunk.source_file,
                is_dumb_summary=True,
                detected_tags=["dumb"],
            )
        return SummaryResult(
            level=ZoomLevel.L0,
            summary=f"Summary for {chunk.symbol_name}",
            source_label=chunk.source_file,
            is_dumb_summary=False,
            detected_tags=["python"],
        )

    async def summarize_l0_async(self, chunk: ParsedChunk) -> SummaryResult:
        return self.summarize_l0(chunk)

    def summarize_l0_grouped(
        self, chunks: list[ParsedChunk], indices: list[int]
    ) -> list[tuple[int, SummaryResult]]:
        out = []
        for idx, chunk in zip(indices, chunks):
            out.append((idx, self.summarize_l0(chunk)))
        return out


def _write_multi_chunk_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "mod_one.py").write_text(
        "def alpha_fn(x: int) -> int:\n"
        "    return x + 1\n\n"
        "def beta_fn(x: int) -> int:\n"
        "    return x + 2\n\n"
        "def gamma_fn(x: int) -> int:\n"
        "    return x + 3\n",
        encoding="utf-8",
    )
    (repo_dir / "mod_two.py").write_text(
        "def delta_fn(x: int) -> int:\n"
        "    return x + 4\n\n"
        "def epsilon_fn(x: int) -> int:\n"
        "    return x + 5\n\n"
        "def zeta_fn(x: int) -> int:\n"
        "    return x + 6\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# T1 — Local-first default (summarize=False) & explicit summarize=True
# ---------------------------------------------------------------------------


def test_t1_local_first_default_and_explicit_summarize(tmp_path: Path) -> None:
    proj_local = tmp_path / "proj_local"
    proj_local.mkdir()
    (proj_local / "app.py").write_text(
        "def fn_one():\n    return 1\n\ndef fn_two():\n    return 2\n",
        encoding="utf-8",
    )

    proj_llm = tmp_path / "proj_llm"
    proj_llm.mkdir()
    (proj_llm / "app.py").write_text(
        "def fn_three():\n    return 3\n\ndef fn_four():\n    return 4\n",
        encoding="utf-8",
    )

    store = SqliteStore(str(tmp_path / "t1.db"))
    try:
        store.create_project("uuid-local", "proj-local")
        store.create_project("uuid-llm", "proj-llm")
        vs = ChromaVectorStore(persist_dir=str(tmp_path / "chroma_t1"), collection_name="t1_col")
        embedder = _StubEmbedder()

        # Default summarize=False -> 0 LLM calls even when summarizer.is_enabled is True
        spy_local = _SpySummarizer(is_enabled=True)
        mgr_local = IngestionManager(
            sqlite_store=store,
            vector_store=vs,
            embedding_manager=embedder,
            summarizer=spy_local,
        )
        res_local = mgr_local.mine("uuid-local", str(proj_local))
        assert spy_local.calls == []
        assert res_local.summaries_generated == 0
        assert res_local.status == "completed"
        assert res_local.embeddings_pending == 0
        assert res_local.resume_hint is None
        d = res_local.to_dict()
        assert d["status"] == "completed"
        assert d["embeddings_pending"] == 0
        assert d["resume_hint"] is None

        local_nodes = [
            n for n in store.get_nodes_by_project("uuid-local") if n.get("type") != "directory"
        ]
        assert len(local_nodes) > 0
        assert all(n.get("summary") is None for n in local_nodes)

        # Explicit summarize=True -> generates & persists genuine summaries
        spy_llm = _SpySummarizer(is_enabled=True)
        mgr_llm = IngestionManager(
            sqlite_store=store,
            vector_store=vs,
            embedding_manager=embedder,
            summarizer=spy_llm,
        )
        res_llm = mgr_llm.mine("uuid-llm", str(proj_llm), summarize=True)
        llm_nodes = [
            n for n in store.get_nodes_by_project("uuid-llm") if n.get("type") != "directory"
        ]
        assert len(spy_llm.calls) > 0
        assert res_llm.summaries_generated == len(llm_nodes)
        assert all(n.get("summary") is not None for n in llm_nodes)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T2 — Resumable batched embedding and repair with time_budget_seconds
# ---------------------------------------------------------------------------


def test_t2_resumable_time_budget_across_mine_and_repair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "repo_t2"
    _write_multi_chunk_repo(repo_dir)

    clock = {"t": 100.0}
    monkeypatch.setattr("ingestion.orchestrator.time.perf_counter", lambda: clock["t"])

    def _advance_clock(_texts: list[str]) -> None:
        clock["t"] += 1.5

    store = SqliteStore(str(tmp_path / "t2.db"))
    try:
        store.create_project("uuid-t2", "repo-t2")
        vs = ChromaVectorStore(persist_dir=str(tmp_path / "chroma_t2"), collection_name="t2_col")
        embedder = _StubEmbedder(on_batch=_advance_clock)
        mgr = IngestionManager(
            sqlite_store=store,
            vector_store=vs,
            embedding_manager=embedder,
            summarizer=None,
        )

        # 1st mine: budget=1.0s, batch=2 -> processes batch 1 (2 vectors), hits deadline before batch 2
        res1 = mgr.mine("uuid-t2", str(repo_dir), time_budget_seconds=1.0, embed_batch_size=2)
        nodes_with_content = [
            n
            for n in store.get_nodes_by_project("uuid-t2", status="ACTIVE")
            if n.get("content") and n["content"].strip()
        ]
        total_chunks = len(nodes_with_content)
        assert total_chunks >= 6
        assert res1.embeddings_stored == 2
        assert len(vs.get_all_stored_node_ids()) == 2
        assert res1.status == "partial"
        assert res1.embeddings_pending == total_chunks - 2
        assert isinstance(res1.resume_hint, str) and "resume" in res1.resume_hint.lower()
        assert res1.embeddings_failed == 0
        assert res1.errors == []

        # 2nd mine: budget=1.0s, batch=2 -> 0 new files, resumes in repair_missing_vectors (2 more vectors), stops partial
        clock["t"] = 200.0
        res2 = mgr.mine("uuid-t2", str(repo_dir), time_budget_seconds=1.0, embed_batch_size=2)
        assert res2.files_processed == 0
        assert res2.embeddings_repaired == 2
        assert len(vs.get_all_stored_node_ids()) == 4
        assert res2.status == "partial"
        assert res2.embeddings_pending == total_chunks - 4
        assert isinstance(res2.resume_hint, str) and "resume" in res2.resume_hint.lower()
        assert res2.embeddings_failed == 0
        assert res2.errors == []

        # 3rd mine: generous budget=60.0s -> completes all remaining vectors
        clock["t"] = 300.0
        res3 = mgr.mine("uuid-t2", str(repo_dir), time_budget_seconds=60.0, embed_batch_size=2)
        assert res3.files_processed == 0
        assert res3.status == "completed"
        assert res3.embeddings_pending == 0
        assert res3.embeddings_repaired == total_chunks - 4
        assert res3.embeddings_failed == 0
        assert res3.errors == []
        assert len(vs.get_all_stored_node_ids()) == total_chunks
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T3 — concierge_mine MCP schema defaults & forwarding
# ---------------------------------------------------------------------------


def test_t3_mcp_concierge_mine_signature_and_forwarding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_mcp_mod, "db_manager", None)
    monkeypatch.setattr(_mcp_mod, "checkpointer", None)
    monkeypatch.setattr(_mcp_mod, "graph_rag", None)
    monkeypatch.setattr(_mcp_mod, "_gc", None)
    monkeypatch.setattr(_mcp_mod, "governor", None)
    monkeypatch.setattr(_gov_mod, "_shared_governor", MCPToolGovernor(default_state="PLANNING"))

    recorded_calls: list[dict] = []

    class _SpyIngestion:
        def mine(
            self,
            project_uuid: str,
            source_path: str,
            auto_tag: bool = True,
            summarize: bool = False,
            time_budget_seconds: Optional[float] = None,
            embed_batch_size: int = 64,
        ) -> IngestionResult:
            recorded_calls.append({
                "project_uuid": project_uuid,
                "source_path": source_path,
                "auto_tag": auto_tag,
                "summarize": summarize,
                "time_budget_seconds": time_budget_seconds,
                "embed_batch_size": embed_batch_size,
            })
            return IngestionResult()

    store = SqliteStore(str(tmp_path / "t3.db"))
    try:
        vs = ChromaVectorStore(persist_dir=str(tmp_path / "chroma_t3"), collection_name="t3_col")
        embedder = _StubEmbedder()
        gc = GrafoConcierge(
            sqlite_store=store,
            vector_store=vs,
            embedding_manager=embedder,
            ingestion_manager=_SpyIngestion(),
        )
        server = GrafoConciergeServer(concierge=gc, janitor=None)

        tools = {t.name: t for t in server.mcp._tool_manager.list_tools()}
        assert len(tools) == 31
        mine_tool = tools["concierge_mine"]

        props = (mine_tool.parameters or {}).get("properties", {})
        assert "time_budget_seconds" in props
        assert "summarize" in props

        sig = inspect.signature(mine_tool.fn)
        assert sig.parameters["time_budget_seconds"].default == 90.0
        assert sig.parameters["summarize"].default is False

        desc = mine_tool.description or ""
        assert "ChromaDB" in desc
        assert "SQLite + Qdrant" not in desc
        assert "partial" in desc.lower()
        assert "summarize" in desc.lower()

        src_dir = tmp_path / "src_t3"
        src_dir.mkdir()

        res_default = server._handle_mine(str(src_dir), "proj-t3", auto_tag=True)
        assert res_default["success"] is True
        assert recorded_calls[-1]["time_budget_seconds"] == 90.0
        assert recorded_calls[-1]["summarize"] is False

        res_custom = server._handle_mine(
            str(src_dir),
            "proj-t3",
            auto_tag=False,
            time_budget_seconds=12.5,
            summarize=True,
        )
        assert res_custom["success"] is True
        assert recorded_calls[-1]["auto_tag"] is False
        assert recorded_calls[-1]["time_budget_seconds"] == 12.5
        assert recorded_calls[-1]["summarize"] is True
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T4 — summarize_project() + CLI concierge summarize & mine flags
# ---------------------------------------------------------------------------


def test_t4_summarize_project_and_cli_summarize(tmp_path: Path) -> None:
    store = SqliteStore(str(tmp_path / "t4.db"))
    try:
        store.create_project("uuid-t4", "meu-proj")
        store.create_node("uuid-t4", "src", content=None, type_="directory")
        n1 = store.create_node("uuid-t4", "a.py::fn1", content="def fn1(): return 1", type_="function")
        n2 = store.create_node("uuid-t4", "a.py::fn2", content="def fn2(): return 2", type_="function")
        n3 = store.create_node("uuid-t4", "b.py::fn3", content="def fn3(): return 3", type_="function")
        n4 = store.create_node("uuid-t4", "b.py::dumb_fn", content="def dumb_fn(): return 4", type_="function")

        vs = ChromaVectorStore(persist_dir=str(tmp_path / "chroma_t4"), collection_name="t4_col")
        embedder = _StubEmbedder()

        # Disabled LLM -> clean response without error
        disabled_adapter = LLMAdapter(model_name="none")
        mgr_off = IngestionManager(
            sqlite_store=store,
            vector_store=vs,
            embedding_manager=embedder,
            summarizer=_SpySummarizer(is_enabled=False),
        )
        assert disabled_adapter.is_enabled is False
        res_off = mgr_off.summarize_project("uuid-t4", limit=2)
        assert res_off["llm_enabled"] is False
        assert res_off["summarized"] == 0
        assert res_off["remaining"] == 4
        assert "disabled" in res_off["message"].lower()

        # Unknown project -> ValueError
        with pytest.raises(ValueError):
            mgr_off.summarize_project("does-not-exist", limit=2)

        # Enabled summarizer with limit=2 -> updates 2 nodes, leaves 2 remaining
        spy_on = _SpySummarizer(is_enabled=True, dumb_symbols={"dumb_fn"})
        mgr_on = IngestionManager(
            sqlite_store=store,
            vector_store=vs,
            embedding_manager=embedder,
            summarizer=spy_on,
        )
        res_on_1 = mgr_on.summarize_project("uuid-t4", limit=2)
        assert res_on_1["llm_enabled"] is True
        assert res_on_1["summarized"] == 2
        assert res_on_1["remaining"] == 2
        assert res_on_1["errors"] == []

        # Second call with limit=2 processes fn3 (genuine) and dumb_fn ([DUMB] ignored)
        res_on_2 = mgr_on.summarize_project("uuid-t4", limit=2)
        assert res_on_2["llm_enabled"] is True
        assert res_on_2["summarized"] == 1
        assert res_on_2["remaining"] == 1  # dumb_fn still has summary=None

        node_map = {n["id"]: n for n in store.get_nodes_by_project("uuid-t4")}
        assert node_map[n1]["summary"] == "Summary for fn1"
        assert node_map[n2]["summary"] == "Summary for fn2"
        assert node_map[n3]["summary"] == "Summary for fn3"
        assert node_map[n4]["summary"] is None
    finally:
        store.close()

    # CLI parser & COMMAND_MAP checks
    assert "summarize" in COMMAND_MAP
    parser = build_parser()
    args_sum = parser.parse_args(["summarize", "--project", "meu-proj", "--limit", "10"])
    assert args_sum.command == "summarize"
    assert args_sum.project == "meu-proj"
    assert args_sum.limit == 10

    args_mine_flags = parser.parse_args(
        ["mine", "--path", "/tmp/p", "--name", "p", "--summarize", "--time-budget", "45"]
    )
    assert args_mine_flags.summarize is True
    assert args_mine_flags.time_budget == 45.0

    args_mine_default = parser.parse_args(["mine", "--path", "/tmp/p", "--name", "p"])
    assert args_mine_default.summarize is False
    assert args_mine_default.time_budget is None


# ---------------------------------------------------------------------------
# T5 — EmbeddingManager.embed_batch([]) & show_progress_bar=False fallback
# ---------------------------------------------------------------------------


def test_t5_embedding_manager_embed_batch_empty_and_progress_bar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    em = EmbeddingManager(tier=EmbeddingTier.FLASH)
    with monkeypatch.context() as m:
        m.setattr(
            em,
            "_load_model",
            lambda: (_ for _ in ()).throw(AssertionError("_load_model must not be called for empty texts")),
        )
        assert em.embed_batch([]) == []

    # Bypass _load_model since _model is injected (real _load_model returns immediately)
    class _Vec:
        def __init__(self, vals):
            self._vals = vals

        def tolist(self):
            return list(self._vals)

    seen_kwargs: list[dict] = []

    class _ModernModel:
        def encode(self, texts, show_progress_bar=True):
            seen_kwargs.append({"show_progress_bar": show_progress_bar})
            return [_Vec([0.5, 0.5]) for _ in texts]

    em._model = _ModernModel()
    out_modern = em.embed_batch(["hello"])
    assert out_modern == [[0.5, 0.5]]
    assert seen_kwargs == [{"show_progress_bar": False}]

    class _LegacyStubModel:
        def encode(self, texts):
            return [_Vec([0.25, 0.75]) for _ in texts]

    em._model = _LegacyStubModel()
    out_legacy = em.embed_batch(["world"])
    assert out_legacy == [[0.25, 0.75]]


# ---------------------------------------------------------------------------
# T6 — Lightweight regression & real embedder failure accounting
# ---------------------------------------------------------------------------


def test_t6_lightweight_regression_and_real_embedder_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_lw = tmp_path / "repo_lw"
    _write_multi_chunk_repo(repo_lw)

    repo_fail = tmp_path / "repo_fail"
    _write_multi_chunk_repo(repo_fail)

    store = SqliteStore(str(tmp_path / "t6.db"))
    try:
        # Lightweight mode
        monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "true")
        store.create_project("uuid-lw", "repo-lw")
        vs_lw = ChromaVectorStore(persist_dir=str(tmp_path / "chroma_lw"), collection_name="lw_col")
        mgr_lw = IngestionManager(
            sqlite_store=store,
            vector_store=vs_lw,
            embedding_manager=EmbeddingManager(tier=EmbeddingTier.FLASH),
            summarizer=None,
        )
        res_lw = mgr_lw.mine("uuid-lw", str(repo_lw))
        assert res_lw.nodes_created > 0
        assert res_lw.status == "completed"
        assert res_lw.embeddings_pending == 0
        assert res_lw.embeddings_failed == 0
        assert res_lw.errors == []

        # Normal mode with failing embedder stops after 1st failed batch and counts all unembedded chunks
        monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "false")
        store.create_project("uuid-fail", "repo-fail")
        vs_fail = ChromaVectorStore(persist_dir=str(tmp_path / "chroma_fail"), collection_name="fail_col")
        failing_embedder = _StubEmbedder(fail_all=True)
        mgr_fail = IngestionManager(
            sqlite_store=store,
            vector_store=vs_fail,
            embedding_manager=failing_embedder,
            summarizer=None,
        )
        res_fail = mgr_fail.mine("uuid-fail", str(repo_fail), embed_batch_size=2)
        nodes_with_content = [
            n
            for n in store.get_nodes_by_project("uuid-fail", status="ACTIVE")
            if n.get("content") and n["content"].strip()
        ]
        assert len(nodes_with_content) >= 6
        assert res_fail.embeddings_stored == 0
        assert res_fail.embeddings_failed == len(nodes_with_content)
        assert len(res_fail.errors) > 0
        assert failing_embedder.batch_calls == 1
    finally:
        store.close()
