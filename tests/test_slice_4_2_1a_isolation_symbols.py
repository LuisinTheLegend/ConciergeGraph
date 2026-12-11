"""
tests/test_slice_4_2_1a_isolation_symbols.py — TDD suite for Slice 4.2.1-A.

Covers:
1. T1: Strict project isolation with identical primary_wing ('geral' and 'engenharia').
2. T2: Impenetrable RESTRICTED privacy protection across same wing, reference_wings,
       all_wings=True, and FTS-only fallback, while keeping self-anchored searches functional.
3. T3: Explicit reference_wings with Vector <-> FTS5 symmetry (and excluding unrelated peers).
4. T4: Defense-in-depth post-filter against dirty/desynchronized vector store.
5. T5: SqliteStore.search_symbols + _handle_search_symbols SQL fix, camelCase/substring
       matching, folder_name -> UUID resolution, priority, special chars, and error handling.
6. T6: _handle_get_callers strict filtering to relation_type='calls' and active nodes.
"""

from __future__ import annotations

import hashlib
import math
import uuid
from pathlib import Path
from typing import Optional

import pytest

import core.mcp_governor as _gov_mod
import interface.mcp_server as _mcp_mod
from core.config import ConciergeConfig
from core.hybrid_search import HybridSearchEngine
from core.mcp_governor import MCPToolGovernor
from core.middleware import GrafoConcierge
from core.project_index import ProjectIndex
from interface.mcp_server import GrafoConciergeServer
from storage.base_backend import VectorSearchResult
from storage.store import SqliteStore
from storage.vector_store import ChromaVectorStore


class _DeterministicEmbedder:
    """384-dim deterministic local embedder without network or model loading."""

    class _Tier:
        value = "FLASH"

    tier = _Tier()

    def __init__(self, return_none: bool = False, fixed_vec: Optional[list[float]] = None):
        self._return_none = return_none
        self._fixed_vec = fixed_vec

    def embed(self, text: str) -> Optional[list[float]]:
        if self._return_none:
            return None
        if self._fixed_vec is not None:
            return list(self._fixed_vec)
        # Produce normalized 384-d vector deterministic for text
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        raw = [((digest[i % len(digest)] / 255.0) * 2.0 - 1.0) for i in range(384)]
        norm = math.sqrt(sum(x * x for x in raw)) or 1.0
        return [x / norm for x in raw]

    def embed_batch(self, texts: list[str]) -> list[Optional[list[float]]]:
        return [self.embed(t) for t in texts]


class _NoopIngestionManager:
    def mine(self, *args, **kwargs):
        raise NotImplementedError


def _unit_basis(dim: int = 0) -> list[float]:
    vec = [0.0] * 384
    vec[dim] = 1.0
    return vec


def _make_isolated_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    collection_name: str,
    embedder: Optional[_DeterministicEmbedder] = None,
    vector_store=None,
):
    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "false")
    monkeypatch.setattr(_mcp_mod, "db_manager", None)
    monkeypatch.setattr(_mcp_mod, "checkpointer", None)
    monkeypatch.setattr(_mcp_mod, "graph_rag", None)
    monkeypatch.setattr(_mcp_mod, "_gc", None)
    monkeypatch.setattr(_mcp_mod, "governor", None)
    monkeypatch.setattr(_gov_mod, "_shared_governor", MCPToolGovernor(default_state="PLANNING"))

    store = SqliteStore(str(tmp_path / "slice_4_2_1a.db"))
    emb = embedder or _DeterministicEmbedder()
    vec = vector_store or ChromaVectorStore(
        persist_dir=str(tmp_path / "chroma_db"),
        embedding_manager=emb,
        collection_name=collection_name,
    )
    config = ConciergeConfig()
    project_index = ProjectIndex(store, config)
    search_engine = HybridSearchEngine(
        sqlite_store=store,
        vector_store=vec,
        embedding_manager=emb,
        project_index=project_index,
        config=config,
    )
    gc = GrafoConcierge(
        sqlite_store=store,
        vector_store=vec,
        embedding_manager=emb,
        ingestion_manager=_NoopIngestionManager(),
        config=config,
    )
    server = GrafoConciergeServer(concierge=gc, janitor=None)
    return store, vec, emb, project_index, search_engine, server


