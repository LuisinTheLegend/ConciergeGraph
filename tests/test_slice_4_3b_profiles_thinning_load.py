"""tests/test_slice_4_3b_profiles_thinning_load.py — TDD suite for Slice 4.3-B.

Covers:
  1. GRAFO_TOOL_PROFILE exposure matrix (full: 18/29/31, brain: 6/12/12, code: 11/18/18) + boot banner.
  2. Active fail-closed enforcement by profile in governed_call_tool (SecurityException) + BL-011 preservation.
  3. Invalid GRAFO_TOOL_PROFILE / tool_profile fails closed with ValueError.
  4. Schema thinning targets (brain/EXECUTION < 1500t, code/EXECUTION < 2200t) + full 31-tool contract preservation.
  5. Deduplication of edges_out/edges_in in concierge_load (single & batch modes).
  6. Single-batch last_accessed write in lazy_load_batch (exactly 1 write call for N nodes, 0 when all missing).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest

import core.mcp_governor as _gov_mod
import interface.mcp_server as _mcp_mod
import main as _main_mod
from core.mcp_governor import MCPToolGovernor, SecurityException
from core.middleware import GrafoConcierge
from ingestion.orchestrator import IngestionManager
from interface.mcp_server import GrafoConciergeServer
from storage.base_backend import EmbeddingTier, VectorSearchResult
from storage.store import SqliteStore

EXPECTED_BRAIN_READ_ONLY: frozenset[str] = frozenset({
    "concierge_wakeup",
    "concierge_search",
    "concierge_load",
    "concierge_list_projects",
    "concierge_list_facts",
    "concierge_get_memory",
})

EXPECTED_BRAIN_MUTATION: frozenset[str] = frozenset({
    "concierge_register",
    "concierge_commit",
    "concierge_store_fact",
    "concierge_set_memory",
    "concierge_feedback",
    "update_project",
})

EXPECTED_BRAIN: frozenset[str] = EXPECTED_BRAIN_READ_ONLY | EXPECTED_BRAIN_MUTATION

EXPECTED_CODE_EXTRA_READ_ONLY: frozenset[str] = frozenset({
    "search_symbols",
    "get_callers",
    "get_implementations",
    "concierge_get_call_chain",
    "concierge_status",
})

EXPECTED_CODE_EXTRA_MUTATION: frozenset[str] = frozenset({
    "concierge_mine",
})

EXPECTED_CODE: frozenset[str] = (
    EXPECTED_BRAIN | EXPECTED_CODE_EXTRA_READ_ONLY | EXPECTED_CODE_EXTRA_MUTATION
)

BASELINE_FULL_EXEC_COMPACT_TOKENS = 4123

# Exact pre-4.3-B contract: tool_name -> (sorted property names, sorted required names)
EXPECTED_31_TOOL_CONTRACT: dict[str, tuple[list[str], list[str]]] = {
    "add_reference_wing": (["project_identifier", "wing_name"], ["project_identifier", "wing_name"]),
    "agent_get_checkpoint": (["agent_id", "checkpoint_id", "session_id"], ["agent_id", "checkpoint_id", "session_id"]),
    "agent_list_checkpoints": (["agent_id", "session_id"], ["agent_id", "session_id"]),
    "agent_save_checkpoint": (
        ["agent_id", "checkpoint_id", "session_id", "state_dict"],
        ["agent_id", "checkpoint_id", "session_id", "state_dict"],
    ),
    "concierge_commit": (
        [
            "decisions",
            "discarded",
            "next_steps",
            "node_ids",
            "node_summaries",
            "phase",
            "project_uuid",
            "source_client",
            "technical_changes",
            "updated_pointers",
        ],
        ["phase", "project_uuid", "technical_changes"],
    ),
    "concierge_feedback": (["fact_id", "revoke", "was_useful"], ["fact_id", "was_useful"]),
    "concierge_get_call_chain": (["depth_limit", "project_identifier", "start_node"], ["start_node"]),
    "concierge_get_memory": (["block_label", "scope_id", "scope_type"], ["scope_id", "scope_type"]),
    "concierge_list_facts": (["scope_id", "scope_type"], ["scope_id", "scope_type"]),
    "concierge_list_projects": ([], []),
    "concierge_load": (["node_id", "node_ids"], []),
    "concierge_mine": (
        ["auto_tag", "dry_run", "path", "project_identifier", "summarize", "time_budget_seconds"],
        ["path", "project_identifier"],
    ),
    "concierge_register": (["privacy_level", "project_path", "summary", "wing"], ["project_path"]),
    "concierge_resume": (["project_uuid"], ["project_uuid"]),
    "concierge_search": (
        ["all_wings", "include_references", "node_type", "node_types", "project_identifier", "query", "top_k"],
        ["query"],
    ),
    "concierge_set_memory": (
        ["block_label", "content", "scope_id", "scope_type"],
        ["block_label", "content", "scope_id", "scope_type"],
    ),
    "concierge_set_state": (["state_name"], ["state_name"]),
    "concierge_status": (["project_uuid"], []),
    "concierge_store_fact": (
        ["fact_statement", "scope_id", "scope_type", "supersedes_fact_id"],
        ["fact_statement", "scope_id", "scope_type"],
    ),
    "concierge_wakeup": (["focus_query", "include_global", "project_uuid", "token_budget"], []),
    "count_embeddings": (["project_identifier"], []),
    "delete_project": (["project_identifier"], ["project_identifier"]),
    "find_similar": (["all_wings", "include_references", "limit", "project_identifier"], ["project_identifier"]),
    "get_callers": (["symbol_id"], ["symbol_id"]),
    "get_full_topology": (["project_identifier"], []),
    "get_implementations": (["symbol_id"], ["symbol_id"]),
    "get_trajectories": (["project_identifier"], ["project_identifier"]),
    "remove_reference_wing": (["project_identifier", "wing_name"], ["project_identifier", "wing_name"]),
    "reset_collection": ([], []),
    "search_symbols": (["project_uuid", "query"], ["query"]),
    "update_project": (
        ["folder_name", "primary_wing", "privacy_level", "project_identifier", "summary"],
        ["project_identifier"],
    ),
}


class _StubEmbedder:
    def __init__(self) -> None:
        self.tier = EmbeddingTier.FLASH
        self.dimensions = 384

    def embed(self, text: str) -> Optional[list[float]]:
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        return [b / 255.0 for b in (digest * 12)[:384]]

    def embed_batch(self, texts: list[str]) -> list[Optional[list[float]]]:
        return [self.embed(t) for t in texts]


class _StubVectorStore:
    BATCH_SIZE: int = 100

    def __init__(self) -> None:
        self._available = True
        self._stored: dict[str, dict[str, Any]] = {}

    def health_check(self) -> bool:
        return True

    def get_all_stored_node_ids(self) -> set[int]:
        return set()

    def store_embeddings_batch(self, items: list[dict[str, Any]]) -> int:
        return 0

    def search(
        self,
        query_embedding: list[float],
        project_uuids: list[str],
        top_k: int = 10,
        filters: Optional[dict] = None,
    ) -> list[VectorSearchResult]:
        return []

    def delete(self, doc_id: str) -> None:
        self._stored.pop(doc_id, None)

    def delete_batch(self, doc_ids: list[str]) -> int:
        return 0

    def verify_sync(self, sqlite_node_ids: set[int]) -> list[str]:
        return []

    def count(self, project_uuid: Optional[str] = None) -> int:
        return len(self._stored)


def _make_isolated_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    db_name: str = "slice_43b.db",
    default_state: str = "PLANNING",
    max_state: Optional[str] = "MAINTENANCE",
    tool_profile: Optional[str] = None,
) -> tuple[GrafoConciergeServer, GrafoConcierge, SqliteStore]:
    monkeypatch.setattr(_mcp_mod, "db_manager", None)
    monkeypatch.setattr(_mcp_mod, "checkpointer", None)
    monkeypatch.setattr(_mcp_mod, "graph_rag", None)
    monkeypatch.setattr(_mcp_mod, "_gc", None)
    monkeypatch.setattr(_mcp_mod, "governor", None)

    gov = MCPToolGovernor(
        default_state=default_state,
        max_state=max_state,
        tool_profile=tool_profile,
    )
    monkeypatch.setattr(_gov_mod, "_shared_governor", gov)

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
# 1. Profile exposure matrix + main.py boot banner
# ---------------------------------------------------------------------------

def test_profile_exposure_matrix_and_defaults(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unset / blank / whitespace env resolves to "full"
    for env_val in (None, "", "   "):
        if env_val is None:
            monkeypatch.delenv("GRAFO_TOOL_PROFILE", raising=False)
        else:
            monkeypatch.setenv("GRAFO_TOOL_PROFILE", env_val)
        gov = MCPToolGovernor(default_state="PLANNING", max_state="MAINTENANCE")
        assert gov.tool_profile == "full"

    assert len(EXPECTED_BRAIN) == 12
    assert len(EXPECTED_CODE) == 18
    assert set(MCPToolGovernor.TOOL_PROFILES.keys()) == {"full", "brain", "code"}
    assert MCPToolGovernor.TOOL_PROFILES["brain"] == EXPECTED_BRAIN
    assert MCPToolGovernor.TOOL_PROFILES["code"] == EXPECTED_CODE
    assert len(MCPToolGovernor.TOOL_PROFILES["full"]) == 31

    # Verify passive disclosure intersection across profiles x states
    expected_counts = {
        "full": {"PLANNING": 18, "EXECUTION": 29, "MAINTENANCE": 31},
        "brain": {"PLANNING": 6, "EXECUTION": 12, "MAINTENANCE": 12},
        "code": {"PLANNING": 11, "EXECUTION": 18, "MAINTENANCE": 18},
    }

    for profile_name, state_counts in expected_counts.items():
        monkeypatch.setenv("GRAFO_TOOL_PROFILE", profile_name)
        server, _, store = _make_isolated_env(
            tmp_path,
            monkeypatch,
            db_name=f"matrix_{profile_name}.db",
            default_state="PLANNING",
            max_state="MAINTENANCE",
            tool_profile=None,
        )
        try:
            assert server.governor.tool_profile == profile_name
            for state_name, expected_len in state_counts.items():
                server.governor.set_session_state("default", state_name)
                tools = asyncio.run(server.mcp.list_tools())
                names = {t.name for t in tools}
                assert len(names) == expected_len, (
                    f"{profile_name}/{state_name}: expected {expected_len}, got {len(names)}"
                )
                if profile_name == "brain":
                    if state_name == "PLANNING":
                        assert names == EXPECTED_BRAIN_READ_ONLY
                    else:
                        assert names == EXPECTED_BRAIN
                elif profile_name == "code":
                    if state_name == "PLANNING":
                        assert names == EXPECTED_BRAIN_READ_ONLY | EXPECTED_CODE_EXTRA_READ_ONLY
                    else:
                        assert names == EXPECTED_CODE
        finally:
            store.close()


def test_main_boot_banner_logs_tool_profile(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("GRAFO_DEFAULT_STATE", "EXECUTION")
    monkeypatch.setenv("GRAFO_TOOL_PROFILE", "brain")
    monkeypatch.setattr(_main_mod, "decouple_stdin_from_fd0", lambda: True)
    monkeypatch.setattr(
        _main_mod,
        "bootstrap",
        lambda: (SimpleNamespace(run=lambda transport: None), None, None),
    )

    with caplog.at_level(logging.INFO, logger="grafo-concierge.main"):
        _main_mod.main(["--transport", "sse"])

    messages = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "Governance: default=EXECUTION" in messages
    assert "profile=brain" in messages


# ---------------------------------------------------------------------------
# 2. Active fail-closed enforcement by profile
# ---------------------------------------------------------------------------

def test_active_profile_enforcement_blocks_out_of_profile_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # brain profile in EXECUTION and MAINTENANCE
    for state in ("EXECUTION", "MAINTENANCE"):
        server, _, store = _make_isolated_env(
            tmp_path,
            monkeypatch,
            db_name=f"enforce_brain_{state}.db",
            default_state=state,
            max_state="MAINTENANCE",
            tool_profile="brain",
        )
        try:
            for forbidden in ("concierge_mine", "search_symbols", "delete_project"):
                with pytest.raises(SecurityException) as exc_info:
                    asyncio.run(server.mcp._tool_manager.call_tool(forbidden, {}))
                assert "brain" in str(exc_info.value).lower()

            # Allowed tool inside brain still executes normally
            res = asyncio.run(server.mcp._tool_manager.call_tool("concierge_list_projects", {}))
            assert res is not None

            # BL-011 undeclared kwargs allowlist remains strictly enforced
            with pytest.raises(SecurityException) as kw_exc:
                asyncio.run(
                    server.mcp._tool_manager.call_tool(
                        "concierge_list_projects", {"unexpected_kwarg": 123}
                    )
                )
            assert "undeclared" in str(kw_exc.value).lower()
        finally:
            store.close()

    # code profile in MAINTENANCE blocks DANGEROUS tools
    server, _, store = _make_isolated_env(
        tmp_path,
        monkeypatch,
        db_name="enforce_code_maint.db",
        default_state="MAINTENANCE",
        max_state="MAINTENANCE",
        tool_profile="code",
    )
    try:
        for forbidden in ("delete_project", "reset_collection"):
            with pytest.raises(SecurityException) as exc_info:
                asyncio.run(server.mcp._tool_manager.call_tool(forbidden, {}))
            assert "code" in str(exc_info.value).lower()
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. Fail-closed invalid profile
# ---------------------------------------------------------------------------

def test_invalid_tool_profile_raises_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="invalido"):
        MCPToolGovernor(tool_profile="invalido")

    monkeypatch.setenv("GRAFO_TOOL_PROFILE", "invalido")
    with pytest.raises(ValueError, match="invalido"):
        MCPToolGovernor()


# ---------------------------------------------------------------------------
# 4. Schema thinning & full 31-tool contract preservation
# ---------------------------------------------------------------------------

def test_schema_thinning_targets_and_contract_preservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _measure(server: GrafoConciergeServer) -> tuple[int, int, list[Any]]:
        tools = asyncio.run(server.mcp.list_tools())
        dumped = [t.model_dump(by_alias=True, exclude_none=True) for t in tools]
        excl_bytes = len(json.dumps(dumped, ensure_ascii=False).encode("utf-8"))
        wire_bytes = len(
            json.dumps(dumped, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        return excl_bytes // 4, wire_bytes // 4, tools

    # brain / EXECUTION < 1500 est tokens & >= 60% drop vs original ~4123 tokens
    srv_b, _, store_b = _make_isolated_env(
        tmp_path,
        monkeypatch,
        db_name="thin_brain.db",
        default_state="EXECUTION",
        max_state="EXECUTION",
        tool_profile="brain",
    )
    try:
        excl_t, wire_t, b_tools = _measure(srv_b)
        assert len(b_tools) == 12
        assert excl_t < 1500, f"brain/EXECUTION excl_none={excl_t}t must be < 1500t"
        assert wire_t < 1500, f"brain/EXECUTION wire_compact={wire_t}t must be < 1500t"
        drop_pct = (1.0 - wire_t / BASELINE_FULL_EXEC_COMPACT_TOKENS) * 100.0
        assert drop_pct >= 60.0, f"Expected >=60% drop vs baseline, got {drop_pct:.1f}%"
    finally:
        store_b.close()

    # code / EXECUTION < 2200 est tokens
    srv_c, _, store_c = _make_isolated_env(
        tmp_path,
        monkeypatch,
        db_name="thin_code.db",
        default_state="EXECUTION",
        max_state="EXECUTION",
        tool_profile="code",
    )
    try:
        excl_t, wire_t, c_tools = _measure(srv_c)
        assert len(c_tools) == 18
        assert excl_t < 2200, f"code/EXECUTION excl_none={excl_t}t must be < 2200t"
        assert wire_t < 2200, f"code/EXECUTION wire_compact={wire_t}t must be < 2200t"
    finally:
        store_c.close()

    # full / MAINTENANCE preserves exact 31-tool contract & shrinks _MCP_INSTRUCTIONS
    srv_f, _, store_f = _make_isolated_env(
        tmp_path,
        monkeypatch,
        db_name="thin_full.db",
        default_state="MAINTENANCE",
        max_state="MAINTENANCE",
        tool_profile="full",
    )
    try:
        _, _, f_tools = _measure(srv_f)
        assert len(f_tools) == 31
        actual_contract = {
            t.name: (
                sorted(((t.inputSchema or {}).get("properties") or {}).keys()),
                sorted((t.inputSchema or {}).get("required") or []),
            )
            for t in f_tools
        }
        assert actual_contract == EXPECTED_31_TOOL_CONTRACT

        instructions = srv_f.mcp.instructions or ""
        assert len(instructions) < 1013
        for required_term in (
            "concierge_wakeup",
            "concierge_commit",
            "concierge_store_fact",
            "dry_run",
            ".conciergeignore",
            "MAINTENANCE",
        ):
            assert required_term in instructions, f"Missing '{required_term}' in _MCP_INSTRUCTIONS"
    finally:
        store_f.close()


# ---------------------------------------------------------------------------
# 5. Deduplication of edges_out / edges_in in concierge_load
# ---------------------------------------------------------------------------

def test_concierge_load_deduplicates_edges_single_and_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, gc, store = _make_isolated_env(
        tmp_path,
        monkeypatch,
        db_name="dedup_load.db",
        default_state="PLANNING",
        max_state="PLANNING",
        tool_profile="brain",
    )
    try:
        proj = gc.register_project("dedup-repo")
        n_a = store.create_node(proj, "a.py::fn_a", node_type="FUNCTION", type_="function", content="def fn_a(): pass")
        n_b = store.create_node(proj, "b.py::fn_b", node_type="CLASS", type_="class", content="class fn_b: pass")
        n_c = store.create_node(proj, "c.py::<module>", node_type="MODULE", type_="module", content="import a")
        store.create_edge(n_a, n_b, relation_type="calls", weight=0.9)
        store.create_edge(n_c, n_a, relation_type="imports", weight=1.0)

        # Single mode
        single = server._handle_load(node_id=n_a)
        assert single["success"] is True
        assert "edges_out" not in single["node"]
        assert "edges_in" not in single["node"]
        assert len(single["edges_out"]) == 1
        assert len(single["edges_in"]) == 1
        assert single["edges_out"][0]["target_label"] == "b.py::fn_b"
        assert single["edges_out"][0]["target_node_type"] == "CLASS"
        assert single["edges_in"][0]["source_label"] == "c.py::<module>"
        assert single["edges_in"][0]["source_node_type"] == "MODULE"

        dedup_single_bytes = len(json.dumps(single, ensure_ascii=False).encode("utf-8"))
        dup_single = dict(single)
        dup_single["node"] = {
            **single["node"],
            "edges_out": single["edges_out"],
            "edges_in": single["edges_in"],
        }
        dup_single_bytes = len(json.dumps(dup_single, ensure_ascii=False).encode("utf-8"))
        assert dedup_single_bytes < dup_single_bytes

        # Batch mode
        batch = server._handle_load(node_ids=[n_a, n_b, 999999, n_a])
        assert batch["success"] is True
        assert batch["count"] == 2
        assert batch["not_found"] == [999999]
        assert [item["node"]["id"] for item in batch["nodes"]] == [n_a, n_b]
        for item in batch["nodes"]:
            assert "edges_out" not in item["node"]
            assert "edges_in" not in item["node"]
        assert batch["nodes"][0]["edges_out"][0]["target_label"] == "b.py::fn_b"
        assert batch["nodes"][0]["edges_in"][0]["source_label"] == "c.py::<module>"
        assert batch["nodes"][1]["edges_in"][0]["source_label"] == "a.py::fn_a"
        assert batch["nodes"][1]["edges_in"][0]["source_node_type"] == "FUNCTION"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 6. Single-batch last_accessed write in lazy_load_batch
# ---------------------------------------------------------------------------

def test_lazy_load_batch_touches_last_accessed_in_single_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, gc, store = _make_isolated_env(
        tmp_path,
        monkeypatch,
        db_name="batch_touch.db",
        default_state="PLANNING",
        max_state="PLANNING",
        tool_profile="brain",
    )
    try:
        proj = gc.register_project("touch-repo")
        ids = [
            store.create_node(proj, f"m{i}.py::f{i}", node_type="FUNCTION", type_="function", content=f"def f{i}(): pass")
            for i in range(4)
        ]
        for nid in ids:
            assert store.get_node(nid)["last_accessed"] is None

        write_calls = 0
        original_write = store._conn_mgr.write

        def _counting_write(fn, *args, **kwargs):
            nonlocal write_calls
            write_calls += 1
            return original_write(fn, *args, **kwargs)

        monkeypatch.setattr(store._conn_mgr, "write", _counting_write)

        # Missing-only batch performs 0 writes
        missing_res = gc.lazy_load_batch([999998, 999999])
        assert missing_res["count"] == 0
        assert missing_res["not_found"] == [999998, 999999]
        assert write_calls == 0

        # Mixed batch with duplicates updates all 4 found nodes in EXACTLY 1 write
        batch_res = gc.lazy_load_batch([ids[0], ids[1], ids[2], 999999, ids[3], ids[1]])
        assert write_calls == 1, f"Expected exactly 1 write call, got {write_calls}"
        assert batch_res["count"] == 4
        assert batch_res["not_found"] == [999999]
        assert [n["id"] for n in batch_res["nodes"]] == ids

        ts_re = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        for nid in ids:
            ts = store.get_node(nid)["last_accessed"]
            assert isinstance(ts, str) and ts_re.match(ts), f"Invalid last_accessed={ts!r} for node {nid}"
    finally:
        store.close()
