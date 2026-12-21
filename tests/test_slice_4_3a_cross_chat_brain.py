"""Slice 4.3-A — Cross-Chat Single Brain TDD tests (offline & deterministic).

Covers:
  1. Idempotent SQLite schema migration 3.9.0 -> 4.0.0 + safe legacy data conversion
     (preserving ('user', 'default') and ('user', 'global'), resolving core memory
     UNIQUE collisions by newest updated_at, and adding commit_log handoff columns).
  2. Real 'project' scope isolation keyed by project_uuid + rename survival.
  3. Symmetry of concierge_set_memory / concierge_get_memory with scope_type='project'
     and fail-closed validation for unregistered projects.
  4. Qdrant episodic_memory payload validation accepting scope_type='project'.
  5. Zero-cost bi-temporal supersession (supersedes_fact_id with cross-scope guard)
     and revocation via concierge_feedback(..., revoke=True).
  6. Cross-chat hand-off in concierge_commit (source_client, decisions, discarded,
     next_steps) including conceptual/non-code projects while preserving
     CommitValidationError for code projects without hand-off or pointers.
  7. concierge_wakeup() global-only mode with active_projects and strict
     PUBLIC-only privacy filtering on focus_query.
  8. concierge_wakeup(project_uuid=..., include_global=..., focus_query=...,
     token_budget=...) with deterministic pruning and exact 31-tool invariant.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Optional

import pytest

import core.mcp_governor as gov_mod
import interface.mcp_server as mcp_mod
from core.config import ConciergeConfig
from core.mcp_governor import MCPToolGovernor
from core.middleware import GrafoConcierge
from core.vector_backend import QdrantVectorStore
from ingestion.orchestrator import IngestionManager
from interface.mcp_server import GrafoConciergeServer
from storage.base_backend import EmbeddingTier
from storage.schema import SchemaManager
from storage.store import CommitValidationError, SqliteStore


# ---------------------------------------------------------------------------
# Offline stubs (zero network, zero ML model downloads)
# ---------------------------------------------------------------------------


class _StubEmbedder:
    """Returns None so HybridSearchEngine runs deterministic FTS5 search."""

    def __init__(self, dims: int = 8) -> None:
        self.tier = EmbeddingTier.FLASH
        self.dimensions = dims

    def embed(self, text: str) -> Optional[list[float]]:
        return None

    def embed_batch(self, texts: list[str]) -> list[Optional[list[float]]]:
        return [None for _ in texts]


class _StubVectorStore:
    def __init__(self) -> None:
        self._available = True
        self._stored: dict[str, dict[str, Any]] = {}

    def health_check(self) -> bool:
        return True

    def get_all_stored_node_ids(self) -> set[int]:
        return set()

    def store_embedding(self, doc_id: str, embedding: list[float], metadata: dict) -> None:
        self._stored[doc_id] = {"doc_id": doc_id, "embedding": embedding, "metadata": metadata}

    def store_embeddings_batch(self, items: list[dict[str, Any]]) -> int:
        return 0

    def search(
        self,
        query_embedding: list[float],
        project_uuids: list[str],
        top_k: int = 10,
        filters: Optional[dict] = None,
    ) -> list[Any]:
        return []

    def delete(self, doc_id: str) -> None:
        self._stored.pop(doc_id, None)

    def delete_batch(self, doc_ids: list[str]) -> int:
        return 0

    def verify_sync(self, sqlite_node_ids: set[int], project_uuid: Optional[str] = None) -> list[str]:
        return []

    def count(self, project_uuid: Optional[str] = None) -> int:
        return len(self._stored)

    def update_metadata(self, doc_id: str, metadata: dict) -> None:
        pass


def _make_isolated_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    db_name: str,
) -> tuple[GrafoConciergeServer, GrafoConcierge, SqliteStore]:
    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "true")
    monkeypatch.setattr(mcp_mod, "db_manager", None)
    monkeypatch.setattr(mcp_mod, "checkpointer", None)
    monkeypatch.setattr(mcp_mod, "graph_rag", None)
    monkeypatch.setattr(mcp_mod, "_gc", None)
    monkeypatch.setattr(mcp_mod, "governor", None)
    monkeypatch.setattr(gov_mod, "_shared_governor", MCPToolGovernor(default_state="EXECUTION"))

    store = SqliteStore(str(tmp_path / db_name))
    vec = _StubVectorStore()
    emb = _StubEmbedder()
    ingestion = IngestionManager(store, vec, emb)
    gc = GrafoConcierge(
        sqlite_store=store,
        vector_store=vec,  # type: ignore[arg-type]
        embedding_manager=emb,  # type: ignore[arg-type]
        ingestion_manager=ingestion,  # type: ignore[arg-type]
        config=ConciergeConfig(),
        llm_adapter=None,
    )
    server = GrafoConciergeServer(concierge=gc, janitor=None)
    return server, gc, store


LEGACY_390_DDL = """
CREATE TABLE projects (
    uuid          TEXT PRIMARY KEY,
    folder_name   TEXT NOT NULL,
    primary_wing  TEXT NOT NULL DEFAULT 'geral',
    privacy_level TEXT NOT NULL DEFAULT 'PUBLIC'
        CHECK(privacy_level IN ('PUBLIC', 'INTERNAL', 'RESTRICTED')),
    summary       TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE nodes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    project_uuid  TEXT NOT NULL REFERENCES projects(uuid) ON DELETE CASCADE,
    label         TEXT NOT NULL,
    summary       TEXT,
    content       TEXT,
    node_type     TEXT NOT NULL DEFAULT 'FACT'
        CHECK(node_type IN ('FACT', 'SKILL', 'INSIGHT', 'TRAJECTORY', 'PATCH', 'CLASS', 'FUNCTION', 'METHOD', 'MODULE')),
    type          TEXT NOT NULL DEFAULT 'file',
    tags          TEXT,
    file_hash     TEXT,
    last_accessed TEXT,
    last_commit_at TEXT,
    status        TEXT NOT NULL DEFAULT 'ACTIVE'
        CHECK(status IN ('ACTIVE', 'STALE', 'ARCHIVED')),
    valid_from_commit TEXT NULL,
    valid_to_commit   TEXT NULL
);

