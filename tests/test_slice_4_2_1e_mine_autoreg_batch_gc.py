"""tests/test_slice_4_2_1e_mine_autoreg_batch_gc.py — TDD suite for Hotfix 4.2.1-E.

Covers:
  T1: _handle_mine preserves explicit project_identifier on auto-register & dry_run,
      never colliding with an existing project for the same folder, and rejects unknown UUIDs.
  T2: SqliteStore.delete_nodes_batch deletes >500 nodes across chunks along with edges & FTS5.
  T3: IngestionManager._step_garbage_collection uses batch SQLite + Vector deletes (0 single-node calls).
  T4: IngestionManager._step_garbage_collection respects time_budget_seconds deadline and resumes partial -> completed.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Optional

from core.mcp_governor import MCPToolGovernor
from core.middleware import GrafoConcierge
from ingestion.orchestrator import IngestionManager
import core.mcp_governor as _gov_mod
import interface.mcp_server as _mcp_mod
from interface.mcp_server import GrafoConciergeServer
from storage.base_backend import EmbeddingTier
from storage.store import SqliteStore
from storage.vector_store import ChromaVectorStore


class _StubEmbedder:
    """Deterministic local embedder producing 384-dim unit-range vectors without network/model downloads."""

    def __init__(self) -> None:
        self.tier = EmbeddingTier.FLASH
        self.dimensions = 384

    def embed(self, text: str) -> Optional[list[float]]:
        if not text or not text.strip():
            return None
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        return [b / 255.0 for b in (digest * 12)[:384]]

    def embed_batch(self, texts: list[str]) -> list[Optional[list[float]]]:
        return [self.embed(t) for t in texts]


def _build_stack(tmp_path: Path, name: str, monkeypatch):
    monkeypatch.delenv("GRAFO_LIGHTWEIGHT_MODE", raising=False)
    monkeypatch.setattr(_mcp_mod, "db_manager", None)
    monkeypatch.setattr(_mcp_mod, "checkpointer", None)
    monkeypatch.setattr(_mcp_mod, "graph_rag", None)
    monkeypatch.setattr(_mcp_mod, "_gc", None)
    monkeypatch.setattr(_mcp_mod, "governor", None)
    monkeypatch.setattr(_gov_mod, "_shared_governor", MCPToolGovernor(default_state="PLANNING"))
    store = SqliteStore(str(tmp_path / f"{name}.db"))
    embedder = _StubEmbedder()
    vector = ChromaVectorStore(
        persist_dir=str(tmp_path / f"chroma_{name}"),
        collection_name=f"col_{name}",
        embedding_manager=embedder,
    )
    manager = IngestionManager(
        sqlite_store=store,
        vector_store=vector,
        embedding_manager=embedder,
    )
    gc = GrafoConcierge(
        sqlite_store=store,
        vector_store=vector,
        embedding_manager=embedder,
        ingestion_manager=manager,
    )
    server = GrafoConciergeServer(concierge=gc, janitor=None)
    return store, vector, manager, gc, server


# ---------------------------------------------------------------------------
# T1 — Auto-register preserves explicit project_identifier & rejects unknown UUID
# ---------------------------------------------------------------------------


def test_t1_auto_register_preserves_explicit_project_identifier_and_rejects_unknown_uuid(
    tmp_path: Path, monkeypatch
) -> None:
    repo_dir = tmp_path / "cobaia-base"
    repo_dir.mkdir()
    (repo_dir / "alpha.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    (repo_dir / "beta.py").write_text("def beta():\n    return 2\n", encoding="utf-8")

    store, _vector, _manager, _gc, server = _build_stack(tmp_path, "t1", monkeypatch)
    try:
        # 1. Register & mine base project with folder name matching repo_dir.name
        base_res = server._handle_mine(str(repo_dir), "cobaia-base", summarize=False)
        assert base_res["success"] is True
        assert base_res["project_name"] == "cobaia-base"
        base_uuid = base_res["project_uuid"]
        assert base_res["nodes_created"] > 0
        base_nodes = store.get_nodes_by_project(base_uuid)
        base_node_ids = [n["id"] for n in base_nodes]

        # 2. dry_run=True with explicit distinct identifier must report that exact name and write nothing
        dry_res = server._handle_mine(str(repo_dir), "cobaia-base-v421", dry_run=True)
        assert dry_res["success"] is True
        assert dry_res["dry_run"] is True
        assert dry_res["project_uuid"] is None
        assert dry_res["project_name"] == "cobaia-base-v421"
        assert len(store.list_projects()) == 1

        # 3. Real auto-register mine with explicit distinct identifier creates a separate project (no collision)
        new_res = server._handle_mine(str(repo_dir), "cobaia-base-v421", summarize=False)
        assert new_res["success"] is True
        assert new_res["project_name"] == "cobaia-base-v421"
        new_uuid = new_res["project_uuid"]
        assert new_uuid != base_uuid
        assert store.get_project(new_uuid)["folder_name"] == "cobaia-base-v421"
        assert len(store.list_projects()) == 2
        assert [n["id"] for n in store.get_nodes_by_project(base_uuid)] == base_node_ids

        # 4. Non-existent syntactic UUID must fail clearly instead of auto-registering or colliding
        missing_uuid = "11111111-2222-3333-4444-555555555555"
        err_res = server._handle_mine(str(repo_dir), missing_uuid, summarize=False)
        assert err_res["success"] is False
        assert missing_uuid in err_res["error"]
        assert "not found" in err_res["error"].lower()
        assert len(store.list_projects()) == 2

        # 5. Blank identifier falls back to directory basename on dry_run
        blank_dry = server._handle_mine(str(repo_dir), "   ", dry_run=True)
        assert blank_dry["success"] is True
        assert blank_dry["project_name"] == "cobaia-base"
        assert len(store.list_projects()) == 2
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T2 — SqliteStore.delete_nodes_batch cleans nodes, edges & FTS5 across chunks
# ---------------------------------------------------------------------------


def test_t2_delete_nodes_batch_cleans_nodes_edges_and_fts5(tmp_path: Path) -> None:
    store = SqliteStore(str(tmp_path / "t2.db"))
    store_fk = SqliteStore(str(tmp_path / "t2_fk_off.db"))
    try:
        # Part A: > 500 nodes (650 deleted + 5 survivors) with edges & FTS5
        proj_uuid = "uuid-t2-batch"
        store.create_project(proj_uuid, "t2-proj")

        nodes_payload = []
        for i in range(650):
            nodes_payload.append({
                "project_uuid": proj_uuid,
                "label": f"del_{i:04d}.py::fn_{i}",
                "node_type": "FUNCTION",
                "type": "function",
                "content": f"def fn_{i}(): return 'tokdel_{i:04d}'",
                "file_hash": f"hash_del_{i:04d}",
            })
        for j in range(5):
            nodes_payload.append({
                "project_uuid": proj_uuid,
                "label": f"keep_{j}.py::keep_{j}",
                "node_type": "FUNCTION",
                "type": "function",
                "content": f"def keep_{j}(): return 'tokkeep_{j}'",
                "file_hash": f"hash_keep_{j}",
            })

        edges_payload = []
        for i in range(649):
            edges_payload.append({
                "source_id": f"idx_{i}",
                "target_id": f"idx_{i + 1}",
                "relation_type": "calls",
            })
        # Cross edges between deleted nodes and survivors
        for j in range(5):
            edges_payload.append({
                "source_id": f"idx_{j}",
                "target_id": f"idx_{650 + j}",
                "relation_type": "calls",
            })
            edges_payload.append({
                "source_id": f"idx_{650 + j}",
                "target_id": f"idx_{100 + j}",
                "relation_type": "depends_on",
            })

        created_ids = store.create_nodes_and_edges_bulk(nodes_payload, edges_payload)
        assert len(created_ids) == 655
        ids_to_delete = created_ids[:650]
        survivor_ids = created_ids[650:]

        deleted_count = store.delete_nodes_batch(ids_to_delete, chunk_size=500)
        assert deleted_count == 650

        remaining_nodes = store.get_nodes_by_project(proj_uuid)
        assert [n["id"] for n in remaining_nodes] == survivor_ids

        edge_rows = store.execute_read_sql("SELECT COUNT(*) AS cnt FROM edges")
        assert edge_rows[0]["cnt"] == 0

        assert store.fts_search("tokdel_0000", project_uuid=proj_uuid) == []
        assert store.fts_search("tokdel_0649", project_uuid=proj_uuid) == []

        for j in range(5):
            hits = store.fts_search(f"tokkeep_{j}", project_uuid=proj_uuid)
            assert len(hits) == 1
            assert hits[0]["id"] == survivor_ids[j]

        # FTS5 integrity check must succeed cleanly
        store.write_callback(
            lambda conn: conn.execute("INSERT INTO nodes_fts(nodes_fts) VALUES('integrity-check');")
        )

        # Part B: Explicit edge deletion works even when PRAGMA foreign_keys = OFF
        fk_proj = "uuid-t2-fkoff"
        store_fk.create_project(fk_proj, "t2-fkoff")
        fk_nodes = [
            {
                "project_uuid": fk_proj,
                "label": f"m_{i}.py::f_{i}",
                "node_type": "FUNCTION",
                "type": "function",
                "content": f"def f_{i}(): pass",
                "file_hash": f"hf_{i}",
            }
            for i in range(20)
        ]
        fk_edges = [
            {"source_id": f"idx_{i}", "target_id": f"idx_{(i + 1) % 20}", "relation_type": "calls"}
            for i in range(15)
        ]
        fk_ids = store_fk.create_nodes_and_edges_bulk(fk_nodes, fk_edges)

        store_fk.write_callback(lambda conn: conn.execute("PRAGMA foreign_keys = OFF;"))
        fk_state = store_fk.write_callback(lambda conn: conn.execute("PRAGMA foreign_keys;").fetchone()[0])
        assert fk_state == 0

        deleted_fk = store_fk.delete_nodes_batch(fk_ids, chunk_size=10)
        assert deleted_fk == 20
        assert store_fk.get_nodes_by_project(fk_proj) == []
        assert store_fk.execute_read_sql("SELECT COUNT(*) AS cnt FROM edges")[0]["cnt"] == 0
    finally:
        store.close()
        store_fk.close()


# ---------------------------------------------------------------------------
# T3 — GC uses batch SQLite + Vector Store deletes (0 single-node calls)
# ---------------------------------------------------------------------------


def test_t3_garbage_collection_uses_batch_deletes_not_single_node_loop(
    tmp_path: Path, monkeypatch
) -> None:
    repo = tmp_path / "repo_t3"
    repo.mkdir()

    for i in range(5):
        (repo / f"keep_{i}.py").write_text(
            f"def keep_a_{i}(): return 1\n"
            f"def keep_b_{i}(): return 2\n"
            f"def keep_c_{i}(): return 3\n",
            encoding="utf-8",
        )
    for i in range(20):
        (repo / f"ignored_{i:02d}.py").write_text(
            f"def ign_a_{i}(): return 1\n"
            f"def ign_b_{i}(): return 2\n"
            f"def ign_c_{i}(): return 3\n",
            encoding="utf-8",
        )

    store, vector, manager, gc, _server = _build_stack(tmp_path, "t3", monkeypatch)
    try:
        proj_uuid = gc.register_project("repo-t3")
        init_res = manager.mine(proj_uuid, str(repo), summarize=False)
        assert init_res.status == "completed"

        all_nodes = store.get_nodes_by_project(proj_uuid)
        orphan_nodes = [n for n in all_nodes if str(n.get("label", "")).startswith("ignored_")]
        keep_nodes = [n for n in all_nodes if str(n.get("label", "")).startswith("keep_")]
        assert len(orphan_nodes) >= 60
        assert len(keep_nodes) >= 15
        orphan_id_set = {n["id"] for n in orphan_nodes}
        keep_id_set = {n["id"] for n in keep_nodes}

        # Ignore all 20 ignored_*.py files
        (repo / ".conciergeignore").write_text("ignored_*.py\n", encoding="utf-8")

        batch_sql_calls = 0
        single_sql_calls = 0
        batch_vec_calls = 0

        orig_delete_nodes_batch = store.delete_nodes_batch
        orig_delete_node = store.delete_node
        orig_delete_batch = vector.delete_batch

        def spy_delete_nodes_batch(node_ids, chunk_size=500):
            nonlocal batch_sql_calls
            batch_sql_calls += 1
            return orig_delete_nodes_batch(node_ids, chunk_size=chunk_size)

        def spy_delete_node(node_id):
            nonlocal single_sql_calls
            single_sql_calls += 1
            return orig_delete_node(node_id)

        def spy_delete_batch(doc_ids, chunk_size=500):
            nonlocal batch_vec_calls
            batch_vec_calls += 1
            return orig_delete_batch(doc_ids, chunk_size=chunk_size)

        monkeypatch.setattr(store, "delete_nodes_batch", spy_delete_nodes_batch)
        monkeypatch.setattr(store, "delete_node", spy_delete_node)
        monkeypatch.setattr(vector, "delete_batch", spy_delete_batch)

        gc_res = manager.mine(proj_uuid, str(repo), summarize=False)
        assert gc_res.status == "completed"
        assert gc_res.files_deleted == 20
        assert batch_sql_calls >= 1
        assert batch_sql_calls < len(orphan_nodes)
        assert single_sql_calls == 0
        assert batch_vec_calls >= 1
        assert batch_vec_calls < len(orphan_nodes)

        remaining_nodes = store.get_nodes_by_project(proj_uuid)
        assert all(not str(n.get("label", "")).startswith("ignored_") for n in remaining_nodes)
        remaining_file_nodes = [
            n for n in remaining_nodes if n.get("type") not in ("directory", "cluster", "project")
        ]
        assert {n["id"] for n in remaining_file_nodes} == keep_id_set

        stored_vec_ids = vector.get_all_stored_node_ids()
        assert orphan_id_set.isdisjoint(stored_vec_ids)
        assert keep_id_set.issubset(stored_vec_ids)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T4 — GC respects time_budget_seconds deadline and resumes partial -> completed
# ---------------------------------------------------------------------------


def test_t4_garbage_collection_respects_time_budget_and_resumes_partial_to_completed(
    tmp_path: Path, monkeypatch
) -> None:
    repo = tmp_path / "repo_t4"
    repo.mkdir()

    for i in range(4):
        (repo / f"keep_{i}.py").write_text(
            f"def keep_fn_{i}(): return {i}\n"
            f"def keep_aux_{i}(): return {i + 10}\n",
            encoding="utf-8",
        )
    for i in range(16):
        (repo / f"ignored_{i:02d}.py").write_text(
            f"def ign_fn_{i}(): return {i}\n"
            f"def ign_aux_{i}(): return {i + 10}\n",
            encoding="utf-8",
        )

    store, vector, manager, gc, _server = _build_stack(tmp_path, "t4", monkeypatch)
    try:
        proj_uuid = gc.register_project("repo-t4")
        init_res = manager.mine(proj_uuid, str(repo), summarize=False)
        assert init_res.status == "completed"

        all_nodes_initial = store.get_nodes_by_project(proj_uuid)
        keep_id_set = {
            n["id"] for n in all_nodes_initial if str(n.get("label", "")).startswith("keep_")
        }
        assert len(keep_id_set) >= 8

        (repo / ".conciergeignore").write_text("ignored_*.py\n", encoding="utf-8")

        # Partition 16 orphan files (3 nodes each = 48 nodes) into 4 batches of ~12 nodes
        monkeypatch.setattr(manager, "GC_BATCH_SIZE", 12)

        clock = {"t": 100.0, "expire_after_first_batch": True}
        monkeypatch.setattr("ingestion.orchestrator.time.perf_counter", lambda: clock["t"])

        orig_delete_nodes_batch = store.delete_nodes_batch

        def timed_delete_nodes_batch(node_ids, chunk_size=500):
            res = orig_delete_nodes_batch(node_ids, chunk_size=chunk_size)
            if clock["expire_after_first_batch"]:
                clock["t"] += 5.0  # Exceeds 1.0s budget immediately after 1st batch
            return res

        monkeypatch.setattr(store, "delete_nodes_batch", timed_delete_nodes_batch)

        res1 = manager.mine(
            proj_uuid,
            str(repo),
            summarize=False,
            time_budget_seconds=1.0,
        )
        assert res1.status == "partial"
        assert 0 < res1.files_deleted < 16
        assert res1.errors == []
        assert isinstance(res1.resume_hint, str) and len(res1.resume_hint) > 0

        # Remaining orphan nodes still keep their file_hash so next mine resumes cleanly
        mid_orphans = [
            n for n in store.get_nodes_by_project(proj_uuid)
            if str(n.get("label", "")).startswith("ignored_")
        ]
        assert len(mid_orphans) > 0
        assert all(bool(n.get("file_hash")) for n in mid_orphans)

        # Resume with free budget
        clock["expire_after_first_batch"] = False
        res2 = manager.mine(
            proj_uuid,
            str(repo),
            summarize=False,
            time_budget_seconds=60.0,
        )
        assert res2.status == "completed"
        assert res1.files_deleted + res2.files_deleted == 16

        final_nodes = store.get_nodes_by_project(proj_uuid)
        assert all(not str(n.get("label", "")).startswith("ignored_") for n in final_nodes)
        final_file_nodes = [
            n for n in final_nodes if n.get("type") not in ("directory", "cluster", "project")
        ]
        assert {n["id"] for n in final_file_nodes} == keep_id_set

        stored_vec_ids = vector.get_all_stored_node_ids()
        assert keep_id_set.issubset(stored_vec_ids)
        assert len(stored_vec_ids) == len(keep_id_set)
    finally:
        store.close()
