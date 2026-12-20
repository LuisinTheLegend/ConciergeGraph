"""Onda 2A (P1) hardening regression tests for v4.2.2.

Covers:
  - P1-1: QdrantVectorStore dynamic collection routing before payload validation,
          safe episodic_memory collection creation/fallback, and middleware store_fact sync.
  - P1-2A: GrafoConcierge.add_reference_wing self-reference guard matching ProjectIndex.
  - P1-2B: scope_type='project' alias observability (zero schema migration, CHECK preserved).
  - P1-3a: Zoom Gear L2 persistence uses real project_uuid (not folder_name).
  - P1-3b: Renamed file without content edits survives re-mining (no GC disappearance).
  - P1-3c: build_l1_clusters strips '::symbol' before splitting parent directory.
  - P1-4a: Janitor _archive_inactive_nodes falls back to last_commit_at.
  - P1-4b: Janitor detect_communities filters valid_to_commit IS NULL on edges.
  - P1-4c: Janitor _auto_zoom triggers on node-count delta between cycles.
  - P1-5a: GraphLogic._calculate_decay normalizes tz-aware, Z, and naive UTC timestamps.
  - P1-5b: GraphLogic.decay_trajectory performs atomic read/validate/optimistic update.
  - P1-5c: SqliteStore.get_lightweight_topology(None) filters ACTIVE endpoints and open edges.
"""

from __future__ import annotations

import logging
import shutil
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Optional

import pytest

import core.mcp_governor as gov_mod
import core.vector_backend as vb
import interface.mcp_server as mcp_mod
from core.config import ConciergeConfig
from core.mcp_governor import MCPToolGovernor
from core.middleware import GrafoConcierge
from core.vector_backend import QdrantVectorStore
from ingestion.orchestrator import IngestionManager
from ingestion.summarizer import LLMAdapter, SummaryResult, ZoomLevel, ZoomSummarizer
from interface.mcp_server import GrafoConciergeServer
from services.janitor import JanitorService, MaintenanceReport
from storage.base_backend import EmbeddingTier
from storage.logic import GraphLogic, InvalidTransitionError
from storage.schema import SchemaManager
from storage.store import SqliteStore


# ---------------------------------------------------------------------------
# Offline fakes & stubs (no network, no ML models, no qdrant-client required)
# ---------------------------------------------------------------------------


class _FakeDistance:
    COSINE = "COSINE"


class _FakeVectorParams:
    def __init__(self, size: int, distance: Any) -> None:
        self.size = size
        self.distance = distance


class _FakePointStruct:
    def __init__(self, id: Any, vector: list[float], payload: dict[str, Any]) -> None:
        self.id = id
        self.vector = vector
        self.payload = payload


class _FakeQdrantModels:
    Distance = _FakeDistance
    VectorParams = _FakeVectorParams
    PointStruct = _FakePointStruct


class _FakeQdrantClient:
    def __init__(
        self,
        collections: Optional[set[str]] = None,
        *,
        fail_create: bool = False,
    ) -> None:
        self.collections: set[str] = set(collections or ())
        self.fail_create = fail_create
        self.upserts: list[tuple[str, list[Any]]] = []
        self.created_collections: list[str] = []

    def collection_exists(self, collection_name: str) -> bool:
        return collection_name in self.collections

    def create_collection(self, collection_name: str, vectors_config: Any) -> None:
        if self.fail_create:
            raise RuntimeError("readonly qdrant storage")
        self.collections.add(collection_name)
        self.created_collections.append(collection_name)

    def upsert(self, collection_name: str, points: list[Any]) -> None:
        if collection_name not in self.collections:
            raise RuntimeError(f"Collection '{collection_name}' not found")
        self.upserts.append((collection_name, list(points)))


class _StubEmbedder:
    def __init__(self, dims: int = 8) -> None:
        self.tier = EmbeddingTier.FLASH
        self.dimensions = dims

    def embed(self, text: str) -> list[float]:
        return [0.1] * self.dimensions

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [self.embed(t) for t in texts]