def _index_node_dual(
    store: SqliteStore,
    vector_store: ChromaVectorStore,
    embedder: _DeterministicEmbedder,
    *,
    project_uuid: str,
    label: str,
    content: str,
    summary: Optional[str] = None,
    node_type: str = "FUNCTION",
    item_type: str = "function",
    status: str = "ACTIVE",
    vector: Optional[list[float]] = None,
) -> int:
    nid = store.create_node(
        project_uuid=project_uuid,
        label=label,
        summary=summary,
        node_type=node_type,
        type_=item_type,
        status=status,
        content=content,
    )
    emb_vec = vector if vector is not None else embedder.embed(f"{label} {summary or ''} {content}")
    if emb_vec is not None:
        vector_store.store_embedding(
            doc_id=f"node_{nid}",
            embedding=emb_vec,
            metadata={
                "node_id": nid,
                "project_uuid": project_uuid,
                "node_type": node_type,
                "source_file": label,
            },
        )
    return nid


# ---------------------------------------------------------------------------
# T1 — Strict isolation with identical primary_wing (all_wings=False)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shared_wing", ["geral", "engenharia"])
def test_t1_strict_isolation_same_primary_wing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shared_wing: str,
):
    emb = _DeterministicEmbedder(fixed_vec=_unit_basis(0))
    store, vec, emb, project_index, search_engine, server = _make_isolated_env(
        tmp_path,
        monkeypatch,
        collection_name=f"t1_{shared_wing}",
        embedder=emb,
    )
    try:
        cobaia_uuid = str(uuid.uuid4())
        grafo_uuid = str(uuid.uuid4())
        store.create_project(cobaia_uuid, "cobaia-go", primary_wing=shared_wing, privacy_level="PUBLIC")
        store.create_project(grafo_uuid, "grafo-py", primary_wing=shared_wing, privacy_level="PUBLIC")

        cobaia_nid = _index_node_dual(
            store,
            vec,
            emb,
            project_uuid=cobaia_uuid,
            label="pkg/auth.go::VerifySession",
            summary="VerifySession token check in cobaia-go",
            content="func VerifySession() { /* sentinel_t1_shared */ }",
        )
        grafo_nid = _index_node_dual(
            store,
            vec,
            emb,
            project_uuid=grafo_uuid,
            label="core/auth.py::verify_session",
            summary="verify_session token check in grafo-py",
            content="def verify_session(): # sentinel_t1_shared",
        )

        # 1. ProjectIndex default scoping returns ONLY anchor project
        assert project_index.resolve_scoped_uuids(cobaia_uuid, all_wings=False) == [cobaia_uuid]
        # Opt-in include_wing_peers=True returns both
        assert set(
            project_index.resolve_scoped_uuids(cobaia_uuid, all_wings=False, include_wing_peers=True)
        ) == {cobaia_uuid, grafo_uuid}

        # 2. HybridSearchEngine returns ONLY cobaia-go node (both FTS and Vector signals active)
        results = search_engine.search(
            query="sentinel_t1_shared",
            project_uuid=cobaia_uuid,
            top_k=10,
            all_wings=False,
        )
        returned_ids = {r["node_id"] for r in results}
        assert cobaia_nid in returned_ids
        assert grafo_nid not in returned_ids
        assert results[0]["score_breakdown"]["vetorial"] > 0.0
        assert results[0]["score_breakdown"]["frequencia"] > 0.0

        # 3. MCP server._handle_search via folder_name returns 0 nodes from grafo-py
        mcp_res = server._handle_search(
            query="sentinel_t1_shared",
            project_identifier="cobaia-go",
            top_k=10,
            node_type=None,
            include_references=False,
            all_wings=False,
        )
        assert mcp_res["success"] is True
        mcp_ids = {r["node_id"] for r in mcp_res["results"]}
        assert mcp_ids == {cobaia_nid}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T2 — Impenetrable RESTRICTED privacy protection
