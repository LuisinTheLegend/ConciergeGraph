"""tests/test_slice_4_2c_edges_polyglot_ast.py — TDD suite for Slice 4.2-C.

Covers:
  T1: Schema 3.9.0, composite PK (source_id, target_id, relation_type) on edges,
      atomic migration from legacy 3.8.x, idempotence, and preservation of custom PK (id).
  T2: Polyglot tree-sitter AST extraction (TS/TSX, JS, Go, Rust, Python),
      parse_quality accounting, calls/get_callers, and imports graph edges.
  T3: Controlled DEGRADED fallback when tree-sitter is unavailable (Python stays AST).
  T4: Optional extra [ast] isolation from core dependencies and non-duplicating
      get_dependency_tree / get_reverse_dependency_tree across multi-edge pairs.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import sys
from pathlib import Path
from typing import Optional

import pytest

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib  # type: ignore

from packaging.requirements import Requirement

from ingestion.crawler import CrawlResult, FileCategory
from ingestion.orchestrator import IngestionManager
from ingestion.parser import ChunkType, FileParser
from storage.base_backend import EmbeddingTier
from storage.logic import GraphLogic
from storage.schema import SchemaManager, TABLES_SQL
from storage.store import SqliteStore
from storage.vector_store import ChromaVectorStore


REPO_ROOT = Path(__file__).resolve().parent.parent


class _StubEmbedder:
    """Minimal deterministic stub embedder for offline ingestion tests."""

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


def _get_edges_pk_cols(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("PRAGMA table_info(edges)").fetchall()
    return [r[1] for r in sorted(rows, key=lambda x: x[5]) if r[5] > 0]


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_crawl_result(root: Path, rel_path: str, category: FileCategory = FileCategory.CODE) -> CrawlResult:
    abs_path = root / rel_path
    return CrawlResult(
        absolute_path=str(abs_path),
        relative_path=rel_path,
        file_hash=_sha256_file(abs_path),
        category=category,
        extension=abs_path.suffix.lower(),
        size_bytes=abs_path.stat().st_size,
    )


def _write_polyglot_fixture(repo_dir: Path) -> None:
    (repo_dir / "web").mkdir(parents=True, exist_ok=True)
    (repo_dir / "goapp" / "util").mkdir(parents=True, exist_ok=True)
    (repo_dir / "rustapp" / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "pyapp" / "pkg").mkdir(parents=True, exist_ok=True)

    # TS / TSX
    (repo_dir / "web" / "hooks.ts").write_text(
        "export interface GraphData {\n"
        "  nodes: number;\n"
        "}\n\n"
        "export type NodeId = string;\n\n"
        "export const useGraphData = (): GraphData => {\n"
        "  return { nodes: 1 };\n"
        "};\n",
        encoding="utf-8",
    )
    (repo_dir / "web" / "GraphCanvas.tsx").write_text(
        "export function GraphCanvas() {\n"
        "  return <div />;\n"
        "}\n",
        encoding="utf-8",
    )
    (repo_dir / "web" / "GraphView.tsx").write_text(
        'import React from "react";\n'
        'import { useGraphData } from "./hooks";\n'
        'import { GraphCanvas } from "./GraphCanvas";\n\n'
        "export const GraphView = () => {\n"
        "  const d = useGraphData();\n"
        "  return (\n"
        "    <div>\n"
        "      <GraphCanvas />\n"
        "      <span>{d.nodes}</span>\n"
        "    </div>\n"
        "  );\n"
        "};\n",
        encoding="utf-8",
    )

    # Go
    (repo_dir / "goapp" / "util" / "helper.go").write_text(
        "package util\n\n"
        "func Helper() int {\n"
        "    return 1\n"
        "}\n",
        encoding="utf-8",
    )
    (repo_dir / "goapp" / "service.go").write_text(
        "package main\n\n"
        "import (\n"
        '    "fmt"\n'
        '    "example.com/goapp/util"\n'
        ")\n\n"
        "type Service struct{}\n\n"
        "type Runner interface {\n"
        "    Handle()\n"
        "}\n\n"
        "func (s *Service) Handle() {\n"
        '    fmt.Println("hi")\n'
        "    util.Helper()\n"
        "}\n",
        encoding="utf-8",
    )

    # Rust
    (repo_dir / "rustapp" / "src" / "util.rs").write_text(
        "pub fn assist() -> i32 {\n"
        "    42\n"
        "}\n",
        encoding="utf-8",
    )
    (repo_dir / "rustapp" / "src" / "engine.rs").write_text(
        "use std::io;\n"
        "use crate::util;\n\n"
        "pub struct Engine;\n\n"
        "pub trait Runnable {\n"
        "    fn run(&self);\n"
        "}\n\n"
        "impl Engine {\n"
        "    pub fn step(&self) {\n"
        "        util::assist();\n"
        "    }\n\n"
        "    pub fn run(&self) {\n"
        "        self.step();\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    # Python
    (repo_dir / "pyapp" / "pkg" / "__init__.py").write_text(
        '"""Package marker."""\n',
        encoding="utf-8",
    )
    (repo_dir / "pyapp" / "pkg" / "helper.py").write_text(
        "def calc(x: int) -> int:\n"
        "    return x + 1\n",
        encoding="utf-8",
    )
    (repo_dir / "pyapp" / "app.py").write_text(
        "import os\n"
        "from pyapp.pkg.helper import calc\n\n"
        "class Runner:\n"
        "    def execute(self) -> int:\n"
        "        return calc(1)\n",
        encoding="utf-8",
    )

    # Structured docs/config
    (repo_dir / "README.md").write_text(
        "# Polyglot Repo\n\n## Overview\n\nTest fixture.\n",
        encoding="utf-8",
    )
    (repo_dir / "package.json").write_text(
        '{\n  "name": "polyglot-fixture",\n  "version": "1.0.0"\n}\n',
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# T1 — Schema 3.9.0 + composite PK on edges + atomic migration
# ---------------------------------------------------------------------------


def test_t1_schema_3_9_0_composite_pk_and_delete_edge(tmp_path: Path) -> None:
    raw_conn = sqlite3.connect(":memory:")
    try:
        raw_conn.executescript(TABLES_SQL)
        assert _get_edges_pk_cols(raw_conn) == ["source_id", "target_id", "relation_type"]
    finally:
        raw_conn.close()

    db_path = tmp_path / "fresh_390.db"
    conn = sqlite3.connect(str(db_path))
    try:
        mgr = SchemaManager(conn)
        assert mgr.SCHEMA_VERSION == "3.9.0"
        mgr.apply_full_schema()

        assert mgr.get_schema_version() == "3.9.0"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 309000
        assert _get_edges_pk_cols(conn) == ["source_id", "target_id", "relation_type"]

        idx_names = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert "idx_edges_relation" in idx_names
    finally:
        conn.close()

    store = SqliteStore(str(db_path))
    try:
        store.create_project("p1", "proj-edges")
        a = store.create_node("p1", "a.py", node_type="MODULE")
        b = store.create_node("p1", "b.py", node_type="MODULE")

        store.create_edge(a, b, relation_type="contains", weight=1.0)
        store.create_edge(a, b, relation_type="calls", weight=0.8)
        store.create_edge(a, b, relation_type="imports", weight=0.9)

        edges_from_a = store.get_edges_from(a)
        rel_types = {e["relation_type"] for e in edges_from_a}
        assert len(edges_from_a) == 3
        assert rel_types == {"contains", "calls", "imports"}

        # Delete only 'calls', preserving 'contains' and 'imports'
        store.delete_edge(a, b, relation_type="calls")
        remaining = {e["relation_type"] for e in store.get_edges_from(a)}
        assert remaining == {"contains", "imports"}

        # Retrocompatible delete_edge(a, b) removes all remaining edges between (a, b)
        store.delete_edge(a, b)
        assert store.get_edges_from(a) == []
    finally:
        store.close()


def test_t1_atomic_migration_from_legacy_3_8_2_and_custom_pk_guard(tmp_path: Path) -> None:
    # 1. Official legacy 3.8.2 schema (2-column PK on edges)
    legacy_db = tmp_path / "legacy_382.db"
    conn = sqlite3.connect(str(legacy_db))
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(
            """
            CREATE TABLE projects (
                uuid          TEXT PRIMARY KEY,
                folder_name   TEXT NOT NULL,
                primary_wing  TEXT NOT NULL DEFAULT 'geral',
                privacy_level TEXT NOT NULL DEFAULT 'PUBLIC',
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
                node_type     TEXT NOT NULL DEFAULT 'FACT',
                type          TEXT NOT NULL DEFAULT 'file',
                tags          TEXT,
                file_hash     TEXT,
                last_accessed TEXT,
                last_commit_at TEXT,
                status        TEXT NOT NULL DEFAULT 'ACTIVE',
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
                confidence_tag    TEXT NOT NULL DEFAULT 'EXTRACTED',
                PRIMARY KEY (source_id, target_id)
            );
            CREATE INDEX idx_edges_source ON edges(source_id);
            CREATE INDEX idx_edges_target ON edges(target_id);
            PRAGMA user_version = 308002;
            """
        )
        conn.execute("INSERT INTO projects (uuid, folder_name) VALUES ('p-leg', 'leg')")
        conn.execute("INSERT INTO nodes (id, project_uuid, label, node_type) VALUES (1, 'p-leg', 'a.py', 'MODULE')")
        conn.execute("INSERT INTO nodes (id, project_uuid, label, node_type) VALUES (2, 'p-leg', 'b.py', 'MODULE')")
        conn.execute(
            "INSERT INTO edges (source_id, target_id, relation_type, weight, valid_from_commit, valid_to_commit, confidence_tag) "
            "VALUES (1, 2, 'contains', 0.75, 'sha1', NULL, 'INFERRED')"
        )
        conn.commit()

        assert _get_edges_pk_cols(conn) == ["source_id", "target_id"]
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1

        mgr = SchemaManager(conn)
        mgr.apply_full_schema()

        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert mgr.get_schema_version() == "3.9.0"
        assert _get_edges_pk_cols(conn) == ["source_id", "target_id", "relation_type"]

        rows = conn.execute(
            "SELECT source_id, target_id, relation_type, weight, valid_from_commit, valid_to_commit, confidence_tag FROM edges"
        ).fetchall()
        assert rows == [(1, 2, "contains", 0.75, "sha1", None, "INFERRED")]

        # Now multiple relation_types on the same (source_id, target_id) work without overwriting
        conn.execute(
            "INSERT INTO edges (source_id, target_id, relation_type) VALUES (1, 2, 'imports')"
        )
        conn.commit()
        assert len(conn.execute("SELECT * FROM edges").fetchall()) == 2

        # Idempotent second call preserves all rows and PK
        mgr.apply_full_schema()
        assert _get_edges_pk_cols(conn) == ["source_id", "target_id", "relation_type"]
        assert len(conn.execute("SELECT * FROM edges").fetchall()) == 2
    finally:
        conn.close()

    # 2. Custom legacy schema with PRIMARY KEY (id) on edges MUST NOT be altered
    custom_db = tmp_path / "legacy_custom_pk_id.db"
    conn2 = sqlite3.connect(str(custom_db))
    try:
        conn2.executescript(
            """
            CREATE TABLE projects (
                uuid TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                root_path TEXT NOT NULL
            );
            CREATE TABLE nodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_uuid TEXT NOT NULL,
                label TEXT NOT NULL,
                node_type TEXT NOT NULL,
                status TEXT DEFAULT 'ACTIVE',
                content TEXT
            );
            CREATE TABLE edges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_uuid TEXT NOT NULL,
                source_id INTEGER NOT NULL,
                target_id INTEGER NOT NULL,
                relation_type TEXT NOT NULL
            );
            INSERT INTO projects (uuid, name, root_path) VALUES ('p1', 'proj1', '/tmp');
            INSERT INTO nodes (project_uuid, label, node_type) VALUES ('p1', 'mod.py', 'MODULE');
            INSERT INTO edges (project_uuid, source_id, target_id, relation_type) VALUES ('p1', 1, 1, 'contains');
            """
        )
        conn2.commit()
        SchemaManager(conn2).apply_full_schema()
        assert _get_edges_pk_cols(conn2) == ["id"]
        assert len(conn2.execute("SELECT * FROM edges").fetchall()) == 1
    finally:
        conn2.close()


# ---------------------------------------------------------------------------
# T2 — Polyglot tree-sitter AST + parse_quality + calls + imports edges
# ---------------------------------------------------------------------------


def test_t2_polyglot_ast_symbols_calls_and_imports_graph(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "true")

    repo_dir = tmp_path / "polyglot_repo"
    _write_polyglot_fixture(repo_dir)

    parser = FileParser()
    # Direct parser check across languages
    tsx_chunks = parser.parse(_make_crawl_result(repo_dir, "web/GraphView.tsx"))
    assert tsx_chunks
    assert all(c.parse_quality == "AST" for c in tsx_chunks)
    tsx_by_sym = {c.symbol_name: c for c in tsx_chunks}
    assert "GraphView" in tsx_by_sym
    assert tsx_by_sym["GraphView"].chunk_type == ChunkType.FUNCTION
    assert "useGraphData" in tsx_by_sym["GraphView"].calls
    assert "GraphCanvas" in tsx_by_sym["GraphView"].calls
    assert "div" not in tsx_by_sym["GraphView"].calls
    assert "span" not in tsx_by_sym["GraphView"].calls
    assert "./hooks" in tsx_by_sym["<module>"].imports
    assert "./GraphCanvas" in tsx_by_sym["<module>"].imports

    ts_chunks = parser.parse(_make_crawl_result(repo_dir, "web/hooks.ts"))
    assert all(c.parse_quality == "AST" for c in ts_chunks)
    ts_syms = {c.symbol_name: c.chunk_type for c in ts_chunks}
    assert ts_syms.get("GraphData") == ChunkType.CLASS
    assert ts_syms.get("NodeId") == ChunkType.CLASS
    assert ts_syms.get("useGraphData") == ChunkType.FUNCTION

    go_chunks = parser.parse(_make_crawl_result(repo_dir, "goapp/service.go"))
    assert all(c.parse_quality == "AST" for c in go_chunks)
    go_by_sym = {c.symbol_name: c for c in go_chunks}
    assert go_by_sym["Service"].chunk_type == ChunkType.CLASS
    assert go_by_sym["Runner"].chunk_type == ChunkType.CLASS
    assert go_by_sym["Service.Handle"].chunk_type == ChunkType.METHOD
    assert "Helper" in go_by_sym["Service.Handle"].calls
    assert "example.com/goapp/util" in go_by_sym["<module>"].imports

    rs_chunks = parser.parse(_make_crawl_result(repo_dir, "rustapp/src/engine.rs"))
    assert all(c.parse_quality == "AST" for c in rs_chunks)
    rs_by_sym = {c.symbol_name: c for c in rs_chunks}
    assert rs_by_sym["Engine"].chunk_type == ChunkType.CLASS
    assert rs_by_sym["Runnable"].chunk_type == ChunkType.CLASS
    assert rs_by_sym["Engine.step"].chunk_type == ChunkType.METHOD
    assert rs_by_sym["Engine.run"].chunk_type == ChunkType.METHOD
    assert "step" in rs_by_sym["Engine.run"].calls
    assert any("assist" in call for call in rs_by_sym["Engine.step"].calls)
    assert "crate::util" in rs_by_sym["<module>"].imports

    py_chunks = parser.parse(_make_crawl_result(repo_dir, "pyapp/app.py"))
    assert all(c.parse_quality == "AST" for c in py_chunks)
    py_by_sym = {c.symbol_name: c for c in py_chunks}
    assert py_by_sym["Runner"].chunk_type == ChunkType.CLASS
    assert py_by_sym["Runner.execute"].chunk_type == ChunkType.METHOD
    assert "calc" in py_by_sym["Runner.execute"].calls
    assert "pyapp.pkg.helper" in py_by_sym["<module>"].imports

    md_chunks = parser.parse(_make_crawl_result(repo_dir, "README.md", FileCategory.DOC))
    cfg_chunks = parser.parse(_make_crawl_result(repo_dir, "package.json", FileCategory.CONFIG))
    assert md_chunks and all(c.parse_quality == "STRUCTURED" for c in md_chunks)
    assert cfg_chunks and all(c.parse_quality == "STRUCTURED" for c in cfg_chunks)

    # Full IngestionManager.mine() end-to-end
    store = SqliteStore(str(tmp_path / "polyglot.db"))
    try:
        store.create_project("proj-poly", "polyglot_repo")
        vs = ChromaVectorStore(persist_dir=str(tmp_path / "chroma_poly"), collection_name="poly_col")
        mgr = IngestionManager(
            sqlite_store=store,
            vector_store=vs,
            embedding_manager=_StubEmbedder(),
            summarizer=None,
        )
        res = mgr.mine("proj-poly", str(repo_dir))
        assert res.parse_quality["AST"] > 0
        assert res.parse_quality["DEGRADED"] == 0
        assert res.parse_quality["STRUCTURED"] > 0
        d = res.to_dict()
        assert "parse_quality" in d
        assert d["parse_quality"] == res.parse_quality

        nodes = store.get_nodes_by_project("proj-poly")
        label_to_id = {n["label"].replace("\\", "/"): n["id"] for n in nodes}

        # Verify get_callers across TS/TSX, Go, Rust, Python
        use_graph_callers = {c["label"].replace("\\", "/") for c in store.get_callers(label_to_id["web/hooks.ts::useGraphData"])}
        assert "web/GraphView.tsx::GraphView" in use_graph_callers

        canvas_callers = {c["label"].replace("\\", "/") for c in store.get_callers(label_to_id["web/GraphCanvas.tsx::GraphCanvas"])}
        assert "web/GraphView.tsx::GraphView" in canvas_callers

        go_helper_callers = {c["label"].replace("\\", "/") for c in store.get_callers(label_to_id["goapp/util/helper.go::Helper"])}
        assert "goapp/service.go::Service.Handle" in go_helper_callers

        rs_step_callers = {c["label"].replace("\\", "/") for c in store.get_callers(label_to_id["rustapp/src/engine.rs::Engine.step"])}
        assert "rustapp/src/engine.rs::Engine.run" in rs_step_callers

        rs_assist_callers = {c["label"].replace("\\", "/") for c in store.get_callers(label_to_id["rustapp/src/util.rs::assist"])}
        assert "rustapp/src/engine.rs::Engine.step" in rs_assist_callers

        py_calc_callers = {c["label"].replace("\\", "/") for c in store.get_callers(label_to_id["pyapp/pkg/helper.py::calc"])}
        assert "pyapp/app.py::Runner.execute" in py_calc_callers

        # Verify 'imports' edges in SQLite
        with store._conn_mgr.read() as conn:
            import_pairs = {
                (r[0], r[1])
                for r in conn.execute(
                    "SELECT source_id, target_id FROM edges WHERE relation_type = 'imports'"
                ).fetchall()
            }

        assert (label_to_id["web/GraphView.tsx::<module>"], label_to_id["web/hooks.ts::<module>"]) in import_pairs
        assert (label_to_id["web/GraphView.tsx::<module>"], label_to_id["web/GraphCanvas.tsx::<module>"]) in import_pairs
        assert (label_to_id["goapp/service.go::<module>"], label_to_id["goapp/util/helper.go::<module>"]) in import_pairs
        assert (label_to_id["rustapp/src/engine.rs::<module>"], label_to_id["rustapp/src/util.rs::<module>"]) in import_pairs
        assert (label_to_id["pyapp/app.py::<module>"], label_to_id["pyapp/pkg/helper.py::<module>"]) in import_pairs
        assert all(s != t for s, t in import_pairs)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T3 — Controlled DEGRADED fallback without [ast]
# ---------------------------------------------------------------------------


def test_t3_degraded_fallback_without_tree_sitter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "true")
    monkeypatch.setitem(sys.modules, "tree_sitter", None)

    repo_dir = tmp_path / "fallback_repo"
    _write_polyglot_fixture(repo_dir)

    parser = FileParser()
    with caplog.at_level(logging.INFO, logger="grafo-concierge"):
        py_chunks = parser.parse(_make_crawl_result(repo_dir, "pyapp/app.py"))
        ts_chunks = parser.parse(_make_crawl_result(repo_dir, "web/GraphView.tsx"))
        go_chunks = parser.parse(_make_crawl_result(repo_dir, "goapp/service.go"))
        rs_chunks = parser.parse(_make_crawl_result(repo_dir, "rustapp/src/engine.rs"))

    assert py_chunks and all(c.parse_quality == "AST" for c in py_chunks)
    py_mod = [c for c in py_chunks if c.chunk_type == ChunkType.MODULE][0]
    assert "pyapp.pkg.helper" in py_mod.imports

    assert ts_chunks and all(c.parse_quality == "DEGRADED" for c in ts_chunks)
    assert go_chunks and all(c.parse_quality == "DEGRADED" for c in go_chunks)
    assert rs_chunks and all(c.parse_quality == "DEGRADED" for c in rs_chunks)

    store = SqliteStore(str(tmp_path / "fallback.db"))
    try:
        store.create_project("proj-fb", "fallback_repo")
        vs = ChromaVectorStore(persist_dir=str(tmp_path / "chroma_fb"), collection_name="fb_col")
        mgr = IngestionManager(
            sqlite_store=store,
            vector_store=vs,
            embedding_manager=_StubEmbedder(),
            summarizer=None,
            parser=FileParser(),
        )
        res = mgr.mine("proj-fb", str(repo_dir))
        assert res.parse_quality["DEGRADED"] > 0
        assert res.parse_quality["AST"] > 0
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T4 — Optional extra [ast] isolation & non-duplicating dependency tree
# ---------------------------------------------------------------------------


def test_t4_ast_extra_isolation_and_non_duplicating_dependency_tree(tmp_path: Path) -> None:
    with open(REPO_ROOT / "pyproject.toml", "rb") as f:
        pyproject = tomllib.load(f)

    project = pyproject["project"]
    core_names = {Requirement(d).name.lower().replace("_", "-") for d in project["dependencies"]}
    ast_pkgs = {
        "tree-sitter",
        "tree-sitter-python",
        "tree-sitter-javascript",
        "tree-sitter-typescript",
        "tree-sitter-go",
        "tree-sitter-rust",
    }
    assert not (core_names & ast_pkgs), f"tree-sitter leaked to core dependencies: {core_names & ast_pkgs}"

    extras = project.get("optional-dependencies", {})
    assert "ast" in extras
    ast_extra_names = {Requirement(d).name.lower().replace("_", "-") for d in extras["ast"]}
    assert ast_extra_names == ast_pkgs

    req_txt = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")
    for pkg in ast_pkgs:
        assert pkg not in req_txt

    # Multi-edge dependency tree deduplication (no combinatorial explosion)
    store = SqliteStore(str(tmp_path / "tree.db"))
    try:
        store.create_project("proj-tree", "tree")
        chain_ids = [store.create_node("proj-tree", f"n{i}.py", node_type="MODULE") for i in range(8)]
        for i in range(len(chain_ids) - 1):
            for rel in ("contains", "imports", "calls"):
                store.create_edge(chain_ids[i], chain_ids[i + 1], relation_type=rel)

        logic = GraphLogic(store._conn_mgr)
        dep_tree = logic.get_dependency_tree(chain_ids[0], max_depth=10)
        rev_tree = logic.get_reverse_dependency_tree(chain_ids[-1], max_depth=10)

        assert len(dep_tree) == len(chain_ids)
        assert [r["id"] for r in dep_tree] == chain_ids
        assert len(rev_tree) == len(chain_ids)
        assert len({r["id"] for r in rev_tree}) == len(chain_ids)
    finally:
        store.close()


def test_t2b_tsx_local_error_recovery_and_broken_syntax_fallback(tmp_path: Path) -> None:
    repo_dir = tmp_path / "tsx_recovery_repo"
    (repo_dir / "web").mkdir(parents=True, exist_ok=True)
    (repo_dir / "pyapp").mkdir(parents=True, exist_ok=True)

    (repo_dir / "web" / "MemoryBoard.tsx").write_text(
        'import React from "react";\n'
        'import { useGraphData } from "./hooks";\n'
        'import { GraphCanvas } from "./GraphCanvas";\n\n'
        "export function MemoryBoard() {\n"
        "  const data = useGraphData();\n"
        "  return (\n"
        "    <section>\n"
        "      <h1>Memória & Vetores</h1>\n"
        "      <GraphCanvas count={data.nodes} />\n"
        "    </section>\n"
        "  );\n"
        "}\n",
        encoding="utf-8",
    )
    (repo_dir / "web" / "Broken.tsx").write_text(
        "export function ((( { @@@\n",
        encoding="utf-8",
    )
    (repo_dir / "pyapp" / "broken.py").write_text(
        "def ((( :\n",
        encoding="utf-8",
    )

    parser = FileParser()

    recovered_chunks = parser.parse(_make_crawl_result(repo_dir, "web/MemoryBoard.tsx"))
    assert recovered_chunks
    assert all(c.parse_quality == "AST" for c in recovered_chunks)
    by_sym = {c.symbol_name: c for c in recovered_chunks}
    assert "MemoryBoard" in by_sym
    assert by_sym["MemoryBoard"].chunk_type == ChunkType.FUNCTION
    assert "useGraphData" in by_sym["MemoryBoard"].calls
    assert "GraphCanvas" in by_sym["MemoryBoard"].calls
    assert "./hooks" in by_sym["<module>"].imports
    assert "./GraphCanvas" in by_sym["<module>"].imports

    broken_tsx = parser.parse(_make_crawl_result(repo_dir, "web/Broken.tsx"))
    assert broken_tsx
    assert all(c.parse_quality == "DEGRADED" for c in broken_tsx)

    broken_py = parser.parse(_make_crawl_result(repo_dir, "pyapp/broken.py"))
    assert broken_py
    assert all(c.parse_quality == "DEGRADED" for c in broken_py)
