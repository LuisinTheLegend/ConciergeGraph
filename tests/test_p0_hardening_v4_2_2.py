"""Onda 1 (P0) hardening regression tests for v4.2.2.

Covers:
  - P0-1: Cross-project vector isolation in verify_sync, JanitorService._sync_vectors,
    and CLI cmd_sync_vector (ChromaDB + Qdrant).
  - P0-2: Real enforcement of privacy_level='INTERNAL' (alongside PUBLIC/RESTRICTED)
    in ProjectIndex, find_similar, HybridSearchEngine, and FTS-only fallback.
  - P0-3: Fail-closed SSE startup outside loopback hosts when GRAFO_API_KEY is unset.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from starlette.testclient import TestClient

from core.config import ConciergeConfig
from core.hybrid_search import HybridSearchEngine
from core.mcp_governor import MCPToolGovernor
from core.middleware import GrafoConcierge
from core.project_index import ProjectIndex
from core.vector_backend import QDRANT_AVAILABLE, QdrantVectorStore
from ingestion.orchestrator import IngestionManager
import interface.cli as cli_mod
import interface.mcp_server as mcp_server_mod
from interface.mcp_server import GrafoConciergeServer
from services.janitor import JanitorService, MaintenanceReport
from storage.store import SqliteStore
from storage.vector_store import ChromaVectorStore


def _unit_vec(idx: int, dims: int = 8) -> list[float]:
    vec = [0.0] * dims
    vec[idx % dims] = 1.0
    return vec


class _StubEmbedder:
    class _Tier:
        value = "FLASH"

    tier = _Tier()
    dimensions = 8

    def __init__(self, *, fixed_vec: list[float] | None = None, return_none: bool = False):
        self._fixed_vec = fixed_vec or _unit_vec(0, 8)
        self._return_none = return_none

    def embed(self, text: str):
        if self._return_none:
            return None
        return list(self._fixed_vec)

    def embed_batch(self, texts: list[str]):
        if self._return_none:
            return [None for _ in texts]
        return [list(self._fixed_vec) for _ in texts]


class _NoOpVectorStore:
    def store_embedding(self, doc_id, embedding, metadata):
        pass

    def store_embeddings_batch(self, items):
        return 0

    def search(self, query_embedding, project_uuids, top_k=10, filters=None):
        return []

    def delete(self, doc_id):
        pass

    def delete_batch(self, doc_ids):
        return 0

    def verify_sync(self, sqlite_node_ids, project_uuid=None):
        return []

    def health_check(self):
        return True

    def count(self, project_uuid=None):
        return 0

    def update_metadata(self, doc_id, metadata):
        pass

    def get_all_stored_node_ids(self):
        return set()


class _NoOpIngestion:
    def mine(self, *args, **kwargs):
        return SimpleNamespace(to_dict=lambda: {})

    def generate_project_context(self, project_uuid):
        return {}


def _index_dual(
    store: SqliteStore,
    vec: ChromaVectorStore,
    *,
    project_uuid: str,
    label: str,
    summary: str,
    content: str,
    embedding: list[float],
) -> int:
    nid = store.create_node(
        project_uuid=project_uuid,
        label=label,
        summary=summary,
        content=content,
        node_type="FUNCTION",
        type_="function",
    )
    vec.store_embedding(
        doc_id=f"node_{nid}",
        embedding=embedding,
        metadata={
            "node_id": nid,
            "project_uuid": project_uuid,
            "source_file": label,
            "chunk_type": "raw",
            "symbol_name": label,
        },
    )
    return nid


# ===========================================================================
# P0-1 — Cross-project vector isolation
# ===========================================================================


def test_p0_1_janitor_sync_vectors_preserves_other_projects_chroma(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "false")
    store = SqliteStore(str(tmp_path / "p0_1_janitor.db"))
    vec = ChromaVectorStore(
        persist_dir=str(tmp_path / "chroma_p0_1_janitor"),
        collection_name="p0_1_janitor",
        embedding_manager=_StubEmbedder(),  # type: ignore[arg-type]
    )
    try:
        proj_a = str(uuid.uuid4())
        proj_b = str(uuid.uuid4())
        store.create_project(proj_a, "proj-a")
        store.create_project(proj_b, "proj-b")

        nid_a = _index_dual(
            store,
            vec,
            project_uuid=proj_a,
            label="a.py::fn_a",
            summary="func a",
            content="def fn_a(): return 1",
            embedding=_unit_vec(0),
        )
        vec.store_embedding(
            doc_id="node_999001",
            embedding=_unit_vec(1),
            metadata={"node_id": 999001, "project_uuid": proj_a},
        )
        nid_b1 = _index_dual(
            store,
            vec,
            project_uuid=proj_b,
            label="b1.py::fn_b1",
            summary="func b1",
            content="def fn_b1(): return 2",
            embedding=_unit_vec(2),
        )
        nid_b2 = _index_dual(
            store,
            vec,
            project_uuid=proj_b,
            label="b2.py::fn_b2",
            summary="func b2",
            content="def fn_b2(): return 3",
            embedding=_unit_vec(3),
        )

        janitor = JanitorService(
            sqlite_store=store,
            vector_store=vec,
            ingestion_manager=None,
        )
        report = MaintenanceReport()
        removed = janitor._sync_vectors(proj_a, report)

        assert report.errors == []
        assert removed == 1
        stored_ids = vec.get_all_stored_node_ids()
        assert 999001 not in stored_ids
        assert nid_a in stored_ids
        assert vec.count(proj_b) == 2
        assert {nid_b1, nid_b2}.issubset(stored_ids)
    finally:
        store.close()


def test_p0_1_cli_sync_vector_preserves_other_projects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "false")
    store = SqliteStore(str(tmp_path / "p0_1_cli.db"))
    emb = _StubEmbedder()
    vec = ChromaVectorStore(
        persist_dir=str(tmp_path / "chroma_p0_1_cli"),
        collection_name="p0_1_cli",
        embedding_manager=emb,  # type: ignore[arg-type]
    )
    try:
        proj_a = str(uuid.uuid4())
        proj_b = str(uuid.uuid4())
        store.create_project(proj_a, "proj-a")
        store.create_project(proj_b, "proj-b")

        nid_a = _index_dual(
            store,
            vec,
            project_uuid=proj_a,
            label="a.py::fn_a",
            summary="func a",
            content="def fn_a(): return 1",
            embedding=_unit_vec(0),
        )
        vec.store_embedding(
            doc_id="node_999002",
            embedding=_unit_vec(1),
            metadata={"node_id": 999002, "project_uuid": proj_a},
        )
        nid_b1 = _index_dual(
            store,
            vec,
            project_uuid=proj_b,
            label="b1.py::fn_b1",
            summary="func b1",
            content="def fn_b1(): return 2",
            embedding=_unit_vec(2),
        )
        nid_b2 = _index_dual(
            store,
            vec,
            project_uuid=proj_b,
            label="b2.py::fn_b2",
            summary="func b2",
            content="def fn_b2(): return 3",
            embedding=_unit_vec(3),
        )

        ingestion = IngestionManager(
            sqlite_store=store,
            vector_store=vec,
            embedding_manager=emb,  # type: ignore[arg-type]
        )
        gc = GrafoConcierge(
            sqlite_store=store,
            vector_store=vec,
            embedding_manager=emb,  # type: ignore[arg-type]
            ingestion_manager=ingestion,
        )

        cli_mod.cmd_sync_vector(SimpleNamespace(project="proj-a"), gc, store)
        out = capsys.readouterr().out

        assert "[ERROR]" not in out
        assert "[OK]" in out
        stored_ids = vec.get_all_stored_node_ids()
        assert 999002 not in stored_ids
        assert nid_a in stored_ids
        assert vec.count(proj_b) == 2
        assert {nid_b1, nid_b2}.issubset(stored_ids)
    finally:
        store.close()


def test_p0_1_chroma_verify_sync_scoped_global_and_empty_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "false")
    vec = ChromaVectorStore(
        persist_dir=str(tmp_path / "chroma_p0_1_verify"),
        collection_name="p0_1_verify",
        embedding_manager=_StubEmbedder(),  # type: ignore[arg-type]
    )
    proj_a = str(uuid.uuid4())
    proj_b = str(uuid.uuid4())
    nid_a = 10
    nid_b = 20

    vec.store_embedding(f"node_{nid_a}", _unit_vec(0), {"node_id": nid_a, "project_uuid": proj_a})
    vec.store_embedding("node_999003", _unit_vec(1), {"node_id": 999003, "project_uuid": proj_a})
    vec.store_embedding(f"node_{nid_b}", _unit_vec(2), {"node_id": nid_b, "project_uuid": proj_b})

    assert vec.verify_sync({nid_a}, project_uuid=proj_a) == ["node_999003"]
    assert vec.verify_sync({nid_a, nid_b}, project_uuid=None) == ["node_999003"]

    with pytest.raises(ValueError):
        vec.verify_sync({nid_a}, project_uuid="")
    with pytest.raises(ValueError):
        vec.verify_sync({nid_a}, project_uuid="   ")


@pytest.mark.skipif(not QDRANT_AVAILABLE, reason="qdrant-client not installed")
def test_p0_1_qdrant_verify_sync_scoped_and_global(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "false")
    qdrant = QdrantVectorStore(
        memory=True,
        collection_name="p0_1_qdrant",
        embedding_dimensions=8,
    )
    proj_a = str(uuid.uuid4())
    proj_b = str(uuid.uuid4())
    id_a_valid = str(uuid.uuid4())
    id_a_orphan = str(uuid.uuid4())
    id_b_valid = str(uuid.uuid4())

    qdrant.store_embedding(id_a_valid, _unit_vec(0), {"node_id": 101, "project_uuid": proj_a})
    qdrant.store_embedding(id_a_orphan, _unit_vec(1), {"node_id": 999101, "project_uuid": proj_a})
    qdrant.store_embedding(id_b_valid, _unit_vec(2), {"node_id": 201, "project_uuid": proj_b})

    assert qdrant.verify_sync({101}, project_uuid=proj_a) == [id_a_orphan]
    assert qdrant.verify_sync({101, 201}, project_uuid=None) == [id_a_orphan]

    with pytest.raises(ValueError):
        qdrant.verify_sync({101}, project_uuid="")


# ===========================================================================
# P0-2 — Privacy level INTERNAL enforcement
# ===========================================================================


def test_p0_2_privacy_matrix_project_index_and_find_similar(tmp_path: Path):
    store = SqliteStore(str(tmp_path / "p0_2_matrix.db"))
    try:
        idx = ProjectIndex(store)
        gc = GrafoConcierge(
            sqlite_store=store,
            vector_store=_NoOpVectorStore(),  # type: ignore[arg-type]
            embedding_manager=_StubEmbedder(),  # type: ignore[arg-type]
            ingestion_manager=_NoOpIngestion(),  # type: ignore[arg-type]
        )

        ids = {name: str(uuid.uuid4()) for name in (
            "anchor_pub", "sibling_pub", "sibling_int", "sibling_res",
            "ref_pub", "ref_int", "ref_res",
            "ext_pub", "ext_int", "ext_res",
        )}

        store.create_project(ids["anchor_pub"], "anchor-pub", primary_wing="alpha", privacy_level="PUBLIC")
        store.create_project(ids["sibling_pub"], "sibling-pub", primary_wing="alpha", privacy_level="PUBLIC")
        store.create_project(ids["sibling_int"], "sibling-int", primary_wing="alpha", privacy_level="INTERNAL")
        store.create_project(ids["sibling_res"], "sibling-res", primary_wing="alpha", privacy_level="RESTRICTED")

        store.create_project(ids["ref_pub"], "ref-pub", primary_wing="ref-wing", privacy_level="PUBLIC")
        store.create_project(ids["ref_int"], "ref-int", primary_wing="ref-wing", privacy_level="INTERNAL")
        store.create_project(ids["ref_res"], "ref-res", primary_wing="ref-wing", privacy_level="RESTRICTED")

        store.create_project(ids["ext_pub"], "ext-pub", primary_wing="beta", privacy_level="PUBLIC")
        store.create_project(ids["ext_int"], "ext-int", primary_wing="beta", privacy_level="INTERNAL")
        store.create_project(ids["ext_res"], "ext-res", primary_wing="beta", privacy_level="RESTRICTED")

        idx.add_reference_wing(ids["anchor_pub"], "ref-wing")

        # Direct self searches
        assert idx.resolve_scoped_uuids(ids["anchor_pub"], include_references=False, all_wings=False) == [ids["anchor_pub"]]
        assert idx.resolve_scoped_uuids(ids["ext_int"], include_references=False, all_wings=False) == [ids["ext_int"]]
        assert idx.resolve_scoped_uuids(ids["ext_res"], include_references=False, all_wings=False) == [ids["ext_res"]]

        # Reference wing expansion (no wing peers, no all_wings)
        assert set(idx.resolve_scoped_uuids(ids["anchor_pub"], include_references=True, all_wings=False)) == {
            ids["anchor_pub"], ids["ref_pub"], ids["ref_int"],
        }

        # all_wings=True without include_references: INTERNAL allowed only in anchor's primary_wing
        assert set(idx.resolve_scoped_uuids(ids["anchor_pub"], include_references=False, all_wings=True)) == {
            ids["anchor_pub"], ids["sibling_pub"], ids["sibling_int"], ids["ref_pub"], ids["ext_pub"],
        }

        # all_wings=True with include_references=True: INTERNAL allowed in anchor's primary_wing + ref_wings
        assert set(idx.resolve_scoped_uuids(ids["anchor_pub"], include_references=True, all_wings=True)) == {
            ids["anchor_pub"], ids["sibling_pub"], ids["sibling_int"],
            ids["ref_pub"], ids["ref_int"], ids["ext_pub"],
        }

        # Unanchored global search: PUBLIC only
        assert set(idx.resolve_scoped_uuids("", all_wings=True)) == {
            ids["anchor_pub"], ids["sibling_pub"], ids["ref_pub"], ids["ext_pub"],
        }

        # find_similar (uses include_wing_peers=True)
        assert {p["uuid"] for p in gc.find_similar(ids["anchor_pub"], limit=20)} == {
            ids["sibling_pub"], ids["sibling_int"],
        }
        assert {p["uuid"] for p in gc.find_similar(ids["anchor_pub"], limit=20, include_references=True)} == {
            ids["sibling_pub"], ids["sibling_int"], ids["ref_pub"], ids["ref_int"],
        }
        assert {p["uuid"] for p in gc.find_similar(ids["anchor_pub"], limit=20, all_wings=True)} == {
            ids["sibling_pub"], ids["sibling_int"], ids["ref_pub"], ids["ext_pub"],
        }
        assert {
            p["uuid"]
            for p in gc.find_similar(ids["anchor_pub"], limit=20, include_references=True, all_wings=True)
        } == {
            ids["sibling_pub"], ids["sibling_int"], ids["ref_pub"], ids["ref_int"], ids["ext_pub"],
        }
    finally:
        store.close()


def test_p0_2_hybrid_search_and_fts_fallback_enforce_internal_privacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "false")
    store = SqliteStore(str(tmp_path / "p0_2_hybrid.db"))
    emb = _StubEmbedder(fixed_vec=_unit_vec(0))
    vec = ChromaVectorStore(
        persist_dir=str(tmp_path / "chroma_p0_2_hybrid"),
        collection_name="p0_2_hybrid",
        embedding_manager=emb,  # type: ignore[arg-type]
    )
    try:
        idx = ProjectIndex(store)
        engine = HybridSearchEngine(
            sqlite_store=store,
            vector_store=vec,
            embedding_manager=emb,  # type: ignore[arg-type]
            project_index=idx,
            config=ConciergeConfig(),
        )
        fts_only_engine = HybridSearchEngine(
            sqlite_store=store,
            vector_store=vec,
            embedding_manager=_StubEmbedder(return_none=True),  # type: ignore[arg-type]
            project_index=idx,
            config=ConciergeConfig(),
        )

        anchor_pub = str(uuid.uuid4())
        sibling_int = str(uuid.uuid4())
        ref_int = str(uuid.uuid4())
        ext_pub = str(uuid.uuid4())
        ext_int = str(uuid.uuid4())
        ext_res = str(uuid.uuid4())

        store.create_project(anchor_pub, "anchor-pub", primary_wing="alpha", privacy_level="PUBLIC")
        store.create_project(sibling_int, "sibling-int", primary_wing="alpha", privacy_level="INTERNAL")
        store.create_project(ref_int, "ref-int", primary_wing="ref-wing", privacy_level="INTERNAL")
        store.create_project(ext_pub, "ext-pub", primary_wing="beta", privacy_level="PUBLIC")
        store.create_project(ext_int, "ext-int", primary_wing="beta", privacy_level="INTERNAL")
        store.create_project(ext_res, "ext-res", primary_wing="beta", privacy_level="RESTRICTED")
        idx.add_reference_wing(anchor_pub, "ref-wing")

        sentinel = "sentinel_p0_2_internal"
        nid_anchor = _index_dual(
            store, vec, project_uuid=anchor_pub, label="anchor.py::f",
            summary=sentinel, content=sentinel, embedding=_unit_vec(0),
        )
        nid_sibling_int = _index_dual(
            store, vec, project_uuid=sibling_int, label="sib_int.py::f",
            summary=sentinel, content=sentinel, embedding=_unit_vec(0),
        )
        nid_ref_int = _index_dual(
            store, vec, project_uuid=ref_int, label="ref_int.py::f",
            summary=sentinel, content=sentinel, embedding=_unit_vec(0),
        )
        nid_ext_pub = _index_dual(
            store, vec, project_uuid=ext_pub, label="ext_pub.py::f",
            summary=sentinel, content=sentinel, embedding=_unit_vec(0),
        )
        nid_ext_int = _index_dual(
            store, vec, project_uuid=ext_int, label="ext_int.py::f",
            summary=sentinel, content=sentinel, embedding=_unit_vec(0),
        )
        _index_dual(
            store, vec, project_uuid=ext_res, label="ext_res.py::f",
            summary=sentinel, content=sentinel, embedding=_unit_vec(0),
        )

        # Direct self search on INTERNAL project
        direct_int = engine.search(sentinel, project_uuid=ext_int, top_k=20)
        assert {r["node_id"] for r in direct_int} == {nid_ext_int}

        # Reference wing includes ref_int, never ext_int or ext_res
        ref_res = engine.search(sentinel, project_uuid=anchor_pub, top_k=20, include_references=True)
        assert {r["node_id"] for r in ref_res} == {nid_anchor, nid_ref_int}

        # all_wings=True from anchor_pub allows sibling_int + ext_pub, blocks ref_int/ext_int/ext_res
        for label, eng in (("hybrid", engine), ("fts_only", fts_only_engine)):
            all_res = eng.search(sentinel, project_uuid=anchor_pub, top_k=20, all_wings=True)
            assert {r["node_id"] for r in all_res} == {
                nid_anchor, nid_sibling_int, nid_ext_pub,
            }, f"{label} leaked unexpected nodes: {all_res}"

            unanchored = eng.search(sentinel, project_uuid="", top_k=20, all_wings=True)
            assert {r["node_id"] for r in unanchored} == {
                nid_anchor, nid_ext_pub,
            }, f"{label} unanchored leaked unexpected nodes: {unanchored}"
    finally:
        store.close()


# ===========================================================================
# P0-3 — SSE Fail-Closed outside loopback without GRAFO_API_KEY
# ===========================================================================


def _make_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    host: str,
    api_key: str | None,
) -> tuple[GrafoConciergeServer, SqliteStore, dict[str, int]]:
    monkeypatch.setattr(mcp_server_mod, "governor", None)
    monkeypatch.setattr(mcp_server_mod, "db_manager", None)
    monkeypatch.setattr(mcp_server_mod, "checkpointer", None)
    monkeypatch.setattr(mcp_server_mod, "graph_rag", None)
    monkeypatch.setattr("core.mcp_governor._shared_governor", MCPToolGovernor(default_state="PLANNING"))

    monkeypatch.setenv("GRAFO_HOST", host)
    if api_key is None:
        monkeypatch.delenv("GRAFO_API_KEY", raising=False)
    else:
        monkeypatch.setenv("GRAFO_API_KEY", api_key)

    store = SqliteStore(str(tmp_path / f"sse_p0_3_{uuid.uuid4().hex}.db"))
    gc_facade = MagicMock()
    gc_facade.config = None
    gc_facade._store = store

    server = GrafoConciergeServer(concierge=gc_facade)
    calls = {"sse": 0, "stdio": 0}

    async def _fake_sse():
        calls["sse"] += 1

    async def _fake_stdio():
        calls["stdio"] += 1

    monkeypatch.setattr(server._mcp, "run_sse_async", _fake_sse)
    monkeypatch.setattr(server._mcp, "run_stdio_async", _fake_stdio)
    return server, store, calls


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "::", "[::]", ""])
@pytest.mark.parametrize("api_key", [None, "", "   "])
def test_p0_3_sse_non_loopback_without_api_key_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    api_key: str | None,
):
    server, store, calls = _make_server(tmp_path, monkeypatch, host=host, api_key=api_key)
    try:
        with pytest.raises(RuntimeError) as exc_run:
            server.run(transport="sse")
        msg = str(exc_run.value)
        assert "GRAFO_HOST" in msg
        assert "GRAFO_API_KEY" in msg
        assert calls["sse"] == 0

        with pytest.raises(RuntimeError) as exc_app:
            server.mcp.sse_app()
        msg_app = str(exc_app.value)
        assert "GRAFO_HOST" in msg_app
        assert "GRAFO_API_KEY" in msg_app
    finally:
        store.close()


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "localhost", "LOCALHOST", "  LocalHost  ", "::1", "[::1]", " [::1] "],
)
def test_p0_3_sse_loopback_allows_startup_without_api_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host: str,
):
    server, store, calls = _make_server(tmp_path, monkeypatch, host=host, api_key=None)
    try:
        server.run(transport="sse")
        assert calls["sse"] == 1
        client = TestClient(server.mcp.sse_app())
        assert client.get("/health").status_code == 200
    finally:
        store.close()


def test_p0_3_sse_non_loopback_with_api_key_allows_startup_with_bearer_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    secret = "p0-3-valid-secret-key"
    server, store, calls = _make_server(tmp_path, monkeypatch, host="0.0.0.0", api_key=secret)
    try:
        server.run(transport="sse")
        assert calls["sse"] == 1
        client = TestClient(server.mcp.sse_app())
        assert client.get("/health").status_code == 200
        assert client.get("/sse").status_code == 401
        resp = client.post(
            "/messages/",
            headers={"Authorization": f"Bearer {secret}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        assert resp.status_code != 401
    finally:
        store.close()


def test_p0_3_stdio_transport_not_blocked_on_non_loopback_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    server, store, calls = _make_server(tmp_path, monkeypatch, host="0.0.0.0", api_key=None)
    try:
        server.run(transport="stdio")
        assert calls["stdio"] == 1
    finally:
        store.close()