class _StubVectorStore:
    def __init__(self) -> None:
        self._available = True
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

    def store_embedding(self, doc_id: str, embedding: list[float], metadata: dict) -> None:
        self._stored[doc_id] = {"doc_id": doc_id, "embedding": embedding, "metadata": metadata}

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

    def verify_sync(self, sqlite_node_ids: set[int], project_uuid: Optional[str] = None) -> list[str]:
        return []

    def count(self, project_uuid: Optional[str] = None) -> int:
        return len(self._stored)

    def update_metadata(self, doc_id: str, metadata: dict) -> None:
        if doc_id in self._stored:
            self._stored[doc_id]["metadata"].update(metadata)


class _StubFactLLM:
    is_enabled = True

    def generate(self, prompt: str, max_tokens: int = 300) -> str:
        return '{"action": "ADD", "target_id": null, "updated_statement": null}'


def _make_mocked_qdrant_store(
    monkeypatch: pytest.MonkeyPatch,
    *,
    collection_name: str = "grafo_concierge",
    collections: Optional[set[str]] = None,
    fail_create: bool = False,
) -> tuple[QdrantVectorStore, _FakeQdrantClient]:
    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "true")
    qstore = QdrantVectorStore(collection_name=collection_name, embedding_dimensions=8)
    fake_client = _FakeQdrantClient(
        collections=collections if collections is not None else {collection_name, "episodic_memory"},
        fail_create=fail_create,
    )
    monkeypatch.setattr(vb, "QDRANT_AVAILABLE", True)
    monkeypatch.setattr(vb, "qdrant_models", _FakeQdrantModels, raising=False)
    qstore._connected = True
    qstore._client = fake_client
    return qstore, fake_client


def _make_isolated_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    db_name: str,
    vector_store: Any = None,
    llm_adapter: Any = None,
) -> tuple[GrafoConciergeServer, GrafoConcierge, SqliteStore]:
    monkeypatch.setattr(mcp_mod, "db_manager", None)
    monkeypatch.setattr(mcp_mod, "checkpointer", None)
    monkeypatch.setattr(mcp_mod, "graph_rag", None)
    monkeypatch.setattr(mcp_mod, "_gc", None)
    monkeypatch.setattr(mcp_mod, "governor", None)
    monkeypatch.setattr(gov_mod, "_shared_governor", MCPToolGovernor(default_state="EXECUTION"))

    store = SqliteStore(str(tmp_path / db_name))
    vec = vector_store if vector_store is not None else _StubVectorStore()
    emb = _StubEmbedder()
    ingestion = IngestionManager(store, vec, emb)
    gc = GrafoConcierge(
        sqlite_store=store,
        vector_store=vec,
        embedding_manager=emb,
        ingestion_manager=ingestion,
        config=ConciergeConfig(),
        llm_adapter=llm_adapter,
    )
    server = GrafoConciergeServer(concierge=gc, janitor=None)
    return server, gc, store


# ===========================================================================
# P1-1 — QdrantVectorStore dynamic routing before validation
# ===========================================================================


def test_p1_1_qdrant_store_embedding_routes_before_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    qstore, fake_client = _make_mocked_qdrant_store(
        monkeypatch,
        collection_name="grafo_concierge",
        collections={"grafo_concierge", "episodic_memory"},
    )

    episodic_payload = {
        "scope_type": "user",
        "scope_id": "proj-alpha",
        "timestamp": "2026-12-20T12:00:00Z",
        "utility_alpha": 1.0,
        "utility_beta": 1.0,
        "fact_id": 1,
    }
    qstore.store_embedding("fact_1", [0.1] * 8, episodic_payload)

    assert len(fake_client.upserts) == 1
    assert fake_client.upserts[0][0] == "episodic_memory"
    assert fake_client.upserts[0][1][0].id == "fact_1"

    # Invalid episodic payload (missing utility_alpha) must fail with episodic_memory error
    bad_episodic = dict(episodic_payload)
    bad_episodic.pop("utility_alpha")
    with pytest.raises(ValueError, match="episodic_memory"):
        qstore.store_embedding("fact_bad", [0.1] * 8, bad_episodic)

    # Code payload (no timestamp) validates node_id/project_uuid and routes to grafo_concierge
    code_payload = {"node_id": 7, "project_uuid": "proj-uuid-1"}
    qstore.store_embedding("node_7", [0.2] * 8, code_payload)
    assert fake_client.upserts[-1][0] == "grafo_concierge"

    # Batch mixes 1 code item + 1 episodic item -> both stored in respective collections
    fake_client.upserts.clear()
    stored = qstore.store_embeddings_batch([
        {"doc_id": "node_8", "embedding": [0.3] * 8, "metadata": {"node_id": 8, "project_uuid": "p"}},
        {"doc_id": "fact_2", "embedding": [0.4] * 8, "metadata": episodic_payload},
    ])
    assert stored == 2
    collections_used = {col for col, _ in fake_client.upserts}
    assert collections_used == {"grafo_concierge", "episodic_memory"}


