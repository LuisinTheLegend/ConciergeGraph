"""tests/test_slice_4_2_1b_ignore_dryrun_tags.py — TDD suite for Slice 4.2.1-B.

Covers:
  T1: GitignoreParser layer & negation precedence + critical secret protection.
  T2: Default anti-noise ignores in ProjectCrawler (minified, sourcemaps, go.sum, generated .d.ts, etc.).
  T3: concierge_mine(..., dry_run=True) 100% read-only preflight + .conciergeignore impact.
  T4: auto_tag language scoping and regex precision (zero Go false positives for nextjs/express/react).
  T5: _MCP_INSTRUCTIONS concise dry_run + .conciergeignore guidance (<= 1050 chars).
"""

from __future__ import annotations

import hashlib
import inspect
from pathlib import Path
from typing import Optional

import pytest

import core.mcp_governor as _gov_mod
import interface.mcp_server as _mcp_mod
from core.mcp_governor import MCPToolGovernor
from core.middleware import GrafoConcierge
from ingestion.crawler import CrawlResult, FileCategory, GitignoreParser, ProjectCrawler
from ingestion.orchestrator import IngestionManager
from ingestion.parser import FileParser
from interface.mcp_server import GrafoConciergeServer
from storage.base_backend import EmbeddingTier
from storage.store import SqliteStore
from storage.vector_store import ChromaVectorStore


class _SpyEmbedder:
    """Stub embedder tracking embed_batch invocations without loading SentenceTransformer."""

    def __init__(self) -> None:
        self.tier = EmbeddingTier.FLASH
        self.dimensions = 384
        self.embed_batch_calls: int = 0

    def embed(self, text: str) -> Optional[list[float]]:
        if not text or not text.strip():
            return None
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        return [b / 255.0 for b in (digest * 12)[:384]]

    def embed_batch(self, texts: list[str]) -> list[Optional[list[float]]]:
        self.embed_batch_calls += 1
        return [self.embed(t) for t in texts]


class _SpyJanitor:
    """Spy janitor verifying dry_run never triggers write-lock signals."""

    def __init__(self) -> None:
        self.mine_start_called = False
        self.mine_end_called = False

    def signal_mine_start(self) -> None:
        self.mine_start_called = True

    def signal_mine_end(self) -> None:
        self.mine_end_called = True


def _make_isolated_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[GrafoConciergeServer, SqliteStore, _SpyEmbedder, _SpyJanitor]:
    monkeypatch.setattr(_mcp_mod, "db_manager", None)
    monkeypatch.setattr(_mcp_mod, "checkpointer", None)
    monkeypatch.setattr(_mcp_mod, "graph_rag", None)
    monkeypatch.setattr(_mcp_mod, "_gc", None)
    monkeypatch.setattr(_mcp_mod, "governor", None)
    monkeypatch.setattr(_gov_mod, "_shared_governor", MCPToolGovernor(default_state="PLANNING"))

    store = SqliteStore(str(tmp_path / "test_4_2_1b.db"))
    vs = ChromaVectorStore(
        persist_dir=str(tmp_path / "chroma_4_2_1b"),
        collection_name="col_4_2_1b",
    )
    embedder = _SpyEmbedder()
    manager = IngestionManager(
        sqlite_store=store,
        vector_store=vs,
        embedding_manager=embedder,
        crawler=ProjectCrawler(store),
        parser=FileParser(),
    )
    gc = GrafoConcierge(
        sqlite_store=store,
        vector_store=vs,
        embedding_manager=embedder,
        ingestion_manager=manager,
    )
    janitor = _SpyJanitor()
    server = GrafoConciergeServer(concierge=gc, janitor=janitor)
    return server, store, embedder, janitor


# ---------------------------------------------------------------------------
# T1 — Precedence in GitignoreParser + critical secret protection
# ---------------------------------------------------------------------------