# ---------------------------------------------------------------------------


def test_t2_restricted_privacy_impenetrable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    emb = _DeterministicEmbedder(fixed_vec=_unit_basis(1))
    store, vec, emb, project_index, search_engine, server = _make_isolated_env(
        tmp_path,
        monkeypatch,
        collection_name="t2_restricted",
        embedder=emb,
    )
    try:
        cobaia_uuid = str(uuid.uuid4())
        segredo_uuid = str(uuid.uuid4())
        segredo_ref_uuid = str(uuid.uuid4())

        store.create_project(cobaia_uuid, "cobaia-go", primary_wing="geral", privacy_level="PUBLIC")
        store.create_project(segredo_uuid, "segredo", primary_wing="geral", privacy_level="RESTRICTED")
        store.create_project(segredo_ref_uuid, "segredo-ref", primary_wing="vault", privacy_level="RESTRICTED")
        project_index.add_reference_wing(cobaia_uuid, "vault")

        cobaia_nid = _index_node_dual(
            store, vec, emb,
            project_uuid=cobaia_uuid,
            label="public/token.go::PublicToken",
            summary="sentinel_t2_secret token handler",
            content="func PublicToken() { /* sentinel_t2_secret */ }",
        )
        segredo_nid = _index_node_dual(
            store, vec, emb,
            project_uuid=segredo_uuid,
            label="private/master_key.go::MasterKey",
            summary="sentinel_t2_secret master key",
            content="func MasterKey() { /* sentinel_t2_secret */ }",
        )
        segredo_ref_nid = _index_node_dual(
            store, vec, emb,
            project_uuid=segredo_ref_uuid,
            label="vault/root.go::VaultRoot",
            summary="sentinel_t2_secret vault root",
            content="func VaultRoot() { /* sentinel_t2_secret */ }",
        )

        # Scoping invariants from cobaia-go
        assert project_index.resolve_scoped_uuids(cobaia_uuid, include_references=True) == [cobaia_uuid]
        assert project_index.resolve_scoped_uuids(cobaia_uuid, include_wing_peers=True) == [cobaia_uuid]
        assert project_index.resolve_scoped_uuids(cobaia_uuid, all_wings=True) == [cobaia_uuid]
        assert project_index.resolve_scoped_uuids("", all_wings=True) == [cobaia_uuid]

        # HybridSearchEngine from cobaia-go must NEVER leak segredo or segredo_ref
        for kwargs in (
            {"include_references": False, "all_wings": False},
            {"include_references": True, "all_wings": False},
            {"include_references": False, "all_wings": True},
            {"include_references": True, "all_wings": True},
        ):
            res = search_engine.search(
                query="sentinel_t2_secret",
                project_uuid=cobaia_uuid,
                top_k=10,
                **kwargs,
            )
            ids = {r["node_id"] for r in res}
            assert ids == {cobaia_nid}, f"Leak detected with {kwargs}: {ids}"

        # Unanchored MCP search with all_wings=True must NEVER return RESTRICTED nodes
        mcp_all = server._handle_search(
            query="sentinel_t2_secret",
            project_identifier="",
            top_k=10,
            node_type=None,
            include_references=True,
            all_wings=True,
        )
        assert mcp_all["success"] is True
        assert {r["node_id"] for r in mcp_all["results"]} == {cobaia_nid}

        # FTS-only fallback with all_wings=True must ALSO exclude RESTRICTED nodes
        none_emb = _DeterministicEmbedder(return_none=True)
        fts_only_engine = HybridSearchEngine(
            sqlite_store=store,
            vector_store=vec,
            embedding_manager=none_emb,
            project_index=project_index,
            config=ConciergeConfig(),
        )
        fts_res = fts_only_engine.search(
            query="sentinel_t2_secret",
            project_uuid=cobaia_uuid,
            top_k=10,
            all_wings=True,
        )
        assert {r["node_id"] for r in fts_res} == {cobaia_nid}

        # Self-anchored search on segredo MUST still work normally
        self_res = search_engine.search(
            query="sentinel_t2_secret",
            project_uuid=segredo_uuid,
            top_k=10,
            all_wings=False,
        )
        assert {r["node_id"] for r in self_res} == {segredo_nid}

        self_all_res = search_engine.search(
            query="sentinel_t2_secret",
            project_uuid=segredo_uuid,
            top_k=10,
            all_wings=True,
        )
        self_all_ids = {r["node_id"] for r in self_all_res}
        assert segredo_nid in self_all_ids
        assert segredo_ref_nid not in self_all_ids
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T3 — Explicit reference_wings + Vector/FTS5 symmetry
# ---------------------------------------------------------------------------


