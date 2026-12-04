"""tests/test_slice_4_2d_skeleton_writeback.py — TDD suite for Slice 4.2-D.

Covers:
  T1: Zero-cost deterministic AST skeleton in wake_up on a real mined multi-file project.
  T2: Strict <300-token budget (<= 1100 chars) on a large synthetic project (40 modules, 30 symbols).
  T3: Empty project without nodes returns an empty valid ast_skeleton.
  T4: $0 write-back summaries via concierge_commit / commit_memory reflected in SQLite, FTS5, and wake_up.
  T5: Strict project_uuid isolation during write-back summaries.
"""

from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path
from typing import Any, Optional

import pytest

import core.mcp_governor as _gov_mod
import interface.mcp_server as _mcp_mod
from core.mcp_governor import MCPToolGovernor
from core.middleware import (
    GrafoConcierge,
    _extract_first_doc_line,
    _extract_signature,
)
from ingestion.orchestrator import IngestionManager
from interface.mcp_server import GrafoConciergeServer
from storage.base_backend import EmbeddingTier
from storage.store import SqliteStore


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
    """Offline in-memory stub vector store supporting IngestionManager."""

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
        return len(self._stored)


def _make_isolated_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    db_name: str = "slice_42d.db",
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


def _write_mini_repo(repo_dir: Path) -> None:
    (repo_dir / "pkg").mkdir(parents=True, exist_ok=True)

    (repo_dir / "pkg" / "core.py").write_text(
        "def core_fn(amount: float) -> float:\n"
        '    """Compute normalized invoice total."""\n'
        "    return round(amount * 1.1, 2)\n\n"
        "class InvoiceEngine:\n"
        '    """Coordinates billing workflows."""\n'
        "    def run(self, amount: float) -> float:\n"
        '        """Execute invoice step."""\n'
        "        return core_fn(amount)\n",
        encoding="utf-8",
    )

    (repo_dir / "pkg" / "api.py").write_text(
        "from pkg.core import core_fn\n\n"
        "def handle_checkout(total: float) -> float:\n"
        '    """Checkout endpoint handler."""\n'
        "    return core_fn(total)\n\n"
        "def handle_refund(total: float) -> float:\n"
        '    """Refund endpoint handler."""\n'
        "    return core_fn(total)\n",
        encoding="utf-8",
    )

    (repo_dir / "pkg" / "cli.py").write_text(
        "from pkg.core import core_fn\n\n"
        "def run_batch(values: list[float]) -> list[float]:\n"
        '    """Run batch invoice calculation."""\n'
        "    return [core_fn(v) for v in values]\n",
        encoding="utf-8",
    )

    (repo_dir / "pkg" / "utils.py").write_text(
        "def format_currency(value: float) -> str:\n"
        '    """Format numeric value as BRL string."""\n'
        '    return f"R$ {value:.2f}"\n',
        encoding="utf-8",
    )

    if importlib.util.find_spec("tree_sitter_typescript") is not None:
        (repo_dir / "web").mkdir(parents=True, exist_ok=True)
        (repo_dir / "web" / "app.ts").write_text(
            "/** Render formatted total. */\n"
            "export function renderTotal(amount: number): string {\n"
            "  return `$${amount.toFixed(2)}`;\n"
            "}\n",
            encoding="utf-8",
        )


# ---------------------------------------------------------------------------
# T1: Real mined project AST skeleton ($0)
# ---------------------------------------------------------------------------

def test_t1_ast_skeleton_zero_cost_on_mined_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, gc, store = _make_isolated_env(tmp_path, monkeypatch)
    try:
        repo_dir = tmp_path / "mini_repo"
        _write_mini_repo(repo_dir)

        project_uuid = gc.register_project("mini_repo", wing="backend", summary="Billing service")
        mine_report = gc.mine(project_uuid, str(repo_dir), summarize=False)
        assert mine_report["files_processed"] >= 4

        wakeup_res = gc.wake_up(project_uuid)
        assert "ast_skeleton" in wakeup_res
        skel = wakeup_res["ast_skeleton"]

        assert skel["modules_count"] >= 4
        assert len(skel["modules"]) >= 4
        assert any(m.endswith("pkg/core.py") for m in skel["modules"])
        if importlib.util.find_spec("tree_sitter_typescript") is not None:
            assert any(m.endswith("web/app.ts") for m in skel["modules"])

        top = skel["top_symbols"]
        assert len(top) >= 1
        assert top[0]["label"] == "pkg/core.py::core_fn"
        assert top[0]["call_in_degree"] >= 2
        assert top[0]["signature"].startswith("def core_fn(")
        assert "Compute normalized invoice total." in top[0]["summary"]

        text = skel["text"]
        assert 0 < len(text) <= 1100
        assert 0 < skel["estimated_tokens"] < 300
        assert "core_fn" in text
        assert "Compute normalized invoice total." in text

        # MCP _handle_wakeup also exposes ast_skeleton transparently
        mcp_wakeup = server._handle_wakeup(project_uuid)
        assert mcp_wakeup["success"] is True
        assert mcp_wakeup["ast_skeleton"] == skel
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T2: Strict <300-token budget on large project
# ---------------------------------------------------------------------------

