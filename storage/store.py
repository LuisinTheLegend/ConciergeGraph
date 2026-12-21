"""
storage/store.py - Grafo Concierge v3.8.0 (Absolute Solidity)

Unified Facade that composes:
    - ConnectionManager (connection.py) -> WAL, busy_timeout, serialized queue
    - SchemaManager (schema.py)        -> DDL, CHECK constraints, FTS5 triggers
    - GraphLogic (logic.py)            -> decay, centrality, recency, FTS5

API consistent with MCP v3.8 Tools:
    concierge_resume   -> get_project / get_project_stats
    concierge_commit   -> create_commit + touch_node_commit
    concierge_search   -> fts_search / hybrid_search_score_batch
    concierge_mine     -> create_node / find_node_by_hash
    concierge_register -> create_project
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional, TYPE_CHECKING

from storage.connection import ConnectionManager

if TYPE_CHECKING:
    from core.config import ConciergeConfig
from storage.schema import (
    DEFAULT_GLOBAL_SCOPE_ID,
    DEFAULT_GLOBAL_SCOPE_TYPE,
    SchemaManager,
    VALID_NODE_TYPES,
    VALID_PRIVACY_LEVELS,
    VALID_SCOPE_TYPES,
    VALID_STATUSES,
)
from storage.logic import GraphLogic, TrajectoryNotFoundError, InvalidTransitionError

logger = logging.getLogger("grafo-concierge.store")


# ---------------------------------------------------------------------------
# Facade exceptions
# ---------------------------------------------------------------------------

class ProjectNotFoundError(Exception):
    """Project not found by UUID or folder_name."""

class NodeNotFoundError(Exception):
    """Node not found by the provided ID."""

class CommitValidationError(Exception):
    """Required fields missing in the commit."""


# ---------------------------------------------------------------------------
# SqliteStore — Unified Facade
# ---------------------------------------------------------------------------

class SqliteStore:
    """SQLite persistence facade for Grafo Concierge v3.8.

    In __init__, the schema is verified and applied automatically.
    The end user only interacts with this class.

    Args:
        db_path: Path to the .db (default: <project_root>/data/concierge.db).
    """

    def __init__(self, db_path: str | None = None, config: Optional["ConciergeConfig"] = None) -> None:
        if db_path is None:
            db_path = str(Path(__file__).parent.parent.resolve() / "data" / "concierge.db")
        resolved = str(Path(db_path).expanduser().absolute())
        Path(resolved).parent.mkdir(parents=True, exist_ok=True)

        # 1. Schema FIRST (applies DDL + FTS5 + triggers before any persistent connection)
        #    The temporary connection is opened and closed here, without competing with the queue.
        self._boot_schema(resolved)

        # 2. Connections (WAL + busy_timeout + serialized queue) - starts AFTER schema is ready
        self._conn_mgr = ConnectionManager(resolved)
        self._conn_mgr.start()

        # 3. Intelligence (centrality, recency, decay, FTS5, CTE)
        #    Now passes ConciergeConfig so that weights obey user config
        self._logic = GraphLogic(self._conn_mgr, config=config)

        logger.info("SqliteStore initialized: %s", resolved)

    def _boot_schema(self, db_path: str) -> None:
        """Opens temporary connection to apply the schema idempotently."""
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA foreign_keys=ON;")
            mgr = SchemaManager(conn)
            mgr.apply_full_schema()

            # Verification log
            tables = mgr.verify_tables_exist()
            missing = [t for t, exists in tables.items() if not exists]
            if missing:
                logger.error("Missing tables after boot: %s", missing)
                raise RuntimeError(f"Incomplete schema: {missing}")

            triggers = mgr.verify_triggers_exist()
            missing_t = [t for t, exists in triggers.items() if not exists]
            if missing_t:
                logger.error("Missing FTS5 triggers: %s", missing_t)
                raise RuntimeError(f"Missing triggers: {missing_t}")

            logger.info("Schema v%s verified - all tables and triggers OK.", SchemaManager.SCHEMA_VERSION)
        finally:
            conn.close()

    @property
    def connection_manager(self) -> ConnectionManager:
        """Returns the backing canonical ConnectionManager."""
        return self._conn_mgr

    def close(self) -> None:
        """Shuts down the write queue and read connections."""
        self._conn_mgr.close()
        logger.info("SqliteStore closed.")

    def write_callback(self, fn: Callable, *args: Any, **kwargs: Any) -> Any:
        """Delegates a write operation to the ConnectionManager's serialized queue.

        This method protects the encapsulation of the ConnectionManager and its
        internal write queue.
        """
        return self._conn_mgr.write(fn, *args, **kwargs)

    # ===================================================================
    # PROJECTS
    # ===================================================================

    def create_project(
        self, uuid: str, folder_name: str, primary_wing: str = "geral",
        privacy_level: str = "PUBLIC", summary: Optional[str] = None,
    ) -> dict:
        """Registers a new project (aligned with concierge_register)."""
        if privacy_level not in VALID_PRIVACY_LEVELS:
            raise ValueError(f"Invalid privacy_level: '{privacy_level}'. Accepted: {sorted(VALID_PRIVACY_LEVELS)}")

        def _do(conn, u, fn, pw, pl, s):
            conn.execute(
                "INSERT INTO projects (uuid, folder_name, primary_wing, privacy_level, summary) VALUES (?,?,?,?,?)",
                (u, fn, pw, pl, s))
            return {"uuid": u, "folder_name": fn, "primary_wing": pw, "privacy_level": pl}

        return self._conn_mgr.write(_do, uuid, folder_name, primary_wing, privacy_level, summary)

    def get_project(self, project_id: str) -> dict:
        """Retrieves a project by UUID or folder_name."""
        with self._conn_mgr.read() as conn:
            row = conn.execute(
                "SELECT * FROM projects WHERE uuid = ? OR folder_name = ?",
                (project_id, project_id)).fetchone()
        if not row:
            raise ProjectNotFoundError(f"Project not found: {project_id}")
        return dict(row)

    def update_project(self, uuid: str, **fields: Any) -> None:
        """Updates allowed fields of a project."""
        allowed = {"folder_name", "primary_wing", "privacy_level", "summary"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return
        if "privacy_level" in updates and updates["privacy_level"] not in VALID_PRIVACY_LEVELS:
            raise ValueError(f"Invalid privacy_level: {updates['privacy_level']}")
        updates["updated_at"] = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        vals = list(updates.values()) + [uuid]

        def _do(conn, sc, v):
            conn.execute(f"UPDATE projects SET {sc} WHERE uuid = ?", v)
        self._conn_mgr.write(_do, set_clause, vals)

    def delete_project(self, uuid: str) -> None:
        """Removes a project and all cascaded data."""
        def _do(conn, u):
            conn.execute("DELETE FROM projects WHERE uuid = ?", (u,))
        self._conn_mgr.write(_do, uuid)

    def list_projects(self) -> list[dict]:
        """Lists all projects sorted by updated_at DESC."""
        with self._conn_mgr.read() as conn:
            rows = conn.execute("SELECT * FROM projects ORDER BY updated_at DESC").fetchall()
        return [dict(r) for r in rows]

    # ===================================================================
    # NODES
    # ===================================================================

    def create_node(
        self, project_uuid: str, label: str, summary: Optional[str] = None,
        node_type: str = "FACT", type_: str = "file",
        tags: Optional[list[str]] = None, file_hash: Optional[str] = None,
        status: str = "ACTIVE", content: Optional[str] = None,
        valid_from_commit: Optional[str] = None,
        valid_to_commit: Optional[str] = None,
    ) -> int:
        """Creates a node in the graph (aligned with concierge_mine).

        Args:
            valid_from_commit: SHA of the commit where the node becomes valid (optional).
            valid_to_commit: SHA of the commit where the node ceases to be valid (optional).
        """
        if node_type not in VALID_NODE_TYPES:
            raise ValueError(f"Invalid node_type: '{node_type}'. Accepted: {sorted(VALID_NODE_TYPES)}")
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid status: '{status}'. Accepted: {sorted(VALID_STATUSES)}")
        
        tags_json = json.dumps(tags, ensure_ascii=False) if tags else None

        def _do(conn, pu, lb, sm, nt, tp, tg, fh, st, ct, vfc, vtc):
            cur = conn.execute(
                """INSERT INTO nodes
                   (project_uuid, label, summary, node_type, type, tags, file_hash, status, content,
                    valid_from_commit, valid_to_commit)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (pu, lb, sm, nt, tp, tg, fh, st, ct, vfc, vtc))
            return cur.lastrowid
        return self._conn_mgr.write(
            _do, project_uuid, label, summary, node_type, type_, tags_json,
            file_hash, status, content, valid_from_commit, valid_to_commit,
        )

    def get_node(self, node_id: int) -> dict:
        """Returns a node by ID."""
        with self._conn_mgr.read() as conn:
            row = conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone()
        if not row:
            raise NodeNotFoundError(f"Node not found: {node_id}")
        result = dict(row)
        if result.get("tags"):
            try:
                result["tags"] = json.loads(result["tags"])
            except (json.JSONDecodeError, TypeError):
                pass
        return result

    def get_nodes_by_project(
        self, project_uuid: str, node_type: Optional[str] = None, status: Optional[str] = None,
    ) -> list[dict]:
        """Lists nodes of a project with optional filters."""
        sql = "SELECT * FROM nodes WHERE project_uuid = ?"
        params: list[Any] = [project_uuid]
        if node_type:
            sql += " AND node_type = ?"
            params.append(node_type)
        if status:
            sql += " AND status = ?"
            params.append(status)
        with self._conn_mgr.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        results = []
        for r in rows:
            d = dict(r)
            if d.get("tags"):
                try:
                    d["tags"] = json.loads(d["tags"])
                except (json.JSONDecodeError, TypeError):
                    pass
            results.append(d)
        return results

    def get_active_node_ids_with_content(self, project_uuid: str) -> set[int]:
        """Returns only the set of IDs for active nodes that have non-empty content.

        Highly optimized: avoids loading heavy 'content', 'summary' or 'tags' into memory.
        """
        sql = (
            "SELECT id FROM nodes WHERE project_uuid = ? AND status = 'ACTIVE' "
            "AND content IS NOT NULL "
            "AND trim(content, char(32) || char(9) || char(10) || char(13)) != ''"
        )
        with self._conn_mgr.read() as conn:
            rows = conn.execute(sql, (project_uuid,)).fetchall()
        return {r["id"] for r in rows}

    def get_nodes_by_ids(self, node_ids: list[int] | set[int]) -> list[dict]:
        """Fetches detailed node records for a specific collection of node IDs."""
        if not node_ids:
            return []
        id_list = list(node_ids)
        results = []
        for i in range(0, len(id_list), 500):
            chunk = id_list[i:i + 500]
            placeholders = ",".join("?" for _ in chunk)
            sql = f"SELECT * FROM nodes WHERE id IN ({placeholders})"
            with self._conn_mgr.read() as conn:
                rows = conn.execute(sql, tuple(chunk)).fetchall()
            for r in rows:
                d = dict(r)
                if d.get("tags"):
                    try:
                        d["tags"] = json.loads(d["tags"])
                    except (json.JSONDecodeError, TypeError):
                        pass
                results.append(d)
        return results

    def get_node_types_batch(self, node_ids: list[int] | set[int]) -> dict[int, str]:
        """Returns a mapping of node_id -> node_type for the given IDs."""
        if not node_ids:
            return {}
        id_list = list(node_ids)
        mapping = {}
        for i in range(0, len(id_list), 500):
            chunk = id_list[i:i + 500]
            placeholders = ",".join("?" for _ in chunk)
            sql = f"SELECT id, node_type FROM nodes WHERE id IN ({placeholders})"
            with self._conn_mgr.read() as conn:
                rows = conn.execute(sql, tuple(chunk)).fetchall()
            for r in rows:
                mapping[r["id"]] = r["node_type"]
        return mapping

    def get_node_labels_batch(self, node_ids: list[int] | set[int]) -> dict[int, str]:
        """Returns a mapping of node_id -> label for the given IDs."""
        if not node_ids:
            return {}
        id_list = list(dict.fromkeys(int(nid) for nid in node_ids))
        mapping: dict[int, str] = {}
        for i in range(0, len(id_list), 500):
            chunk = id_list[i:i + 500]
            placeholders = ",".join("?" for _ in chunk)
            sql = f"SELECT id, label FROM nodes WHERE id IN ({placeholders})"
            with self._conn_mgr.read() as conn:
                rows = conn.execute(sql, tuple(chunk)).fetchall()
            for r in rows:
                mapping[int(r["id"])] = str(r["label"] or "")
        return mapping

    def get_node_scope_metadata_batch(self, node_ids: list[int] | set[int]) -> dict[int, dict]:
        """Returns a mapping of node_id -> {project_uuid, status, node_type} for active/scope checks."""
        if not node_ids:
            return {}
        id_list = list(node_ids)
        mapping: dict[int, dict] = {}
        for i in range(0, len(id_list), 500):
            chunk = id_list[i:i + 500]
            placeholders = ",".join("?" for _ in chunk)
            sql = (
                f"SELECT id, project_uuid, status, node_type "
                f"FROM nodes WHERE id IN ({placeholders})"
            )
            with self._conn_mgr.read() as conn:
                rows = conn.execute(sql, tuple(chunk)).fetchall()
            for r in rows:
                mapping[r["id"]] = {
                    "project_uuid": r["project_uuid"],
                    "status": r["status"],
                    "node_type": r["node_type"],
                }
        return mapping

    def get_lightweight_topology(self, project_uuid: Optional[str] = None) -> dict[str, list[dict]]:
        """Returns the complete and lightweight topology (nodes and edges) from the database.

        Avoids loading text summaries (summary) or embeddings for bandwidth optimization.

        Args:
            project_uuid: Optional UUID to filter the nodes and edges of that project.

        Returns:
            Dict with structure:
            {
                "nodes": [{"node_id": int, "name": str, "node_type": str}],
                "edges": [{"source": int, "target": int, "edge_type": str}]
            }
        """
        if project_uuid:
            nodes_sql = "SELECT id AS node_id, label AS name, node_type FROM nodes WHERE project_uuid = ? AND status = 'ACTIVE'"
            nodes_params = [project_uuid]

            edges_sql = """
                SELECT e.source_id AS source, e.target_id AS target, e.relation_type AS edge_type
                FROM edges e
                JOIN nodes n1 ON e.source_id = n1.id
                JOIN nodes n2 ON e.target_id = n2.id
                WHERE n1.project_uuid = ? AND n2.project_uuid = ?
                  AND n1.status = 'ACTIVE' AND n2.status = 'ACTIVE'
                  AND e.valid_to_commit IS NULL
            """
            edges_params = [project_uuid, project_uuid]
        else:
            nodes_sql = "SELECT id AS node_id, label AS name, node_type FROM nodes WHERE status = 'ACTIVE'"
            nodes_params = []

            edges_sql = """
                SELECT e.source_id AS source, e.target_id AS target, e.relation_type AS edge_type
                FROM edges e
                JOIN nodes n1 ON e.source_id = n1.id
                JOIN nodes n2 ON e.target_id = n2.id
                WHERE n1.status = 'ACTIVE' AND n2.status = 'ACTIVE'
                  AND e.valid_to_commit IS NULL
            """
            edges_params = []

        with self._conn_mgr.read() as conn:
            node_rows = conn.execute(nodes_sql, nodes_params).fetchall()
            edge_rows = conn.execute(edges_sql, edges_params).fetchall()

        return {
            "nodes": [dict(r) for r in node_rows],
            "edges": [dict(r) for r in edge_rows]
        }

    def get_project_ast_skeleton_data(
        self,
        project_uuid: str,
        max_modules: int = 15,
        max_super_nodes: int = 8,
    ) -> dict:
        """Returns lightweight AST skeleton inputs for zero-cost wakeup context.

        Never loads full ``content`` for all nodes: projects only metadata and
        ``substr(n.content, 1, 400) AS content_head`` for top super-nodes.
        """
        limit_modules = max(0, int(max_modules))
        limit_symbols = max(0, int(max_super_nodes))
        symbol_pool_limit = max(60, limit_symbols * 8) if limit_symbols > 0 else 0

        with self._conn_mgr.read() as conn:
            all_module_rows = conn.execute(
                """
                SELECT label
                FROM nodes
                WHERE project_uuid = ?
                  AND status = 'ACTIVE'
                  AND (node_type = 'MODULE' OR type = 'module')
                ORDER BY label ASC
                """,
                (project_uuid,),
            ).fetchall()
            all_module_labels = [str(r["label"]) for r in all_module_rows]
            total_modules = len(all_module_labels)

            module_rows = conn.execute(
                """
                SELECT id, label, summary
                FROM nodes
                WHERE project_uuid = ?
                  AND status = 'ACTIVE'
                  AND (node_type = 'MODULE' OR type = 'module')
                ORDER BY label ASC
                LIMIT ?
                """,
                (project_uuid, limit_modules),
            ).fetchall()

            symbol_rows = conn.execute(
                """
                SELECT
                    n.id,
                    n.label,
                    n.node_type,
                    n.summary,
                    COUNT(e.source_id) AS in_degree,
                    COALESCE(SUM(CASE WHEN e.relation_type = 'calls' THEN 1 ELSE 0 END), 0) AS call_in_degree,
                    substr(n.content, 1, 400) AS content_head
                FROM nodes n
                LEFT JOIN edges e ON e.target_id = n.id
                WHERE n.project_uuid = ?
                  AND n.status = 'ACTIVE'
                  AND n.node_type IN ('CLASS', 'FUNCTION', 'METHOD')
                GROUP BY n.id
                ORDER BY call_in_degree DESC, in_degree DESC, n.id ASC
                LIMIT ?
                """,
                (project_uuid, symbol_pool_limit),
            ).fetchall()

        return {
            "total_modules": total_modules,
            "modules": [dict(r) for r in module_rows],
            "all_module_labels": all_module_labels,
            "top_symbols": [dict(r) for r in symbol_rows],
        }

    def update_node_summary_by_label(
        self,
        project_uuid: str,
        target: str,
        summary: str,
    ) -> Optional[int]:
        """Updates an active node's summary by exact label or module path.

        Strictly scoped to ``project_uuid``. Returns the updated ``node_id``,
        or ``None`` silently if no matching active node exists.
        """
        normalized = (target or "").strip().replace("\\", "/")
        if not normalized:
            return None

        with self._conn_mgr.read() as conn:
            if "::" in normalized:
                row = conn.execute(
                    """
                    SELECT id
                    FROM nodes
                    WHERE status = 'ACTIVE'
                      AND project_uuid = ?
                      AND label = ?
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (project_uuid, normalized),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT id
                    FROM nodes
                    WHERE status = 'ACTIVE'
                      AND project_uuid = ?
                      AND (label = ? OR label = ?)
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (project_uuid, normalized, f"{normalized}::<module>"),
                ).fetchone()

        if not row:
            return None

        node_id = int(row["id"])
        self.update_node(node_id, summary=summary)
        return node_id

    def update_node_summary_by_id(
        self,
        project_uuid: str,
        node_id: int,
        summary: str,
    ) -> Optional[int]:
        """Updates an active node's summary by numeric node ID, strictly scoped to project_uuid.

        Returns the updated ``node_id``, or ``None`` if no matching active node exists.
        """
        if not isinstance(node_id, int) or isinstance(node_id, bool) or node_id <= 0:
            return None

        def _do(conn: sqlite3.Connection, sm: str, nid: int, pu: str) -> int:
            cur = conn.execute(
                """
                UPDATE nodes
                SET summary = ?
                WHERE id = ?
                  AND project_uuid = ?
                  AND status = 'ACTIVE'
                  AND valid_to_commit IS NULL
                """,
                (sm, nid, pu),
            )
            return cur.rowcount

        updated_rows = self._conn_mgr.write(_do, summary, node_id, project_uuid)
        return node_id if updated_rows > 0 else None


    def update_node(self, node_id: int, **fields: Any) -> None:
        """Updates allowed fields of a node (includes temporal fields)."""
        allowed = {"label", "summary", "node_type", "type", "tags", "file_hash",
                    "last_accessed", "last_commit_at", "status",
                    "valid_from_commit", "valid_to_commit"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return
        if "node_type" in updates and updates["node_type"] not in VALID_NODE_TYPES:
            raise ValueError(f"Invalid node_type: {updates['node_type']}")
        if "status" in updates and updates["status"] not in VALID_STATUSES:
            raise ValueError(f"Invalid status: {updates['status']}")
        if "tags" in updates and isinstance(updates["tags"], list):
            updates["tags"] = json.dumps(updates["tags"], ensure_ascii=False)
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        vals = list(updates.values()) + [node_id]

        def _do(conn, sc, v):
            conn.execute(f"UPDATE nodes SET {sc} WHERE id = ?", v)
        self._conn_mgr.write(_do, set_clause, vals)

    def delete_node(self, node_id: int) -> None:
        """Removes a node and its edges (CASCADE)."""
        def _do(conn, nid):
            conn.execute("DELETE FROM nodes WHERE id = ?", (nid,))
        self._conn_mgr.write(_do, node_id)

    def delete_nodes_batch(
        self,
        node_ids: list[int] | set[int],
        chunk_size: int = 500,
    ) -> int:
        """Removes multiple nodes, their incident edges, and FTS5 entries in chunked transactions."""
        if not node_ids:
            return 0
        unique_ids = list(dict.fromkeys(int(nid) for nid in node_ids))
        if not unique_ids:
            return 0
        effective_chunk = max(1, min(int(chunk_size), 500))
        total_deleted = 0

        def _do_chunk(conn: sqlite3.Connection, chunk: list[int]) -> int:
            placeholders = ",".join("?" for _ in chunk)
            params = tuple(chunk)
            conn.execute(f"DELETE FROM edges WHERE source_id IN ({placeholders})", params)
            conn.execute(f"DELETE FROM edges WHERE target_id IN ({placeholders})", params)
            cur = conn.execute(f"DELETE FROM nodes WHERE id IN ({placeholders})", params)
            return max(0, int(cur.rowcount))

        for i in range(0, len(unique_ids), effective_chunk):
            chunk = unique_ids[i:i + effective_chunk]
            total_deleted += self._conn_mgr.write(_do_chunk, chunk)
        return total_deleted

    def find_node_by_hash(self, project_uuid: str, file_hash: str) -> Optional[dict]:
        """Searches node by SHA256 hash (delta update check in concierge_mine)."""
        with self._conn_mgr.read() as conn:
            row = conn.execute(
                "SELECT * FROM nodes WHERE project_uuid = ? AND file_hash = ?",
                (project_uuid, file_hash)).fetchone()
        return dict(row) if row else None

    def touch_node_commit(self, node_id: int) -> None:
        """Updates last_commit_at to now (used in commit_memory)."""
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        self.update_node(node_id, last_commit_at=now)

    def touch_nodes_accessed_batch(self, node_ids: list[int]) -> int:
        """Updates last_accessed for multiple nodes in a single serialized write."""
        if not node_ids:
            return 0
        unique_ids = list(dict.fromkeys(int(nid) for nid in node_ids))
        if not unique_ids:
            return 0
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        def _do(conn: sqlite3.Connection, ts: str, ids: list[int]) -> int:
            total = 0
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    f"UPDATE nodes SET last_accessed = ? WHERE id IN ({placeholders})",
                    (ts, *chunk),
                )
                total += max(0, int(cur.rowcount))
            return total

        return self._conn_mgr.write(_do, now, unique_ids)

    def update_nodes_file_hash_bulk(self, updates: list[tuple[int, str]]) -> int:
        """Updates file_hash of multiple nodes in a single transaction.

        Used by Delta Cache to bind cached nodes to the new file hash,
        preventing Garbage Collection from marking them as orphans.

        Args:
            updates: List of tuples (node_id, new_file_hash).

        Returns:
            Number of successfully updated nodes.
        """
        if not updates:
            return 0

        def _do(conn, upd):
            for node_id, new_hash in upd:
                conn.execute(
                    "UPDATE nodes SET file_hash = ? WHERE id = ?",
                    (new_hash, node_id),
                )
        self._conn_mgr.write(_do, updates)
        return len(updates)

    def cleanup_obsolete_nodes(self, project_uuid: str, relative_path: str, current_file_hash: str) -> None:
        """Removes orphan nodes from a modified file (chunks that ceased to exist).

        When modifying a file, unchanged chunks are cached and new ones are
        inserted (both with the new file_hash). Old chunks of the same file
        that were not reused keep the old hash and are removed here.
        """
        def _do(conn):
            prefix = f"{relative_path}::"
            conn.execute(
                "DELETE FROM nodes WHERE project_uuid = ? AND (label = ? OR label LIKE ?) AND (file_hash IS NULL OR file_hash != ?)",
                (project_uuid, relative_path, prefix + "%", current_file_hash)
            )
        self._conn_mgr.write(_do)


    def create_nodes_and_edges_bulk(
        self,
        nodes_to_create: list[dict],
        edges_to_create: list[dict]
    ) -> list[int]:
        """Creates multiple nodes and edges in a single SQLite transaction (WAL-friendly).

        Supports temporal fields and confidence_tag in each node/edge dict.
        """
        def _do(conn) -> list[int]:
            node_ids = []
            # Insert nodes
            for n in nodes_to_create:
                if n.get("node_type", "FACT") not in VALID_NODE_TYPES:
                    raise ValueError(f"Invalid node_type in bulk: {n.get('node_type')}")
                if n.get("status", "ACTIVE") not in VALID_STATUSES:
                    raise ValueError(f"Invalid status in bulk: {n.get('status')}")
                    
                tags_json = json.dumps(n.get("tags"), ensure_ascii=False) if n.get("tags") else None
                cur = conn.execute(
                    """INSERT INTO nodes
                       (project_uuid, label, summary, content, node_type, type, tags, file_hash, status,
                        valid_from_commit, valid_to_commit)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (n["project_uuid"], n["label"], n.get("summary"), n.get("content"),
                     n.get("node_type", "FACT"), n.get("type", "file"), tags_json,
                     n.get("file_hash"), n.get("status", "ACTIVE"),
                     n.get("valid_from_commit"), n.get("valid_to_commit"))
                )
                node_ids.append(cur.lastrowid)
                
            # Insert edges
            for e in edges_to_create:
                src_id = e["source_id"]
                tgt_id = e["target_id"]
                
                # Resolution of index references if passed as idx_0, idx_1 etc.
                if isinstance(src_id, str) and src_id.startswith("idx_"):
                    idx = int(src_id.split("_")[1])
                    src_id = node_ids[idx]
                if isinstance(tgt_id, str) and tgt_id.startswith("idx_"):
                    idx = int(tgt_id.split("_")[1])
                    tgt_id = node_ids[idx]
                    
                conn.execute(
                    """INSERT OR REPLACE INTO edges
                       (source_id, target_id, relation_type, weight,
                        valid_from_commit, valid_to_commit, confidence_tag)
                       VALUES (?,?,?,?,?,?,?)""",
                    (src_id, tgt_id, e.get("relation_type", "depends_on"), e.get("weight", 1.0),
                     e.get("valid_from_commit"), e.get("valid_to_commit"),
                     e.get("confidence_tag", "EXTRACTED"))
                )
            return node_ids
            
        return self._conn_mgr.write(_do)

    # ===================================================================
    # EDGES
    # ===================================================================

    def create_edge(
        self, source_id: int, target_id: int,
        relation_type: str = "depends_on", weight: float = 1.0,
        valid_from_commit: Optional[str] = None,
        valid_to_commit: Optional[str] = None,
        confidence_tag: str = "EXTRACTED",
    ) -> None:
        """Creates or updates an edge between two nodes.

        Args:
            valid_from_commit: Commit SHA in which the edge becomes valid.
            valid_to_commit: Commit SHA in which the edge ceases to be valid.
            confidence_tag: Confidence degree of the relation ('EXTRACTED'|'INFERRED'|'AMBIGUOUS').
        """
        def _do(conn, s, t, r, w, vfc, vtc, ct):
            conn.execute(
                """INSERT OR REPLACE INTO edges
                   (source_id, target_id, relation_type, weight,
                    valid_from_commit, valid_to_commit, confidence_tag)
                   VALUES (?,?,?,?,?,?,?)""",
                (s, t, r, w, vfc, vtc, ct))
        self._conn_mgr.write(
            _do, source_id, target_id, relation_type, weight,
            valid_from_commit, valid_to_commit, confidence_tag,
        )

    def get_edges_from(self, node_id: int) -> list[dict]:
        """Edges coming out of a node (source → targets)."""
        with self._conn_mgr.read() as conn:
            rows = conn.execute("SELECT * FROM edges WHERE source_id = ?", (node_id,)).fetchall()
        return [dict(r) for r in rows]

    def get_edges_to(self, node_id: int) -> list[dict]:
        """Edges arriving at a node (sources → target)."""
        with self._conn_mgr.read() as conn:
            rows = conn.execute("SELECT * FROM edges WHERE target_id = ?", (node_id,)).fetchall()
        return [dict(r) for r in rows]

    def get_edges_from_enriched(self, node_id: int) -> list[dict]:
        """Outgoing edges from a node enriched with target label and node_type."""
        sql = """
            SELECT e.*, n.label AS target_label, n.node_type AS target_node_type
            FROM edges e
            LEFT JOIN nodes n ON n.id = e.target_id
            WHERE e.source_id = ?
        """
        with self._conn_mgr.read() as conn:
            rows = conn.execute(sql, (node_id,)).fetchall()
        return [dict(r) for r in rows]

    def get_edges_to_enriched(self, node_id: int) -> list[dict]:
        """Incoming edges to a node enriched with source label and node_type."""
        sql = """
            SELECT e.*, n.label AS source_label, n.node_type AS source_node_type
            FROM edges e
            LEFT JOIN nodes n ON n.id = e.source_id
            WHERE e.target_id = ?
        """
        with self._conn_mgr.read() as conn:
            rows = conn.execute(sql, (node_id,)).fetchall()
        return [dict(r) for r in rows]

    def get_in_degree(self, node_id: int) -> int:
        """Counts incoming edges (in-degree) of a node."""
        with self._conn_mgr.read() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM edges WHERE target_id = ?", (node_id,)).fetchone()
        return row["c"] if row else 0

    def delete_edge(
        self, source_id: int, target_id: int, relation_type: Optional[str] = None
    ) -> None:
        """Removes an edge (or all edges between source and target if relation_type is None)."""
        def _do(conn, s, t, r):
            if r is None:
                conn.execute("DELETE FROM edges WHERE source_id = ? AND target_id = ?", (s, t))
            else:
                conn.execute(
                    "DELETE FROM edges WHERE source_id = ? AND target_id = ? AND relation_type = ?",
                    (s, t, r),
                )
        self._conn_mgr.write(_do, source_id, target_id, relation_type)

    # ===================================================================
    # TRAJECTORIES
    # ===================================================================

    def create_trajectory(
        self, project_uuid: str, prompt_origem: str, tentativa_execucao: str,
        erro_encontrado: Optional[str] = None, solucao_aplicada: Optional[str] = None,
        status: str = "ACTIVE",
    ) -> int:
        """Registers an episodic trajectory (Learning Loop)."""
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid status: '{status}'")

        def _do(conn, pu, po, te, ee, sa, st):
            cur = conn.execute(
                """INSERT INTO trajectories
                   (project_uuid, prompt_origem, tentativa_execucao, erro_encontrado, solucao_aplicada, status)
                   VALUES (?,?,?,?,?,?)""",
                (pu, po, te, ee, sa, st))
            return cur.lastrowid
        return self._conn_mgr.write(_do, project_uuid, prompt_origem, tentativa_execucao,
                                     erro_encontrado, solucao_aplicada, status)

    def get_trajectories(self, project_uuid: str, status: Optional[str] = None) -> list[dict]:
        """Lists trajectories of a project with optional status filter."""
        sql = "SELECT * FROM trajectories WHERE project_uuid = ?"
        params: list[Any] = [project_uuid]
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY created_at DESC"
        with self._conn_mgr.read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def decay_trajectory(self, trajectory_id: int, new_status: str) -> bool:
        """Delegates to GraphLogic (state machine with validation)."""
        return self._logic.decay_trajectory(trajectory_id, new_status)

    # ===================================================================
    # COMMIT LOG (aligned with concierge_commit)
    # ===================================================================

    def create_commit(
        self,
        project_uuid: str,
        phase: str,
        technical_changes: str,
        updated_pointers: Optional[list[str]] = None,
        revisor_approved: bool = False,
        partial_audit: bool = False,
        source_client: Optional[str] = None,
        decisions: Optional[list[str]] = None,
        discarded: Optional[list[str]] = None,
        next_steps: Optional[list[str]] = None,
    ) -> int:
        """Registers an audited memory commit (with optional cross-chat hand-off).

        Validation:
            - technical_changes is always mandatory and non-empty.
            - updated_pointers is required when no structured hand-off fields
              (decisions/discarded/next_steps/source_client) are provided AND
              the project currently has active nodes.
        """
        if not technical_changes or not str(technical_changes).strip():
            raise CommitValidationError("technical_changes is mandatory and cannot be empty.")

        def _clean_str_list(items: Optional[list[str]]) -> list[str]:
            if not items:
                return []
            return [str(x).strip() for x in items if str(x).strip()]

        clean_client: Optional[str] = (
            source_client.strip() if isinstance(source_client, str) and source_client.strip() else None
        )
        has_handoff_lists = (
            decisions is not None or discarded is not None or next_steps is not None
        )
        handoff_json: Optional[str] = None
        if has_handoff_lists:
            handoff_payload = {
                "decisions": _clean_str_list(decisions),
                "discarded": _clean_str_list(discarded),
                "next_steps": _clean_str_list(next_steps),
            }
            handoff_json = json.dumps(handoff_payload, ensure_ascii=False)

        pointers = list(updated_pointers) if updated_pointers else []
        has_handoff = handoff_json is not None or clean_client is not None

        if not pointers and not has_handoff:
            with self._conn_mgr.read() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM nodes WHERE project_uuid = ? AND status = 'ACTIVE'",
                    (project_uuid,),
                ).fetchone()
                active_nodes = int(row["cnt"]) if row else 0
            if active_nodes > 0:
                raise CommitValidationError("updated_pointers is mandatory and cannot be empty.")

        pointers_json = json.dumps(pointers, ensure_ascii=False)

        def _do(conn, pu, ph, tc, up, ra, pa, sc, hj):
            cur = conn.execute(
                """INSERT INTO commit_log
                   (project_uuid, phase, technical_changes, updated_pointers,
                    revisor_approved, partial_audit, source_client, handoff_json)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (pu, ph, tc, up, int(ra), int(pa), sc, hj))
            return cur.lastrowid

        return self._conn_mgr.write(
            _do,
            project_uuid,
            phase,
            technical_changes,
            pointers_json,
            revisor_approved,
            partial_audit,
            clean_client,
            handoff_json,
        )

    def get_recent_commits(self, project_uuid: str, limit: int = 5) -> list[dict]:
        """Returns the N most recent commits of a project (with deserialized handoff)."""
        with self._conn_mgr.read() as conn:
            rows = conn.execute(
                "SELECT * FROM commit_log WHERE project_uuid = ? ORDER BY created_at DESC, id DESC LIMIT ?",
                (project_uuid, limit)).fetchall()
        results = []
        for r in rows:
            d = dict(r)
            if d.get("updated_pointers"):
                try:
                    d["updated_pointers"] = json.loads(d["updated_pointers"])
                except (json.JSONDecodeError, TypeError):
                    pass
            raw_handoff = d.get("handoff_json")
            if raw_handoff:
                try:
                    parsed = json.loads(raw_handoff)
                    d["handoff"] = parsed if isinstance(parsed, dict) else None
                except (json.JSONDecodeError, TypeError):
                    d["handoff"] = None
            else:
                d["handoff"] = None
            d.setdefault("source_client", None)
            results.append(d)
        return results

    def get_summarized_nodes(self, project_uuid: str, limit: int = 20) -> list[dict]:
        """Returns active project nodes with non-empty summaries (never loads raw content)."""
        eff_limit = max(0, int(limit))
        if eff_limit == 0:
            return []
        with self._conn_mgr.read() as conn:
            rows = conn.execute(
                """
                SELECT id, label, node_type, summary, last_commit_at, last_accessed
                FROM nodes
                WHERE project_uuid = ?
                  AND status = 'ACTIVE'
                  AND valid_to_commit IS NULL
                  AND summary IS NOT NULL
                  AND trim(summary) != ''
                ORDER BY
                  CASE WHEN last_commit_at IS NOT NULL THEN 0 ELSE 1 END,
                  last_commit_at DESC,
                  CASE UPPER(node_type)
                    WHEN 'MODULE' THEN 1
                    WHEN 'CLASS' THEN 2
                    WHEN 'FUNCTION' THEN 3
                    WHEN 'METHOD' THEN 4
                    ELSE 5
                  END,
                  id DESC
                LIMIT ?
                """,
                (project_uuid, eff_limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_projects_overview(self) -> list[dict]:
        """Returns a compact overview of all registered projects for global wake-up."""
        with self._conn_mgr.read() as conn:
            rows = conn.execute(
                """
                SELECT
                    p.uuid,
                    p.folder_name,
                    p.primary_wing,
                    p.privacy_level,
                    p.summary,
                    p.updated_at,
                    (SELECT MAX(c.created_at) FROM commit_log c WHERE c.project_uuid = p.uuid) AS last_commit_at,
                    (SELECT COUNT(*) FROM commit_log c WHERE c.project_uuid = p.uuid) AS commits_count,
                    (SELECT COUNT(*) FROM nodes n WHERE n.project_uuid = p.uuid AND n.status = 'ACTIVE') AS nodes_count
                FROM projects p
                ORDER BY COALESCE(last_commit_at, p.updated_at) DESC, p.folder_name ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    # ===================================================================
    # REFERENCE WINGS
    # ===================================================================

    def add_reference_wing(self, project_uuid: str, wing_name: str) -> None:
        """Adds a Reference Wing to the project."""
        def _do(conn, pu, wn):
            conn.execute("INSERT OR IGNORE INTO reference_wings (project_uuid, wing_name) VALUES (?,?)", (pu, wn))
        self._conn_mgr.write(_do, project_uuid, wing_name)

    def get_reference_wings(self, project_uuid: str) -> list[str]:
        """Lists Reference Wings of a project."""
        with self._conn_mgr.read() as conn:
            rows = conn.execute("SELECT wing_name FROM reference_wings WHERE project_uuid = ?", (project_uuid,)).fetchall()
        return [r["wing_name"] for r in rows]

    def remove_reference_wing(self, project_uuid: str, wing_name: str) -> None:
        """Removes a Reference Wing."""
        def _do(conn, pu, wn):
            conn.execute("DELETE FROM reference_wings WHERE project_uuid = ? AND wing_name = ?", (pu, wn))
        self._conn_mgr.write(_do, project_uuid, wing_name)

    # ===================================================================
    # INTELLIGENCE (delegated to GraphLogic)
    # ===================================================================

    def compute_centrality(self, node_id: int) -> float:
        """Normalized centrality: min(in_degree/10, 1.0)."""
        return self._logic.compute_centrality(node_id)

    def compute_recency_score(self, node_id: int) -> float:
        """Recency score: max(e^(-λ×t), 0.01)."""
        return self._logic.compute_recency_score(node_id)

    def fts_search(
        self,
        query: str,
        project_uuid: Optional[str] = None,
        node_type: Optional[str] = None,
        limit: int = 20,
        node_types: Optional[list[str]] = None,
        project_uuids: Optional[list[str]] = None,
    ) -> list[dict]:
        """FTS5 search with normalized BM25 (concierge_search - frequency component)."""
        return self._logic.fts_search(
            query,
            project_uuid,
            node_type,
            limit,
            node_types=node_types,
            project_uuids=project_uuids,
        )

    def hybrid_search_score(self, node_id: int, vector_score: float, fts_score: float) -> dict:
        """Individual hybrid score: 0.50×vet + 0.25×fts + 0.25×max(rec,cent)."""
        return self._logic.hybrid_search_score(node_id, vector_score, fts_score)

    def hybrid_search_score_batch(self, candidates: list[dict]) -> list[dict]:
        """Hybrid score in batch — used by concierge_search."""
        return self._logic.hybrid_search_score_batch(candidates)

    def fts_rebuild(self) -> None:
        """Rebuilds the FTS5 index (post massive concierge_mine)."""
        self._logic.fts_rebuild()

    def get_dependency_tree(self, start_node_id: int, max_depth: int = 10) -> list[dict]:
        """CTE: dependency tree with anti-loop protection."""
        return self._logic.get_dependency_tree(start_node_id, max_depth)

    def get_reverse_dependency_tree(self, start_node_id: int, max_depth: int = 10) -> list[dict]:
        """Reverse CTE: who depends on this node."""
        return self._logic.get_reverse_dependency_tree(start_node_id, max_depth)

    def get_project_stats(self, project_uuid: str) -> dict:
        """Complete statistics of a project."""
        return self._logic.get_project_stats(project_uuid)

    def get_last_commit_phase(self, project_uuid: str) -> Optional[str]:
        """Phase of the most recent commit."""
        return self._logic.get_last_commit_phase(project_uuid)

    def bulk_decay_stale_trajectories(self, project_uuid: str, stale_threshold_days: int = 30) -> int:
        """Mass decay for the Background Janitor."""
        return self._logic.bulk_decay_stale_trajectories(project_uuid, stale_threshold_days)

    def search_symbols(self, query: str, project_uuid: Optional[str] = None, limit: int = 20) -> list[dict]:
        """Searches for indexed classes, methods, and functions using FTS5 + LIKE fallback."""
        if not query or not isinstance(query, str):
            return []
        cleaned = query.strip()
        if not cleaned or limit <= 0:
            return []

        q_lower = cleaned.lower()
        base_filter = (
            "n.status = 'ACTIVE' "
            "AND n.valid_to_commit IS NULL "
            "AND (n.node_type IN ('CLASS', 'FUNCTION', 'METHOD') "
            "OR LOWER(n.type) IN ('class', 'function', 'method'))"
        )
        type_order = (
            "CASE UPPER(COALESCE(NULLIF(n.node_type, ''), n.type)) "
            "WHEN 'CLASS' THEN 1 WHEN 'FUNCTION' THEN 2 WHEN 'METHOD' THEN 3 ELSE 4 END, n.id"
        )
        fetch_limit = max(int(limit) * 3, 100)

        merged: dict[int, dict] = {}

        # Step 1: FTS5 label query (safe tokenized literals)
        tokens = re.findall(r"\w+", cleaned, flags=re.UNICODE)
        if tokens:
            escaped_tokens = ['"' + t.replace('"', '""') + '"' for t in tokens]
            if len(escaped_tokens) == 1:
                match_expr = f"label : {escaped_tokens[0]}"
            else:
                match_expr = "label : (" + " AND ".join(escaped_tokens) + ")"

            fts_sql = (
                "SELECT n.id, n.label, n.type, n.node_type, n.project_uuid, n.file_hash, n.summary "
                "FROM nodes_fts f "
                "JOIN nodes n ON n.id = f.rowid "
                f"WHERE nodes_fts MATCH ? AND {base_filter}"
            )
            fts_params: list[Any] = [match_expr]
            if project_uuid:
                fts_sql += " AND n.project_uuid = ?"
                fts_params.append(project_uuid)
            fts_sql += f" ORDER BY {type_order} LIMIT ?"
            fts_params.append(fetch_limit)

            try:
                fts_rows = self._conn_mgr.execute_raw_read(fts_sql, tuple(fts_params))
            except sqlite3.OperationalError:
                fts_rows = []

            for r in fts_rows:
                merged[r["id"]] = r

        # Step 2: Parameterized LIKE fallback for camelCase, qualified names, and substrings
        if len(merged) < fetch_limit:
            escaped_like = (
                q_lower.replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            like_pattern = f"%{escaped_like}%"
            like_sql = (
                "SELECT n.id, n.label, n.type, n.node_type, n.project_uuid, n.file_hash, n.summary "
                "FROM nodes n "
                f"WHERE {base_filter} "
                "AND LOWER(n.label) LIKE ? ESCAPE '\\'"
            )
            like_params: list[Any] = [like_pattern]
            if project_uuid:
                like_sql += " AND n.project_uuid = ?"
                like_params.append(project_uuid)
            like_sql += f" ORDER BY {type_order} LIMIT ?"
            like_params.append(fetch_limit)

            like_rows = self._conn_mgr.execute_raw_read(like_sql, tuple(like_params))
            for r in like_rows:
                merged.setdefault(r["id"], r)

        if not merged:
            return []

        type_rank = {"CLASS": 1, "FUNCTION": 2, "METHOD": 3}

        def _priority_key(row: dict) -> tuple[int, int, int, int]:
            label = str(row.get("label") or "")
            label_l = label.lower()
            sym_name = label_l.rsplit("::", 1)[-1]
            short_name = sym_name.rsplit(".", 1)[-1]

            if label_l == q_lower or sym_name == q_lower or short_name == q_lower:
                tier = 0
            elif sym_name.startswith(q_lower) or short_name.startswith(q_lower):
                tier = 1
            elif q_lower in sym_name:
                tier = 2
            else:
                tier = 3

            nt = str(row.get("node_type") or row.get("type") or "").upper()
            return (tier, type_rank.get(nt, 4), len(label), int(row["id"]))

        ordered = sorted(merged.values(), key=_priority_key)
        return ordered[:limit]

    def get_callers(self, symbol_id: int) -> list[dict]:
        """Returns all active nodes that call the specified symbol (relation_type='calls')."""
        sql = """
            SELECT n.id, n.label, n.type, n.node_type, n.project_uuid, e.relation_type
            FROM edges e
            JOIN nodes n ON e.source_id = n.id
            WHERE e.target_id = ?
              AND e.relation_type = 'calls'
              AND e.valid_to_commit IS NULL
              AND n.status = 'ACTIVE'
              AND n.valid_to_commit IS NULL
            ORDER BY n.id
        """
        return self._conn_mgr.execute_raw_read(sql, (symbol_id,))


    # ===================================================================
    # ENCAPSULATION — Public API for JanitorService (Patch 2)
    # ===================================================================

    def is_write_queue_empty(self) -> bool:
        """Returns True if the write queue (SerializedWriteQueue) has no pending jobs.

        Replaces direct access to _conn_mgr._write_queue._queue.empty() in Janitor.
        """
        return self._conn_mgr.is_write_queue_empty()

    def execute_read_sql(self, sql: str, params: tuple = ()) -> list[dict]:
        """Executes arbitrary read SQL and returns a list of dicts.

        Allows JanitorService to make complex queries (WITH RECURSIVE,
        JOIN with FTS5, etc.) without needing to access self._conn_mgr directly.

        Args:
            sql: SQL query for reading (SELECT / WITH RECURSIVE).
            params: Positional parameters for the query.

        Returns:
            List of dictionaries with the results.
        """
        return self._conn_mgr.execute_raw_read(sql, params)

    # ===================================================================
    # USER CORE MEMORY — Complete CRUD (Patch 1)
    # ===================================================================

    _VALID_SCOPE_TYPES: frozenset[str] = VALID_SCOPE_TYPES

    def set_core_memory(
        self,
        scope_type: str,
        scope_id: str,
        block_label: str,
        content: str,
    ) -> int:
        """Writes or updates a block of user/session core memory.

        Uses INSERT OR REPLACE to ensure block_label is unique per scope.

        Args:
            scope_type: Scope type — 'user', 'session', 'agent' or 'org'.
            scope_id: Scope identifier (e.g. user UUID, session UUID).
            block_label: Label of the memory block (e.g. 'preferred_language').
            content: Content of the memory block.

        Returns:
            The id of the inserted or replaced record.

        Raises:
            ValueError: If scope_type is invalid or required fields are empty.
        """
        if scope_type not in self._VALID_SCOPE_TYPES:
            raise ValueError(f"Invalid scope_type: '{scope_type}'. Accepted: {sorted(self._VALID_SCOPE_TYPES)}")
        if not scope_id or not scope_id.strip():
            raise ValueError("scope_id cannot be empty.")
        if not block_label or not block_label.strip():
            raise ValueError("block_label cannot be empty.")

        def _write(conn: "sqlite3.Connection") -> int:
            cursor = conn.execute(
                """INSERT OR REPLACE INTO user_core_memory
                   (scope_type, scope_id, block_label, content, updated_at)
                   VALUES (?, ?, ?, ?, datetime('now'))""",
                (scope_type, scope_id.strip(), block_label.strip(), content),
            )
            return cursor.lastrowid

        return self._conn_mgr.write(_write)

    def get_core_memory(
        self,
        scope_type: str,
        scope_id: str,
        block_label: str,
    ) -> Optional[dict]:
        """Returns a specific core memory block, or None if it doesn't exist.

        Args:
            scope_type: Scope type.
            scope_id: Scope identifier.
            block_label: Label of the memory block.

        Returns:
            Dict with the record columns, or None.
        """
        if scope_type not in self._VALID_SCOPE_TYPES:
            raise ValueError(f"Invalid scope_type: '{scope_type}'.")
        rows = self._conn_mgr.execute_raw_read(
            """SELECT id, scope_type, scope_id, block_label, content, updated_at
               FROM user_core_memory
               WHERE scope_type = ? AND scope_id = ? AND block_label = ?
               LIMIT 1""",
            (scope_type, scope_id.strip(), block_label.strip()),
        )
        return rows[0] if rows else None

    def list_core_memory_blocks(
        self,
        scope_type: str,
        scope_id: str,
    ) -> list[dict]:
        """Returns all core memory blocks for a scope.

        Args:
            scope_type: Scope type.
            scope_id: Scope identifier.

        Returns:
            List of dicts (can be empty).
        """
        if scope_type not in self._VALID_SCOPE_TYPES:
            raise ValueError(f"Invalid scope_type: '{scope_type}'.")
        return self._conn_mgr.execute_raw_read(
            """SELECT id, scope_type, scope_id, block_label, content, updated_at
               FROM user_core_memory
               WHERE scope_type = ? AND scope_id = ?
               ORDER BY block_label ASC""",
            (scope_type, scope_id.strip()),
        )