def test_p1_1_qdrant_episodic_missing_collection_auto_creates_and_degrades_safely(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 1. Missing episodic_memory collection is auto-created and upsert succeeds
    qstore, fake_client = _make_mocked_qdrant_store(
        monkeypatch,
        collection_name="grafo_concierge",
        collections={"grafo_concierge"},
    )
    episodic_payload = {
        "scope_type": "user",
        "scope_id": "proj-beta",
        "timestamp": "2026-12-20T12:00:00Z",
        "utility_alpha": 1.0,
        "utility_beta": 1.0,
        "fact_id": 10,
    }
    qstore.store_embedding("fact_10", [0.1] * 8, episodic_payload)
    assert "episodic_memory" in fake_client.collections
    assert "episodic_memory" in fake_client.created_collections
    assert fake_client.upserts[-1][0] == "episodic_memory"

    # 2. If creating episodic_memory fails, degrade safely with warning (no unhandled exception)
    qstore_ro, fake_ro = _make_mocked_qdrant_store(
        monkeypatch,
        collection_name="grafo_concierge",
        collections={"grafo_concierge"},
        fail_create=True,
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="grafo-concierge.qdrant-backend"):
        qstore_ro.store_embedding("fact_11", [0.1] * 8, episodic_payload)
    assert fake_ro.upserts == []
    assert any("episodic_memory" in rec.message for rec in caplog.records)


def test_p1_1_middleware_store_fact_syncs_to_qdrant_without_false_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    qstore, fake_client = _make_mocked_qdrant_store(
        monkeypatch,
        collection_name="grafo_concierge",
        collections={"grafo_concierge", "episodic_memory"},
    )
    _, gc, store = _make_isolated_server(
        tmp_path,
        monkeypatch,
        db_name="p1_1_store_fact.db",
        vector_store=qstore,
        llm_adapter=_StubFactLLM(),
    )
    try:
        project_uuid = gc.register_project("qdrant-proj")
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            results = gc.store_fact("project", project_uuid, "Uses Qdrant episodic memory")

        assert len(results) == 1
        assert results[0]["action"] == "ADD"
        warnings = [
            rec.message
            for rec in caplog.records
            if "node_id" in rec.message or "Failed to synchronize semantic fact in Qdrant" in rec.message
        ]
        assert warnings == [], f"Unexpected Qdrant sync warnings: {warnings}"
        assert len(fake_client.upserts) == 1
        col, points = fake_client.upserts[0]
        assert col == "episodic_memory"
        assert points[0].payload["scope_type"] == "user"
        assert points[0].payload["scope_id"] == "qdrant-proj"
    finally:
        store.close()


# ===========================================================================
# P1-2 — add_reference_wing self-reference guard + scope_type='project' note
# ===========================================================================


def test_p1_2a_add_reference_wing_rejects_self_reference(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, gc, store = _make_isolated_server(tmp_path, monkeypatch, db_name="p1_2a.db")
    try:
        project_uuid = gc.register_project("wing-proj", wing="finance")

        with pytest.raises(ValueError, match="Primary Wing"):
            gc.add_reference_wing(project_uuid, "finance")
        assert store.get_reference_wings(project_uuid) == []

        mcp_res = server._handle_add_reference_wing(project_uuid, "finance")
        assert mcp_res["success"] is False
        assert "Primary Wing" in mcp_res["error"]
        assert store.get_reference_wings(project_uuid) == []

        with pytest.raises(ValueError):
            gc.add_reference_wing(project_uuid, "   ")

        gc.add_reference_wing(project_uuid, "security")
        assert store.get_reference_wings(project_uuid) == ["security"]
    finally:
        store.close()


def test_p1_2b_store_fact_project_scope_observability_preserves_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, gc, store = _make_isolated_server(tmp_path, monkeypatch, db_name="p1_2b.db")
    try:
        assert SchemaManager.SCHEMA_VERSION == "3.9.0"
        project_uuid = gc.register_project("alias-proj")

        direct = gc.store_fact("project", project_uuid, "Decision A")
        assert len(direct) == 1
        assert direct[0]["effective_scope_type"] == "user"
        assert direct[0]["effective_scope_id"] == "alias-proj"
        assert isinstance(direct[0].get("scope_alias_note"), str)
        assert "semantic_facts" in direct[0]["scope_alias_note"]

        mcp_store = server._handle_store_fact("project", project_uuid, "Decision B")
        assert mcp_store["success"] is True
        assert mcp_store["scope_type"] == "project"
        assert mcp_store["effective_scope_type"] == "user"
        assert mcp_store["effective_scope_id"] == "alias-proj"
        assert isinstance(mcp_store.get("scope_alias_note"), str)
        assert "CHECK" in mcp_store["scope_alias_note"]

        mcp_list = server._handle_list_facts("project", project_uuid)
        assert mcp_list["success"] is True
        assert mcp_list["scope_type"] == "project"
        assert mcp_list["effective_scope_type"] == "user"
        assert mcp_list["effective_scope_id"] == "alias-proj"
        assert isinstance(mcp_list.get("scope_alias_note"), str)

        statements = {f["fact_statement"] for f in gc.wake_up(project_uuid)["semantic_facts"]}
        assert {"Decision A", "Decision B"} <= statements
    finally:
        store.close()


# ===========================================================================
# P1-3 — Ingestion (L2 UUID, renamed file survival, L1 cluster slash fix)
# ===========================================================================


def test_p1_3a_persist_l2_updates_project_by_uuid_not_folder_name(tmp_path: Path) -> None:
    store = SqliteStore(str(tmp_path / "p1_3a.db"))
    try:
        project_uuid = "proj-uuid-distinct"
        store.create_project(project_uuid, "friendly-folder-name")
        store.create_node(
            project_uuid=project_uuid,
            label="src/app.py::main",
            summary="Main entry point.",
            node_type="FUNCTION",
            type_="function",
            content="def main(): pass\n",
        )
        llm = LLMAdapter(
            model_name="stub",
            call_fn=lambda prompt, max_tokens: '{"summary": "L2 Compass OK", "tags": ["python"]}',
        )
        summarizer = ZoomSummarizer(llm_adapter=llm, sqlite_store=store)
        ingestion = IngestionManager(store, _StubVectorStore(), _StubEmbedder(), summarizer=summarizer)

        ctx = ingestion.generate_project_context(project_uuid)
        assert ctx["l2_summary"] == "L2 Compass OK"
        assert store.get_project(project_uuid)["summary"] == "L2 Compass OK"
    finally:
        store.close()


def test_p1_3b_renamed_file_without_content_change_survives_in_graph(tmp_path: Path) -> None:
    store = SqliteStore(str(tmp_path / "p1_3b.db"))
    vec = _StubVectorStore()
    emb = _StubEmbedder()
    repo = tmp_path / "repo_rename"
    repo.mkdir()
    try:
        project_uuid = str(uuid.uuid4())
        store.create_project(project_uuid, "repo-rename")

        old_file = repo / "old_name.py"
        old_file.write_text("def alpha():\n    return 42\n", encoding="utf-8")

        ingestion = IngestionManager(store, vec, emb)
        res1 = ingestion.mine(project_uuid, str(repo), summarize=False)
        assert res1.files_processed == 1
        labels1 = {n["label"] for n in store.get_nodes_by_project(project_uuid)}
        assert "old_name.py::alpha" in labels1

        # Rename without changing a single byte (identical SHA256)
        new_file = repo / "new_name.py"
        old_file.rename(new_file)

        res2 = ingestion.mine(project_uuid, str(repo), summarize=False)
        assert res2.files_processed == 1
        assert res2.files_deleted >= 1

        nodes2 = store.get_nodes_by_project(project_uuid)
        labels2 = {n["label"] for n in nodes2}
        assert not any(lbl.startswith("old_name.py") for lbl in labels2)
        assert "new_name.py::<module>" in labels2
        assert "new_name.py::alpha" in labels2

        new_alpha_id = next(n["id"] for n in nodes2 if n["label"] == "new_name.py::alpha")
        assert new_alpha_id in vec.get_all_stored_node_ids()

        # Third mine must be a clean noop
        res3 = ingestion.mine(project_uuid, str(repo), summarize=False)
        assert res3.files_processed == 0
        assert res3.files_skipped == 1
        assert res3.files_deleted == 0

        # Duplicate identical files (copy_a.py & copy_b.py) both remain indexed and skip on re-mine
        copy_a = repo / "copy_a.py"
        copy_b = repo / "copy_b.py"
        shutil.copyfile(new_file, copy_a)
        shutil.copyfile(new_file, copy_b)

        res4 = ingestion.mine(project_uuid, str(repo), summarize=False)
        assert res4.files_processed == 2
        labels4 = {n["label"] for n in store.get_nodes_by_project(project_uuid)}
        assert "copy_a.py::alpha" in labels4
        assert "copy_b.py::alpha" in labels4

        res5 = ingestion.mine(project_uuid, str(repo), summarize=False)
        assert res5.files_processed == 0
        assert res5.files_skipped == 3
    finally:
        store.close()


def test_p1_3c_build_l1_clusters_ignores_slashes_in_symbol_or_markdown_heading() -> None:
    summarizer = ZoomSummarizer(LLMAdapter(model_name="stub", call_fn=lambda p, m: "{}"))
    l0s = [
        SummaryResult(level=ZoomLevel.L0, summary="s1", source_label="docs/guide.md::CI/CD"),
        SummaryResult(level=ZoomLevel.L0, summary="s2", source_label="docs/api.md::GET /v1/users"),
        SummaryResult(level=ZoomLevel.L0, summary="s3", source_label="README.md::Input/Output"),
        SummaryResult(level=ZoomLevel.L0, summary="s4", source_label="src\\core\\auth.py::OAuth/JWT"),
    ]
    clusters = summarizer.build_l1_clusters(l0s)
    assert set(clusters.keys()) == {"docs", "<root>", "src/core"}
    assert len(clusters["docs"]) == 2


# ===========================================================================
# P1-4 — Janitor (last_commit_at fallback, valid_to_commit, auto-zoom delta)
# ===========================================================================


def test_p1_4a_archive_inactive_nodes_uses_last_commit_at_fallback(tmp_path: Path) -> None:
    store = SqliteStore(str(tmp_path / "p1_4a.db"))
    try:
        project_uuid = str(uuid.uuid4())
        store.create_project(project_uuid, "janitor-archive")

        old_ts = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%d %H:%M:%S")
        recent_commit_ts = (datetime.now(timezone.utc) - timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S")
        recent_access_ts = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")

        n_old_commit = store.create_node(project_uuid, "old_commit.py")
        store.update_node(n_old_commit, last_commit_at=old_ts)

        n_recent_commit = store.create_node(project_uuid, "recent_commit.py")
        store.update_node(n_recent_commit, last_commit_at=recent_commit_ts)

        n_no_timestamps = store.create_node(project_uuid, "no_ts.py")

        n_recent_access = store.create_node(project_uuid, "recent_access.py")
        store.update_node(n_recent_access, last_commit_at=old_ts, last_accessed=recent_access_ts)

        janitor = JanitorService(store, _StubVectorStore(), inactive_days=60)
        report = MaintenanceReport(project_uuid=project_uuid)
        archived = janitor._archive_inactive_nodes(project_uuid, report)

        assert report.errors == []
        assert archived == 1
        assert store.get_node(n_old_commit)["status"] == "ARCHIVED"
        assert store.get_node(n_recent_commit)["status"] == "ACTIVE"
        assert store.get_node(n_no_timestamps)["status"] == "ACTIVE"
        assert store.get_node(n_recent_access)["status"] == "ACTIVE"
    finally:
        store.close()


def test_p1_4b_detect_communities_filters_valid_to_commit_is_null(tmp_path: Path) -> None:
    store = SqliteStore(str(tmp_path / "p1_4b.db"))
    try:
        project_uuid = str(uuid.uuid4())
        store.create_project(project_uuid, "janitor-communities")

        hub_closed = store.create_node(project_uuid, "hub_closed.py")
        c1 = store.create_node(project_uuid, "c1.py")
        c2 = store.create_node(project_uuid, "c2.py")
        c3 = store.create_node(project_uuid, "c3.py")
        store.create_edge(c1, hub_closed, relation_type="calls", valid_to_commit=None)
        store.create_edge(c2, hub_closed, relation_type="calls", valid_to_commit="deadbeef")
        store.create_edge(c3, hub_closed, relation_type="calls", valid_to_commit="deadbeef")

        hub_active = store.create_node(project_uuid, "hub_active.py")
        a1 = store.create_node(project_uuid, "a1.py")
        a2 = store.create_node(project_uuid, "a2.py")
        closed_leaf = store.create_node(project_uuid, "closed_leaf.py")
        store.create_edge(a1, hub_active, relation_type="calls", valid_to_commit=None)
        store.create_edge(a2, hub_active, relation_type="calls", valid_to_commit=None)
        store.create_edge(hub_active, closed_leaf, relation_type="calls", valid_to_commit="oldsha")

        janitor = JanitorService(store, _StubVectorStore(), super_node_threshold=2)
        communities = janitor.detect_communities(project_uuid)

        assert hub_closed not in communities
        assert hub_active in communities
        assert closed_leaf not in communities[hub_active]
        assert {hub_active, a1, a2}.issubset(set(communities[hub_active]))
    finally:
        store.close()


def test_p1_4c_auto_zoom_tracks_delta_between_cycles(tmp_path: Path) -> None:
    store = SqliteStore(str(tmp_path / "p1_4c.db"))
    try:
        project_uuid = str(uuid.uuid4())
        store.create_project(project_uuid, "janitor-zoom")

        zoom_calls: list[str] = []

        class _SpyIngestion:
            def generate_project_context(self, puuid: str) -> dict[str, Any]:
                zoom_calls.append(puuid)
                return {"l1_count": 2, "l2_summary": f"zoom #{len(zoom_calls)}"}

        janitor = JanitorService(
            store,
            _StubVectorStore(),
            ingestion_manager=_SpyIngestion(),  # type: ignore[arg-type]
            auto_zoom_threshold=3,
        )

        for i in range(4):
            store.create_node(project_uuid, f"m{i}.py")

        # Cycle 1: 4 nodes (delta 4 >= 3) -> triggers
        r1 = MaintenanceReport(project_uuid=project_uuid)
        janitor._auto_zoom(project_uuid, r1)
        assert r1.zoom_triggered is True
        assert len(zoom_calls) == 1

        # Cycle 2: still 4 nodes (delta 0 < 3) -> does NOT trigger
        r2 = MaintenanceReport(project_uuid=project_uuid)
        janitor._auto_zoom(project_uuid, r2)
        assert r2.zoom_triggered is False
        assert len(zoom_calls) == 1

        # Cycle 3: +2 nodes -> total 6 (delta 2 < 3) -> does NOT trigger
        for i in range(2):
            store.create_node(project_uuid, f"extra_{i}.py")
        r3 = MaintenanceReport(project_uuid=project_uuid)
        janitor._auto_zoom(project_uuid, r3)
        assert r3.zoom_triggered is False
        assert len(zoom_calls) == 1

        # Cycle 4: +1 node -> total 7 (delta 3 >= 3) -> triggers
        store.create_node(project_uuid, "extra_2.py")
        r4 = MaintenanceReport(project_uuid=project_uuid)
        janitor._auto_zoom(project_uuid, r4)
        assert r4.zoom_triggered is True
        assert len(zoom_calls) == 2
    finally:
        store.close()


# ===========================================================================
# P1-5 — Storage (tz-aware decay, atomic decay_trajectory, global topology)
# ===========================================================================


def test_p1_5a_calculate_decay_supports_tz_aware_z_and_naive_timestamps() -> None:
    logic = GraphLogic(conn_manager=SimpleNamespace())

    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.isoformat()
    now_z = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    week_ago_iso = (now_utc - timedelta(days=7)).isoformat()
    now_offset_neg3 = datetime.now(timezone(timedelta(hours=-3))).isoformat()
    week_ago_naive = (now_utc - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")

    assert logic._calculate_decay(now_iso) > 0.99
    assert logic._calculate_decay(now_z) > 0.99
    assert logic._calculate_decay(week_ago_iso) == pytest.approx(0.5, abs=0.02)
    assert logic._calculate_decay(now_offset_neg3) > 0.99
    assert logic._calculate_decay(week_ago_naive) == pytest.approx(0.5, abs=0.02)


def test_p1_5b_decay_trajectory_atomic_guards_against_toctou(tmp_path: Path) -> None:
    store = SqliteStore(str(tmp_path / "p1_5b.db"))
    try:
        project_uuid = str(uuid.uuid4())
        store.create_project(project_uuid, "toctou-proj")
        tid = store.create_trajectory(project_uuid, "prompt", "attempt", status="ACTIVE")

        real_mgr = store._conn_mgr
        injected = {"done": False}

        class _RacingConnMgr:
            @contextmanager
            def read(self):
                with real_mgr.read() as conn:
                    yield conn

            def write(self, fn: Callable, *args: Any, **kwargs: Any) -> Any:
                # Simulate a concurrent writer archiving the trajectory between
                # external read and queued write execution.
                if not injected["done"]:
                    injected["done"] = True
                    real_mgr.write(
                        lambda conn: conn.execute(
                            "UPDATE trajectories SET status = 'ARCHIVED' WHERE id = ?",
                            (tid,),
                        )
                    )
                return real_mgr.write(fn, *args, **kwargs)

        racing_logic = GraphLogic(_RacingConnMgr())
        with pytest.raises(InvalidTransitionError):
            racing_logic.decay_trajectory(tid, "STALE")

        rows = store.get_trajectories(project_uuid)
        assert rows[0]["status"] == "ARCHIVED"

        # Real multi-threaded race sanity check (10 trials)
        for trial in range(10):
            race_tid = store.create_trajectory(project_uuid, f"p-{trial}", "a", status="ACTIVE")
            barrier = threading.Barrier(2)

            def _worker(target_status: str) -> None:
                barrier.wait()
                try:
                    store.decay_trajectory(race_tid, target_status)
                except InvalidTransitionError:
                    pass

            t_arch = threading.Thread(target=_worker, args=("ARCHIVED",))
            t_stale = threading.Thread(target=_worker, args=("STALE",))
            t_arch.start()
            t_stale.start()
            t_arch.join()
            t_stale.join()

            status_after_race = store.execute_read_sql(
                "SELECT status FROM trajectories WHERE id = ?",
                (race_tid,),
            )[0]["status"]
            if status_after_race == "ARCHIVED":
                with pytest.raises(InvalidTransitionError):
                    store.decay_trajectory(race_tid, "ACTIVE")
    finally:
        store.close()


def test_p1_5c_get_lightweight_topology_global_filters_inactive_nodes_and_closed_edges(
    tmp_path: Path,
) -> None:
    store = SqliteStore(str(tmp_path / "p1_5c.db"))
    try:
        proj_uuid = str(uuid.uuid4())
        store.create_project(proj_uuid, "topo-proj")

        n_active1 = store.create_node(proj_uuid, "active1.py", status="ACTIVE")
        n_active2 = store.create_node(proj_uuid, "active2.py", status="ACTIVE")
        n_archived = store.create_node(proj_uuid, "archived.py", status="ARCHIVED")
        n_stale = store.create_node(proj_uuid, "stale.py", status="STALE")

        store.create_edge(n_active1, n_active2, relation_type="CALLS", valid_to_commit=None)
        store.create_edge(n_active1, n_archived, relation_type="CALLS", valid_to_commit=None)
        store.create_edge(n_stale, n_active2, relation_type="CALLS", valid_to_commit=None)
        store.create_edge(n_active2, n_active1, relation_type="OLD_CALL", valid_to_commit="abc123")

        expected_nodes = {n_active1, n_active2}
        expected_edges = [(n_active1, n_active2, "CALLS")]

        for scoped in (None, proj_uuid):
            topo = store.get_lightweight_topology(project_uuid=scoped)
            node_ids = {n["node_id"] for n in topo["nodes"]}
            edges = [(e["source"], e["target"], e["edge_type"]) for e in topo["edges"]]
            assert node_ids == expected_nodes
            assert edges == expected_edges
    finally:
        store.close()