def test_t2_ast_skeleton_strict_token_budget_on_large_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, gc, store = _make_isolated_env(tmp_path, monkeypatch)
    try:
        project_uuid = gc.register_project("large-repo", wing="platform")

        module_ids: list[int] = []
        for i in range(40):
            mid = store.create_node(
                project_uuid=project_uuid,
                label=f"services/domain_{i:02d}/module_{i:02d}.py::<module>",
                node_type="MODULE",
                type_="module",
                content=f"# Module {i}\n",
            )
            module_ids.append(mid)

        sym_ids: list[int] = []
        for i in range(30):
            long_doc = f"Processes architectural step {i} across distributed shards " + ("detail " * 25)
            sid = store.create_node(
                project_uuid=project_uuid,
                label=f"services/domain_{i:02d}/module_{i:02d}.py::process_payload_{i:02d}",
                node_type="FUNCTION",
                type_="function",
                content=(
                    f"def process_payload_{i:02d}(tenant_id: str, payload: dict[str, object], "
                    f"strict_validation: bool = True) -> dict[str, object]:\n"
                    f'    """{long_doc}"""\n'
                    "    return {}\n"
                ),
            )
            sym_ids.append(sid)

        # Give sym_ids[0] the highest call_in_degree (12), and descending degrees for others
        for caller_idx in range(1, 13):
            store.create_edge(sym_ids[caller_idx], sym_ids[0], relation_type="calls")
        for target_idx in range(1, 10):
            for k in range(10 - target_idx):
                store.create_edge(sym_ids[(target_idx + k + 1) % 30], sym_ids[target_idx], relation_type="calls")

        skel = gc.wake_up(project_uuid)["ast_skeleton"]
        assert skel["modules_count"] == 40
        assert len(skel["modules"]) == 15
        assert len(skel["top_symbols"]) == 8
        assert skel["top_symbols"][0]["label"].endswith("::process_payload_00")
        assert len(skel["text"]) <= 1100
        assert skel["estimated_tokens"] < 300
        assert "(+" in skel["text"] and "more)" in skel["text"]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T3: Empty project without nodes
# ---------------------------------------------------------------------------

def test_t3_ast_skeleton_empty_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, gc, store = _make_isolated_env(tmp_path, monkeypatch)
    try:
        project_uuid = gc.register_project("empty-repo")
        skel = gc.wake_up(project_uuid)["ast_skeleton"]
        assert skel == {
            "modules_count": 0,
            "modules": [],
            "top_symbols": [],
            "text": "",
            "estimated_tokens": 0,
        }
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T4: $0 write-back in commit reflected in SQLite, FTS5, and wake_up
# ---------------------------------------------------------------------------