CREATE TABLE edges (
    source_id     INTEGER NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    target_id     INTEGER NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    relation_type TEXT NOT NULL DEFAULT 'depends_on',
    weight        REAL NOT NULL DEFAULT 1.0,
    valid_from_commit TEXT NULL,
    valid_to_commit   TEXT NULL,
    confidence_tag    TEXT NOT NULL DEFAULT 'EXTRACTED'
        CHECK(confidence_tag IN ('EXTRACTED', 'INFERRED', 'AMBIGUOUS')),
    PRIMARY KEY (source_id, target_id, relation_type)
);

CREATE TABLE reference_wings (
    project_uuid  TEXT NOT NULL REFERENCES projects(uuid) ON DELETE CASCADE,
    wing_name     TEXT NOT NULL,
    PRIMARY KEY (project_uuid, wing_name)
);

CREATE TABLE trajectories (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    project_uuid       TEXT NOT NULL REFERENCES projects(uuid) ON DELETE CASCADE,
    prompt_origem      TEXT NOT NULL,
    tentativa_execucao TEXT NOT NULL,
    erro_encontrado    TEXT,
    solucao_aplicada   TEXT,
    status             TEXT NOT NULL DEFAULT 'ACTIVE'
        CHECK(status IN ('ACTIVE', 'STALE', 'ARCHIVED')),
    created_at         TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE commit_log (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    project_uuid      TEXT NOT NULL REFERENCES projects(uuid) ON DELETE CASCADE,
    phase             TEXT NOT NULL,
    technical_changes TEXT NOT NULL,
    updated_pointers  TEXT NOT NULL,
    revisor_approved  INTEGER NOT NULL DEFAULT 0,
    partial_audit     INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE user_core_memory (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_type    TEXT NOT NULL CHECK(scope_type IN ('user', 'session', 'agent', 'org')),
    scope_id      TEXT NOT NULL,
    block_label   TEXT NOT NULL,
    content       TEXT,
    updated_at    TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(scope_type, scope_id, block_label)
);

CREATE TABLE semantic_facts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_type     TEXT NOT NULL CHECK(scope_type IN ('user', 'session', 'agent', 'org')),
    scope_id       TEXT NOT NULL,
    fact_statement TEXT NOT NULL,
    t_valid        TEXT NOT NULL DEFAULT (datetime('now')),
    t_invalid      TEXT NULL,
    utility_alpha  REAL NOT NULL DEFAULT 1.0,
    utility_beta   REAL NOT NULL DEFAULT 1.0,
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE agent_checkpoints (
    agent_id      TEXT NOT NULL,
    session_id    TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    state_blob    TEXT NOT NULL,
    owner_hash    TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (agent_id, session_id, checkpoint_id)
);

CREATE UNIQUE INDEX uq_core_memory_scope_label
    ON user_core_memory(scope_type, scope_id, block_label);
CREATE INDEX idx_user_core_memory_scope ON user_core_memory(scope_type, scope_id);
CREATE INDEX idx_semantic_facts_scope ON semantic_facts(scope_type, scope_id);
CREATE INDEX idx_semantic_facts_temporal ON semantic_facts(t_valid, t_invalid);
PRAGMA user_version = 309000;
"""


# ---------------------------------------------------------------------------
# Test 1: Schema Migration 3.9.0 -> 4.0.0 + Idempotency + Legacy Data
# ---------------------------------------------------------------------------


def test_1_schema_migration_390_to_400_idempotent_and_safe_legacy_data(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_390.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(LEGACY_390_DDL)

        conn.execute(
            "INSERT INTO projects (uuid, folder_name, primary_wing) VALUES (?, ?, ?)",
            ("proj-uuid-1", "meu-proj", "core"),
        )
        # Seed semantic_facts (global + legacy project by folder_name & by uuid)
        conn.executemany(
            "INSERT INTO semantic_facts (scope_type, scope_id, fact_statement) VALUES (?, ?, ?)",
            [
                ("user", "default", "Global pref"),
                ("user", "global", "Global note"),
                ("user", "meu-proj", "Legacy proj fact by folder"),
                ("user", "proj-uuid-1", "Legacy proj fact by uuid"),
            ],
        )
        # Seed user_core_memory with intentional UNIQUE collision on 'arch'
        conn.executemany(
            """INSERT INTO user_core_memory (scope_type, scope_id, block_label, content, updated_at)
               VALUES (?, ?, ?, ?, ?)""",
            [
                ("user", "default", "persona", "Global persona", "2026-01-01 00:00:00"),
                ("user", "meu-proj", "arch", "Old arch", "2026-01-01 00:00:00"),
                ("user", "proj-uuid-1", "arch", "Newer arch", "2026-06-01 00:00:00"),
                ("user", "meu-proj", "stack", "Python 3.13", "2026-02-01 00:00:00"),
            ],
        )
        # Seed legacy commit_log row
        conn.execute(
            """INSERT INTO commit_log (project_uuid, phase, technical_changes, updated_pointers)
               VALUES (?, ?, ?, ?)""",
            ("proj-uuid-1", "build", "Legacy commit", '["a.py"]'),
        )
        conn.commit()

        # Run migration twice to prove idempotency
        mgr = SchemaManager(conn)
        mgr.apply_full_schema()
        mgr.apply_full_schema()

        assert SchemaManager.SCHEMA_VERSION == "4.0.0"
        assert mgr.get_schema_version() == "4.0.0"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 400000

        # Global rows MUST remain untouched under 'user'
        facts = [
            (r["scope_type"], r["scope_id"], r["fact_statement"])
            for r in conn.execute(
                "SELECT scope_type, scope_id, fact_statement FROM semantic_facts ORDER BY id ASC"
            ).fetchall()
        ]
        assert facts == [
            ("user", "default", "Global pref"),
            ("user", "global", "Global note"),
            ("project", "proj-uuid-1", "Legacy proj fact by folder"),
            ("project", "proj-uuid-1", "Legacy proj fact by uuid"),
        ]

        # user_core_memory collision resolved preserving newest updated_at
        mems = {
            (r["scope_type"], r["scope_id"], r["block_label"]): (r["content"], r["updated_at"])
            for r in conn.execute(
                "SELECT scope_type, scope_id, block_label, content, updated_at FROM user_core_memory"
            ).fetchall()
        }
        assert mems == {
            ("user", "default", "persona"): ("Global persona", "2026-01-01 00:00:00"),
            ("project", "proj-uuid-1", "arch"): ("Newer arch", "2026-06-01 00:00:00"),
            ("project", "proj-uuid-1", "stack"): ("Python 3.13", "2026-02-01 00:00:00"),
        }

        # commit_log extended with source_client & handoff_json and row preserved
        commit_cols = {row[1] for row in conn.execute("PRAGMA table_info(commit_log)").fetchall()}
        assert "source_client" in commit_cols
        assert "handoff_json" in commit_cols
        commit_rows = conn.execute("SELECT phase, technical_changes, source_client, handoff_json FROM commit_log").fetchall()
        assert len(commit_rows) == 1
        assert commit_rows[0]["technical_changes"] == "Legacy commit"
        assert commit_rows[0]["source_client"] is None
        assert commit_rows[0]["handoff_json"] is None

        # Direct SQL INSERT with scope_type='project' now succeeds on both tables
        conn.execute(
            "INSERT INTO semantic_facts (scope_type, scope_id, fact_statement) VALUES ('project', 'proj-uuid-1', 'Direct SQL ok')"
        )
        conn.execute(
            "INSERT INTO user_core_memory (scope_type, scope_id, block_label, content) VALUES ('project', 'proj-uuid-1', 'rules', 'strict')"
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Test 2: Real 'project' Scope Isolation & Rename Survival
# ---------------------------------------------------------------------------


def test_2_project_scope_isolation_and_rename_survival(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, gc, store = _make_isolated_server(tmp_path, monkeypatch, db_name="t2_rename.db")
    try:
        proj_uuid = gc.register_project("orig-name", wing="dev")

        # Global personal/operational memory
        assert server._handle_store_fact("user", "default", "Global user fact")["success"] is True
        assert server._handle_set_memory("user", "default", "tone", "concise")["success"] is True

        # Project memory written via folder_name
        fact_res = server._handle_store_fact("project", "orig-name", "Project uses SQLite WAL")
        assert fact_res["success"] is True
        assert fact_res["effective_scope_type"] == "project"
        assert fact_res["effective_scope_id"] == proj_uuid
        assert "scope_alias_note" not in fact_res

        mem_res = server._handle_set_memory("project", "orig-name", "arch", "hexagonal")
        assert mem_res["success"] is True
        assert mem_res["effective_scope_type"] == "project"
        assert mem_res["effective_scope_id"] == proj_uuid

        # Rename folder_name
        gc.update_project(proj_uuid, folder_name="renamed-proj")

        for identifier in (proj_uuid, "renamed-proj"):
            wake = server._handle_wakeup(identifier)
            assert wake["success"] is True
            proj_facts = {f["fact_statement"] for f in wake["semantic_facts"]}
            proj_mems = {m["block_label"]: m["content"] for m in wake["core_memory"]}
            global_facts = {f["fact_statement"] for f in wake["global_memory"]["semantic_facts"]}
            global_mems = {m["block_label"]: m["content"] for m in wake["global_memory"]["core_memory"]}

            assert proj_facts == {"Project uses SQLite WAL"}
            assert proj_mems == {"arch": "hexagonal"}
            assert global_facts == {"Global user fact"}
            assert global_mems == {"tone": "concise"}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Test 3: Core Memory Project Scope Symmetry & Fail-Closed Validation
# ---------------------------------------------------------------------------


def test_3_core_memory_project_scope_symmetry_and_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, gc, store = _make_isolated_server(tmp_path, monkeypatch, db_name="t3_symmetry.db")
    try:
        proj_uuid = gc.register_project("sym-proj")

        # Write via folder_name, read via UUID
        set_a = server._handle_set_memory("project", "sym-proj", "k1", "v1")
        assert set_a["success"] is True
        get_a = server._handle_get_memory("project", proj_uuid, "k1")
        assert get_a["success"] is True
        assert get_a["effective_scope_type"] == "project"
        assert get_a["effective_scope_id"] == proj_uuid
        assert [b["content"] for b in get_a["blocks"]] == ["v1"]

        # Write via UUID, read via folder_name
        set_b = server._handle_set_memory("project", proj_uuid, "k2", "v2")
        assert set_b["success"] is True
        get_b = server._handle_get_memory("project", "sym-proj", None)
        assert get_b["success"] is True
        assert {b["block_label"]: b["content"] for b in get_b["blocks"]} == {"k1": "v1", "k2": "v2"}

        # Fail-closed on unregistered project (direct & MCP)
        with pytest.raises(ValueError, match="not found"):
            gc.store_fact("project", "ghost-proj", "should fail")
        with pytest.raises(ValueError, match="not found"):
            gc.list_facts("project", "ghost-proj")
        with pytest.raises(ValueError, match="not found"):
            gc.set_core_memory("project", "ghost-proj", "k", "v")
        with pytest.raises(ValueError, match="not found"):
            gc.get_core_memory_blocks("project", "ghost-proj")

        for res in (
            server._handle_store_fact("project", "ghost-proj", "nope"),
            server._handle_list_facts("project", "ghost-proj"),
            server._handle_set_memory("project", "ghost-proj", "k", "v"),
            server._handle_get_memory("project", "ghost-proj", None),
        ):
            assert res["success"] is False

        # Confirm nothing leaked into ('user', 'ghost-proj')
        assert gc.list_facts("user", "ghost-proj") == []
        assert gc.get_core_memory_blocks("user", "ghost-proj") == []
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Test 4: Qdrant episodic_memory Accepts scope_type='project'
# ---------------------------------------------------------------------------


def test_4_qdrant_episodic_memory_accepts_project_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "true")
    qstore = QdrantVectorStore(collection_name="episodic_memory")

    valid_payload = {
        "scope_type": "project",
        "scope_id": "proj-uuid-123",
        "timestamp": "2026-12-21T00:00:00Z",
        "utility_alpha": 1.0,
        "utility_beta": 1.0,
    }
    qstore._validate_payload(valid_payload, target_collection="episodic_memory")

    invalid_payload = dict(valid_payload, scope_type="invalid_scope")
    with pytest.raises(ValueError, match="Invalid scope_type"):
        qstore._validate_payload(invalid_payload, target_collection="episodic_memory")


# ---------------------------------------------------------------------------
# Test 5: Bi-Temporal Supersession & Revocation ($0, no new tools)
# ---------------------------------------------------------------------------


def test_5_bitemporal_supersession_and_revocation_zero_cost(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, gc, store = _make_isolated_server(tmp_path, monkeypatch, db_name="t5_bitemporal.db")
    try:
        proj_a = gc.register_project("proj-alpha")
        proj_b = gc.register_project("proj-beta")

        f1_res = server._handle_store_fact("project", proj_a, "Uses v1 API")
        f2_res = server._handle_store_fact("project", proj_b, "Beta secret fact")
        f1_id = f1_res["fact_id"]
        f2_id = f2_res["fact_id"]

        # Cross-scope supersession MUST fail closed without mutating either scope
        cross_res = server._handle_store_fact(
            "project",
            proj_a,
            "Hacked override",
            supersedes_fact_id=f2_id,
        )
        assert cross_res["success"] is False
        assert {f["id"] for f in server._handle_list_facts("project", proj_b)["facts"]} == {f2_id}
        assert {f["id"] for f in server._handle_list_facts("project", proj_a)["facts"]} == {f1_id}

        # Valid same-scope atomic supersession
        sup_res = server._handle_store_fact(
            "project",
            proj_a,
            "Uses v2 API",
            supersedes_fact_id=f1_id,
        )
        assert sup_res["success"] is True
        assert sup_res["superseded_fact_id"] == f1_id
        f3_id = sup_res["fact_id"]
        assert f3_id != f1_id

        # F1 is invalidated in SQLite; only F3 is active
        assert [f["id"] for f in server._handle_list_facts("project", proj_a)["facts"]] == [f3_id]
        assert [f["id"] for f in server._handle_wakeup(proj_a)["semantic_facts"]] == [f3_id]
        with store._conn_mgr.read() as conn:
            row_f1 = conn.execute("SELECT t_invalid FROM semantic_facts WHERE id = ?", (f1_id,)).fetchone()
        assert row_f1["t_invalid"] is not None

        # Superseding an already invalidated fact MUST fail
        re_sup = server._handle_store_fact("project", proj_a, "Again", supersedes_fact_id=f1_id)
        assert re_sup["success"] is False

        # Revocation via concierge_feedback(..., revoke=True)
        rev_res = server._handle_feedback(f3_id, False, revoke=True)
        assert rev_res["success"] is True
        assert rev_res["revoked"] is True

        assert server._handle_list_facts("project", proj_a)["facts"] == []
        assert server._handle_wakeup(proj_a)["semantic_facts"] == []
        with store._conn_mgr.read() as conn:
            row_f3 = conn.execute(
                "SELECT t_invalid, utility_beta FROM semantic_facts WHERE id = ?", (f3_id,)
            ).fetchone()
        assert row_f3["t_invalid"] is not None
        assert row_f3["utility_beta"] == 2.0

        # Double revoke or non-existent fact fails cleanly
        assert server._handle_feedback(f3_id, False, revoke=True)["success"] is False
        assert server._handle_feedback(999999, False, revoke=True)["success"] is False

        # Retrocompatible 2-arg feedback on active F2
        fb_ok = server._handle_feedback(f2_id, True)
        assert fb_ok["success"] is True
        assert fb_ok["revoked"] is False
        with store._conn_mgr.read() as conn:
            row_f2 = conn.execute(
                "SELECT t_invalid, utility_alpha FROM semantic_facts WHERE id = ?", (f2_id,)
            ).fetchone()
        assert row_f2["t_invalid"] is None
        assert row_f2["utility_alpha"] == 2.0
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Test 6: Cross-Chat Hand-Off in concierge_commit (incl. Non-Code Projects)
# ---------------------------------------------------------------------------


def test_6_cross_chat_handoff_in_commit_including_non_code_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, gc, store = _make_isolated_server(tmp_path, monkeypatch, db_name="t6_handoff.db")
    try:
        strategy_uuid = gc.register_project("strategy-proj", wing="planning")

        # Non-code project with updated_pointers=[] and structured handoff
        commit_res = server._handle_commit(
            project_uuid="strategy-proj",
            phase="planning",
            technical_changes="Defined Q3 roadmap",
            updated_pointers=[],
            source_client="claude-desktop",
            decisions=["Adopt GraphRAG"],
            discarded=["Legacy cron"],
            next_steps=["Draft RFC"],
        )
        assert commit_res["success"] is True

        # Omitting updated_pointers (None -> []) also works for non-code project
        commit_res2 = server._handle_commit(
            project_uuid="strategy-proj",
            phase="review",
            technical_changes="Reviewed milestone scope",
        )
        assert commit_res2["success"] is True

        commits = store.get_recent_commits(strategy_uuid, limit=5)
        assert len(commits) == 2
        handoff_commit = next(c for c in commits if c["source_client"] == "claude-desktop")
        assert handoff_commit["handoff"] == {
            "decisions": ["Adopt GraphRAG"],
            "discarded": ["Legacy cron"],
            "next_steps": ["Draft RFC"],
        }

        wake = server._handle_wakeup("strategy-proj")
        assert wake["success"] is True
        assert wake["ast_skeleton"]["modules_count"] == 0
        wake_handoff = next(c for c in wake["recent_commits"] if c["source_client"] == "claude-desktop")
        assert wake_handoff["handoff"]["decisions"] == ["Adopt GraphRAG"]

        # Retrocompatible CommitValidationError preserved for code project without handoff or pointers
        code_uuid = gc.register_project("code-proj", wing="dev")
        store.create_node(code_uuid, "app.py::<module>", node_type="MODULE", type_="module", content="x = 1\n")
        with pytest.raises(CommitValidationError, match="updated_pointers"):
            store.create_commit(code_uuid, "build", "Changed code", [])
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Test 7: Global-Only Wake-Up & Strict Privacy Isolation
# ---------------------------------------------------------------------------


def test_7_wakeup_global_mode_and_privacy_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, gc, store = _make_isolated_server(tmp_path, monkeypatch, db_name="t7_global_wake.db")
    try:
        gc.store_fact("user", "default", "Prefers concise Brazilian Portuguese")
        gc.set_core_memory("user", "default", "style", "direct")

        pub_uuid = gc.register_project("pub-proj", wing="open", privacy_level="PUBLIC", summary="Public docs")
        int_uuid = gc.register_project("int-proj", wing="corp", privacy_level="INTERNAL", summary="Internal corp")
        res_uuid = gc.register_project("res-proj", wing="vault", privacy_level="RESTRICTED", summary="Secret vault")

        store.create_node(
            pub_uuid, "pub.py", summary="ZEBRA public marker",
            node_type="FACT", content="ZEBRA_PUBLIC_TOKEN in public repo",
        )
        store.create_node(
            int_uuid, "int.py", summary="ZEBRA internal marker",
            node_type="FACT", content="ZEBRA_INTERNAL_SECRET in internal repo",
        )
        store.create_node(
            res_uuid, "res.py", summary="ZEBRA restricted marker",
            node_type="FACT", content="ZEBRA_RESTRICTED_SECRET in restricted repo",
        )

        wake = server._handle_wakeup(project_uuid=None, focus_query="ZEBRA")
        assert wake["success"] is True
        assert wake["mode"] == "global"
        assert {f["fact_statement"] for f in wake["global_memory"]["semantic_facts"]} == {
            "Prefers concise Brazilian Portuguese"
        }
        assert {m["block_label"]: m["content"] for m in wake["global_memory"]["core_memory"]} == {
            "style": "direct"
        }

        proj_names = {p["folder_name"] for p in wake["active_projects"]}
        assert proj_names == {"pub-proj", "int-proj", "res-proj"}
        for p in wake["active_projects"]:
            for key in ("uuid", "folder_name", "primary_wing", "privacy_level", "summary", "last_commit_at"):
                assert key in p

        match_uuids = {m["project_uuid"] for m in wake["focused_matches"]}
        assert match_uuids == {pub_uuid}

        # Direct targeted queries for INTERNAL/RESTRICTED tokens must leak ZERO results
        assert server._handle_wakeup(focus_query="ZEBRA_INTERNAL_SECRET")["focused_matches"] == []
        assert server._handle_wakeup(focus_query="ZEBRA_RESTRICTED_SECRET")["focused_matches"] == []

        assert set(wake["budget"].keys()) == {"token_budget", "estimated_tokens", "truncated_sections"}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Test 8: Project Mode Enrichments, Token Budget Pruning & 31-Tool Invariant
# ---------------------------------------------------------------------------


def test_8_wakeup_project_mode_budget_pruning_and_31_tools_invariant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, gc, store = _make_isolated_server(tmp_path, monkeypatch, db_name="t8_proj_budget.db")
    try:
        gc.store_fact("user", "default", "Global rule")
        gc.set_core_memory("user", "default", "lang", "pt-BR")

        proj_uuid = gc.register_project("rich-proj", wing="backend", summary="Rich backend service")
        gc.store_fact("project", proj_uuid, "Uses FastMCP stdio transport")
        gc.set_core_memory("project", proj_uuid, "constraints", "No breaking changes")

        mod_id = store.create_node(
            proj_uuid,
            "src/app.py::<module>",
            summary="Main entrypoint module for rich backend",
            node_type="MODULE",
            type_="module",
            content="def main(): pass\n" * 20,
        )
        # Create 12 functions so several summarized nodes sit outside top 8 ast_skeleton
        for i in range(12):
            nid = store.create_node(
                proj_uuid,
                f"src/app.py::fn_{i}",
                summary=f"Helper function number {i} handles special_query_token_{i}",
                node_type="FUNCTION",
                type_="function",
                content=f"def fn_{i}():\n    return '{'x' * 300}'\n",
            )
            if i < 2:
                store.create_edge(mod_id, nid, relation_type="contains")

        for k in range(3):
            server._handle_commit(
                project_uuid=proj_uuid,
                phase=f"phase-{k}",
                technical_changes=f"Implemented milestone {k} " + ("detail " * 20),
                updated_pointers=[f"src/file_{k}.py"],
                source_client="cursor",
                decisions=[f"Decision {k}"],
                next_steps=[f"Next step {k}"],
            )

        # Standard project wakeup (generous budget so all sections appear unpruned)
        wake = server._handle_wakeup(
            project_uuid=proj_uuid,
            include_global=True,
            focus_query="special_query_token_11",
            token_budget=2500,
        )
        assert wake["success"] is True
        assert wake["mode"] == "project"
        for legacy_key in (
            "project",
            "resume",
            "reference_wings",
            "recent_commits",
            "stats",
            "semantic_facts",
            "core_memory",
            "ast_skeleton",
        ):
            assert legacy_key in wake
        for new_key in ("global_memory", "summarized_nodes", "focused_matches", "budget"):
            assert new_key in wake

        assert wake["summarized_nodes"]
        assert all("content" not in n for n in wake["summarized_nodes"])
        assert any(n["node_type"] == "MODULE" for n in wake["summarized_nodes"])
        assert any("fn_11" in n["label"] for n in wake["summarized_nodes"])
        assert wake["global_memory"]["semantic_facts"]
        assert wake["global_memory"]["core_memory"]

        # include_global=False suppresses global_memory
        wake_no_global = server._handle_wakeup(project_uuid=proj_uuid, include_global=False)
        assert wake_no_global["global_memory"] == {"core_memory": [], "semantic_facts": []}

        # Clamping checks
        assert server._handle_wakeup(project_uuid=proj_uuid, token_budget=50)["budget"]["token_budget"] == 200
        assert server._handle_wakeup(project_uuid=proj_uuid, token_budget=99999)["budget"]["token_budget"] == 8000

        # Tight token budget triggers deterministic priority-ordered pruning
        tight = server._handle_wakeup(
            project_uuid=proj_uuid,
            include_global=True,
            focus_query="special_query_token_11",
            token_budget=600,
        )
        assert tight["budget"]["token_budget"] == 600
        assert tight["budget"]["estimated_tokens"] <= 600
        truncated = tight["budget"]["truncated_sections"]
        assert "focused_matches" in truncated
        assert "summarized_nodes" in truncated
        assert "ast_skeleton" in truncated
        # Higher-priority sections remain preserved
        assert tight["resume"] == "Rich backend service"
        assert tight["semantic_facts"]
        assert tight["core_memory"]

        # Exact 31-tool invariant (18 READ_ONLY / 11 LOCAL_MUTATION / 2 DANGEROUS)
        registered = set(server.mcp._tool_manager._tools.keys())
        gov_cls = server.governor.TOOL_CLASSIFICATION
        assert len(registered) == 31
        assert set(gov_cls.keys()) == registered
        assert sum(1 for c in gov_cls.values() if c == "READ_ONLY") == 18
        assert sum(1 for c in gov_cls.values() if c == "LOCAL_MUTATION") == 11
        assert sum(1 for c in gov_cls.values() if c == "DANGEROUS") == 2
    finally:
        store.close()
