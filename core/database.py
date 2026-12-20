"""
core/database.py — SDD-SURVIVAL-02

SQLite Hybrid Connection Orchestrator.

Manages concurrent reads (SELECT) and delegates all mutations
(INSERT, UPDATE, DELETE) to the canonical ConnectionManager /
SerializedWriteQueue in storage/connection.py (WAL, busy_timeout,
PRAGMA foreign_keys=ON).

Architectural Pattern:
  - Reads: Thread-local connections via ConnectionManager.read()
  - Writes: Synchronous delegation to SerializedWriteQueue (single writer thread)
"""

from __future__ import annotations

import sqlite3
import threading
import weakref
from typing import Optional

from storage.connection import ConnectionManager


def _close_owned_connection_manager(conn_mgr: ConnectionManager) -> None:
    """Finalizer helper to close an owned ConnectionManager without retaining self."""
    try:
        conn_mgr.close()
    except Exception:
        pass


class ConciergeDatabaseManager:
    """
    Manages concurrent reads and serialized writes via the canonical
    storage.connection.ConnectionManager.

    Accepts either:
      - an injected shared ``connection_manager`` (e.g., from SqliteStore), or
      - a standalone ``db_path`` (creates and owns a dedicated ConnectionManager).
    """

    def __init__(
        self,
        db_path: Optional[str] = None,
        connection_manager: Optional[ConnectionManager] = None,
    ) -> None:
        if connection_manager is not None:
            self._conn_mgr = connection_manager
            self._owns_connection_manager = False
            self.db_path = (
                str(db_path)
                if db_path is not None
                else str(connection_manager._db_path)
            )
            self._finalizer: Optional[weakref.finalize] = None
        else:
            if not db_path:
                raise ValueError("db_path is required when connection_manager is not provided.")
            self.db_path = str(db_path)
            self._conn_mgr = ConnectionManager(self.db_path)
            self._owns_connection_manager = True
            self._finalizer = weakref.finalize(
                self, _close_owned_connection_manager, self._conn_mgr
            )
        self._start_lock = threading.Lock()
        self._closed = False
        self._init_tables()

    @property
    def connection_manager(self) -> ConnectionManager:
        """Returns the backing canonical ConnectionManager."""
        return self._conn_mgr

    def _init_tables(self) -> None:
        """No-op: Schema creation is managed exclusively by SchemaManager (storage/schema.py)."""
        pass

    def _ensure_started(self) -> None:
        """Lazily starts the owned writer queue on first write operation."""
        if self._closed:
            raise RuntimeError("ConciergeDatabaseManager is closed.")
        if self._owns_connection_manager:
            with self._start_lock:
                if self._closed:
                    raise RuntimeError("ConciergeDatabaseManager is closed.")
                if not self._conn_mgr._write_queue._started:
                    self._conn_mgr.start()

    def read_query(self, query: str, params: tuple = ()):
        """Fast concurrent read query via ConnectionManager thread-local connection."""
        if self._closed:
            raise RuntimeError("ConciergeDatabaseManager is closed.")
        with self._conn_mgr.read() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            return [tuple(row) for row in cursor.fetchall()]

    def execute_write(self, query: str, params: tuple = ()):
        """Safe write operation delegated to the canonical SerializedWriteQueue."""
        self._ensure_started()

        def _op(conn: sqlite3.Connection) -> int:
            cursor = conn.cursor()
            cursor.execute(query, params)
            return cursor.lastrowid

        try:
            last_id = self._conn_mgr.write(_op)
            return True, last_id
        except Exception as e:
            return False, str(e)

    def write_query(self, query: str, params: tuple = ()):
        """Safe write query delegating to execute_write."""
        return self.execute_write(query, params)

    def close(self) -> None:
        """Closes the backing ConnectionManager if owned by this instance."""
        self._closed = True
        if self._owns_connection_manager and self._finalizer is not None:
            self._finalizer()

    def __enter__(self) -> "ConciergeDatabaseManager":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