def test_t1_gitignore_parser_precedence_and_secret_protection(tmp_path: Path) -> None:
    gitignore = tmp_path / ".gitignore"
    gitignore.write_text("!ui/public/libs/foo.js\n", encoding="utf-8")

    conciergeignore = tmp_path / ".conciergeignore"
    conciergeignore.write_text(
        "ui/public/libs/\n"
        "!keep_me.log\n"
        "!.env\n"
        "!.env.local\n"
        "!secret.pem\n"
        "!private.key\n"
        "!keys/id_rsa\n",
        encoding="utf-8",
    )

    # Without .conciergeignore, Layer 2 negation overrides Layer 1 default **/public/libs/**
    parser_no_ci = GitignoreParser()
    parser_no_ci.add_patterns(ProjectCrawler.DEFAULT_IGNORE_PATTERNS)
    parser_no_ci.load(str(gitignore))
    assert parser_no_ci.should_ignore("ui/public/libs/foo.js", is_dir=False) is False

    # With .conciergeignore (Layer 3), positive rule overrides .gitignore negation
    parser = GitignoreParser()
    parser.add_patterns(ProjectCrawler.DEFAULT_IGNORE_PATTERNS)
    parser.load(str(gitignore))
    parser.load(str(conciergeignore))

    assert parser.should_ignore("ui/public/libs/foo.js", is_dir=False) is True
    assert parser.should_ignore("keep_me.log", is_dir=False) is False
    assert parser.should_ignore("other.log", is_dir=False) is True

    # Critical secrets remain protected even if negated in .conciergeignore
    assert parser.should_ignore(".env", is_dir=False) is True
    assert parser.should_ignore(".env.local", is_dir=False) is True
    assert parser.should_ignore("secret.pem", is_dir=False) is True
    assert parser.should_ignore("private.key", is_dir=False) is True
    assert parser.should_ignore("keys/id_rsa", is_dir=False) is True

    # End-to-end verification with ProjectCrawler.crawl()
    repo = tmp_path / "repo"
    (repo / "ui" / "public" / "libs").mkdir(parents=True)
    (repo / "keys").mkdir(parents=True)
    (repo / ".gitignore").write_text("!ui/public/libs/foo.js\n", encoding="utf-8")
    (repo / ".conciergeignore").write_text(
        "ui/public/libs/\n!keep_me.log\n!.env\n!secret.pem\n!private.key\n!keys/id_rsa\n",
        encoding="utf-8",
    )
    (repo / "ui" / "public" / "libs" / "foo.js").write_text("console.log('lib');\n", encoding="utf-8")
    (repo / "keep_me.log").write_text("important log entry\n", encoding="utf-8")
    (repo / "other.log").write_text("noise log entry\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (repo / "secret.pem").write_text("CERT\n", encoding="utf-8")
    (repo / "private.key").write_text("KEY\n", encoding="utf-8")
    (repo / "keys" / "id_rsa").write_text("RSA\n", encoding="utf-8")
    (repo / "app.go").write_text("package main\nfunc main() {}\n", encoding="utf-8")

    store = SqliteStore(str(tmp_path / "crawl_t1.db"))
    try:
        store.create_project("proj-t1", "proj-t1")
        crawler = ProjectCrawler(store)
        report = crawler.crawl(str(repo), "proj-t1")
        collected = {f.relative_path for f in report.new_files}
        assert collected == {"app.go", "keep_me.log"}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T2 — Anti-noise defaults in ProjectCrawler
# ---------------------------------------------------------------------------

def test_t2_default_anti_noise_ignores(tmp_path: Path) -> None:
    repo = tmp_path / "repo_t2"
    noise_files = [
        "ui/public/libs/tinymce/model.min.js",
        "ui/public/libs/shablon/shablon.iife.js",
        "assets/vendor.min.js",
        "assets/widget.iife.js",
        "assets/app.bundle.js",
        "assets/app.min.css",
        "assets/app.js.map",
        "go.sum",
        "plugins/jsvm/internal/types/generated/types.d.ts",
        "third_party/lib.go",
        ".reversa/state.json",
        "_reversa_sdd/soul.md",
        ".agents/skills/x.md",
        ".claude/a.md",
        ".cursor/b.md",
    ]
    real_files = [
        "core/app.go",
        "src/manual.d.ts",
    ]

    for rel in noise_files + real_files:
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("// non-empty content\nexport const x = 1;\n", encoding="utf-8")

    store = SqliteStore(str(tmp_path / "crawl_t2.db"))
    try:
        store.create_project("proj-t2", "proj-t2")
        crawler = ProjectCrawler(store)
        report = crawler.crawl(str(repo), "proj-t2")
        collected = {f.relative_path for f in report.new_files}
        assert collected == {"core/app.go", "src/manual.d.ts"}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T3 — concierge_mine(..., dry_run=True) 100% read-only + .conciergeignore impact
# ---------------------------------------------------------------------------

def test_t3_dry_run_readonly_preflight_and_conciergeignore_effect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, store, embedder, janitor = _make_isolated_server(tmp_path, monkeypatch)
    try:
        # Verify MCP tool schema exposes dry_run=False
        tools = {t.name: t for t in server.mcp._tool_manager.list_tools()}
        assert len(tools) == 31
        mine_tool = tools["concierge_mine"]
        props = (mine_tool.parameters or {}).get("properties", {})
        assert "dry_run" in props
        sig = inspect.signature(mine_tool.fn)
        assert sig.parameters["dry_run"].default is False

        repo = tmp_path / "pocket_like"
        (repo / "core").mkdir(parents=True)
        (repo / "apis").mkdir(parents=True)
        (repo / "data").mkdir(parents=True)

        (repo / "core" / "app.go").write_text("package core\nfunc App() {}\n", encoding="utf-8")
        (repo / "core" / "db.go").write_text("package core\nfunc DB() {}\n", encoding="utf-8")
        (repo / "apis" / "router.go").write_text("package apis\nfunc Route() {}\n", encoding="utf-8")
        for i in range(1, 13):
            (repo / "core" / f"unit_{i:02d}_test.go").write_text(
                f"package core\nfunc TestUnit{i:02d}() {{}}\n",
                encoding="utf-8",
            )
        (repo / "data" / "huge_fixture.json").write_text(
            '{"items": ["' + ("x" * 115000) + '"]}\n',
            encoding="utf-8",
        )

        res = server._handle_mine(str(repo), "novo-projeto-inexistente", dry_run=True)

        assert res["success"] is True
        assert res["status"] == "dry_run"
        assert res["dry_run"] is True
        assert res["project_uuid"] is None
        assert res["has_conciergeignore"] is False
        assert res["files_eligible"] == 16
        assert res["estimated_bytes"] > 100 * 1024
        assert res["categories"]["code"] == 15
        assert res["categories"]["config"] == 1

        top_dirs = res["top_directories"]
        assert isinstance(top_dirs, list) and len(top_dirs) >= 3
        assert set(top_dirs[0].keys()) == {"dir", "files", "bytes"}
        assert top_dirs[0]["dir"] == "core"
        assert top_dirs[0]["files"] == 14

        ext_breakdown = res["extensions_breakdown"]
        assert ext_breakdown[".go"] == 15
        assert ext_breakdown[".json"] == 1

        suggestions = res["suggested_ignores"]
        assert isinstance(suggestions, list) and len(suggestions) > 0
        patterns = {s["pattern"]: s for s in suggestions}
        assert "*_test.go" in patterns
        assert patterns["*_test.go"]["files_affected"] == 12
        assert "data/huge_fixture.json" in patterns
        assert patterns["data/huge_fixture.json"]["files_affected"] == 1
        assert isinstance(res.get("advisory"), str)
        assert ".conciergeignore" in res["advisory"]

        # Strictly 0 writes, 0 embeddings, 0 janitor signals
        assert store.list_projects() == []
        row = store.execute_read_sql("SELECT COUNT(*) AS cnt FROM nodes")[0]
        assert row["cnt"] == 0
        assert embedder.embed_batch_calls == 0
        assert janitor.mine_start_called is False
        assert janitor.mine_end_called is False

        # Apply suggested ignore in .conciergeignore and verify second dry_run reflects it
        (repo / ".conciergeignore").write_text("*_test.go\n", encoding="utf-8")
        res2 = server._handle_mine(str(repo), "novo-projeto-inexistente", dry_run=True)
        assert res2["success"] is True
        assert res2["has_conciergeignore"] is True
        assert res2["files_eligible"] == 4
        assert store.list_projects() == []
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T4 — auto_tag precision & language scoping
# ---------------------------------------------------------------------------

def test_t4_auto_tag_no_false_positives_and_language_precision(tmp_path: Path) -> None:
    parser = FileParser()

    go_content = (
        "package main\n"
        "func walk(e *Event, rows *Rows) {\n"
        "    for rows.Next() {\n"
        "        _ = e.Next()\n"
        "        expr := dbx.Expression(\"express checkout\")\n"
        "        react_to_event(expr)\n"
        "        fastapi_like()\n"
        "    }\n"
        "}\n"
    )
    go_tags = parser._detect_tags(go_content, FileCategory.CODE, ext=".go")
    assert "nextjs" not in go_tags
    assert "express" not in go_tags
    assert "react" not in go_tags
    assert "fastapi" not in go_tags

    # Also verify FileParser.parse() passes ext properly
    go_file = tmp_path / "sample.go"
    go_file.write_text(go_content, encoding="utf-8")
    go_cr = CrawlResult(
        absolute_path=str(go_file),
        relative_path="sample.go",
        file_hash="hash-go",
        category=FileCategory.CODE,
        extension=".go",
        size_bytes=len(go_content.encode("utf-8")),
    )
    go_chunks = parser.parse(go_cr)
    assert len(go_chunks) >= 1
    for ch in go_chunks:
        assert "nextjs" not in ch.detected_tags
        assert "express" not in ch.detected_tags
        assert "react" not in ch.detected_tags

    # 2-arg backward compatibility must not trigger raw substring false positives
    legacy_tags = parser._detect_tags("e.Next(); dbx.Expression('express')", FileCategory.CODE)
    assert "nextjs" not in legacy_tags
    assert "express" not in legacy_tags

    # TSX with real Next.js + React imports
    tsx_content = (
        'import Link from "next/link";\n'
        'import React from "react";\n'
        'export default function Page() { return <Link href="/">Home</Link>; }\n'
    )
    tsx_tags = parser._detect_tags(tsx_content, FileCategory.CODE, ext=".tsx")
    assert "nextjs" in tsx_tags
    assert "react" in tsx_tags

    # TS with real Express import
    ts_content = (
        'import express from "express";\n'
        "const app = express();\n"
    )
    ts_tags = parser._detect_tags(ts_content, FileCategory.CODE, ext=".ts")
    assert "express" in ts_tags
    assert "fastapi" not in ts_tags

    # Python with real FastAPI import (comments mentioning next/express must NOT tag JS frameworks)
    py_content = (
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n"
        "# next express\n"
    )
    py_tags = parser._detect_tags(py_content, FileCategory.CODE, ext=".py")
    assert "fastapi" in py_tags
    assert "nextjs" not in py_tags
    assert "express" not in py_tags


# ---------------------------------------------------------------------------
# T5 — _MCP_INSTRUCTIONS compact and guides dry_run + .conciergeignore
# ---------------------------------------------------------------------------

def test_t5_mcp_instructions_mentions_dry_run_and_stays_compact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, store, _, _ = _make_isolated_server(tmp_path, monkeypatch)
    try:
        instructions = server.mcp.instructions
        assert isinstance(instructions, str)
        assert "dry_run" in instructions
        assert ".conciergeignore" in instructions
        assert len(instructions) <= 1050
    finally:
        store.close()