def test_t3_explicit_reference_wings_vector_fts_symmetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    query_vec = _unit_basis(2)
    other_vec = _unit_basis(3)
    emb = _DeterministicEmbedder(fixed_vec=query_vec)

    store, vec, emb, project_index, search_engine, _ = _make_isolated_env(
        tmp_path,
        monkeypatch,
        collection_name="t3_ref_wings",
        embedder=emb,
    )
    try:
        cobaia_uuid = str(uuid.uuid4())
        lib_uuid = str(uuid.uuid4())
        terceiro_geral_uuid = str(uuid.uuid4())
        terceiro_fin_uuid = str(uuid.uuid4())

        store.create_project(cobaia_uuid, "cobaia-go", primary_wing="geral", privacy_level="PUBLIC")
        store.create_project(lib_uuid, "lib-publica", primary_wing="shared-libs", privacy_level="PUBLIC")
        store.create_project(terceiro_geral_uuid, "terceiro-geral", primary_wing="geral", privacy_level="PUBLIC")
        store.create_project(terceiro_fin_uuid, "terceiro-fin", primary_wing="finance", privacy_level="PUBLIC")

        project_index.add_reference_wing(cobaia_uuid, "shared-libs")

        # Anchor node in cobaia-go
        cobaia_nid = _index_node_dual(
            store, vec, emb,
            project_uuid=cobaia_uuid,
            label="app/main.go::Bootstrap",
            summary="Bootstrap uses sentinel_t3_token",
            content="func Bootstrap() { /* sentinel_t3_token */ }",
            vector=query_vec,
        )
        # Node A in lib-publica: matches FTS5 ONLY (vector orthogonal -> 0 vector match)
        lib_fts_nid = _index_node_dual(
            store, vec, emb,
            project_uuid=lib_uuid,
            label="shared/fts_only.go::SharedFtsHelper",
            summary="Shared helper matching sentinel_t3_token",
            content="func SharedFtsHelper() { /* sentinel_t3_token */ }",
            vector=other_vec,
        )
        # Node B in lib-publica: matches Vector ONLY (no sentinel_t3_token in text)
        lib_vec_nid = _index_node_dual(
            store, vec, emb,
            project_uuid=lib_uuid,
            label="shared/vec_only.go::SharedVectorHelper",
            summary="Semantic utility without literal keyword",
            content="func SharedVectorHelper() { return true }",
            vector=query_vec,
        )
        # Distractor nodes in terceiro-geral (same wing as cobaia-go) and terceiro-fin
        terceiro_geral_nid = _index_node_dual(
            store, vec, emb,
            project_uuid=terceiro_geral_uuid,
            label="other/leak.go::UnrelatedGeral",
            summary="sentinel_t3_token unrelated project in geral",
            content="func UnrelatedGeral() { /* sentinel_t3_token */ }",
            vector=query_vec,
        )
        terceiro_fin_nid = _index_node_dual(
            store, vec, emb,
            project_uuid=terceiro_fin_uuid,
            label="fin/leak.go::UnrelatedFin",
            summary="sentinel_t3_token unrelated finance project",
            content="func UnrelatedFin() { /* sentinel_t3_token */ }",
            vector=query_vec,
        )

        results = search_engine.search(
            query="sentinel_t3_token",
            project_uuid=cobaia_uuid,
            top_k=10,
            include_references=True,
            all_wings=False,
        )
        by_id = {r["node_id"]: r for r in results}

        # Both lib-publica nodes (FTS5 + Vector) must be returned
        assert cobaia_nid in by_id
        assert lib_fts_nid in by_id
        assert lib_vec_nid in by_id
        assert by_id[lib_fts_nid]["score_breakdown"]["frequencia"] > 0.0
        assert by_id[lib_vec_nid]["score_breakdown"]["vetorial"] > 0.0

        # Neither terceiro-geral nor terceiro-fin may leak
        assert terceiro_geral_nid not in by_id
        assert terceiro_fin_nid not in by_id

        # FTS-only fallback with include_references=True must also find lib_fts_nid and exclude terceiros
        none_emb = _DeterministicEmbedder(return_none=True)
        fts_only_engine = HybridSearchEngine(
            sqlite_store=store,
            vector_store=vec,
            embedding_manager=none_emb,
            project_index=project_index,
            config=ConciergeConfig(),
        )
        fts_res = fts_only_engine.search(
            query="sentinel_t3_token",
            project_uuid=cobaia_uuid,
            top_k=10,
            include_references=True,
            all_wings=False,
        )
        fts_ids = {r["node_id"] for r in fts_res}
        assert {cobaia_nid, lib_fts_nid}.issubset(fts_ids)
        assert terceiro_geral_nid not in fts_ids
        assert terceiro_fin_nid not in fts_ids
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T4 — Defense-in-depth post-filter against dirty vector store
# ---------------------------------------------------------------------------


