"""
storage/schema.py - Grafo Concierge v3.8.0 (Absolute Solidity)

SQL Schema Definitions, CHECK constraints and FTS5 Triggers.

Responsibilities:
    - SQL constants for creation of the 6 tables of Schema v3.8:
        projects, nodes, edges, reference_wings, trajectories, commit_log.
    - CHECK constraints inline for validation at database level:
        node_type IN ('FACT','SKILL','INSIGHT','TRAJECTORY','PATCH')
        privacy_level IN ('PUBLIC','INTERNAL','RESTRICTED')
        status IN ('ACTIVE','STALE','ARCHIVED')
    - Performance indexes (10 indexes).
    - FTS5 virtual table (nodes_fts) with content sync.
    - FTS5 synchronization triggers (INSERT, DELETE, UPDATE).
    - SchemaManager: class that applies the schema idempotently
      and offers verification and migration utilities.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from typing import Any, Optional

logger = logging.getLogger("grafo-concierge.schema")


# ---------------------------------------------------------------------------
# Validation enums (mirror of SQL CHECK constraints)
# ---------------------------------------------------------------------------

VALID_NODE_TYPES: frozenset[str] = frozenset({
    "FACT", "SKILL", "INSIGHT", "TRAJECTORY", "PATCH",
    "CLASS", "FUNCTION", "METHOD", "MODULE"
})

VALID_PRIVACY_LEVELS: frozenset[str] = frozenset({
    "PUBLIC", "INTERNAL", "RESTRICTED"
})

VALID_STATUSES: frozenset[str] = frozenset({
    "ACTIVE", "STALE", "ARCHIVED"
})

VALID_SCOPE_TYPES: frozenset[str] = frozenset({
    "project", "user", "session", "agent", "org"
})

DEFAULT_GLOBAL_SCOPE_TYPE: str = "user"
DEFAULT_GLOBAL_SCOPE_ID: str = "default"


# ---------------------------------------------------------------------------
# SQL Constants — Tables v3.8.0 with CHECK constraints
# ---------------------------------------------------------------------------

TABLES_SQL: str = """
CREATE TABLE IF NOT EXISTS projects (
    uuid          TEXT PRIMARY KEY,
    folder_name   TEXT NOT NULL,
    primary_wing  TEXT NOT NULL DEFAULT 'geral',
    privacy_level TEXT NOT NULL DEFAULT 'PUBLIC' 
        CHECK(privacy_level IN ('PUBLIC', 'INTERNAL', 'RESTRICTED')),
    summary       TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS nodes (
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

CREATE TABLE IF NOT EXISTS edges (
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

CREATE TABLE IF NOT EXISTS reference_wings (
    project_uuid  TEXT NOT NULL REFERENCES projects(uuid) ON DELETE CASCADE,
    wing_name     TEXT NOT NULL,
    PRIMARY KEY (project_uuid, wing_name)
);

CREATE TABLE IF NOT EXISTS trajectories (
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

CREATE TABLE IF NOT EXISTS commit_log (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    project_uuid      TEXT NOT NULL REFERENCES projects(uuid) ON DELETE CASCADE,
    phase             TEXT NOT NULL,
    technical_changes TEXT NOT NULL,
    updated_pointers  TEXT NOT NULL,
    revisor_approved  INTEGER NOT NULL DEFAULT 0,
    partial_audit     INTEGER NOT NULL DEFAULT 0,
    source_client     TEXT NULL,
    handoff_json      TEXT NULL,
    created_at        TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS user_core_memory (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_type    TEXT NOT NULL CHECK(scope_type IN ('project', 'user', 'session', 'agent', 'org')),
    scope_id      TEXT NOT NULL,
    block_label   TEXT NOT NULL,
    content       TEXT,
    updated_at    TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(scope_type, scope_id, block_label)
);

CREATE TABLE IF NOT EXISTS semantic_facts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_type     TEXT NOT NULL CHECK(scope_type IN ('project', 'user', 'session', 'agent', 'org')),
    scope_id       TEXT NOT NULL,
    fact_statement TEXT NOT NULL,
    t_valid        TEXT NOT NULL DEFAULT (datetime('now')),
    t_invalid      TEXT NULL,
    utility_alpha  REAL NOT NULL DEFAULT 1.0,
    utility_beta   REAL NOT NULL DEFAULT 1.0,
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS agent_checkpoints (
    agent_id      TEXT NOT NULL,
    session_id    TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    state_blob    TEXT NOT NULL,
    owner_hash    TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (agent_id, session_id, checkpoint_id)
);
"""

INDEXES_SQL: str = """
CREATE INDEX IF NOT EXISTS idx_nodes_project ON nodes(project_uuid);
CREATE INDEX IF NOT EXISTS idx_nodes_type ON nodes(node_type);
CREATE INDEX IF NOT EXISTS idx_nodes_status ON nodes(status);
CREATE INDEX IF NOT EXISTS idx_edges_source ON edges(source_id);
CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(target_id);
CREATE INDEX IF NOT EXISTS idx_edges_relation ON edges(relation_type);
CREATE INDEX IF NOT EXISTS idx_refwings_project ON reference_wings(project_uuid);
CREATE INDEX IF NOT EXISTS idx_trajectories_project ON trajectories(project_uuid);
CREATE INDEX IF NOT EXISTS idx_trajectories_status ON trajectories(status);
CREATE INDEX IF NOT EXISTS idx_commitlog_project ON commit_log(project_uuid);
CREATE INDEX IF NOT EXISTS idx_commitlog_date ON commit_log(created_at);
CREATE INDEX IF NOT EXISTS idx_user_core_memory_scope ON user_core_memory(scope_type, scope_id);
CREATE INDEX IF NOT EXISTS idx_semantic_facts_scope ON semantic_facts(scope_type, scope_id);
CREATE INDEX IF NOT EXISTS idx_semantic_facts_temporal ON semantic_facts(t_valid, t_invalid);
CREATE INDEX IF NOT EXISTS idx_agent_checkpoints_lookup ON agent_checkpoints(agent_id, session_id, created_at);
"""

FTS5_TABLE_SQL: str = """
CREATE VIRTUAL TABLE IF NOT EXISTS nodes_fts USING fts5(
    label, tags, summary, content, content='nodes', content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);
"""

TRIGGER_AI_SQL: str = """
CREATE TRIGGER IF NOT EXISTS nodes_ai AFTER INSERT ON nodes BEGIN
  INSERT INTO nodes_fts(rowid, label, tags, summary, content)
  VALUES (new.id, new.label, new.tags, new.summary, new.content);
END;
"""

TRIGGER_AD_SQL: str = """
CREATE TRIGGER IF NOT EXISTS nodes_ad AFTER DELETE ON nodes BEGIN
  INSERT INTO nodes_fts(nodes_fts, rowid, label, tags, summary, content)
  VALUES('delete', old.id, old.label, old.tags, old.summary, old.content);
END;
"""

TRIGGER_AU_SQL: str = """
CREATE TRIGGER IF NOT EXISTS nodes_au AFTER UPDATE ON nodes BEGIN
  INSERT INTO nodes_fts(nodes_fts, rowid, label, tags, summary, content)
  VALUES('delete', old.id, old.label, old.tags, old.summary, old.content);
  INSERT INTO nodes_fts(rowid, label, tags, summary, content)
  VALUES (new.id, new.label, new.tags, new.summary, new.content);
END;
"""

FTS5_TRIGGER_STATEMENTS: tuple[str, ...] = (
    TRIGGER_AI_SQL,
    TRIGGER_AD_SQL,
    TRIGGER_AU_SQL,
)

FTS5_TRIGGERS_SQL: str = "\n".join(FTS5_TRIGGER_STATEMENTS)


# ---------------------------------------------------------------------------
# SchemaManager — application and verification of schema
# ---------------------------------------------------------------------------

class SchemaManager:
    """Applies and verifies Schema v3.8 idempotently.

    Responsibilities:
        - Creation of tables (IF NOT EXISTS).
        - Application of CHECK constraints at SQL level.
        - Creation of indexes.
        - Creation of the virtual table FTS5 and its triggers.
        - Verification of the schema version.
        - Rebuild of the FTS5 index for large loads.

    Args:
        conn: Configured SQLite connection (WAL, busy_timeout, foreign_keys).
    """

    # Semantic schema version for controlling future migrations.
    SCHEMA_VERSION: str = "4.0.0"

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def apply_full_schema(self) -> None:
        """Applies the full schema (tables + indexes + FTS5 + triggers).

        Idempotent operation — safe to call multiple times.
        Executes within a single transaction.

        Raises:
            sqlite3.OperationalError: If there is an unrecoverable DDL error.
        """
        logger.debug("Starting application of Schema v%s", self.SCHEMA_VERSION)
        try:
            self._conn.executescript(TABLES_SQL)
            self._conn.executescript(INDEXES_SQL)
            self._conn.executescript(FTS5_TABLE_SQL)
            self._conn.executescript(FTS5_TRIGGERS_SQL)
            self._conn.commit()
            
            # Ensure the column 'content' exists (retroactive migration for legacy databases)
            cursor = self._conn.execute("PRAGMA table_info(nodes)")
            cols = [row[1] for row in cursor.fetchall()]
            if "content" not in cols:
                self._conn.execute("ALTER TABLE nodes ADD COLUMN content TEXT;")
                self._conn.commit()
                logger.info("Migration: 'content' column added to table 'nodes'.")

            # Ensure 'utility_alpha' and 'utility_beta' columns exist in semantic_facts
            cursor = self._conn.execute("PRAGMA table_info(semantic_facts)")
            sem_cols = [row[1] for row in cursor.fetchall()]
            if "utility_alpha" not in sem_cols:
                self._conn.execute("ALTER TABLE semantic_facts ADD COLUMN utility_alpha REAL NOT NULL DEFAULT 1.0;")
                self._conn.commit()
                logger.info("Migration: 'utility_alpha' column added to table 'semantic_facts'.")
            if "utility_beta" not in sem_cols:
                self._conn.execute("ALTER TABLE semantic_facts ADD COLUMN utility_beta REAL NOT NULL DEFAULT 1.0;")
                self._conn.commit()
                logger.info("Migration: 'utility_beta' column added to table 'semantic_facts'.")

            # Ensure 'source_client' and 'handoff_json' columns exist in commit_log (v4.0.0)
            cursor = self._conn.execute("PRAGMA table_info(commit_log)")
            commit_cols = [row[1] for row in cursor.fetchall()]
            if "source_client" not in commit_cols:
                self._conn.execute("ALTER TABLE commit_log ADD COLUMN source_client TEXT NULL;")
                self._conn.commit()
                logger.info("Migration: 'source_client' column added to table 'commit_log'.")
            if "handoff_json" not in commit_cols:
                self._conn.execute("ALTER TABLE commit_log ADD COLUMN handoff_json TEXT NULL;")
                self._conn.commit()
                logger.info("Migration: 'handoff_json' column added to table 'commit_log'.")

            # Atomic migration (3.9.0 -> 4.0.0): allow 'project' in scope_type CHECK constraints
            # and safely promote legacy project-scoped rows from 'user' -> 'project' keyed by UUID.
            self._migrate_scope_check_tables_v4()
            self._migrate_legacy_project_scopes_v4()

            # Ensure 'owner_hash' column exists in agent_checkpoints (BL-012)
            cursor = self._conn.execute("PRAGMA table_info(agent_checkpoints)")
            cp_cols = [row[1] for row in cursor.fetchall()]
            if "owner_hash" not in cp_cols:
                self._conn.execute(
                    "ALTER TABLE agent_checkpoints ADD COLUMN owner_hash TEXT NOT NULL DEFAULT '';"
                )
                self._conn.commit()
                logger.info("Migration: 'owner_hash' column added to table 'agent_checkpoints'.")

            # Atomic migration: upgrade legacy edges PK (source_id, target_id) ->
            # (source_id, target_id, relation_type) without touching custom PK (id) schemas.
            edge_info_rows = self._conn.execute("PRAGMA table_info(edges)").fetchall()
            pk_cols = [
                row[1]
                for row in sorted(edge_info_rows, key=lambda r: r[5])
                if row[5] > 0
            ]
            if pk_cols == ["source_id", "target_id"]:
                if getattr(self._conn, "in_transaction", False):
                    self._conn.commit()
                fk_row = self._conn.execute("PRAGMA foreign_keys").fetchone()
                fk_orig = bool(fk_row[0]) if fk_row else False
                if fk_orig:
                    self._conn.execute("PRAGMA foreign_keys = OFF;")
                try:
                    self._conn.execute("BEGIN IMMEDIATE;")
                    self._conn.execute("DROP TABLE IF EXISTS edges_new;")
                    self._conn.execute("""
                        CREATE TABLE edges_new (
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
                    """)
                    existing_edge_cols = {row[1] for row in edge_info_rows}
                    ordered_edge_cols = (
                        "source_id",
                        "target_id",
                        "relation_type",
                        "weight",
                        "valid_from_commit",
                        "valid_to_commit",
                        "confidence_tag",
                    )
                    copy_cols = [c for c in ordered_edge_cols if c in existing_edge_cols]
                    cols_sql = ", ".join(copy_cols)
                    self._conn.execute(
                        f"INSERT INTO edges_new ({cols_sql}) SELECT {cols_sql} FROM edges;"
                    )
                    self._conn.execute("DROP TABLE edges;")
                    self._conn.execute("ALTER TABLE edges_new RENAME TO edges;")
                    self._conn.execute("CREATE INDEX IF NOT EXISTS idx_edges_source ON edges(source_id);")
                    self._conn.execute("CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(target_id);")
                    self._conn.execute("CREATE INDEX IF NOT EXISTS idx_edges_relation ON edges(relation_type);")
                    self._conn.execute("COMMIT;")
                    logger.info(
                        "Migration: 'edges' table migrated atomically to composite PK "
                        "(source_id, target_id, relation_type)."
                    )
                except Exception as edge_mig_err:
                    if getattr(self._conn, "in_transaction", False):
                        self._conn.execute("ROLLBACK;")
                    logger.error("Edges PK migration failed and was rolled back atomically: %s", edge_mig_err)
                    raise
                finally:
                    if fk_orig:
                        self._conn.execute("PRAGMA foreign_keys = ON;")

            # FTS5 Migration: upgrade nodes_fts to 4 columns (label, tags, summary, content)
            # with unicode61 remove_diacritics 2.
            cursor = self._conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='nodes_fts'"
            )
            fts_row = cursor.fetchone()
            needs_fts_upgrade = False
            if fts_row and fts_row[0]:
                fts_sql = fts_row[0].lower()
                if "content," not in fts_sql and "content)" not in fts_sql:
                    needs_fts_upgrade = True
                elif "remove_diacritics 2" not in fts_sql:
                    needs_fts_upgrade = True
            elif not fts_row:
                needs_fts_upgrade = True

            if needs_fts_upgrade and fts_row:
                # Non-new database with old nodes_fts schema:
                # 1. Check if database has nodes; if so, create backup before modifying.
                node_count = 0
                try:
                    cur_cnt = self._conn.execute("SELECT COUNT(*) FROM nodes")
                    node_count = cur_cnt.fetchone()[0]
                except Exception:
                    pass

                if node_count > 0:
                    try:
                        db_list = self._conn.execute("PRAGMA database_list").fetchall()
                        db_path = None
                        for db_entry in db_list:
                            if db_entry[1] == "main" and db_entry[2]:
                                db_path = db_entry[2]
                                break
                        if db_path and os.path.exists(db_path) and db_path != ":memory:":
                            bak_path = f"{db_path}.pre_fts_v2.bak"
                            # Use SQLite online backup API
                            backup_conn = sqlite3.connect(bak_path)
                            self._conn.backup(backup_conn)
                            backup_conn.close()
                            logger.info("FTS Migration: backup created at %s (melhor esforço)", bak_path)
                    except Exception as bak_err:
                        logger.warning("FTS Migration backup warning (melhor esforço, prosseguindo com migração atômica): %s", bak_err)

                # 2. Atomic FTS Migration: Execute DROP, CREATE, TRIGGERS, REBUILD and INTEGRITY-CHECK
                # in a single explicit transaction using execute() (never executescript(), which commits implicitly).
                # All-or-nothing: if an interruption occurs at any point, the entire block is rolled back.
                self._conn.execute("BEGIN IMMEDIATE;")
                try:
                    self._conn.execute("DROP TRIGGER IF EXISTS nodes_ai;")
                    self._conn.execute("DROP TRIGGER IF EXISTS nodes_ad;")
                    self._conn.execute("DROP TRIGGER IF EXISTS nodes_au;")
                    self._conn.execute("DROP TABLE IF EXISTS nodes_fts;")

                    self._conn.execute(FTS5_TABLE_SQL.strip())
                    for trig_sql in FTS5_TRIGGER_STATEMENTS:
                        self._conn.execute(trig_sql.strip())

                    self._conn.execute("INSERT INTO nodes_fts(nodes_fts) VALUES('rebuild');")
                    self._conn.execute("INSERT INTO nodes_fts(nodes_fts) VALUES('integrity-check');")
                    self._conn.execute("COMMIT;")
                    logger.info("FTS Migration: nodes_fts upgraded to 4 columns with unicode61 remove_diacritics 2.")
                except Exception as mig_err:
                    self._conn.execute("ROLLBACK;")
                    logger.error("FTS Migration failed and was rolled back atomically: %s", mig_err)
                    raise

            # Ensure the current version is saved in DB.
            current_version = self.get_schema_version()
            if not current_version or current_version != self.SCHEMA_VERSION:
                self.set_schema_version(self.SCHEMA_VERSION)

            # Retroactive migration: UNIQUE(scope_type, scope_id, block_label) in user_core_memory.
            # Databases created before this version do not have the unique index — without it the
            # INSERT OR REPLACE does not work as upsert.
            cursor = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name='uq_core_memory_scope_label'"
            )
            if cursor.fetchone() is None:
                try:
                    # Removes duplicates keeping only the most recent record
                    self._conn.execute("""
                        DELETE FROM user_core_memory
                        WHERE id NOT IN (
                            SELECT MAX(id) FROM user_core_memory
                            GROUP BY scope_type, scope_id, block_label
                        )
                    """)
                    self._conn.execute("""
                        CREATE UNIQUE INDEX IF NOT EXISTS uq_core_memory_scope_label
                        ON user_core_memory(scope_type, scope_id, block_label)
                    """)
                    self._conn.commit()
                    logger.info("Migration: UNIQUE index 'uq_core_memory_scope_label' created in user_core_memory.")
                except Exception as idx_err:
                    logger.warning("Migration UNIQUE index user_core_memory failed (may already exist): %s", idx_err)

            # Independent startup consistency check for FTS5 index.
            # Verifies that nodes table and nodes_fts_docsize are in sync;
            # repairs any index left empty or corrupted by prior crashes.
            self._check_and_repair_fts_consistency()

        except Exception as e:
            self._conn.rollback()
            logger.error("Failed to apply schema: %s", e)
            raise

    def _migrate_scope_check_tables_v4(self) -> None:
        """Atomically upgrades semantic_facts and user_core_memory CHECK constraints to include 'project'."""
        # 1. semantic_facts
        sem_row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='semantic_facts'"
        ).fetchone()
        if sem_row and sem_row[0] and "'project'" not in str(sem_row[0]).lower():
            if getattr(self._conn, "in_transaction", False):
                self._conn.commit()
            existing_sem_cols = {
                row[1] for row in self._conn.execute("PRAGMA table_info(semantic_facts)").fetchall()
            }
            ordered_sem_cols = (
                "id",
                "scope_type",
                "scope_id",
                "fact_statement",
                "t_valid",
                "t_invalid",
                "utility_alpha",
                "utility_beta",
                "created_at",
            )
            copy_cols = [c for c in ordered_sem_cols if c in existing_sem_cols]
            cols_sql = ", ".join(copy_cols)
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute("DROP TABLE IF EXISTS semantic_facts_new;")
                self._conn.execute("""
                    CREATE TABLE semantic_facts_new (
                        id             INTEGER PRIMARY KEY AUTOINCREMENT,
                        scope_type     TEXT NOT NULL CHECK(scope_type IN ('project', 'user', 'session', 'agent', 'org')),
                        scope_id       TEXT NOT NULL,
                        fact_statement TEXT NOT NULL,
                        t_valid        TEXT NOT NULL DEFAULT (datetime('now')),
                        t_invalid      TEXT NULL,
                        utility_alpha  REAL NOT NULL DEFAULT 1.0,
                        utility_beta   REAL NOT NULL DEFAULT 1.0,
                        created_at     TEXT NOT NULL DEFAULT (datetime('now'))
                    );
                """)
                if cols_sql:
                    self._conn.execute(
                        f"INSERT INTO semantic_facts_new ({cols_sql}) SELECT {cols_sql} FROM semantic_facts;"
                    )
                self._conn.execute("DROP TABLE semantic_facts;")
                self._conn.execute("ALTER TABLE semantic_facts_new RENAME TO semantic_facts;")
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_semantic_facts_scope ON semantic_facts(scope_type, scope_id);"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_semantic_facts_temporal ON semantic_facts(t_valid, t_invalid);"
                )
                self._conn.execute("COMMIT;")
                logger.info("Migration: 'semantic_facts' CHECK constraint upgraded to include 'project'.")
            except Exception as mig_err:
                if getattr(self._conn, "in_transaction", False):
                    self._conn.execute("ROLLBACK;")
                logger.error("semantic_facts CHECK migration failed and rolled back: %s", mig_err)
                raise

        # 2. user_core_memory
        mem_row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='user_core_memory'"
        ).fetchone()
        if mem_row and mem_row[0] and "'project'" not in str(mem_row[0]).lower():
            if getattr(self._conn, "in_transaction", False):
                self._conn.commit()
            existing_mem_cols = {
                row[1] for row in self._conn.execute("PRAGMA table_info(user_core_memory)").fetchall()
            }
            ordered_mem_cols = (
                "id",
                "scope_type",
                "scope_id",
                "block_label",
                "content",
                "updated_at",
            )
            copy_cols = [c for c in ordered_mem_cols if c in existing_mem_cols]
            cols_sql = ", ".join(copy_cols)
            order_sql = "updated_at ASC, id ASC" if "updated_at" in existing_mem_cols else "id ASC"
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute("DROP TABLE IF EXISTS user_core_memory_new;")
                self._conn.execute("""
                    CREATE TABLE user_core_memory_new (
                        id            INTEGER PRIMARY KEY AUTOINCREMENT,
                        scope_type    TEXT NOT NULL CHECK(scope_type IN ('project', 'user', 'session', 'agent', 'org')),
                        scope_id      TEXT NOT NULL,
                        block_label   TEXT NOT NULL,
                        content       TEXT,
                        updated_at    TEXT NOT NULL DEFAULT (datetime('now')),
                        UNIQUE(scope_type, scope_id, block_label)
                    );
                """)
                if cols_sql:
                    self._conn.execute(
                        f"INSERT OR REPLACE INTO user_core_memory_new ({cols_sql}) "
                        f"SELECT {cols_sql} FROM user_core_memory ORDER BY {order_sql};"
                    )
                self._conn.execute("DROP TABLE user_core_memory;")
                self._conn.execute("ALTER TABLE user_core_memory_new RENAME TO user_core_memory;")
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_user_core_memory_scope ON user_core_memory(scope_type, scope_id);"
                )
                self._conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_core_memory_scope_label "
                    "ON user_core_memory(scope_type, scope_id, block_label);"
                )
                self._conn.execute("COMMIT;")
                logger.info("Migration: 'user_core_memory' CHECK constraint upgraded to include 'project'.")
            except Exception as mig_err:
                if getattr(self._conn, "in_transaction", False):
                    self._conn.execute("ROLLBACK;")
                logger.error("user_core_memory CHECK migration failed and rolled back: %s", mig_err)
                raise

    def _migrate_legacy_project_scopes_v4(self) -> None:
        """Promotes legacy ('user', <project_uuid|folder_name>) rows to ('project', <project_uuid>).

        Never migrates 'default' or 'global' unless an explicit project is registered with that
        exact name/uuid. Resolves UNIQUE(scope_type, scope_id, block_label) collisions in
        user_core_memory by preserving the row with the newest updated_at.
        """
        proj_cols = {
            row[1] for row in self._conn.execute("PRAGMA table_info(projects)").fetchall()
        }
        if "uuid" not in proj_cols or "folder_name" not in proj_cols:
            return
        proj_rows = self._conn.execute("SELECT uuid, folder_name FROM projects").fetchall()
        if not proj_rows:
            return

        uuid_set: set[str] = set()
        folder_counts: dict[str, int] = {}
        folder_to_uuid: dict[str, str] = {}
        for row in proj_rows:
            p_uuid = str(row[0] or "").strip()
            p_folder = str(row[1] or "").strip()
            if p_uuid:
                uuid_set.add(p_uuid)
            if p_folder:
                folder_counts[p_folder] = folder_counts.get(p_folder, 0) + 1
                folder_to_uuid[p_folder] = p_uuid

        # Only map unambiguous folder names to avoid cross-project misattribution.
        unambiguous_folders = {
            fname: uid for fname, uid in folder_to_uuid.items() if folder_counts.get(fname) == 1
        }

        def _resolve_target_uuid(scope_id: str) -> Optional[str]:
            if scope_id in uuid_set:
                return scope_id
            if scope_id in unambiguous_folders:
                return unambiguous_folders[scope_id]
            return None

        sem_candidates = self._conn.execute(
            "SELECT id, scope_id FROM semantic_facts WHERE scope_type = 'user'"
        ).fetchall()
        sem_updates: list[tuple[str, int]] = []
        for row in sem_candidates:
            row_id = int(row[0])
            scope_id = str(row[1] or "").strip()
            target_uuid = _resolve_target_uuid(scope_id)
            if target_uuid is not None:
                sem_updates.append((target_uuid, row_id))

        mem_candidates = self._conn.execute(
            """SELECT id, scope_id, block_label, content, updated_at
               FROM user_core_memory
               WHERE scope_type = 'user'
               ORDER BY updated_at ASC, id ASC"""
        ).fetchall()
        mem_to_migrate: list[tuple[int, str, str, Any, Any]] = []
        for row in mem_candidates:
            row_id = int(row[0])
            scope_id = str(row[1] or "").strip()
            target_uuid = _resolve_target_uuid(scope_id)
            if target_uuid is not None:
                mem_to_migrate.append((row_id, target_uuid, str(row[2]), row[3], row[4]))

        if not sem_updates and not mem_to_migrate:
            return

        if getattr(self._conn, "in_transaction", False):
            self._conn.commit()
        self._conn.execute("BEGIN IMMEDIATE;")
        try:
            for target_uuid, row_id in sem_updates:
                self._conn.execute(
                    "UPDATE semantic_facts SET scope_type = 'project', scope_id = ? WHERE id = ?",
                    (target_uuid, row_id),
                )

            for row_id, target_uuid, block_label, content, updated_at in mem_to_migrate:
                existing = self._conn.execute(
                    """SELECT id, updated_at
                       FROM user_core_memory
                       WHERE scope_type = 'project' AND scope_id = ? AND block_label = ?""",
                    (target_uuid, block_label),
                ).fetchone()
                if existing is None:
                    self._conn.execute(
                        "UPDATE user_core_memory SET scope_type = 'project', scope_id = ? WHERE id = ?",
                        (target_uuid, row_id),
                    )
                else:
                    ex_id = int(existing[0])
                    ex_updated = existing[1]
                    if (str(updated_at or ""), row_id) > (str(ex_updated or ""), ex_id):
                        self._conn.execute(
                            "UPDATE user_core_memory SET content = ?, updated_at = ? WHERE id = ?",
                            (content, updated_at, ex_id),
                        )
                    self._conn.execute("DELETE FROM user_core_memory WHERE id = ?", (row_id,))

            self._conn.execute("COMMIT;")
            if sem_updates or mem_to_migrate:
                logger.info(
                    "Migration v4.0.0: promoted %d semantic_facts and %d user_core_memory rows to 'project' scope.",
                    len(sem_updates),
                    len(mem_to_migrate),
                )
        except Exception as mig_err:
            if getattr(self._conn, "in_transaction", False):
                self._conn.execute("ROLLBACK;")
            logger.error("Legacy project scope migration failed and rolled back: %s", mig_err)
            raise

    def verify_tables_exist(self) -> dict[str, bool]:
        """Verifies which tables of Schema v3.8 exist in the database.

        Returns:
            Dict mapping table name → bool (exists or not).
            Verified tables: projects, nodes, edges, reference_wings,
            trajectories, commit_log, nodes_fts.
        """
        required_tables = [
            "projects", "nodes", "edges", "reference_wings", 
            "trajectories", "commit_log", "nodes_fts",
            "user_core_memory", "semantic_facts", "agent_checkpoints"
        ]
        
        cursor = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' OR type='view'"
        )
        existing_tables = {row[0] for row in cursor.fetchall()}
        
        return {table: table in existing_tables for table in required_tables}

    def verify_triggers_exist(self) -> dict[str, bool]:
        """Verifies which FTS5 triggers exist in the database.

        Returns:
            Dict mapping trigger name → bool.
            Triggers: nodes_ai, nodes_ad, nodes_au.
        """
        required_triggers = ["nodes_ai", "nodes_ad", "nodes_au"]
        
        cursor = self._conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
        existing_triggers = {row[0] for row in cursor.fetchall()}
        
        return {trigger: trigger in existing_triggers for trigger in required_triggers}

    def get_schema_version(self) -> Optional[str]:
        """Returns the schema version stored in user_version of SQLite (converted back).
        In SQLite, we will use 'user_version' which stores int.
        
        Since we want to store semantic strings, should we save them in a metadata table?
        But if it doesn't exist, we will use a trick with PRAGMA user_version.
        3.8.0 -> 308000
        """
        cursor = self._conn.execute("PRAGMA user_version")
        val = cursor.fetchone()[0]
        if val == 0:
            return None
        
        # Converts back: 308000 -> 3.8.0
        major = val // 100000
        minor = (val % 100000) // 1000
        patch = val % 1000
        return f"{major}.{minor}.{patch}"

    def set_schema_version(self, version: str) -> None:
        """Writes the schema version in PRAGMA user_version.

        Args:
            version: Semantic version (e.g. '3.8.0').
        """
        try:
            parts = [int(p) for p in version.split(".")]
            # major * 100000 + minor * 1000 + patch
            val = parts[0] * 100000 + parts[1] * 1000 + parts[2]
            self._conn.execute(f"PRAGMA user_version = {val}")
            self._conn.commit()
            logger.debug("Schema version saved as PRAGMA user_version=%d", val)
        except Exception as e:
            logger.warning("Failed to save schema version %s: %s", version, e)

    def _check_and_repair_fts_consistency(self) -> None:
        """Verifies that nodes_fts index is consistent with nodes table on startup.

        If nodes table has rows but nodes_fts_docsize has a divergent count (or 0),
        executes an automatic rebuild to repair the index and logs a warning.
        """
        try:
            cur = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('nodes', 'nodes_fts')"
            )
            tables = {row[0] for row in cur.fetchall()}
            if "nodes" not in tables or "nodes_fts" not in tables:
                return

            cur_cnt = self._conn.execute("SELECT COUNT(*) FROM nodes")
            node_count = cur_cnt.fetchone()[0]

            if node_count > 0:
                cur_doc = self._conn.execute("SELECT COUNT(*) FROM nodes_fts_docsize")
                doc_count = cur_doc.fetchone()[0]

                if doc_count != node_count:
                    logger.warning(
                        "FTS consistency mismatch: table 'nodes' has %d rows, but 'nodes_fts_docsize' has %d indexed docs. Rebuilding FTS index...",
                        node_count,
                        doc_count,
                    )
                    self.rebuild_fts_index()
                    logger.info("FTS consistency repair: rebuild completed successfully.")
        except Exception as fts_chk_err:
            logger.warning("FTS consistency check warning: %s", fts_chk_err)

    def rebuild_fts_index(self) -> None:
        """Rebuilds the FTS5 index from the nodes table.

        Useful after large ingestion operations (concierge mine).
        Potentially slow operation for large databases.
        """
        logger.info("Manual rebuild of FTS5 index started...")
        try:
            self._conn.execute("INSERT INTO nodes_fts(nodes_fts) VALUES('rebuild');")
            self._conn.execute("INSERT INTO nodes_fts(nodes_fts) VALUES('integrity-check');")
            self._conn.commit()
            logger.info("FTS5 index rebuilt and integrity-checked successfully.")
        except Exception as e:
            self._conn.rollback()
            logger.error("Failed to rebuild FTS5: %s", e)
            raise

    def get_table_row_counts(self) -> dict[str, int]:
        """Returns the row count of each table in the schema.

        Returns:
            Dict mapping table name → record count.
        """
        counts = {}
        tables = [
            "projects", "nodes", "edges", "reference_wings", 
            "trajectories", "commit_log", "user_core_memory", "semantic_facts",
            "agent_checkpoints"
        ]
        
        for table in tables:
            try:
                cursor = self._conn.execute(f"SELECT COUNT(*) FROM {table}")
                counts[table] = cursor.fetchone()[0]
            except sqlite3.OperationalError:
                counts[table] = -1  # Indicates that the table probably does not exist
                
        return counts
