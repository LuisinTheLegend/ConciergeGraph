"""
tests/test_slice_4_2a_ax_observability.py — TDD suite for Slice 4.2-A.

Covers:
1. Autouse DB/Chroma environment isolation in tests/conftest.py.
2. Native FastMCP instructions, actionable tool descriptions, and Qdrant cleanup.
3. Transparent folder_name resolution in _handle_wakeup, _handle_commit,
   _handle_resume, and _handle_status (preserving project_uuid parameter name).
4. Real observability in concierge_status (governance, vector_store, llm without
   secrets) and boot banner logs in main.py.
5. Multi-type node_types filter across SqliteStore, HybridSearchEngine (hybrid +
   FTS-only fallback), GrafoConcierge, and GrafoConciergeServer._handle_search.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import core.mcp_governor as _gov_mod
import interface.mcp_server as _mcp_mod
from core.config import ConciergeConfig
from core.hybrid_search import HybridSearchEngine
from core.mcp_governor import MCPToolGovernor
from core.middleware import GrafoConcierge
from core.project_index import ProjectIndex
from interface.mcp_server import GrafoConciergeServer
from storage.store import SqliteStore

REPO_ROOT = Path(__file__).resolve().parent.parent


class _DummyEmbedder:
    class _tier:
        value = "FLASH"

    tier = _tier()

    def __init__(self, return_none: bool = False):
        self._return_none = return_none

    def embed(self, text: str):
        if self._return_none:
            return None
        return [0.1] * 384

    def embed_batch(self, texts: list[str]):
        return [[0.1] * 384 for _ in texts]


class _DummyVectorStore:
    def __init__(self, ranked_node_ids: list[int] | None = None, available: bool = True):
        self._ranked_node_ids = list(ranked_node_ids or [])
        self._available = available
        self.search_calls: list[dict] = []

    def search(self, query_embedding, project_uuids, top_k=10, filters=None):
        self.search_calls.append(
            {
                "project_uuids": list(project_uuids),
                "top_k": top_k,
            }
        )

        project_uuid = project_uuids[0] if project_uuids else ""

        class _Res:
            def __init__(self, nid: int, score: float, proj_uuid: str):
                self.node_id = nid
                self.doc_id = f"node_{nid}"
                self.project_uuid = proj_uuid
                self.score = score
                self.metadata = {"node_id": nid, "project_uuid": proj_uuid}

        return [
            _Res(nid, max(0.1, 0.95 - idx * 0.05), project_uuid)
            for idx, nid in enumerate(self._ranked_node_ids[:top_k])
        ]

    def store_embeddings_batch(self, items):
        return len(items)

    def delete_batch(self, doc_ids):
        return len(doc_ids)

    def count(self, project_uuid=None):
        return len(self._ranked_node_ids)

    def reset_collection(self):
        return True


class _DummyLLMAdapter:
    def __init__(self, enabled: bool = True, provider: str = "gemini", model_name: str = "gemini-2.0-flash"):
        self.is_enabled = enabled
        self.provider = provider
        self.model_name = model_name
        self._api_key = "AIzaSyShouldNeverLeakFromLLMAdapter"


class _DummySummarizer:
    def __init__(self, llm: _DummyLLMAdapter):
        self._llm = llm


class _DummyIngestionManager:
    def __init__(self, llm: _DummyLLMAdapter | None = None):
        self._summarizer = _DummySummarizer(llm) if llm is not None else None

    def mine(
        self,
        project_uuid,
        source_path,
        auto_tag=True,
        summarize=False,
        time_budget_seconds=None,
        embed_batch_size=64,
    ):
        raise NotImplementedError


def _make_isolated_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    ranked_node_ids: list[int] | None = None,
    vector_available: bool = True,
    embedder_none: bool = False,
    llm_adapter: _DummyLLMAdapter | None = None,
    default_state: str = "PLANNING",
):
    monkeypatch.setattr(_mcp_mod, "db_manager", None)
    monkeypatch.setattr(_mcp_mod, "checkpointer", None)
    monkeypatch.setattr(_mcp_mod, "graph_rag", None)
    monkeypatch.setattr(_mcp_mod, "_gc", None)
    monkeypatch.setattr(_mcp_mod, "governor", None)
    monkeypatch.setattr(_gov_mod, "_shared_governor", MCPToolGovernor(default_state=default_state))

    store = SqliteStore(str(tmp_path / "slice_42a.db"))
    vector = _DummyVectorStore(ranked_node_ids=ranked_node_ids, available=vector_available)
    embedder = _DummyEmbedder(return_none=embedder_none)
    ingestion = _DummyIngestionManager(llm=llm_adapter)
    gc = GrafoConcierge(
        sqlite_store=store,
        vector_store=vector,
        embedding_manager=embedder,
        ingestion_manager=ingestion,
        llm_adapter=llm_adapter,
    )
    server = GrafoConciergeServer(concierge=gc, janitor=None)
    return server, store, vector


# ---------------------------------------------------------------------------
# 1.1 conftest.py DB/Chroma isolation
# ---------------------------------------------------------------------------

def test_conftest_isolates_db_and_chroma_paths(tmp_path: Path):
    db_path = os.environ.get("GRAFO_DB_PATH", "")
    chroma_path = os.environ.get("GRAFO_CHROMA_PATH", "")
    assert db_path, "GRAFO_DB_PATH must be set by autouse conftest fixture"
    assert chroma_path, "GRAFO_CHROMA_PATH must be set by autouse conftest fixture"

    repo_data = (REPO_ROOT / "data").resolve()
    resolved_db = Path(db_path).resolve()
    resolved_chroma = Path(chroma_path).resolve()

    assert not resolved_db.is_relative_to(repo_data)
    assert not resolved_chroma.is_relative_to(repo_data)
    assert resolved_db.parent == (tmp_path / "grafo_test_data").resolve()
    assert resolved_chroma.parent == (tmp_path / "grafo_test_data").resolve()


def test_conftest_allows_explicit_env_override(tmp_path: Path):
    isolated_db = Path(os.environ["GRAFO_DB_PATH"]).resolve()
    custom_db = tmp_path / "custom" / "override.db"
    custom_chroma = tmp_path / "custom" / "override_chroma"

    # 1. Explicit SqliteStore(db_path=...) persists to custom_db without touching isolated_db
    store = SqliteStore(db_path=str(custom_db))
    try:
        proj_uuid = str(uuid.uuid4())
        store.create_project(proj_uuid, "explicit-override-proj", primary_wing="backend")
        fetched = store.get_project(proj_uuid)
        assert fetched["folder_name"] == "explicit-override-proj"
        assert custom_db.is_file()
        assert not isolated_db.exists()
    finally:
        store.close()

    # 2. Subprocess bootstrap/main resolves explicit GRAFO_DB_PATH / GRAFO_CHROMA_PATH overrides
    env = os.environ.copy()
    env["GRAFO_DB_PATH"] = str(custom_db)
    env["GRAFO_CHROMA_PATH"] = str(custom_chroma)
    env["GRAFO_LIGHTWEIGHT_MODE"] = "true"
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, main; print(json.dumps({'db': main.DB_PATH, 'chroma': main.CHROMA_PATH}))",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert Path(payload["db"]).resolve() == custom_db.resolve()
    assert Path(payload["chroma"]).resolve() == custom_chroma.resolve()


# ---------------------------------------------------------------------------
# 1.2 Native AX: instructions, actionable descriptions, and Qdrant cleanup
# ---------------------------------------------------------------------------

def test_mcp_instructions_and_no_qdrant_health_hardcoding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    server, store, _ = _make_isolated_server(tmp_path, monkeypatch)
    try:
        instructions = server.mcp.instructions
        assert isinstance(instructions, str)
        assert 0 < len(instructions) < 1200
        assert server.mcp._mcp_server.instructions == instructions
        for token in ("concierge_wakeup", "concierge_search", "concierge_commit", "MAINTENANCE"):
            assert token in instructions

        tools = {t.name: t for t in server.mcp._tool_manager.list_tools()}
        for tool_name, tool_obj in tools.items():
            desc = tool_obj.description or ""
            assert "Qdrant health" not in desc, f"Hardcoded 'Qdrant health' found in {tool_name}"

        assert "SQLite + Qdrant" not in (tools["concierge_mine"].description or "")
        assert "ChromaDB" in (tools["concierge_status"].description or "")
        assert "ChromaDB" in (tools["concierge_mine"].description or "")

        assert "start of every session" in (tools["concierge_wakeup"].description or "").lower()
        assert "completing a task" in (tools["concierge_commit"].description or "").lower()
        assert "before reading multiple files" in (tools["concierge_search"].description or "").lower()
        assert "folder_name" in (tools["concierge_resume"].description or "")
        assert "node_types" in (tools["concierge_search"].parameters or {}).get("properties", {})
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 1.3 Transparent folder_name resolution without contract breakage
# ---------------------------------------------------------------------------

def test_folder_name_resolution_for_wakeup_commit_resume_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    server, store, _ = _make_isolated_server(tmp_path, monkeypatch)
    try:
        real_uuid = str(uuid.uuid4())
        folder_name = "slice-42a-proj"
        store.create_project(real_uuid, folder_name, primary_wing="backend", summary="Compass 4.2-A")
        store.create_node(real_uuid, "core/app.py", summary="App entry", node_type="MODULE")

        # Parameter names in MCP schema remain project_uuid (backwards compatibility)
        tools = {t.name: t for t in server.mcp._tool_manager.list_tools()}
        for tname in ("concierge_wakeup", "concierge_commit", "concierge_resume", "concierge_status"):
            props = (tools[tname].parameters or {}).get("properties", {})
            assert "project_uuid" in props, f"{tname} must preserve project_uuid parameter"

        commit_res = server._handle_commit(
            folder_name,
            "build",
            "Implemented slice 4.2-A",
            ["core/middleware.py"],
            None,
        )
        assert commit_res["success"] is True
        assert commit_res["project_uuid"] == real_uuid
        assert commit_res["commit_id"] >= 1

        wakeup_res = server._handle_wakeup(folder_name)
        assert wakeup_res["success"] is True
        assert wakeup_res["project"]["uuid"] == real_uuid
        assert wakeup_res["stats"]["nodes"] >= 1
        assert len(wakeup_res["recent_commits"]) >= 1

        resume_res = server._handle_resume(folder_name)
        assert resume_res["success"] is True
        assert resume_res["project_uuid"] == real_uuid
        assert resume_res["stats"]["nodes"] >= 1

        status_res = server._handle_status(folder_name)
        assert status_res["success"] is True
        assert status_res["project"]["project"]["uuid"] == real_uuid
        assert status_res["project"]["stats"]["nodes"] >= 1

        # UUID still works transparently
        assert server._handle_wakeup(real_uuid)["success"] is True
        assert server._handle_resume(real_uuid)["success"] is True
        assert server._handle_status(real_uuid)["success"] is True

        # Non-existent project name fails cleanly with success=False
        missing = "nonexistent-project-42a"
        assert server._handle_wakeup(missing)["success"] is False
        assert server._handle_commit(missing, "build", "x", ["a.py"], None)["success"] is False
        assert server._handle_resume(missing)["success"] is False
        assert server._handle_status(missing)["success"] is False
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 1.4 Real observability in concierge_status and main.py boot banner
# ---------------------------------------------------------------------------

def test_status_observability_components_and_no_secret_leak(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake_secret = "AIzaSyFakeSecretTestKey123456789"
    monkeypatch.setenv("GRAFO_LLM_API_KEY", fake_secret)
    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "true")

    llm = _DummyLLMAdapter(enabled=True, provider="gemini", model_name="gemini-2.0-flash")
    server, store, _ = _make_isolated_server(
        tmp_path,
        monkeypatch,
        vector_available=False,
        llm_adapter=llm,
        default_state="EXECUTION",
    )
    try:
        res = server._handle_status(None)
        assert res["success"] is True
        components = res["components"]

        assert "sqlite" in components
        assert "janitor" in components
        assert "chromadb" not in components

        gov = components["governance"]
        assert gov["default_state"] == "EXECUTION"
        assert gov["max_state"] == "EXECUTION"
        assert gov["session_state"] == "EXECUTION"

        vs = components["vector_store"]
        assert vs["backend"] == "_DummyVectorStore"
        assert vs["available"] is False
        assert vs["lightweight_mode"] is True

        llm_info = components["llm"]
        assert llm_info == {
            "enabled": True,
            "provider": "gemini",
            "model": "gemini-2.0-flash",
        }

        serialized = json.dumps(res)
        assert fake_secret not in serialized
        assert "ShouldNeverLeak" not in serialized
        assert "api_key" not in serialized.lower()
    finally:
        store.close()


def test_main_boot_banner_logs_governance_lightweight_llm_without_secrets(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    import main

    fake_secret = "AIzaSyFakeSecretTestKey123456789"
    monkeypatch.setenv("GRAFO_DEFAULT_STATE", "EXECUTION")
    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "true")
    monkeypatch.setenv("GRAFO_LLM_MODEL", "gemini-2.0-flash")
    monkeypatch.setenv("GRAFO_LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GRAFO_LLM_API_KEY", fake_secret)

    monkeypatch.setattr(main, "LLM_MODEL", "gemini-2.0-flash")
    monkeypatch.setattr(main, "LLM_PROVIDER", "gemini")
    monkeypatch.setattr(main, "LLM_API_KEY", fake_secret)
    monkeypatch.setattr(main, "decouple_stdin_from_fd0", lambda: True)
    monkeypatch.setattr(main, "bootstrap", lambda: (SimpleNamespace(run=lambda transport: None), None, None))

    with caplog.at_level(logging.INFO, logger="grafo-concierge.main"):
        main.main(["--transport", "sse"])

    messages = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "Governance: default=EXECUTION" in messages
    assert "Lightweight: True" in messages
    assert "provider=gemini" in messages
    assert "enabled=True" in messages
    assert fake_secret not in messages


# ---------------------------------------------------------------------------
# 1.5 Multi-type node_types filter in search pipeline
# ---------------------------------------------------------------------------

def test_search_node_types_filter_hybrid_fts_fallback_and_backcompat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    server, store, vector = _make_isolated_server(tmp_path, monkeypatch)
    try:
        proj_uuid = str(uuid.uuid4())
        store.create_project(proj_uuid, "search-types-proj", primary_wing="backend")

        fact_id = store.create_node(
            proj_uuid,
            "docs/quantum.md",
            summary="quantum pipeline engine overview",
            node_type="FACT",
            content="quantum pipeline engine documentation",
        )
        class_id = store.create_node(
            proj_uuid,
            "core/engine.py::QuantumEngine",
            summary="quantum pipeline engine class",
            node_type="CLASS",
            content="class QuantumEngine: pass",
        )
        func_id = store.create_node(
            proj_uuid,
            "core/engine.py::run_pipeline",
            summary="quantum pipeline engine runner",
            node_type="FUNCTION",
            content="def run_pipeline(): pass",
        )

        # Put FACT at top of vector candidates to ensure vector_top_k & filtering handle it
        vector._ranked_node_ids = [fact_id, class_id, func_id]

        # 1. Hybrid search via server._handle_search with node_types=["CLASS", "FUNCTION"]
        res = server._handle_search(
            query="quantum pipeline engine",
            project_identifier="search-types-proj",
            top_k=5,
            node_type=None,
            include_references=False,
            all_wings=False,
            node_types=["CLASS", "FUNCTION"],
        )
        assert res["success"] is True
        returned_ids = [r["node_id"] for r in res["results"]]
        returned_types = {r["node_type"] for r in res["results"]}
        assert fact_id not in returned_ids
        assert class_id in returned_ids
        assert func_id in returned_ids
        assert returned_types == {"CLASS", "FUNCTION"}
        assert vector.search_calls[-1]["top_k"] >= 50

        # 2. Backwards compatibility with single node_type="FUNCTION"
        res_single = server._handle_search(
            query="quantum pipeline engine",
            project_identifier=proj_uuid,
            top_k=5,
            node_type="FUNCTION",
            include_references=False,
            all_wings=False,
        )
        assert res_single["success"] is True
        assert [r["node_id"] for r in res_single["results"]] == [func_id]

        # 3. Direct SqliteStore.fts_search with node_types and combined deduplication
        fts_multi = store.fts_search(
            "quantum pipeline engine",
            project_uuid=proj_uuid,
            node_types=["CLASS", "FUNCTION"],
        )
        fts_ids = {r["id"] for r in fts_multi}
        assert fts_ids == {class_id, func_id}

        fts_combined = store.fts_search(
            "quantum pipeline engine",
            project_uuid=proj_uuid,
            node_type="method",
            node_types=["class", "FUNCTION"],
        )
        assert {r["id"] for r in fts_combined} == {class_id, func_id}

        # 4. FTS-only fallback path (embedder returning None)
        project_index = ProjectIndex(store, ConciergeConfig())
        fallback_engine = HybridSearchEngine(
            sqlite_store=store,
            vector_store=vector,
            embedding_manager=_DummyEmbedder(return_none=True),
            project_index=project_index,
            config=ConciergeConfig(),
        )
        fb_results = fallback_engine.search(
            query="quantum pipeline engine",
            project_uuid=proj_uuid,
            top_k=5,
            node_types=["CLASS", "FUNCTION"],
        )
        fb_ids = {r["node_id"] for r in fb_results}
        assert fb_ids == {class_id, func_id}
        assert fact_id not in fb_ids
    finally:
        store.close()


def test_status_resilient_with_plain_magicmock_facade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Ensure MagicMock facade without explicit vector/ingestion attrs does not crash or fabricate fake attrs."""
    monkeypatch.setattr(_mcp_mod, "db_manager", None)
    monkeypatch.setattr(_mcp_mod, "checkpointer", None)
    monkeypatch.setattr(_mcp_mod, "graph_rag", None)
    monkeypatch.setattr(_mcp_mod, "_gc", None)
    monkeypatch.setattr(_mcp_mod, "governor", None)
    monkeypatch.setattr(_gov_mod, "_shared_governor", MCPToolGovernor(default_state="PLANNING"))

    store = SqliteStore(str(tmp_path / "mock_facade.db"))
    try:
        gc_facade = MagicMock()
        gc_facade.config = None
        gc_facade._store = store
        gc_facade.store = store
        server = GrafoConciergeServer(concierge=gc_facade)
        res = server._handle_status(None)
        assert res["success"] is True
        assert res["components"]["vector_store"]["backend"] == "none"
        assert res["components"]["vector_store"]["available"] is False
        assert isinstance(res["components"]["llm"]["enabled"], bool)
        assert isinstance(res["components"]["llm"]["provider"], str)
        assert isinstance(res["components"]["llm"]["model"], str)
    finally:
        store.close()
