"""Onda 2B (P2) hardening regression tests for v4.2.2.

Covers:
  - P2-1: Remove interface/queue_writer.py, eliminate reverse core -> interface
          imports, unify ConciergeDatabaseManager / AgnosticCheckpointer on the
          canonical storage/connection.py ConnectionManager (WAL, busy_timeout,
          PRAGMA foreign_keys = ON), and wire GrafoConciergeServer to share the
          active store's ConnectionManager.
  - P2-2: Propagate GRAFO_EMBEDDING_MODEL / ConciergeConfig.embedding_model to
          EmbeddingManager across main.bootstrap, interface.cli._bootstrap_concierge,
          and GrafoConcierge while keeping all-MiniLM-L6-v2 as default and
          respecting GRAFO_LIGHTWEIGHT_MODE=true.
  - P2-3: Unify official defaults (10 MB, 1000/1500/1500 tokens) in
          ConciergeConfig and propagate custom overrides into ProjectCrawler,
          IngestionManager, and ZoomSummarizer.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import sqlite3
import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

import core.mcp_governor as gov_mod
import ingestion.summarizer as summarizer_mod
import interface.cli as cli_mod
import interface.mcp_server as mcp_server_mod
import main as main_mod
import storage.vector_store as vector_store_mod
from core.checkpointer import AgnosticCheckpointer
from core.config import DEFAULT_CONFIG, ConciergeConfig
from core.database import ConciergeDatabaseManager
from core.mcp_governor import MCPToolGovernor
from ingestion.crawler import FileCategory, ProjectCrawler
from ingestion.orchestrator import IngestionManager
from ingestion.parser import ChunkType, ParsedChunk
from ingestion.summarizer import LLMAdapter, ZoomLevel, ZoomSummarizer
from interface.mcp_server import GrafoConciergeServer
from storage.base_backend import EmbeddingTier
from storage.connection import ConnectionManager
from storage.schema import SchemaManager
from storage.store import SqliteStore
from storage.vector_store import EmbeddingManager


REPO_ROOT = Path(__file__).resolve().parent.parent


def _init_official_schema(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        SchemaManager(conn).apply_full_schema()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# P2-1: Remove interface/queue_writer.py & unify on storage/connection.py
# ---------------------------------------------------------------------------


def test_p2_1_no_interface_imports_in_core_ast():
    """Zero imports of 'interface' or 'interface.*' inside core/."""
    core_dir = REPO_ROOT / "core"
    offenders: list[str] = []

    for py_file in sorted(core_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "interface" or alias.name.startswith("interface."):
                        offenders.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "interface" or mod.startswith("interface."):
                    offenders.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}: from {mod} import ...")

    assert offenders == [], f"Found forbidden core -> interface imports: {offenders}"


def test_p2_1_queue_writer_module_removed():
    """interface/queue_writer.py must not exist in the live package."""
    assert not (REPO_ROOT / "interface" / "queue_writer.py").exists()
    assert importlib.util.find_spec("interface.queue_writer") is None


def test_p2_1_database_manager_uses_canonical_connection_manager_fk_and_concurrency(tmp_path: Path):
    """Standalone and shared ConnectionManager modes enforce FK, WAL, concurrency, and clean close."""
    db_path = tmp_path / "p2_1_standalone.db"
    _init_official_schema(db_path)

    # Standalone mode creates & owns its ConnectionManager
    db_mgr = ConciergeDatabaseManager(str(db_path))
    try:
        assert isinstance(db_mgr.connection_manager, ConnectionManager)
        assert db_mgr.read_query("PRAGMA foreign_keys;") == [(1,)]

        # Foreign key enforcement on write path
        ok, err = db_mgr.execute_write(
            "INSERT INTO nodes (project_uuid, label, node_type, status) VALUES (?, ?, ?, ?);",
            ("nonexistent-project-uuid", "orphan.py", "MODULE", "ACTIVE"),
        )
        assert ok is False
        assert "foreign key" in str(err).lower()

        # Concurrent writes through AgnosticCheckpointer (8 threads x 15 writes = 120)
        cp = AgnosticCheckpointer(db_mgr)
        errors: list[Any] = []
        err_lock = threading.Lock()
        num_threads = 8
        writes_per_thread = 15

        def _worker(tid: int) -> None:
            for i in range(writes_per_thread):
                saved, save_err = cp.save_checkpoint_detailed(
                    agent_id=f"agent-{tid}",
                    session_id=f"sess-{tid}",
                    checkpoint_id=f"cp-{i:03d}",
                    state_dict={"tid": tid, "i": i},
                )
                if not saved:
                    with err_lock:
                        errors.append(save_err)

        threads = [threading.Thread(target=_worker, args=(t,)) for t in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)

        assert errors == [], f"Concurrent checkpoint writes failed: {errors}"
        rows = db_mgr.read_query("SELECT COUNT(*) FROM agent_checkpoints;")
        assert rows == [(num_threads * writes_per_thread,)]

        writer_thread = db_mgr.connection_manager._write_queue._thread
        assert writer_thread.is_alive()
    finally:
        db_mgr.close()

    assert not writer_thread.is_alive(), "Owned writer thread leaked after db_mgr.close()"

    # Shared injected ConnectionManager must NOT be stopped by db_mgr.close()
    shared_db = tmp_path / "p2_1_shared.db"
    _init_official_schema(shared_db)
    shared_cm = ConnectionManager(str(shared_db))
    shared_cm.start()
    try:
        shared_mgr = ConciergeDatabaseManager(str(shared_db), connection_manager=shared_cm)
        assert shared_mgr.connection_manager is shared_cm
        assert shared_mgr.read_query("PRAGMA foreign_keys;") == [(1,)]
        shared_mgr.close()
        assert shared_cm._write_queue._thread.is_alive(), "db_mgr.close() must not stop an injected shared ConnectionManager"
    finally:
        shared_cm.close()
    assert not shared_cm._write_queue._thread.is_alive()


def test_p2_1_mcp_server_wires_checkpointer_to_shared_store_connection_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """GrafoConciergeServer shares store._conn_mgr with ConciergeDatabaseManager and AgnosticCheckpointer."""
    monkeypatch.setattr(mcp_server_mod, "governor", None)
    monkeypatch.setattr(mcp_server_mod, "db_manager", None)
    monkeypatch.setattr(mcp_server_mod, "checkpointer", None)
    monkeypatch.setattr(mcp_server_mod, "graph_rag", None)
    gov = MCPToolGovernor(default_state="EXECUTION")
    monkeypatch.setattr(gov_mod, "_shared_governor", gov)

    db_path = tmp_path / "p2_1_mcp.db"
    store = SqliteStore(str(db_path))
    try:
        stub_gc = SimpleNamespace(_store=store, config=None)
        server = GrafoConciergeServer(concierge=stub_gc)

        assert mcp_server_mod.db_manager is not None
        assert mcp_server_mod.db_manager.connection_manager is store._conn_mgr
        assert mcp_server_mod.checkpointer.db_manager is mcp_server_mod.db_manager
        assert server._db_manager is mcp_server_mod.db_manager

        # Spy on store._conn_mgr.write to verify checkpoint write flows through shared queue
        original_write = store._conn_mgr.write
        write_calls = 0

        def _spy_write(fn, *args, **kwargs):
            nonlocal write_calls
            write_calls += 1
            return original_write(fn, *args, **kwargs)

        monkeypatch.setattr(store._conn_mgr, "write", _spy_write)

        saved = mcp_server_mod.checkpointer.save_checkpoint("a1", "s1", "c1", {"k": 1})
        assert saved is True
        assert write_calls >= 1
        assert mcp_server_mod.checkpointer.get_checkpoint("a1", "s1", "c1") == {"k": 1}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# P2-2: Propagate GRAFO_EMBEDDING_MODEL to EmbeddingManager
# ---------------------------------------------------------------------------


def test_p2_2_config_from_env_and_default_embedding_model(monkeypatch: pytest.MonkeyPatch):
    """ConciergeConfig.from_env() respects GRAFO_EMBEDDING_MODEL, blank fallback, and explicit overrides."""
    monkeypatch.delenv("GRAFO_EMBEDDING_MODEL", raising=False)
    assert ConciergeConfig.from_env().embedding_model == "all-MiniLM-L6-v2"

    monkeypatch.setenv("GRAFO_EMBEDDING_MODEL", "   ")
    assert ConciergeConfig.from_env().embedding_model == "all-MiniLM-L6-v2"

    monkeypatch.setenv("GRAFO_EMBEDDING_MODEL", "custom/test-embed-model")
    assert ConciergeConfig.from_env().embedding_model == "custom/test-embed-model"

    explicit = ConciergeConfig(embedding_model="explicit/model")
    assert explicit.embedding_model == "explicit/model"
    assert ConciergeConfig.from_env(embedding_model="explicit/model").embedding_model == "explicit/model"


def test_p2_2_embedding_manager_propagates_model_name_and_respects_lightweight(
    monkeypatch: pytest.MonkeyPatch,
):
    """EmbeddingManager uses model_name without mutating TIER_CONFIG and respects lightweight mode."""
    monkeypatch.delenv("GRAFO_EMBEDDING_MODEL", raising=False)
    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "false")

    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    class _FakeVec:
        def __init__(self, vals: list[float]) -> None:
            self._vals = vals

        def tolist(self) -> list[float]:
            return list(self._vals)

    class _FakeSentenceTransformer:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            calls.append((args, kwargs))

        def get_sentence_embedding_dimension(self) -> int:
            return 768

        def encode(self, text: Any, **kwargs: Any) -> Any:
            if isinstance(text, list):
                return [_FakeVec([0.1, 0.2, 0.3]) for _ in text]
            return _FakeVec([0.1, 0.2, 0.3])

    fake_st_mod = types.ModuleType("sentence_transformers")
    fake_st_mod.SentenceTransformer = _FakeSentenceTransformer
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_st_mod)
    monkeypatch.setattr(vector_store_mod, "SENTENCE_TRANSFORMERS_AVAILABLE", True)

    mgr = EmbeddingManager(tier=EmbeddingTier.FLASH, model_name="custom/test-embed-model")
    assert mgr.model_name == "custom/test-embed-model"
    assert EmbeddingManager.TIER_CONFIG[EmbeddingTier.FLASH]["model_name"] == "all-MiniLM-L6-v2"

    vec = mgr.embed("hello")
    assert vec == [0.1, 0.2, 0.3]
    assert mgr.dimensions == 768
    assert calls == [(("custom/test-embed-model",), {"local_files_only": True})]

    # Lightweight mode bypasses SentenceTransformer completely
    calls.clear()
    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "true")
    lw_mgr = EmbeddingManager(tier=EmbeddingTier.FLASH, model_name="custom/test-embed-model")
    assert lw_mgr.embed("hello") is None
    assert lw_mgr.embed_batch(["hello"]) == [None]
    assert calls == []


def test_p2_2_bootstrap_wiring_main_cli_and_concierge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """main.bootstrap() and interface.cli._bootstrap_concierge() propagate GRAFO_EMBEDDING_MODEL."""
    db_path = tmp_path / "boot.db"
    chroma_path = tmp_path / "chroma"
    monkeypatch.setenv("GRAFO_EMBEDDING_MODEL", "custom/test-embed-model")
    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "true")
    monkeypatch.setenv("GRAFO_DB_PATH", str(db_path))
    monkeypatch.setenv("GRAFO_CHROMA_PATH", str(chroma_path))
    monkeypatch.setenv("GRAFO_VECTOR_BACKEND", "chroma")
    monkeypatch.setattr(main_mod, "DB_PATH", str(db_path))
    monkeypatch.setattr(main_mod, "CHROMA_PATH", str(chroma_path))
    monkeypatch.setattr(mcp_server_mod, "governor", None)
    monkeypatch.setattr(mcp_server_mod, "db_manager", None)
    monkeypatch.setattr(mcp_server_mod, "checkpointer", None)
    monkeypatch.setattr(mcp_server_mod, "graph_rag", None)

    server, _janitor, store = main_mod.bootstrap()
    try:
        assert server._gc.config.embedding_model == "custom/test-embed-model"
        assert server._gc._embedder.model_name == "custom/test-embed-model"
    finally:
        store.close()

    # Reset sentinels and test explicit ConciergeConfig override
    monkeypatch.setattr(mcp_server_mod, "db_manager", None)
    monkeypatch.setattr(mcp_server_mod, "checkpointer", None)
    monkeypatch.setattr(mcp_server_mod, "graph_rag", None)
    server2, _janitor2, store2 = main_mod.bootstrap(
        config=ConciergeConfig(embedding_model="explicit/boot-model")
    )
    try:
        assert server2._gc.config.embedding_model == "explicit/boot-model"
        assert server2._gc._embedder.model_name == "explicit/boot-model"
    finally:
        store2.close()

    # CLI bootstrap wiring
    gc, cli_store = cli_mod._bootstrap_concierge()
    try:
        assert gc.config.embedding_model == "custom/test-embed-model"
        assert gc._embedder.model_name == "custom/test-embed-model"
    finally:
        cli_store.close()


# ---------------------------------------------------------------------------
# P2-3: Unify official limits (10 MB and 1000/1500/1500 tokens) in ConciergeConfig
# ---------------------------------------------------------------------------


def test_p2_3_config_defaults_and_synced_constants(monkeypatch: pytest.MonkeyPatch):
    """ConciergeConfig defaults match official 10 MB / 1000 / 1500 / 1500 limits and class/module constants."""
    monkeypatch.delenv("GRAFO_EMBEDDING_MODEL", raising=False)
    monkeypatch.delenv("GRAFO_LIGHTWEIGHT_MODE", raising=False)
    monkeypatch.delenv("GRAFO_API_KEY", raising=False)
    monkeypatch.delenv("GRAFO_CORS_ORIGINS", raising=False)

    cfg = ConciergeConfig()
    assert cfg.max_file_size_bytes == 10 * 1024 * 1024
    assert cfg.max_l0_tokens == 1000
    assert cfg.max_l1_tokens == 1500
    assert cfg.max_l2_tokens == 1500

    assert ProjectCrawler.MAX_FILE_SIZE_BYTES == DEFAULT_CONFIG.max_file_size_bytes == 10 * 1024 * 1024
    assert summarizer_mod.MAX_L0_TOKENS == ZoomSummarizer.MAX_L0_TOKENS == DEFAULT_CONFIG.max_l0_tokens == 1000
    assert summarizer_mod.MAX_L1_TOKENS == ZoomSummarizer.MAX_L1_TOKENS == DEFAULT_CONFIG.max_l1_tokens == 1500
    assert summarizer_mod.MAX_L2_TOKENS == ZoomSummarizer.MAX_L2_TOKENS == DEFAULT_CONFIG.max_l2_tokens == 1500


def test_p2_3_crawler_and_ingestion_manager_respect_custom_max_file_size(tmp_path: Path):
    """ProjectCrawler and IngestionManager enforce custom max_file_size_bytes without mutating class constant."""
    src_dir = tmp_path / "repo"
    src_dir.mkdir()
    (src_dir / "small.py").write_text("x = 1\n" * 5, encoding="utf-8")    # 30 bytes
    (src_dir / "large.py").write_text("y = 2\n" * 50, encoding="utf-8")   # 300 bytes

    custom_cfg = ConciergeConfig(max_file_size_bytes=100)
    store = SqliteStore(str(tmp_path / "p2_3.db"))
    try:
        crawler = ProjectCrawler(store, config=custom_cfg)
        entries, _ = crawler.scan_eligible(str(src_dir))
        paths = [e["relative_path"] for e in entries]
        assert "small.py" in paths
        assert "large.py" not in paths
        assert ProjectCrawler.MAX_FILE_SIZE_BYTES == 10 * 1024 * 1024

        stub_vec = MagicMock()
        stub_emb = SimpleNamespace(tier=EmbeddingTier.FLASH)
        mgr = IngestionManager(
            sqlite_store=store,
            vector_store=stub_vec,
            embedding_manager=stub_emb,
            config=custom_cfg,
        )
        mgr_entries, _ = mgr._crawler.scan_eligible(str(src_dir))
        mgr_paths = [e["relative_path"] for e in mgr_entries]
        assert "small.py" in mgr_paths
        assert "large.py" not in mgr_paths
    finally:
        store.close()


def test_p2_3_summarizer_respects_custom_token_limits():
    """ZoomSummarizer applies custom L0/L1/L2 token limits to LLM calls and dumb fallback."""
    sync_max_tokens: list[int] = []
    async_max_tokens: list[int] = []

    def _call_fn(prompt: str, max_tokens: int) -> str:
        sync_max_tokens.append(max_tokens)
        return '{"summary": "ok", "tags": ["api"]}'

    llm = LLMAdapter(model_name="stub", call_fn=_call_fn)

    async def _fake_generate_async(prompt: str, max_tokens: int = 1000) -> str:
        async_max_tokens.append(max_tokens)
        return '{"summary": "async ok", "tags": []}'

    llm.generate_async = _fake_generate_async  # type: ignore[method-assign]

    custom_cfg = ConciergeConfig(max_l0_tokens=222, max_l1_tokens=333, max_l2_tokens=444)
    summarizer = ZoomSummarizer(llm_adapter=llm, config=custom_cfg)

    chunk = ParsedChunk(
        content="def run():\n    return 1\n",
        armored_content="<code_context>def run():\n    return 1\n</code_context>",
        chunk_type=ChunkType.FUNCTION,
        chunk_index=0,
        source_file="src/app.py",
        file_hash="abc123",
        category=FileCategory.CODE,
        start_line=1,
        end_line=2,
        symbol_name="run",
        detected_tags=[],
        estimated_tokens=10,
    )

    l0 = summarizer.summarize_l0(chunk)
    l0_async = asyncio.run(summarizer.summarize_l0_async(chunk))
    l1 = summarizer.summarize_l1([l0, l0_async], cluster_label="src")
    l2 = summarizer.summarize_l2([l1], project_name="demo")
    assert l2.level == ZoomLevel.L2

    assert sync_max_tokens == [222, 333, 444]
    assert async_max_tokens == [222]

    # Dumb summary fallback must also respect custom max_l0_tokens
    bad_llm = LLMAdapter(model_name="stub", call_fn=lambda p, m: "not-json")
    dumb_cfg = ConciergeConfig(max_l0_tokens=10)
    dumb_summarizer = ZoomSummarizer(llm_adapter=bad_llm, config=dumb_cfg)
    long_chunk = ParsedChunk(
        content="word " * 100,
        armored_content="word " * 100,
        chunk_type=ChunkType.MODULE,
        chunk_index=0,
        source_file="src/long.py",
        file_hash="def456",
        category=FileCategory.CODE,
        start_line=1,
        end_line=1,
        symbol_name="long",
        detected_tags=[],
        estimated_tokens=200,
    )
    dumb_res = dumb_summarizer.summarize_l0(long_chunk)
    assert dumb_res.is_dumb_summary is True
    assert len(dumb_res.summary) <= 10 * 4 + len("[DUMB] ...")
