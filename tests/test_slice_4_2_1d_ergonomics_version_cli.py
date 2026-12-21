"""tests/test_slice_4_2_1d_ergonomics_version_cli.py — TDD suite for Slice 4.2.1-D.

Covers:
  T1: concierge_load batch mode (node_ids, max 20) + enriched edges_out/edges_in.
  T2: scope_type="project" transparent alias in store_fact, list_facts & wake_up (zero schema migration).
  T3: concierge_commit node_summaries by numeric ID + strict project_uuid isolation + unmatched_keys.
  T4: core/version.py single source of truth (local pyproject.toml priority + Python 3.10 fallback).
  T5: CLI folder_name -> UUID resolution parity across all 6 remaining subcommands.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest

import core.mcp_governor as _gov_mod
import interface.cli as _cli_mod
import interface.mcp_server as _mcp_mod
import main as _main_mod
from core.mcp_governor import MCPToolGovernor
from core.middleware import GrafoConcierge
from ingestion.orchestrator import IngestionManager
from interface.mcp_server import GrafoConciergeServer
from storage.base_backend import EmbeddingTier, VectorSearchResult
from storage.schema import SchemaManager
from storage.store import SqliteStore

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib  # type: ignore

REPO_ROOT = Path(__file__).resolve().parent.parent


class _StubEmbedder:
    """Offline deterministic stub embedder."""

    def __init__(self) -> None:
        self.tier = EmbeddingTier.FLASH
        self.dimensions = 384

    def embed(self, text: str) -> Optional[list[float]]:
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        return [b / 255.0 for b in (digest * 12)[:384]]

    def embed_batch(self, texts: list[str]) -> list[Optional[list[float]]]:
        return [self.embed(t) for t in texts]


class _StubVectorStore:
    """Offline in-memory stub vector store supporting IngestionManager and HybridSearch."""

    BATCH_SIZE: int = 100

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

    def store_embeddings_batch(self, items: list[dict[str, Any]]) -> int:
        stored = 0
        for item in items:
            if item.get("embedding") is not None:
                self._stored[item["doc_id"]] = item
                stored += 1
        return stored

    def search(
        self,
        query_embedding: list[float],
        project_uuids: list[str],
        top_k: int = 10,
        filters: Optional[dict] = None,
    ) -> list[VectorSearchResult]:
        results: list[VectorSearchResult] = []
        allowed_projects = set(project_uuids)
        for doc_id, item in self._stored.items():
            meta = item.get("metadata") or {}
            proj = str(meta.get("project_uuid") or "")
            if allowed_projects and proj not in allowed_projects:
                continue
            if doc_id.startswith("node_"):
                try:
                    nid = int(doc_id.split("_", 1)[1])
                except ValueError:
                    continue
                results.append(
                    VectorSearchResult(
                        doc_id=doc_id,
                        node_id=nid,
                        project_uuid=proj,
                        score=0.9,
                        metadata=meta,
                    )
                )
        return results[:top_k]

    def delete(self, doc_id: str) -> None:
        self._stored.pop(doc_id, None)

    def delete_batch(self, doc_ids: list[str]) -> int:
        removed = 0
        for doc_id in doc_ids:
            if self._stored.pop(doc_id, None) is not None:
                removed += 1
        return removed

    def verify_sync(self, sqlite_node_ids: set[int]) -> list[str]:
        return []

    def count(self, project_uuid: Optional[str] = None) -> int:
        if not project_uuid:
            return len(self._stored)
        return sum(
            1
            for item in self._stored.values()
            if (item.get("metadata") or {}).get("project_uuid") == project_uuid
        )


def _make_isolated_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    db_name: str = "slice_421d.db",
) -> tuple[GrafoConciergeServer, GrafoConcierge, SqliteStore]:
    monkeypatch.setattr(_mcp_mod, "db_manager", None)
    monkeypatch.setattr(_mcp_mod, "checkpointer", None)
    monkeypatch.setattr(_mcp_mod, "graph_rag", None)
    monkeypatch.setattr(_mcp_mod, "_gc", None)
    monkeypatch.setattr(_mcp_mod, "governor", None)
    monkeypatch.setattr(_gov_mod, "_shared_governor", MCPToolGovernor(default_state="EXECUTION"))

    store = SqliteStore(str(tmp_path / db_name))
    vec = _StubVectorStore()
    emb = _StubEmbedder()
    ingestion = IngestionManager(store, vec, emb)  # type: ignore[arg-type]
    gc = GrafoConcierge(
        sqlite_store=store,
        vector_store=vec,  # type: ignore[arg-type]
        embedding_manager=emb,  # type: ignore[arg-type]
        ingestion_manager=ingestion,
    )
    server = GrafoConciergeServer(concierge=gc, janitor=None)
    return server, gc, store


# ---------------------------------------------------------------------------
# T1: concierge_load batch mode + enriched edges_out & edges_in
# ---------------------------------------------------------------------------

def test_t1_concierge_load_batch_and_enriched_edges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, gc, store = _make_isolated_env(tmp_path, monkeypatch, db_name="t1_load.db")
    try:
        project_uuid = gc.register_project("load-batch-repo")
        node_a = store.create_node(
            project_uuid=project_uuid,
            label="pkg/a.py::fn_a",
            node_type="FUNCTION",
            type_="function",
            content="def fn_a(): return fn_b()\n",
        )
        node_b = store.create_node(
            project_uuid=project_uuid,
            label="pkg/b.py::fn_b",
            node_type="CLASS",
            type_="class",
            content="class fn_b: pass\n",
        )
        node_c = store.create_node(
            project_uuid=project_uuid,
            label="pkg/c.py::<module>",
            node_type="MODULE",
            type_="module",
            content="from pkg.a import fn_a\n",
        )
        store.create_edge(node_a, node_b, relation_type="calls", weight=0.9)
        store.create_edge(node_c, node_a, relation_type="imports", weight=1.0)

        # Single mode remains 100% backward compatible and returns enriched edges_out + edges_in
        single_res = server._handle_load(node_id=node_a)
        assert single_res["success"] is True
        assert "duration_seconds" in single_res
        assert single_res["node"]["id"] == node_a
        assert len(single_res["edges_out"]) == 1
        assert len(single_res["edges_in"]) == 1
        assert single_res["node"]["edges_out"] == single_res["edges_out"]
        assert single_res["node"]["edges_in"] == single_res["edges_in"]

        out_edge = single_res["edges_out"][0]
        assert out_edge["source_id"] == node_a
        assert out_edge["target_id"] == node_b
        assert out_edge["relation_type"] == "calls"
        assert out_edge["target_label"] == "pkg/b.py::fn_b"
        assert out_edge["target_node_type"] == "CLASS"

        in_edge = single_res["edges_in"][0]
        assert in_edge["source_id"] == node_c
        assert in_edge["target_id"] == node_a
        assert in_edge["relation_type"] == "imports"
        assert in_edge["source_label"] == "pkg/c.py::<module>"
        assert in_edge["source_node_type"] == "MODULE"

        # Batch mode deduplicates preserving order and collects not_found
        batch_res = server._handle_load(node_ids=[node_a, node_b, 999999, node_a])
        assert batch_res["success"] is True
        assert batch_res["count"] == 2
        assert batch_res["not_found"] == [999999]
        assert [item["node"]["id"] for item in batch_res["nodes"]] == [node_a, node_b]
        assert batch_res["nodes"][0]["edges_out"][0]["target_label"] == "pkg/b.py::fn_b"
        assert batch_res["nodes"][0]["edges_in"][0]["source_label"] == "pkg/c.py::<module>"
        assert batch_res["nodes"][1]["edges_in"][0]["source_label"] == "pkg/a.py::fn_a"
        assert batch_res["nodes"][1]["edges_in"][0]["source_node_type"] == "FUNCTION"

        # Guardrails
        empty_res = server._handle_load(node_ids=[])
        assert empty_res["success"] is False
        assert "error" in empty_res

        too_many_res = server._handle_load(node_ids=list(range(1, 26)))
        assert too_many_res["success"] is False
        assert "20" in too_many_res["error"]

        neither_res = server._handle_load()
        assert neither_res["success"] is False
        assert "node_id" in neither_res["error"] and "node_ids" in neither_res["error"]

        bool_res = server._handle_load(node_ids=[True])  # type: ignore[list-item]
        assert bool_res["success"] is False

        # Tool schema exposes both parameters and _MCP_INSTRUCTIONS stays <= 1050 chars
        tools = {t.name: t for t in server.mcp._tool_manager.list_tools()}
        load_props = (tools["concierge_load"].parameters or {}).get("properties", {})
        assert "node_id" in load_props
        assert "node_ids" in load_props
        assert len(server.mcp.instructions) <= 1050
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T2: scope_type="project" transparent alias (zero schema migration)
# ---------------------------------------------------------------------------

def test_t2_project_scope_alias_without_schema_migration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, gc, store = _make_isolated_env(tmp_path, monkeypatch, db_name="t2_facts.db")
    try:
        assert SchemaManager.SCHEMA_VERSION == "4.0.0"
        project_uuid = gc.register_project("meu-proj")

        res_uuid = server._handle_store_fact(
            scope_type="project",
            scope_id=project_uuid,
            fact_statement="Uses SQLite WAL mode",
        )
        assert res_uuid["success"] is True
        assert res_uuid["scope_type"] == "project"
        assert res_uuid["effective_scope_type"] == "project"
        assert res_uuid["effective_scope_id"] == project_uuid
        assert res_uuid["decisions"][0]["fact_id"] >= 1

        res_name = server._handle_store_fact(
            scope_type="project",
            scope_id="meu-proj",
            fact_statement="Zero schema migration in v4.2.1",
        )
        assert res_name["success"] is True
        assert res_name["effective_scope_type"] == "project"
        assert res_name["effective_scope_id"] == project_uuid

        listed_by_name = server._handle_list_facts(scope_type="project", scope_id="meu-proj")
        listed_by_uuid = server._handle_list_facts(scope_type="project", scope_id=project_uuid)
        assert listed_by_name["success"] is True
        assert listed_by_uuid["success"] is True
        assert listed_by_name["facts_count"] == 2
        assert listed_by_uuid["facts_count"] == 2
        statements = {f["fact_statement"] for f in listed_by_name["facts"]}
        assert statements == {
            "Uses SQLite WAL mode",
            "Zero schema migration in v4.2.1",
        }

        # Surfacing in wake_up (direct & MCP)
        wakeup_facts = {f["fact_statement"] for f in gc.wake_up(project_uuid)["semantic_facts"]}
        assert statements <= wakeup_facts
        mcp_wakeup = server._handle_wakeup("meu-proj")
        assert mcp_wakeup["success"] is True
        assert statements <= {f["fact_statement"] for f in mcp_wakeup["semantic_facts"]}

        # Invalid scope error documents all accepted scopes
        invalid_store = server._handle_store_fact("invalid_scope", "meu-proj", "nope")
        invalid_list = server._handle_list_facts("invalid_scope", "meu-proj")
        for res in (invalid_store, invalid_list):
            assert res["success"] is False
            for valid_scope in ("project", "user", "session", "agent", "org"):
                assert valid_scope in res["error"]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T3: concierge_commit node_summaries by numeric ID + isolation + unmatched_keys
# ---------------------------------------------------------------------------

def test_t3_commit_node_summaries_by_numeric_id_and_unmatched_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, gc, store = _make_isolated_env(tmp_path, monkeypatch, db_name="t3_commit.db")
    try:
        proj_a = gc.register_project("proj-a")
        proj_b = gc.register_project("proj-b")

        id_in_a = store.create_node(
            project_uuid=proj_a,
            label="pkg/a.py::fn_a",
            node_type="FUNCTION",
            type_="function",
            content="def fn_a(): return 1\n",
        )
        mod_in_a = store.create_node(
            project_uuid=proj_a,
            label="mod.py::<module>",
            node_type="MODULE",
            type_="module",
            content="# mod\n",
        )
        id_in_b = store.create_node(
            project_uuid=proj_b,
            label="pkg/b.py::fn_b",
            node_type="FUNCTION",
            type_="function",
            content="def fn_b(): return 2\n",
        )

        res = server._handle_commit(
            proj_a,
            "build",
            "Write-back via numeric ID and path",
            ["mod.py"],
            None,
            {
                str(id_in_a): "Resumo via ID",
                "mod.py": "Resumo via path",
                str(id_in_b): "Ataque cross-project",
                "nao_existe.py": "Ghost",
            },
        )
        assert res["success"] is True
        assert res["summaries_updated"] == 2
        assert set(res["unmatched_keys"]) == {str(id_in_b), "nao_existe.py"}

        assert store.get_node(id_in_a)["summary"] == "Resumo via ID"
        assert store.get_node(mod_in_a)["summary"] == "Resumo via path"
        assert store.get_node(id_in_b)["summary"] is None

        fts_hits = store.fts_search("Resumo via ID", proj_a)
        assert any(hit["id"] == id_in_a for hit in fts_hits)

        # Backward compatibility: apply_node_summaries() continues returning list[int] by default
        compat_ids = gc.apply_node_summaries(proj_a, {str(id_in_a): "Resumo compat"})
        assert compat_ids == [id_in_a]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T4: core/version.py local priority vs installed wheel + Python 3.10 fallback
# ---------------------------------------------------------------------------

def test_t4_unified_version_local_priority_wheel_and_py310_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core import version as version_mod

    with open(REPO_ROOT / "pyproject.toml", "rb") as f:
        pyproject_version = tomllib.load(f)["project"]["version"]
    assert pyproject_version == "4.2.2"

    # 1. Local pyproject.toml beats stale importlib.metadata (e.g. 4.1.0 installed wheel)
    monkeypatch.setattr(importlib.metadata, "version", lambda _name: "4.1.0")
    assert version_mod.get_version() == "4.2.2"

    # 2. Missing local pyproject.toml simulates installed wheel -> falls back to metadata
    missing_toml = tmp_path / "missing" / "pyproject.toml"
    assert version_mod.get_version(pyproject_path=missing_toml) == "4.1.0"

    # 3. Missing both local pyproject.toml and package metadata -> 0.0.0-dev
    def _raise_not_found(_name: str) -> str:
        raise importlib.metadata.PackageNotFoundError(_name)

    monkeypatch.setattr(importlib.metadata, "version", _raise_not_found)
    assert version_mod.get_version(pyproject_path=missing_toml) == "0.0.0-dev"

    # 4. Python 3.10 regex fallback (without tomllib) parses [project] name & version accurately
    assert version_mod._read_local_pyproject_version(
        REPO_ROOT / "pyproject.toml",
        use_tomllib=False,
    ) == "4.2.2"

    foreign_toml = tmp_path / "foreign.toml"
    foreign_toml.write_text(
        '[project]\nname = "other-package"\nversion = "9.9.9"\n',
        encoding="utf-8",
    )
    assert version_mod._read_local_pyproject_version(foreign_toml, use_tomllib=False) is None

    # 5. All wrappers return unified version
    assert _main_mod._get_package_version() == "4.2.2"
    assert _mcp_mod._get_version() == "4.2.2"
    assert _cli_mod._get_version() == "4.2.2"


# ---------------------------------------------------------------------------
# T5: CLI folder_name -> UUID parity across all 6 remaining subcommands
# ---------------------------------------------------------------------------

def test_t5_cli_folder_name_resolution_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, gc, store = _make_isolated_env(tmp_path, monkeypatch, db_name="t5_cli.db")
    try:
        repo_dir = tmp_path / "demo-cli"
        repo_dir.mkdir(parents=True, exist_ok=True)
        (repo_dir / "app.py").write_text(
            "def compute_invoice(amount: float) -> float:\n"
            '    """Compute invoice total with tax."""\n'
            "    return round(amount * 1.1, 2)\n",
            encoding="utf-8",
        )
        (repo_dir / "helper.py").write_text(
            "from app import compute_invoice\n\n"
            "def run_invoice() -> float:\n"
            "    return compute_invoice(100.0)\n",
            encoding="utf-8",
        )

        project_uuid = gc.register_project("demo-cli", summary="CLI parity demo project")
        mine_res = gc.mine(project_uuid, str(repo_dir), summarize=False)
        assert mine_res["nodes_created"] > 0
        capsys.readouterr()

        # 1. cmd_wakeup
        _cli_mod.cmd_wakeup(SimpleNamespace(project="demo-cli"), gc, store)
        wakeup_payload = json.loads(capsys.readouterr().out)
        assert wakeup_payload["project"]["uuid"] == project_uuid
        assert wakeup_payload["stats"]["nodes"] > 0
        assert wakeup_payload["ast_skeleton"]["modules_count"] >= 2

        # 2. cmd_status
        _cli_mod.cmd_status(SimpleNamespace(project="demo-cli"), gc, store)
        status_payload = json.loads(capsys.readouterr().out)
        assert status_payload["project"]["uuid"] == project_uuid
        assert status_payload["stats"]["nodes"] > 0

        # 3. cmd_search
        _cli_mod.cmd_search(
            SimpleNamespace(
                query="invoice",
                project="demo-cli",
                top_k=5,
                node_type=None,
                refs=False,
                all_wings=False,
            ),
            gc,
            store,
        )
        search_payload = json.loads(capsys.readouterr().out)
        assert search_payload["results_count"] >= 1

        # 4. cmd_commit
        _cli_mod.cmd_commit(
            SimpleNamespace(
                project="demo-cli",
                phase="build",
                changes="CLI parity commit",
                pointers="app.py",
            ),
            gc,
            store,
        )
        commit_out = capsys.readouterr().out
        assert "Commit registered: id=" in commit_out
        assert len(store.get_recent_commits(project_uuid)) == 1

        # 5. cmd_resume
        _cli_mod.cmd_resume(SimpleNamespace(project="demo-cli"), gc, store)
        resume_out = capsys.readouterr().out.strip()
        assert "CLI parity demo project" in resume_out

        # 6. cmd_sync_vector
        _cli_mod.cmd_sync_vector(SimpleNamespace(project="demo-cli"), gc, store)
        sync_out = capsys.readouterr().out
        assert "demo-cli" in sync_out
        assert project_uuid in sync_out
        assert "[OK]" in sync_out
        assert "[ERROR]" not in sync_out

        # Non-existent project raises friendly ValueError
        with pytest.raises(ValueError, match="not found"):
            _cli_mod.cmd_wakeup(SimpleNamespace(project="nonexistent-cli-proj"), gc, store)
    finally:
        store.close()