class _DirtyVectorStore:
    """Fidelity stub simulating a desynchronized/dirty vector store ignoring filters."""

    def __init__(self, foreign_id: int, archived_id: int, orphan_id: int, legit_id: int, foreign_uuid: str, legit_uuid: str):
        self._items = [
            VectorSearchResult(f"node_{foreign_id}", foreign_id, foreign_uuid, 0.99, {}),
            VectorSearchResult(f"node_{archived_id}", archived_id, legit_uuid, 0.98, {}),
            VectorSearchResult(f"node_{orphan_id}", orphan_id, legit_uuid, 0.97, {}),
            VectorSearchResult(f"node_{legit_id}", legit_id, legit_uuid, 0.85, {}),
        ]

    def search(self, query_embedding, project_uuids, top_k=10, filters=None):
        # Deliberately ignores project_uuids to test defense-in-depth post-filter
        return list(self._items[:top_k])

    def store_embeddings_batch(self, items):
        return len(items)

    def delete_batch(self, doc_ids):
        return len(doc_ids)

    def count(self, project_uuid=None):
        return len(self._items)

    def reset_collection(self):
        return True


def test_t4_defense_in_depth_post_filter_dirty_vector_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    emb = _DeterministicEmbedder(fixed_vec=_unit_basis(0))
    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "false")
    store = SqliteStore(str(tmp_path / "t4.db"))
    try:
        cobaia_uuid = str(uuid.uuid4())
        grafo_uuid = str(uuid.uuid4())
        store.create_project(cobaia_uuid, "cobaia-go", primary_wing="geral", privacy_level="PUBLIC")
        store.create_project(grafo_uuid, "grafo-py", primary_wing="geral", privacy_level="PUBLIC")

        legit_id = store.create_node(
            cobaia_uuid, "pkg/legit.go::LegitFunc",
            summary="Legitimate active function", node_type="FUNCTION", type_="function",
            status="ACTIVE", content="func LegitFunc() {}",
        )
        archived_id = store.create_node(
            cobaia_uuid, "pkg/old.go::ArchivedFunc",
            summary="Archived function", node_type="FUNCTION", type_="function",
            status="ARCHIVED", content="func ArchivedFunc() {}",
        )
        foreign_id = store.create_node(
            grafo_uuid, "core/foreign.py::foreign_func",
            summary="Foreign active function", node_type="FUNCTION", type_="function",
            status="ACTIVE", content="def foreign_func(): pass",
        )
        orphan_id = 999999

        dirty_vec = _DirtyVectorStore(
            foreign_id=foreign_id,
            archived_id=archived_id,
            orphan_id=orphan_id,
            legit_id=legit_id,
            foreign_uuid=grafo_uuid,
            legit_uuid=cobaia_uuid,
        )
        config = ConciergeConfig()
        engine = HybridSearchEngine(
            sqlite_store=store,
            vector_store=dirty_vec,
            embedding_manager=emb,
            project_index=ProjectIndex(store, config),
            config=config,
        )

        results = engine.search(
            query="function",
            project_uuid=cobaia_uuid,
            top_k=10,
            all_wings=False,
        )
        returned_ids = [r["node_id"] for r in results]
        assert returned_ids == [legit_id]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T5 — search_symbols & _handle_search_symbols