def test_t4_writeback_summaries_in_commit_reflected_in_wakeup_and_fts5(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, gc, store = _make_isolated_env(tmp_path, monkeypatch)
    try:
        project_uuid = gc.register_project("billing-core", wing="payments")

        mod_id = store.create_node(
            project_uuid=project_uuid,
            label="pkg/core.py::<module>",
            node_type="MODULE",
            type_="module",
            content="def core_fn(): pass\n",
        )
        fn_id = store.create_node(
            project_uuid=project_uuid,
            label="pkg/core.py::core_fn",
            node_type="FUNCTION",
            type_="function",
            content=(
                "def core_fn(invoice_id: str) -> float:\n"
                '    """Original docstring."""\n'
                "    return 10.0\n"
            ),
        )
        caller_id = store.create_node(
            project_uuid=project_uuid,
            label="pkg/api.py::checkout",
            node_type="FUNCTION",
            type_="function",
            content="def checkout(): return core_fn('1')\n",
        )
        store.create_edge(caller_id, fn_id, relation_type="calls")

        # Schema exposes node_summaries parameter
        tools = {t.name: t for t in server.mcp._tool_manager.list_tools()}
        commit_props = (tools["concierge_commit"].parameters or {}).get("properties", {})
        assert "node_summaries" in commit_props

        # 1. MCP _handle_commit write-back
        res = server._handle_commit(
            project_uuid,
            "build",
            "Refactored billing core and retry flow",
            ["pkg/core.py"],
            None,
            {
                "pkg/core.py": "Central billing engine with idempotent retries",
                "pkg/core.py::core_fn": "Computes invoice totals",
                "nao_existe.py": "ignored",
            },
        )
        assert res["success"] is True
        assert res["summaries_updated"] == 2

        mod_node = store.get_node(mod_id)
        fn_node = store.get_node(fn_id)
        assert mod_node["summary"] == "Central billing engine with idempotent retries"
        assert fn_node["summary"] == "Computes invoice totals"
        assert mod_node["last_commit_at"] is not None
        assert fn_node["last_commit_at"] is not None

        # 2. FTS5 trigger nodes_au updated nodes_fts immediately
        fts_hits = store.fts_search("idempotent retries", project_uuid)
        assert any(hit["id"] == mod_id for hit in fts_hits)

        # 3. Subsequent wake_up prioritizes write-back summary over docstring
        skel = gc.wake_up(project_uuid)["ast_skeleton"]
        core_sym = next(s for s in skel["top_symbols"] if s["label"] == "pkg/core.py::core_fn")
        assert core_sym["summary"] == "Computes invoice totals"
        assert "Computes invoice totals" in skel["text"]
        assert "Original docstring." not in skel["text"]

        # 4. Direct gc.commit_memory preserves int return and enforces 300-char 1-line cap
        long_summary = ("X" * 450) + "\nsecond line should be collapsed"
        commit_id = gc.commit_memory(
            project_uuid=project_uuid,
            phase="review",
            technical_changes="Truncated summary verification",
            updated_pointers=["pkg/core.py"],
            node_summaries={"pkg/core.py": long_summary},
        )
        assert isinstance(commit_id, int)
        updated_mod = store.get_node(mod_id)
        assert updated_mod["summary"] is not None
        assert len(updated_mod["summary"]) <= 300
        assert "\n" not in updated_mod["summary"]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T5: Project isolation in write-back
# ---------------------------------------------------------------------------

def test_t5_writeback_project_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, gc, store = _make_isolated_env(tmp_path, monkeypatch)
    try:
        proj_a = gc.register_project("proj-a")
        proj_b = gc.register_project("proj-b")

        node_a = store.create_node(
            project_uuid=proj_a,
            label="app.py::<module>",
            node_type="MODULE",
            type_="module",
            content="# app A\n",
        )
        # Created after node_a so node_b > node_a; an un-scoped ORDER BY id DESC hits node_b.
        node_b = store.create_node(
            project_uuid=proj_b,
            label="app.py::<module>",
            node_type="MODULE",
            type_="module",
            content="# app B\n",
        )
        assert node_b > node_a

        res = server._handle_commit(
            proj_a,
            "build",
            "Updated app.py in project A",
            ["app.py"],
            None,
            {"app.py": "Resumo exclusivo de A"},
        )
        assert res["success"] is True
        assert res["summaries_updated"] == 1

        assert store.get_node(node_a)["summary"] == "Resumo exclusivo de A"
        assert store.get_node(node_b)["summary"] is None
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T6: Write-back summaries applied even when updated_pointers=[]
# ---------------------------------------------------------------------------

def test_t6_writeback_summaries_applied_when_updated_pointers_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, gc, store = _make_isolated_env(tmp_path, monkeypatch)
    try:
        project_uuid = gc.register_project("summary-only-repo")
        mod_id = store.create_node(
            project_uuid=project_uuid,
            label="pkg/core.py::<module>",
            node_type="MODULE",
            type_="module",
            content="def run(): pass\n",
        )

        res = server._handle_commit(
            project_uuid,
            "review",
            "Summary-only write-back",
            [],
            None,
            {"pkg/core.py": "Resumo aplicado sem updated_pointers"},
        )
        assert res["success"] is True
        assert res["summaries_updated"] == 1
        assert store.get_node(mod_id)["summary"] == "Resumo aplicado sem updated_pointers"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T7: Positional TS/TSX/Python signatures and no internal comment leakage
# ---------------------------------------------------------------------------

def test_t7_positional_ts_signatures_and_no_internal_comment_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handle_conn_err_head = (
        "private handleConnectionError(message: string): void {\n"
        "  const attempt = this.state.reconnectAttempt + 1;\n"
        "  try {\n"
        "    this.updateState(attempt);\n"
        "  } catch {\n"
        "    // Listener errors should not crash the client\n"
        "  }\n"
        "}\n"
    )
    send_req_head = (
        "public async sendRequest(method: string): Promise<void> {\n"
        "  const id = ++this.requestIdCounter;\n"
        "  return Promise.resolve();\n"
        "}\n"
    )
    graph_skeleton_head = (
        "function GraphSkeleton({ message }: { message: string }) {\n"
        "  return (\n"
        "    <div>\n"
        "      {/* Animated orbital rings */}\n"
        "      <span>{message}</span>\n"
        "    </div>\n"
        "  );\n"
        "}\n"
    )
    jsdoc_method_head = (
        "/** Handles reconnect backoff. */\n"
        "private scheduleReconnect(attempt: number): void {\n"
        "  // internal backoff\n"
        "  const delay = attempt * 100;\n"
        "}\n"
    )
    py_no_doc_head = (
        "def run_worker(task_id: str) -> None:\n"
        "    # internal comment must never leak as summary\n"
        "    return None\n"
    )
    py_multiline_doc_head = (
        "async def fetch_batch(\n"
        "    items: list[str],\n"
        "    limit: int = 10,\n"
        ") -> list[str]:\n"
        '    """Real docstring."""\n'
        "    return items[:limit]\n"
    )

    sig_conn = _extract_signature(handle_conn_err_head)
    assert sig_conn.startswith("private handleConnectionError(")
    assert not sig_conn.startswith("const attempt")
    assert _extract_first_doc_line(handle_conn_err_head) == ""

    sig_send = _extract_signature(send_req_head)
    assert sig_send.startswith("public async sendRequest(")
    assert not sig_send.startswith("const id")
    assert _extract_first_doc_line(send_req_head) == ""

    sig_skel = _extract_signature(graph_skeleton_head)
    assert sig_skel.startswith("function GraphSkeleton(")
    assert _extract_first_doc_line(graph_skeleton_head) == ""

    sig_jsdoc = _extract_signature(jsdoc_method_head)
    assert sig_jsdoc.startswith("private scheduleReconnect(")
    assert _extract_first_doc_line(jsdoc_method_head) == "Handles reconnect backoff."

    assert _extract_signature(py_no_doc_head).startswith("def run_worker(")
    assert _extract_first_doc_line(py_no_doc_head) == ""

    assert _extract_signature(py_multiline_doc_head).startswith("async def fetch_batch(")
    assert _extract_first_doc_line(py_multiline_doc_head) == "Real docstring."

    # End-to-end verification through GrafoConcierge.wake_up()
    _, gc, store = _make_isolated_env(tmp_path, monkeypatch, db_name="slice_42d_t7.db")
    try:
        project_uuid = gc.register_project("ts-positional-repo", wing="frontend")
        store.create_node(
            project_uuid=project_uuid,
            label="lib/mcp/client.ts::<module>",
            node_type="MODULE",
            type_="module",
            content="export class McpClient {}\n",
        )
        store.create_node(
            project_uuid=project_uuid,
            label="components/Graph.tsx::<module>",
            node_type="MODULE",
            type_="module",
            content="export function Graph() {}\n",
        )
        m1 = store.create_node(
            project_uuid=project_uuid,
            label="lib/mcp/client.ts::McpClient.handleConnectionError",
            node_type="METHOD",
            type_="method",
            content=handle_conn_err_head,
        )
        m2 = store.create_node(
            project_uuid=project_uuid,
            label="lib/mcp/client.ts::McpClient.sendRequest",
            node_type="METHOD",
            type_="method",
            content=send_req_head,
        )
        m3 = store.create_node(
            project_uuid=project_uuid,
            label="components/Graph.tsx::GraphSkeleton",
            node_type="FUNCTION",
            type_="function",
            content=graph_skeleton_head,
        )
        m4 = store.create_node(
            project_uuid=project_uuid,
            label="lib/mcp/client.ts::McpClient.scheduleReconnect",
            node_type="METHOD",
            type_="method",
            content=jsdoc_method_head,
        )
        caller = store.create_node(
            project_uuid=project_uuid,
            label="lib/mcp/client.ts::McpClient.connect",
            node_type="METHOD",
            type_="method",
            content="public connect(): void {}\n",
        )
        for target in (m1, m2, m3, m4):
            store.create_edge(caller, target, relation_type="calls")

        skel = gc.wake_up(project_uuid)["ast_skeleton"]
        by_label = {s["label"]: s for s in skel["top_symbols"]}

        assert by_label["lib/mcp/client.ts::McpClient.handleConnectionError"]["signature"].startswith(
            "private handleConnectionError("
        )
        assert by_label["lib/mcp/client.ts::McpClient.handleConnectionError"]["summary"] == ""
        assert by_label["lib/mcp/client.ts::McpClient.sendRequest"]["signature"].startswith(
            "public async sendRequest("
        )
        assert by_label["components/Graph.tsx::GraphSkeleton"]["signature"].startswith(
            "function GraphSkeleton("
        )
        assert by_label["components/Graph.tsx::GraphSkeleton"]["summary"] == ""
        assert by_label["lib/mcp/client.ts::McpClient.scheduleReconnect"]["signature"].startswith(
            "private scheduleReconnect("
        )
        assert (
            by_label["lib/mcp/client.ts::McpClient.scheduleReconnect"]["summary"]
            == "Handles reconnect backoff."
        )
    finally:
        store.close()
