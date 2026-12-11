"""tests/test_slice_4_2_1c_polyglot_graph_skeleton.py — TDD suite for Slice 4.2.1-C.

Covers:
  T1: Strict language-family isolation for `calls` edges (Go vs JS/TS vs Python).
  T2: Conservative Go interface/receiver method dispatch (`e.App.CanAccessRecord`
      -> `BaseApp.CanAccessRecord`) plus anti-noise guards for generic/ambiguous methods.
  T3: `ast_skeleton` v2 production-first symbol selection filtering tests/minified/.d.ts
      with non-empty fallback for test-only projects.
  T4: `ast_skeleton` v2 on large multi-directory repos (>15 modules): `top_directories`,
      round-robin multi-directory `modules`, directory summary text, and <300 tokens.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Optional

import pytest

from core.middleware import GrafoConcierge
from ingestion.orchestrator import IngestionManager
from storage.base_backend import EmbeddingTier
from storage.store import SqliteStore


class _StubEmbedder:
    """Offline deterministic stub embedder."""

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


def _make_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    db_name: str = "slice_4_2_1c.db",
) -> tuple[GrafoConcierge, SqliteStore]:
    monkeypatch.setenv("GRAFO_LIGHTWEIGHT_MODE", "true")
    monkeypatch.setenv("GRAFO_LLM_MODEL", "none")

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
    return gc, store


def _ext_family(label: str) -> str:
    file_part = label.split("::", 1)[0].replace("\\", "/").lower()
    if file_part.endswith(".go"):
        return "go"
    if file_part.endswith((".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")):
        return "js_ts"
    if file_part.endswith(".py"):
        return "python"
    if file_part.endswith(".rs"):
        return "rust"
    return ""


# ---------------------------------------------------------------------------
# T1 — Strict language-family isolation for calls edges
# ---------------------------------------------------------------------------


def test_t1_calls_strict_language_family_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gc, store = _make_env(tmp_path, monkeypatch, db_name="t1_lang_iso.db")
    try:
        repo_dir = tmp_path / "poly_iso_repo"
        (repo_dir / "apis").mkdir(parents=True, exist_ok=True)
        (repo_dir / "ui").mkdir(parents=True, exist_ok=True)

        (repo_dir / "apis" / "auth.go").write_text(
            "package apis\n\n"
            "func AuthFlow() {\n"
            "    RenderWidget()\n"
            "    HandleAuth()\n"
            "}\n",
            encoding="utf-8",
        )
        (repo_dir / "apis" / "handler.go").write_text(
            "package apis\n\n"
            "func HandleAuth() {\n"
            "}\n",
            encoding="utf-8",
        )
        (repo_dir / "ui" / "widget.js").write_text(
            "export function RenderWidget() {\n"
            "  return 1;\n"
            "}\n\n"
            "export function HandleAuth() {\n"
            "  return 2;\n"
            "}\n",
            encoding="utf-8",
        )
        (repo_dir / "ui" / "hooks.ts").write_text(
            "export function loadSession() {\n"
            "  return 42;\n"
            "}\n",
            encoding="utf-8",
        )
        (repo_dir / "ui" / "App.tsx").write_text(
            'import { loadSession } from "./hooks";\n\n'
            "export function AppView() {\n"
            "  return <span>{loadSession()}</span>;\n"
            "}\n",
            encoding="utf-8",
        )

        project_uuid = gc.register_project("poly-iso")
        gc.mine(project_uuid, str(repo_dir), summarize=False)

        nodes = store.get_nodes_by_project(project_uuid)
        label_to_id = {n["label"].replace("\\", "/"): n["id"] for n in nodes}

        # .go -> .go works
        go_callers = {
            c["label"].replace("\\", "/")
            for c in store.get_callers(label_to_id["apis/handler.go::HandleAuth"])
        }
        assert "apis/auth.go::AuthFlow" in go_callers

        # .go -> .js is strictly blocked (both RenderWidget and colliding HandleAuth)
        assert store.get_callers(label_to_id["ui/widget.js::RenderWidget"]) == []
        assert store.get_callers(label_to_id["ui/widget.js::HandleAuth"]) == []

        # .tsx -> .ts (same js_ts family) still links normally
        ts_callers = {
            c["label"].replace("\\", "/")
            for c in store.get_callers(label_to_id["ui/hooks.ts::loadSession"])
        }
        assert "ui/App.tsx::AppView" in ts_callers

        # Global SQL check: zero cross-language-family calls edges
        with store._conn_mgr.read() as conn:
            call_rows = conn.execute(
                """
                SELECT n1.label, n2.label
                FROM edges e
                JOIN nodes n1 ON e.source_id = n1.id
                JOIN nodes n2 ON e.target_id = n2.id
                WHERE n1.project_uuid = ?
                  AND e.relation_type = 'calls'
                """,
                (project_uuid,),
            ).fetchall()

        assert len(call_rows) >= 2
        for src_label, tgt_label in call_rows:
            src_fam = _ext_family(src_label)
            tgt_fam = _ext_family(tgt_label)
            assert src_fam == tgt_fam, f"Cross-language call leaked: {src_label} -> {tgt_label}"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T2 — Go interface dispatch + generic/ambiguity guards
# ---------------------------------------------------------------------------


def test_t2_go_interface_dispatch_and_anti_noise_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gc, store = _make_env(tmp_path, monkeypatch, db_name="t2_go_dispatch.db")
    try:
        repo_dir = tmp_path / "go_dispatch_repo"
        (repo_dir / "core").mkdir(parents=True, exist_ok=True)
        (repo_dir / "apis").mkdir(parents=True, exist_ok=True)

        (repo_dir / "core" / "record_query.go").write_text(
            "package core\n\n"
            "type BaseApp struct{}\n\n"
            "func (app *BaseApp) CanAccessRecord(id string) bool {\n"
            "    return id != \"\"\n"
            "}\n",
            encoding="utf-8",
        )
        (repo_dir / "core" / "event.go").write_text(
            "package core\n\n"
            "type Event struct{}\n\n"
            "func (e *Event) Next() error {\n"
            "    return nil\n"
            "}\n",
            encoding="utf-8",
        )
        (repo_dir / "core" / "noise.go").write_text(
            "package core\n\n"
            "type A struct{}\n"
            "type B struct{}\n"
            "type C struct{}\n\n"
            "func (a *A) SharedName() {}\n"
            "func (b *B) SharedName() {}\n"
            "func (c *C) Get() string { return \"\" }\n",
            encoding="utf-8",
        )
        (repo_dir / "apis" / "record_crud.go").write_text(
            "package apis\n\n"
            "func HandleView(e any) {\n"
            "    _ = e.App.CanAccessRecord(\"1\")\n"
            "    _ = e.Next()\n"
            "    _ = e.Get()\n"
            "}\n",
            encoding="utf-8",
        )
        (repo_dir / "apis" / "caller_ambiguous.go").write_text(
            "package apis\n\n"
            "func HandleAmbiguous(x any, c any) {\n"
            "    x.SharedName()\n"
            "    _ = c.Get()\n"
            "}\n",
            encoding="utf-8",
        )

        project_uuid = gc.register_project("go-dispatch")
        gc.mine(project_uuid, str(repo_dir), summarize=False)

        nodes = store.get_nodes_by_project(project_uuid)
        label_to_id = {n["label"].replace("\\", "/"): n["id"] for n in nodes}

        # Unique production method resolved conservatively via interface/receiver dispatch
        can_access_id = label_to_id["core/record_query.go::BaseApp.CanAccessRecord"]
        can_access_callers = {
            c["label"].replace("\\", "/") for c in store.get_callers(can_access_id)
        }
        assert "apis/record_crud.go::HandleView" in can_access_callers

        # Short/generic methods blocked
        assert store.get_callers(label_to_id["core/noise.go::C.Get"]) == []
        assert store.get_callers(label_to_id["core/event.go::Event.Next"]) == []

        # Ambiguous methods (2 candidates outside same dir/imports) NOT guessed
        assert store.get_callers(label_to_id["core/noise.go::A.SharedName"]) == []
        assert store.get_callers(label_to_id["core/noise.go::B.SharedName"]) == []
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T3 — ast_skeleton v2 production-first & test-only fallback
# ---------------------------------------------------------------------------


def test_t3_ast_skeleton_v2_production_first_and_test_only_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gc, store = _make_env(tmp_path, monkeypatch, db_name="t3_skel_prod.db")
    try:
        # Case A: Mixed project where test/min/.d.ts symbols have higher call_in_degree
        proj_mixed = gc.register_project("mixed-prod-first")

        prod_modules = [
            "core/app.go",
            "apis/auth.go",
            "apis/records.go",
            "tools/router.go",
        ]
        noise_modules = [
            "tests/app_test.go",
            "ui/public/libs/model.min.js",
            "plugins/jsvm/internal/types/generated/types.d.ts",
        ]
        for mod in prod_modules + noise_modules:
            store.create_node(
                project_uuid=proj_mixed,
                label=f"{mod}::<module>",
                node_type="MODULE",
                type_="module",
                content=f"// {mod}\n",
            )

        prod_defs = [
            ("core/app.go::BaseApp", "CLASS", "type BaseApp struct{}"),
            ("apis/auth.go::RecordAuthResponse", "FUNCTION", "func RecordAuthResponse() {}"),
            ("apis/records.go::HandleRecordView", "FUNCTION", "func HandleRecordView() {}"),
            ("apis/records.go::HandleRecordList", "FUNCTION", "func HandleRecordList() {}"),
            ("tools/router.go::NewRouter", "FUNCTION", "func NewRouter() {}"),
            ("core/app.go::NewBaseApp", "FUNCTION", "func NewBaseApp() {}"),
            ("core/app.go::Bootstrap", "METHOD", "func (a *BaseApp) Bootstrap() {}"),
            ("apis/auth.go::BindAuthRoutes", "FUNCTION", "func BindAuthRoutes() {}"),
        ]
        prod_ids: list[int] = []
        for label, ntype, content in prod_defs:
            prod_ids.append(
                store.create_node(
                    project_uuid=proj_mixed,
                    label=label,
                    node_type=ntype,
                    type_=ntype.lower(),
                    content=content,
                )
            )

        noise_defs = [
            ("tests/app_test.go::NewTestApp", "FUNCTION", "func NewTestApp() {}", 10),
            ("ui/public/libs/model.min.js::minHelper", "FUNCTION", "function minHelper(){}", 9),
            ("plugins/jsvm/internal/types/generated/types.d.ts::GeneratedIface", "CLASS", "interface GeneratedIface {}", 8),
        ]
        caller_pool = [
            store.create_node(
                project_uuid=proj_mixed,
                label=f"core/caller_{idx}.go::Caller{idx}",
                node_type="FUNCTION",
                type_="function",
                content=f"func Caller{idx}() {{}}",
            )
            for idx in range(12)
        ]

        # Production symbols get call_in_degree=2
        for pid in prod_ids:
            store.create_edge(caller_pool[0], pid, relation_type="calls")
            store.create_edge(caller_pool[1], pid, relation_type="calls")

        # Noise symbols get artificially higher call_in_degree (10, 9, 8)
        for label, ntype, content, deg in noise_defs:
            nid = store.create_node(
                project_uuid=proj_mixed,
                label=label,
                node_type=ntype,
                type_=ntype.lower(),
                content=content,
            )
            for k in range(deg):
                store.create_edge(caller_pool[k], nid, relation_type="calls")

        skel = gc.wake_up(proj_mixed)["ast_skeleton"]
        top_labels = [s["label"] for s in skel["top_symbols"]]

        assert len(top_labels) == 8
        assert "core/app.go::BaseApp" in top_labels
        assert "apis/auth.go::RecordAuthResponse" in top_labels
        assert "tests/app_test.go::NewTestApp" not in top_labels
        assert "ui/public/libs/model.min.js::minHelper" not in top_labels
        assert "plugins/jsvm/internal/types/generated/types.d.ts::GeneratedIface" not in top_labels
        assert "NewTestApp" not in skel["text"]
        assert "minHelper" not in skel["text"]
        assert "GeneratedIface" not in skel["text"]
        key_symbols_block = skel["text"].split("Key Symbols:", 1)[-1]
        assert "model.min.js" not in key_symbols_block
        assert "types.d.ts" not in key_symbols_block

        # Case B: Test-only project must still populate top_symbols via fallback
        proj_test_only = gc.register_project("test-only-proj")
        store.create_node(
            project_uuid=proj_test_only,
            label="tests/only_test.go::<module>",
            node_type="MODULE",
            type_="module",
            content="package tests\n",
        )
        store.create_node(
            project_uuid=proj_test_only,
            label="tests/only_test.go::TestOnlyHelper",
            node_type="FUNCTION",
            type_="function",
            content="func TestOnlyHelper() {}",
        )
        skel_test = gc.wake_up(proj_test_only)["ast_skeleton"]
        assert len(skel_test["top_symbols"]) == 1
        assert skel_test["top_symbols"][0]["label"] == "tests/only_test.go::TestOnlyHelper"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T4 — ast_skeleton v2 on large multi-directory repo
# ---------------------------------------------------------------------------


def test_t4_ast_skeleton_v2_large_repo_top_directories_round_robin_and_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gc, store = _make_env(tmp_path, monkeypatch, db_name="t4_skel_large.db")
    try:
        project_uuid = gc.register_project("large-polyglot-pb")

        for i in range(12):
            store.create_node(
                project_uuid=project_uuid,
                label=f"apis/mod_{i:02d}.go::<module>",
                node_type="MODULE",
                type_="module",
                content="package apis\n",
            )
        for i in range(6):
            store.create_node(
                project_uuid=project_uuid,
                label=f"apis/mod_{i:02d}_test.go::<module>",
                node_type="MODULE",
                type_="module",
                content="package apis\n",
            )
        for i in range(6):
            store.create_node(
                project_uuid=project_uuid,
                label=f"core/core_{i:02d}.go::<module>",
                node_type="MODULE",
                type_="module",
                content="package core\n",
            )
        for i in range(4):
            store.create_node(
                project_uuid=project_uuid,
                label=f"tools/tool_{i:02d}.go::<module>",
                node_type="MODULE",
                type_="module",
                content="package tools\n",
            )
        for i in range(2):
            store.create_node(
                project_uuid=project_uuid,
                label=f"cmd/cmd_{i:02d}.go::<module>",
                node_type="MODULE",
                type_="module",
                content="package cmd\n",
            )

        s_core = store.create_node(
            project_uuid=project_uuid,
            label="core/core_00.go::BaseApp",
            node_type="CLASS",
            type_="class",
            content="type BaseApp struct{}",
        )
        s_api = store.create_node(
            project_uuid=project_uuid,
            label="apis/mod_00.go::RecordView",
            node_type="FUNCTION",
            type_="function",
            content="func RecordView() {}",
        )
        s_tool = store.create_node(
            project_uuid=project_uuid,
            label="tools/tool_00.go::Router",
            node_type="CLASS",
            type_="class",
            content="type Router struct{}",
        )
        store.create_edge(s_api, s_core, relation_type="calls")
        store.create_edge(s_tool, s_core, relation_type="calls")
        store.create_edge(s_core, s_api, relation_type="calls")

        skel = gc.wake_up(project_uuid)["ast_skeleton"]

        assert skel["modules_count"] == 30
        assert len(skel["modules"]) == 15

        assert "top_directories" in skel
        top_dir_map = {d["dir"]: d["modules"] for d in skel["top_directories"]}
        assert top_dir_map["apis"] == 12
        assert top_dir_map["core"] == 6
        assert top_dir_map["tools"] == 4
        assert top_dir_map["cmd"] == 2

        module_dirs = {m.split("/", 1)[0] for m in skel["modules"] if "/" in m}
        assert {"apis", "core", "tools", "cmd"}.issubset(module_dirs)

        text = skel["text"]
        assert "Modules (30):" in text
        assert "apis/ (12)" in text
        assert "core/ (6)" in text
        assert "tools/ (4)" in text
        assert "cmd/ (2)" in text
        assert 0 < skel["estimated_tokens"] < 300
        assert len(text) <= 1100
    finally:
        store.close()