# ---------------------------------------------------------------------------


def test_t5_search_symbols_sql_fix_camelcase_and_handler_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    store, _, _, _, _, server = _make_isolated_env(
        tmp_path,
        monkeypatch,
        collection_name="t5_symbols",
    )
    try:
        cobaia_uuid = str(uuid.uuid4())
        outro_uuid = str(uuid.uuid4())
        store.create_project(cobaia_uuid, "cobaia-go", primary_wing="geral", privacy_level="PUBLIC")
        store.create_project(outro_uuid, "outro-proj", primary_wing="geral", privacy_level="PUBLIC")

        # Qualifying ACTIVE symbols in cobaia-go
        id_req = store.create_node(
            cobaia_uuid, "apis/middlewares.go::RequireSuperuserAuth",
            summary="Superuser middleware", node_type="FUNCTION", type_="function",
            status="ACTIVE", content="func RequireSuperuserAuth() {}",
        )
        id_rec_auth = store.create_node(
            cobaia_uuid, "apis/record_auth.go::recordAuthWithPassword",
            summary="Password login", node_type="FUNCTION", type_="function",
            status="ACTIVE", content="func recordAuthWithPassword() {}",
        )
        id_can_access = store.create_node(
            cobaia_uuid, "core/app.go::BaseApp.CanAccessRecord",
            summary="Access control", node_type="METHOD", type_="method",
            status="ACTIVE", content="func (a *BaseApp) CanAccessRecord() bool {}",
        )
        id_ts_cls = store.create_node(
            cobaia_uuid, "web/auth.ts::AuthController",
            summary="TS controller", node_type="CLASS", type_="class",
            status="ACTIVE", content="export class AuthController {}",
        )
        id_py_fn = store.create_node(
            cobaia_uuid, "pkg/util.py::compute_tax",
            summary="Tax calculator", node_type="FUNCTION", type_="function",
            status="ACTIVE", content="def compute_tax(): return 0",
        )
        # Priority ranking fixtures: exact vs prefix vs mid-word substring
        id_exact = store.create_node(
            cobaia_uuid, "pkg/exact.go::Superuser",
            summary="Exact Superuser symbol", node_type="FUNCTION", type_="function",
            status="ACTIVE", content="func Superuser() {}",
        )
        id_prefix = store.create_node(
            cobaia_uuid, "pkg/prefix.go::SuperuserGuard",
            summary="Prefix Superuser symbol", node_type="FUNCTION", type_="function",
            status="ACTIVE", content="func SuperuserGuard() {}",
        )

        # Non-qualifying nodes in cobaia-go (must NOT be returned)
        id_module = store.create_node(
            cobaia_uuid, "apis/middlewares.go::<module>",
            summary="Module RequireSuperuserAuth", node_type="MODULE", type_="module",
            status="ACTIVE", content="RequireSuperuserAuth",
        )
        id_fact = store.create_node(
            cobaia_uuid, "docs/RequireSuperuserAuth.md",
            summary="Doc RequireSuperuserAuth", node_type="FACT", type_="file",
            status="ACTIVE", content="RequireSuperuserAuth",
        )
        id_archived = store.create_node(
            cobaia_uuid, "apis/old.go::RequireSuperuserAuthOld",
            summary="Archived", node_type="FUNCTION", type_="function",
            status="ARCHIVED", content="func RequireSuperuserAuthOld() {}",
        )
        id_stale = store.create_node(
            cobaia_uuid, "apis/stale.go::RequireSuperuserAuthStale",
            summary="Stale", node_type="FUNCTION", type_="function",
            status="STALE", content="func RequireSuperuserAuthStale() {}",
        )
        id_superseded = store.create_node(
            cobaia_uuid, "apis/v1.go::RequireSuperuserAuthV1",
            summary="Superseded", node_type="FUNCTION", type_="function",
            status="ACTIVE", content="func RequireSuperuserAuthV1() {}",
            valid_to_commit="deadbeef",
        )
        id_deleted = store.create_node(
            cobaia_uuid, "apis/deleted.go::RequireSuperuserAuthDeleted",
            summary="Deleted", node_type="FUNCTION", type_="function",
            status="ACTIVE", content="func RequireSuperuserAuthDeleted() {}",
        )
        store.delete_node(id_deleted)

        # Foreign project symbol (must NOT leak when project_uuid is specified)
        id_foreign = store.create_node(
            outro_uuid, "other/auth.go::RequireSuperuserAuth",
            summary="Foreign project symbol", node_type="FUNCTION", type_="function",
            status="ACTIVE", content="func RequireSuperuserAuth() {}",
        )

        # 1. Direct SqliteStore.search_symbols with UUID (previously failed with SQL syntax error!)
        direct = store.search_symbols("RequireSuperuserAuth", project_uuid=cobaia_uuid)
        assert [r["id"] for r in direct] == [id_req]
        forbidden_ids = {id_module, id_fact, id_archived, id_stale, id_superseded, id_deleted, id_foreign}
        assert forbidden_ids.isdisjoint({r["id"] for r in direct})

        # 2. _handle_search_symbols resolves folder_name -> UUID & finds camelCase exact/substrings
        for query, expected_id in (
            ("RequireSuperuserAuth", id_req),
            ("recordAuthWithPassword", id_rec_auth),
            ("BaseApp.CanAccessRecord", id_can_access),
            ("AuthController", id_ts_cls),
            ("compute_tax", id_py_fn),
            ("AuthWithPassword", id_rec_auth),
            ("CanAccess", id_can_access),
        ):
            res = server._handle_search_symbols(query, project_uuid="cobaia-go")
            assert res["success"] is True, f"Failed for {query}: {res}"
            ids = [s["id"] for s in res["symbols"]]
            assert expected_id in ids, f"Expected {expected_id} for query {query!r}, got {res['symbols']}"
            assert forbidden_ids.isdisjoint(ids)

        # 3. Priority ordering: exact ('Superuser') -> prefix ('SuperuserGuard') -> substring ('RequireSuperuserAuth')
        prio_res = server._handle_search_symbols("Superuser", project_uuid="cobaia-go")
        assert prio_res["success"] is True
        prio_ids = [s["id"] for s in prio_res["symbols"]]
        assert prio_ids.index(id_exact) < prio_ids.index(id_prefix) < prio_ids.index(id_req)

        # 4. Special characters do not break SQL or FTS5, and % / _ are escaped (not wildcards)
        for tricky in ("'", '"', "%", "_", ":", "*", "' OR 1=1 --", "::*", "Require%Auth"):
            safe_res = store.search_symbols(tricky, project_uuid=cobaia_uuid)
            assert isinstance(safe_res, list)
        assert store.search_symbols("%", project_uuid=cobaia_uuid) == []
        underscore_ids = [r["id"] for r in store.search_symbols("_", project_uuid=cobaia_uuid)]
        assert underscore_ids == [id_py_fn, id_rec_auth]

        # 5. Empty/whitespace query returns []
        assert store.search_symbols("", project_uuid=cobaia_uuid) == []
        assert store.search_symbols("   ", project_uuid=cobaia_uuid) == []

        # 6. Nonexistent folder_name returns explicit success=False error (not silent [])
        err_res = server._handle_search_symbols("RequireSuperuserAuth", project_uuid="projeto-inexistente-xyz")
        assert err_res["success"] is False
        assert "error" in err_res and "projeto-inexistente-xyz" in err_res["error"]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T6 — _handle_get_callers strictly filters to relation_type='calls'
# ---------------------------------------------------------------------------


def test_t6_handle_get_callers_strictly_calls_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    store, _, _, _, _, server = _make_isolated_env(
        tmp_path,
        monkeypatch,
        collection_name="t6_callers",
    )
    try:
        proj_uuid = str(uuid.uuid4())
        store.create_project(proj_uuid, "cobaia-go", primary_wing="geral", privacy_level="PUBLIC")

        target_id = store.create_node(
            proj_uuid, "pkg/auth.go::ValidateToken",
            node_type="FUNCTION", type_="function", status="ACTIVE",
            content="func ValidateToken() bool { return true }",
        )
        mod_contains_id = store.create_node(
            proj_uuid, "pkg/auth.go::<module>",
            node_type="MODULE", type_="module", status="ACTIVE",
            content="package auth",
        )
        mod_imports_id = store.create_node(
            proj_uuid, "pkg/router.go::<module>",
            node_type="MODULE", type_="module", status="ACTIVE",
            content="import auth",
        )
        caller1_id = store.create_node(
            proj_uuid, "pkg/handler.go::LoginHandler",
            node_type="FUNCTION", type_="function", status="ACTIVE",
            content="func LoginHandler() { ValidateToken() }",
        )
        caller2_id = store.create_node(
            proj_uuid, "pkg/middleware.go::AuthMiddleware",
            node_type="FUNCTION", type_="function", status="ACTIVE",
            content="func AuthMiddleware() { ValidateToken() }",
        )
        archived_caller_id = store.create_node(
            proj_uuid, "pkg/old.go::OldCaller",
            node_type="FUNCTION", type_="function", status="ARCHIVED",
            content="func OldCaller() { ValidateToken() }",
        )
        superseded_caller_id = store.create_node(
            proj_uuid, "pkg/v1.go::SupersededCaller",
            node_type="FUNCTION", type_="function", status="ACTIVE",
            content="func SupersededCaller() { ValidateToken() }",
            valid_to_commit="deadbeef",
        )

        store.create_edge(mod_contains_id, target_id, relation_type="contains")
        store.create_edge(mod_imports_id, target_id, relation_type="imports")
        store.create_edge(caller1_id, target_id, relation_type="calls")
        store.create_edge(caller2_id, target_id, relation_type="calls")
        store.create_edge(archived_caller_id, target_id, relation_type="calls")
        store.create_edge(superseded_caller_id, target_id, relation_type="calls")

        res = server._handle_get_callers(target_id)
        assert res["success"] is True
        assert res["symbol_id"] == target_id

        caller_ids = {c["id"] for c in res["callers"]}
        assert caller_ids == {caller1_id, caller2_id}
        assert all(c["relation_type"] == "calls" for c in res["callers"])
    finally:
        store.close()
