"""
core/middleware.py - Grafo Concierge v3.8.0 (Absolute Solidity)

The Central Facade - GrafoConcierge.

This is the class that the outside world consumes. It encapsulates ALL the
complexity of the internal layers (storage, ingestion, services, core)
into a clean, project-oriented public API.

Consumers of this class:
    - interface/mcp_server.py (MCP Server → Claude Desktop, Cursor)
    - interface/cli.py (Command Line Interface)
    - Integration tests

Public methods:
    - register_project()  → Registers a new project in the graph
    - wake_up()           → Re-activates consciousness: compass + wings + commits
    - mine()              → Ingests files (concierge mine)
    - hybrid_search()     → Complete Hybrid Search v4
    - commit_memory()     → Registers consolidated changes
    - get_resume()        → Context Compass (concise summary)
    - lazy_load()         → On-demand node loading
    - delete_project()    → Cascaded project deletion
    - find_similar()      → Projects in the same wing
    - status()            → Project statistics

Principle: No internal class (SqliteStore, ChromaVectorStore, etc.)
is exposed to the outside world. Everything flows through this facade.
"""

from __future__ import annotations

import json
import logging
import re
import uuid as uuid_lib
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional

from core.config import ConciergeConfig, DEFAULT_CONFIG
from core.project_index import ProjectIndex
from core.hybrid_search import HybridSearchEngine
from core.memory_extractor import SemanticExtractor
from storage.schema import (
    DEFAULT_GLOBAL_SCOPE_ID,
    DEFAULT_GLOBAL_SCOPE_TYPE,
    VALID_SCOPE_TYPES,
)
from storage.store import NodeNotFoundError, SqliteStore
from storage.vector_store import ChromaVectorStore, EmbeddingManager
if TYPE_CHECKING:
    from ingestion.orchestrator import IngestionManager

logger = logging.getLogger("grafo-concierge.middleware")

_NON_PROD_DIR_SEGMENTS: frozenset[str] = frozenset({
    "tests",
    "test",
    "__tests__",
    "testdata",
    "fixtures",
    "vendor",
    "third_party",
    "generated",
})


def _is_non_production_path(path: str) -> bool:
    """Returns True for test, vendored, minified, or generated paths."""
    file_part = path.split("::", 1)[0].replace("\\", "/").strip().lower()
    if not file_part:
        return False
    parts = [seg for seg in file_part.split("/") if seg and seg != "."]
    if not parts:
        return False
    dir_parts = parts[:-1]
    fname = parts[-1]

    if any(seg in _NON_PROD_DIR_SEGMENTS for seg in dir_parts):
        return True
    for idx in range(len(dir_parts) - 1):
        if dir_parts[idx] == "public" and dir_parts[idx + 1] == "libs":
            return True

    if (
        fname.endswith("_test.go")
        or fname.endswith("_test.py")
        or (fname.startswith("test_") and fname.endswith(".py"))
        or fname.endswith(".d.ts")
        or ".test." in fname
        or ".spec." in fname
        or ".min." in fname
        or ".iife." in fname
        or ".bundle." in fname
    ):
        return True
    return False


def _top_directory_of(module_path: str) -> str:
    """Returns the top-level directory segment of a normalized module path, or '.'."""
    norm = module_path.replace("\\", "/").strip().lstrip("./")
    if "/" in norm:
        return norm.split("/", 1)[0]
    return "."

_DEF_PREFIXES: tuple[str, ...] = (
    "def ",
    "async def ",
    "class ",
    "function ",
    "async function ",
    "export default ",
    "export async ",
    "export const ",
    "export function ",
    "export class ",
    "export interface ",
    "export type ",
    "export ",
    "private ",
    "public ",
    "protected ",
    "static ",
    "readonly ",
    "abstract ",
    "override ",
    "async ",
    "const ",
    "func ",
    "fn ",
    "pub fn ",
    "pub async fn ",
    "struct ",
    "pub struct ",
    "trait ",
    "pub trait ",
    "interface ",
    "type ",
)


def _truncate_text(text: str, max_len: int = 90) -> str:
    """Collapses whitespace to a single line and truncates cleanly."""
    collapsed = re.sub(r"\s+", " ", text).strip()
    if not collapsed or max_len <= 0:
        return ""
    if len(collapsed) <= max_len:
        return collapsed
    if max_len <= 3:
        return collapsed[:max_len]
    return collapsed[: max_len - 3].rstrip() + "..."


def _scan_leading_trivia(lines: list[str]) -> tuple[Optional[int], str, Optional[str]]:
    """Positional scanner skipping only leading blanks, comments, and decorators.

    Returns (first_code_line_index, first_code_line_text, first_leading_doc_line).
    """
    in_block_comment = False
    decorator_paren_depth = 0
    attr_bracket_depth = 0
    leading_doc: Optional[str] = None

    for idx, raw_line in enumerate(lines):
        stripped = raw_line.strip()

        if in_block_comment:
            end_pos = stripped.find("*/")
            if end_pos != -1:
                comment_part = stripped[:end_pos]
                clean = re.sub(r"^\*+\s*", "", comment_part.strip()).strip()
                if clean and leading_doc is None:
                    leading_doc = clean
                in_block_comment = False
                after = stripped[end_pos + 2 :].strip()
                if after:
                    return idx, after, leading_doc
            else:
                clean = re.sub(r"^\*+\s*", "", stripped).strip()
                if clean and leading_doc is None:
                    leading_doc = clean
            continue

        if decorator_paren_depth > 0:
            decorator_paren_depth += stripped.count("(") - stripped.count(")")
            if decorator_paren_depth < 0:
                decorator_paren_depth = 0
            continue

        if attr_bracket_depth > 0:
            attr_bracket_depth += stripped.count("[") - stripped.count("]")
            if attr_bracket_depth < 0:
                attr_bracket_depth = 0
            continue

        if not stripped:
            continue

        if stripped.startswith("/*"):
            after_open = stripped[2:]
            end_pos = after_open.find("*/")
            if end_pos != -1:
                comment_part = after_open[:end_pos]
                clean = re.sub(r"^\*+\s*", "", comment_part.strip()).strip()
                if clean and leading_doc is None:
                    leading_doc = clean
                after = after_open[end_pos + 2 :].strip()
                if after:
                    return idx, after, leading_doc
            else:
                in_block_comment = True
                clean = re.sub(r"^\*+\s*", "", after_open.strip()).strip()
                if clean and leading_doc is None:
                    leading_doc = clean
            continue

        if stripped.startswith(("#[", "#![")):
            attr_bracket_depth = max(0, stripped.count("[") - stripped.count("]"))
            continue

        if stripped.startswith("@"):
            decorator_paren_depth = max(0, stripped.count("(") - stripped.count(")"))
            continue

        if stripped.startswith(("///", "//", "#")):
            clean = re.sub(r"^(?:///|//|#)\s*", "", stripped).strip()
            if clean and leading_doc is None:
                leading_doc = clean
            continue

        return idx, stripped, leading_doc

    return None, "", leading_doc


def _extract_python_docstring_after_header(lines: list[str], code_idx: int) -> Optional[str]:
    """Extracts the first non-empty line of a Python docstring strictly after the header ':'."""
    tail_text = "\n".join(lines[code_idx:])
    depth = 0
    in_quote: Optional[str] = None
    escaped = False
    in_comment = False
    header_colon_idx: Optional[int] = None

    for pos, ch in enumerate(tail_text):
        if in_comment:
            if ch == "\n":
                in_comment = False
            continue
        if in_quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue

        if ch == "#":
            in_comment = True
        elif ch in ("'", '"'):
            in_quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth > 0:
                depth -= 1
        elif ch == ":" and depth == 0:
            header_colon_idx = pos
            break

    if header_colon_idx is None:
        return None

    body_start = tail_text[header_colon_idx + 1 :].lstrip()
    match = re.match(r'^(?:[rRuU])?("""|\'\'\')(.*?)(?:\1|\Z)', body_start, flags=re.DOTALL)
    if not match:
        return None

    for raw_line in match.group(2).splitlines():
        clean = raw_line.strip()
        if clean:
            return clean
    return None


def _extract_signature(content_head: Optional[str], max_len: int = 90) -> str:
    """Deterministically extracts the first real code line as signature ($0)."""
    if not isinstance(content_head, str) or not content_head.strip():
        return ""

    lines = content_head.splitlines()
    code_idx, code_line, _ = _scan_leading_trivia(lines)
    if code_idx is not None and code_line:
        return _truncate_text(code_line, max_len)

    for raw_line in lines:
        stripped = raw_line.strip()
        if stripped:
            return _truncate_text(stripped, max_len)
    return ""


def _extract_first_doc_line(content_head: Optional[str], max_len: int = 90) -> str:
    """Strictly positional doc/comment extraction ($0): never captures body comments."""
    if not isinstance(content_head, str) or not content_head.strip():
        return ""

    lines = content_head.splitlines()
    code_idx, code_line, leading_doc = _scan_leading_trivia(lines)
    if leading_doc:
        return _truncate_text(leading_doc, max_len)

    if code_idx is not None and code_line.startswith(("def ", "async def ", "class ")):
        py_doc = _extract_python_docstring_after_header(lines, code_idx)
        if py_doc:
            return _truncate_text(py_doc, max_len)

    return ""


class GrafoConcierge:
    """Central Facade of Grafo Concierge - unified public API.

    By instantiating this class, all subsystems are initialized
    automatically and interconnected.

    Args:
        sqlite_store: SqliteStore instance.
        vector_store: ChromaVectorStore instance.
        embedding_manager: EmbeddingManager instance.
        ingestion_manager: IngestionManager instance.
        config: Centralized parameters (default: DEFAULT_CONFIG).
    """

    _STORAGE_FACT_SCOPES: frozenset[str] = VALID_SCOPE_TYPES
    _VALID_FACT_SCOPES: frozenset[str] = VALID_SCOPE_TYPES
    _WAKEUP_MIN_TOKEN_BUDGET: int = 200
    _WAKEUP_MAX_TOKEN_BUDGET: int = 8000

    def __init__(
        self,
        sqlite_store: SqliteStore,
        vector_store: ChromaVectorStore,
        embedding_manager: EmbeddingManager,
        ingestion_manager: IngestionManager,
        config: ConciergeConfig = DEFAULT_CONFIG,
        llm_adapter: Any = None,
    ) -> None:
        self._store = sqlite_store
        self._vector = vector_store
        self._embedder = (
            embedding_manager
            if embedding_manager is not None
            else EmbeddingManager(model_name=config.embedding_model)
        )
        self._ingestion = ingestion_manager
        self._config = config

        # Core submodules
        self._project_index = ProjectIndex(sqlite_store, config)
        self._search_engine = HybridSearchEngine(
            sqlite_store=sqlite_store,
            vector_store=vector_store,
            embedding_manager=self._embedder,
            project_index=self._project_index,
            config=config,
        )

        # Semantic Extraction Engine (requires LLM adapter)
        self._semantic_extractor: SemanticExtractor | None = (
            SemanticExtractor(llm_adapter) if llm_adapter else None
        )

        logger.info("GrafoConcierge (Facade) initialized successfully.")

    @property
    def config(self) -> ConciergeConfig:
        """Returns the centralized configuration."""
        return self._config

    # ===================================================================
    # REGISTER — Registers a new project
    # ===================================================================

    def register_project(
        self,
        folder_name: str,
        wing: Optional[str] = None,
        privacy_level: str = "PUBLIC",
        summary: Optional[str] = None,
    ) -> str:
        """Registers a new project in the graph.

        If the project already exists (by folder_name), returns the existing UUID.
        Otherwise, generates a v4 UUID and creates the record.

        Args:
            folder_name: Source directory / project identifier.
            wing: Primary Wing (if None, defaults to default_wing).
            privacy_level: Privacy level (PUBLIC, INTERNAL, RESTRICTED).
            summary: Initial description of the project.

        Returns:
            UUID of the project (new or existing).
        """
        # Checks if already exists
        try:
            existing = self._store.get_project(folder_name)
            logger.info("Project already exists: '%s' → %s", folder_name, existing["uuid"])
            return existing["uuid"]
        except Exception:
            pass

        project_uuid = str(uuid_lib.uuid4())
        primary_wing = wing or self._config.default_wing

        self._store.create_project(
            uuid=project_uuid,
            folder_name=folder_name,
            primary_wing=primary_wing,
            privacy_level=privacy_level,
            summary=summary,
        )

        logger.info(
            "Projeto registrado: '%s' → %s (wing='%s', privacy='%s')",
            folder_name, project_uuid, primary_wing, privacy_level,
        )
        return project_uuid

    # ===================================================================
    # WAKE UP — Re-activation of consciousness
    # ===================================================================

    @staticmethod
    def _estimate_payload_tokens(obj: Any) -> int:
        """Deterministic $0 token estimate (~4 chars/token) for JSON-serialized wakeup payload."""
        raw = json.dumps(obj, ensure_ascii=False, default=str)
        return (len(raw) + 3) // 4 if raw else 0

    def _load_global_memory(self) -> dict[str, list[dict]]:
        """Loads canonical global ('user', 'default') core memory and active semantic facts."""
        core_blocks: list[dict] = []
        facts: list[dict] = []
        try:
            core_blocks = self._store.list_core_memory_blocks(
                DEFAULT_GLOBAL_SCOPE_TYPE, DEFAULT_GLOBAL_SCOPE_ID
            )
        except Exception as e:
            logger.warning("Failed to load global core memory: %s", e)
        try:
            from storage.semantic_logic import get_active_semantic_facts

            with self._store._conn_mgr.read() as conn:
                facts = get_active_semantic_facts(
                    conn, DEFAULT_GLOBAL_SCOPE_TYPE, DEFAULT_GLOBAL_SCOPE_ID
                )
        except Exception as e:
            logger.warning("Failed to load global semantic facts: %s", e)
        return {
            "core_memory": core_blocks,
            "semantic_facts": facts,
        }

    def _build_focused_matches(
        self,
        focus_query: Optional[str],
        resolved_project_uuid: Optional[str],
        top_k: int = 6,
    ) -> list[dict]:
        """Runs privacy-safe compact hybrid search for wake_up focus_query (no raw content)."""
        if not isinstance(focus_query, str) or not focus_query.strip():
            return []
        clean_query = focus_query.strip()
        is_global = resolved_project_uuid is None
        anchor_uuid = "" if is_global else resolved_project_uuid

        try:
            allowed_uuids = set(
                self._project_index.resolve_scoped_uuids(
                    anchor_uuid,
                    include_references=False,
                    all_wings=is_global,
                )
            )
            if not allowed_uuids:
                return []
            raw_results = self.hybrid_search(
                query=clean_query,
                project_uuid=anchor_uuid,
                top_k=top_k,
                include_references=False,
                all_wings=is_global,
            )
        except Exception as e:
            logger.warning("wake_up focus_query search failed: %s", e)
            return []

        matches: list[dict] = []
        for item in raw_results:
            nid = item.get("node_id")
            if nid is None:
                continue
            try:
                node = self._store.get_node(nid)
            except Exception:
                continue
            if node.get("status") != "ACTIVE":
                continue
            node_proj = str(node.get("project_uuid") or "")
            if node_proj not in allowed_uuids:
                continue
            if not is_global and node_proj != resolved_project_uuid:
                continue
            matches.append(
                {
                    "node_id": int(node["id"]),
                    "project_uuid": node_proj,
                    "label": str(node.get("label") or ""),
                    "node_type": str(node.get("node_type") or ""),
                    "summary": _truncate_text(str(node.get("summary") or ""), 180),
                    "hybrid_score": round(float(item.get("score_final") or 0.0), 4),
                }
            )
        return matches

    def _apply_wakeup_budget(
        self,
        result: dict[str, Any],
        token_budget: int,
        mode: str,
    ) -> dict[str, Any]:
        """Applies deterministic $0 priority-based pruning to fit token_budget."""
        clamped = max(
            self._WAKEUP_MIN_TOKEN_BUDGET,
            min(int(token_budget), self._WAKEUP_MAX_TOKEN_BUDGET),
        )
        truncated: list[str] = []

        def _mark(section: str) -> None:
            if section not in truncated:
                truncated.append(section)

        def _tokens() -> int:
            return self._estimate_payload_tokens(result)

        if _tokens() > clamped:
            if mode == "global":
                # Priority: global_memory > active_projects > focused_matches
                while _tokens() > clamped and result.get("focused_matches"):
                    result["focused_matches"].pop()
                    _mark("focused_matches")
                while _tokens() > clamped and result.get("active_projects"):
                    result["active_projects"].pop()
                    _mark("active_projects")
                gm = result.get("global_memory")
                if isinstance(gm, dict):
                    while _tokens() > clamped and gm.get("semantic_facts"):
                        gm["semantic_facts"].pop()
                        _mark("global_memory")
                    while _tokens() > clamped and gm.get("core_memory"):
                        gm["core_memory"].pop()
                        _mark("global_memory")
            else:
                # Priority: resume + global_memory + core_memory + semantic_facts
                #         > recent_commits/handoffs > ast_skeleton > summarized_nodes > focused_matches
                while _tokens() > clamped and result.get("focused_matches"):
                    result["focused_matches"].pop()
                    _mark("focused_matches")

                while _tokens() > clamped and result.get("summarized_nodes"):
                    result["summarized_nodes"].pop()
                    _mark("summarized_nodes")

                if _tokens() > clamped:
                    skel = result.get("ast_skeleton")
                    if isinstance(skel, dict) and (
                        skel.get("top_symbols") or skel.get("modules") or skel.get("text")
                    ):
                        skel["top_symbols"] = []
                        skel["modules"] = []
                        skel["text"] = ""
                        skel["estimated_tokens"] = 0
                        _mark("ast_skeleton")

                if _tokens() > clamped and isinstance(result.get("recent_commits"), list):
                    commits = result["recent_commits"]
                    while _tokens() > clamped and len(commits) > 1:
                        commits.pop()
                        _mark("recent_commits")
                    if _tokens() > clamped and commits:
                        c0 = dict(commits[0])
                        if isinstance(c0.get("technical_changes"), str) and len(c0["technical_changes"]) > 120:
                            c0["technical_changes"] = _truncate_text(c0["technical_changes"], 120)
                            commits[0] = c0
                            _mark("recent_commits")
                    if _tokens() > clamped and commits:
                        commits.pop()
                        _mark("recent_commits")

                if _tokens() > clamped and isinstance(result.get("semantic_facts"), list):
                    while _tokens() > clamped and result["semantic_facts"]:
                        result["semantic_facts"].pop()
                        _mark("semantic_facts")

                gm = result.get("global_memory")
                if _tokens() > clamped and isinstance(gm, dict):
                    while _tokens() > clamped and gm.get("semantic_facts"):
                        gm["semantic_facts"].pop()
                        _mark("global_memory")
                    while _tokens() > clamped and gm.get("core_memory"):
                        gm["core_memory"].pop()
                        _mark("global_memory")

                if _tokens() > clamped and isinstance(result.get("core_memory"), list):
                    while _tokens() > clamped and result["core_memory"]:
                        result["core_memory"].pop()
                        _mark("core_memory")

                if _tokens() > clamped and isinstance(result.get("reference_wings"), list) and result["reference_wings"]:
                    result["reference_wings"] = []
                    _mark("reference_wings")

                if _tokens() > clamped and isinstance(result.get("resume"), str) and len(result["resume"]) > 120:
                    result["resume"] = _truncate_text(result["resume"], 120)
                    _mark("resume")

        estimated = _tokens()
        # Account for the budget envelope itself with one bounded pass if needed
        result["budget"] = {
            "token_budget": clamped,
            "estimated_tokens": estimated,
            "truncated_sections": truncated,
        }
        final_est = self._estimate_payload_tokens(result)
        if final_est > clamped:
            # Final trim on remaining optional fields so budget contract holds strictly
            for key in ("focused_matches", "summarized_nodes", "recent_commits", "semantic_facts", "core_memory", "active_projects"):
                if isinstance(result.get(key), list) and result[key]:
                    while self._estimate_payload_tokens(result) > clamped and result[key]:
                        result[key].pop()
                        _mark(key)
            if self._estimate_payload_tokens(result) > clamped and isinstance(result.get("project"), dict):
                proj_summary = result["project"].get("summary")
                if isinstance(proj_summary, str) and proj_summary:
                    result["project"] = dict(result["project"], summary=_truncate_text(proj_summary, 60))
                    _mark("project")
            result["budget"]["truncated_sections"] = truncated
            final_est = self._estimate_payload_tokens(result)
        result["budget"]["estimated_tokens"] = final_est
        return result

    def wake_up(
        self,
        project_uuid: Optional[str] = None,
        include_global: bool = True,
        focus_query: Optional[str] = None,
        token_budget: int = 1500,
    ) -> dict:
        """Re-activates the agent's consciousness (global-only or project-scoped).

        Aligned with the MCP Tool concierge_wakeup. Read-only (zero SQLite writes).
        """
        raw_proj = str(project_uuid).strip() if isinstance(project_uuid, str) else ""
        global_memory = (
            self._load_global_memory()
            if include_global
            else {"core_memory": [], "semantic_facts": []}
        )

        # --- Global-only mode ---
        if not raw_proj:
            overview_fn = getattr(self._store, "get_projects_overview", None)
            raw_projects = overview_fn() if callable(overview_fn) else self._store.list_projects()
            active_projects: list[dict] = []
            for p in raw_projects:
                active_projects.append(
                    {
                        "uuid": p.get("uuid"),
                        "folder_name": p.get("folder_name"),
                        "primary_wing": p.get("primary_wing"),
                        "privacy_level": p.get("privacy_level"),
                        "summary": _truncate_text(str(p.get("summary") or ""), 160),
                        "last_commit_at": p.get("last_commit_at"),
                        "commits_count": int(p.get("commits_count") or 0),
                        "nodes_count": int(p.get("nodes_count") or 0),
                    }
                )
            focused_matches = self._build_focused_matches(focus_query, None)
            result: dict[str, Any] = {
                "mode": "global",
                "global_memory": global_memory,
                "active_projects": active_projects,
                "focused_matches": focused_matches,
            }
            result = self._apply_wakeup_budget(result, token_budget=token_budget, mode="global")
            logger.info(
                "Wake-up (global): projects=%d, global_facts=%d, global_core=%d, matches=%d, tokens=%d/%d",
                len(result["active_projects"]),
                len(result["global_memory"].get("semantic_facts", [])),
                len(result["global_memory"].get("core_memory", [])),
                len(result["focused_matches"]),
                result["budget"]["estimated_tokens"],
                result["budget"]["token_budget"],
            )
            return result

        # --- Project mode ---
        project = self._store.get_project(raw_proj)
        resolved_uuid = str(project.get("uuid") or raw_proj)
        folder_name = str(project.get("folder_name") or "").strip()

        ref_wings = self._project_index.get_reference_wings(resolved_uuid)
        recent_commits = [
            {k: v for k, v in c.items() if k != "handoff_json"}
            for c in self._store.get_recent_commits(resolved_uuid, limit=5)
        ]
        stats = self._store.get_project_stats(resolved_uuid)

        resume = project.get("summary", "")
        if not resume:
            resume = f"Project '{folder_name or 'unknown'}' — no Context Compass defined."

        # Project semantic facts keyed by real ('project', resolved_uuid) scope
        semantic_facts: list[dict] = []
        try:
            semantic_facts = self.list_facts("project", resolved_uuid)
        except Exception as e:
            logger.warning("Failed to load semantic facts on wake_up: %s", e)

        # Project core memory keyed by ('project', resolved_uuid), plus unshadowed legacy
        # ('user', folder_name|uuid) blocks (excluding 'default'/'global') for read compatibility.
        core_memory: list[dict] = []
        try:
            seen_labels: set[str] = set()
            for block in self._store.list_core_memory_blocks("project", resolved_uuid):
                label = str(block.get("block_label", ""))
                seen_labels.add(label)
                core_memory.append(block)

            legacy_scope_ids: list[str] = []
            if folder_name and folder_name.lower() not in ("default", "global"):
                legacy_scope_ids.append(folder_name)
            if resolved_uuid and resolved_uuid != folder_name and resolved_uuid.lower() not in ("default", "global"):
                legacy_scope_ids.append(resolved_uuid)

            for legacy_id in legacy_scope_ids:
                for block in self._store.list_core_memory_blocks("user", legacy_id):
                    label = str(block.get("block_label", ""))
                    if label not in seen_labels:
                        seen_labels.add(label)
                        core_memory.append(block)
        except Exception as e:
            logger.warning("Failed to load core memory on wake_up: %s", e)

        ast_skeleton = self._build_ast_skeleton(resolved_uuid)

        summarized_nodes: list[dict] = []
        sum_fn = getattr(self._store, "get_summarized_nodes", None)
        if callable(sum_fn):
            try:
                for n in sum_fn(resolved_uuid, limit=20):
                    summarized_nodes.append(
                        {
                            "node_id": int(n["id"]),
                            "label": str(n.get("label") or ""),
                            "node_type": str(n.get("node_type") or ""),
                            "summary": _truncate_text(str(n.get("summary") or ""), 180),
                            "last_commit_at": n.get("last_commit_at"),
                        }
                    )
            except Exception as e:
                logger.warning("Failed to load summarized nodes on wake_up: %s", e)

        focused_matches = self._build_focused_matches(focus_query, resolved_uuid)

        result = {
            "mode": "project",
            "project": project,
            "resume": resume,
            "reference_wings": ref_wings,
            "recent_commits": recent_commits,
            "stats": stats,
            "semantic_facts": semantic_facts,
            "core_memory": core_memory,
            "global_memory": global_memory,
            "ast_skeleton": ast_skeleton,
            "summarized_nodes": summarized_nodes,
            "focused_matches": focused_matches,
        }
        result = self._apply_wakeup_budget(result, token_budget=token_budget, mode="project")

        logger.info(
            "Wake-up (project): project=%s, commits=%d, ref_wings=%d, semantic_facts=%d, core_memory=%d, "
            "summarized=%d, matches=%d, tokens=%d/%d",
            resolved_uuid,
            len(result["recent_commits"]),
            len(result["reference_wings"]),
            len(result["semantic_facts"]),
            len(result["core_memory"]),
            len(result["summarized_nodes"]),
            len(result["focused_matches"]),
            result["budget"]["estimated_tokens"],
            result["budget"]["token_budget"],
        )
        return result

    def _build_ast_skeleton(
        self,
        project_uuid: str,
        max_modules: int = 15,
        max_super_nodes: int = 8,
        max_chars: int = 1100,
    ) -> dict:
        """Builds a deterministic $0 AST architectural skeleton (<300 tokens)."""
        empty = {
            "modules_count": 0,
            "modules": [],
            "top_symbols": [],
            "text": "",
            "estimated_tokens": 0,
        }
        fetcher = getattr(self._store, "get_project_ast_skeleton_data", None)
        if not callable(fetcher):
            return empty

        try:
            raw = fetcher(
                project_uuid,
                max_modules=max_modules,
                max_super_nodes=max_super_nodes,
            )
        except Exception as e:
            logger.warning("Failed to build ast_skeleton for %s: %s", project_uuid, e)
            return empty

        if not isinstance(raw, dict):
            return empty

        raw_modules = raw.get("modules") or []
        raw_symbols = raw.get("top_symbols") or []
        raw_all_labels = raw.get("all_module_labels")
        if not isinstance(raw_modules, list) or not isinstance(raw_symbols, list):
            return empty

        try:
            total_modules = int(raw.get("total_modules", len(raw_modules)))
        except (TypeError, ValueError):
            total_modules = len(raw_modules)

        def _clean_mod_label(raw_lbl: Any) -> str:
            lbl = str(raw_lbl or "").strip().replace("\\", "/")
            if lbl.endswith("::<module>"):
                lbl = lbl[:-10]
            return lbl

        all_module_paths: list[str] = []
        if isinstance(raw_all_labels, list) and raw_all_labels:
            for item in raw_all_labels:
                cleaned = _clean_mod_label(item)
                if cleaned:
                    all_module_paths.append(cleaned)
        else:
            for mod in raw_modules:
                if not isinstance(mod, dict):
                    continue
                cleaned = _clean_mod_label(mod.get("label"))
                if cleaned:
                    all_module_paths.append(cleaned)

        prod_modules = [m for m in all_module_paths if not _is_non_production_path(m)]
        non_prod_modules = [m for m in all_module_paths if _is_non_production_path(m)]

        dir_source = prod_modules if prod_modules else all_module_paths
        dir_buckets: dict[str, list[str]] = {}
        for mod_path in dir_source:
            top_dir = _top_directory_of(mod_path)
            dir_buckets.setdefault(top_dir, []).append(mod_path)

        sorted_dirs = sorted(dir_buckets.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        top_directories = [
            {"dir": d, "modules": len(items)} for d, items in sorted_dirs[:8]
        ]

        modules: list[str] = []
        if max_modules > 0:
            if total_modules <= max_modules:
                modules = (prod_modules + non_prod_modules)[:max_modules]
            else:
                # Round-robin across top directories so the skeleton spans the codebase
                bucket_lists = [list(items) for _, items in sorted_dirs]
                bucket_idx = 0
                while len(modules) < max_modules and any(bucket_lists):
                    if bucket_lists[bucket_idx]:
                        modules.append(bucket_lists[bucket_idx].pop(0))
                    bucket_idx = (bucket_idx + 1) % len(bucket_lists)
                if len(modules) < max_modules:
                    for mod_path in non_prod_modules:
                        if len(modules) >= max_modules:
                            break
                        if mod_path not in modules:
                            modules.append(mod_path)

        prod_raw_symbols: list[dict] = []
        fallback_raw_symbols: list[dict] = []
        for sym in raw_symbols:
            if not isinstance(sym, dict):
                continue
            sym_label = str(sym.get("label") or "")
            if _is_non_production_path(sym_label):
                fallback_raw_symbols.append(sym)
            else:
                prod_raw_symbols.append(sym)

        selected_raw_symbols = prod_raw_symbols[:max_super_nodes]
        if len(selected_raw_symbols) < max_super_nodes:
            needed = max_super_nodes - len(selected_raw_symbols)
            selected_raw_symbols.extend(fallback_raw_symbols[:needed])

        top_symbols: list[dict] = []
        for sym in selected_raw_symbols:
            content_head = sym.get("content_head")
            signature = _extract_signature(content_head, max_len=90)
            stored_summary = re.sub(r"\s+", " ", str(sym.get("summary") or "")).strip()
            note = stored_summary if stored_summary else _extract_first_doc_line(content_head, max_len=90)
            top_symbols.append(
                {
                    "node_id": sym.get("id"),
                    "label": str(sym.get("label") or ""),
                    "node_type": str(sym.get("node_type") or ""),
                    "in_degree": int(sym.get("in_degree") or 0),
                    "call_in_degree": int(sym.get("call_in_degree") or 0),
                    "signature": signature,
                    "summary": note,
                }
            )

        if total_modules == 0 and not modules and not top_symbols:
            return empty

        lines: list[str] = []
        if modules:
            mod_budget = min(max_chars, 420) if top_symbols else max_chars
            prefix = f"Modules ({total_modules}): "
            if total_modules > max_modules and len(top_directories) > 1:
                shown_dirs: list[str] = []
                for idx, entry in enumerate(top_directories):
                    d_label = "./" if entry["dir"] == "." else f"{entry['dir']}/"
                    token = f"{d_label} ({entry['modules']})"
                    omitted_dirs = len(sorted_dirs) - (idx + 1)
                    suffix = f" (+{omitted_dirs} more dirs)" if omitted_dirs > 0 else ""
                    candidate = prefix + ", ".join(shown_dirs + [token]) + suffix
                    if shown_dirs and len(candidate) > mod_budget:
                        break
                    if not shown_dirs and len(candidate) > mod_budget:
                        shown_dirs.append(_truncate_text(token, max(12, mod_budget - len(prefix) - len(suffix))))
                        break
                    shown_dirs.append(token)
                omitted_dirs = len(sorted_dirs) - len(shown_dirs)
                suffix = f" (+{omitted_dirs} more dirs)" if omitted_dirs > 0 else ""
                mod_line = prefix + ", ".join(shown_dirs) + suffix
            else:
                shown: list[str] = []
                for idx, mod_path in enumerate(modules):
                    remaining = total_modules - (idx + 1)
                    suffix = f" (+{remaining} more)" if remaining > 0 else ""
                    candidate = prefix + ", ".join(shown + [mod_path]) + suffix
                    if shown and len(candidate) > mod_budget:
                        break
                    if not shown and len(candidate) > mod_budget:
                        shown.append(_truncate_text(mod_path, max(12, mod_budget - len(prefix) - len(suffix))))
                        break
                    shown.append(mod_path)
                omitted = total_modules - len(shown)
                suffix = f" (+{omitted} more)" if omitted > 0 else ""
                mod_line = prefix + ", ".join(shown) + suffix

            if len(mod_line) <= max_chars:
                lines.append(mod_line)

        if top_symbols:
            header = "Key Symbols:"
            projected = "\n".join(lines + [header]) if lines else header
            if len(projected) <= max_chars:
                lines.append(header)
                for sym in top_symbols:
                    sym_line = f"- {sym['label']} [{sym['node_type']}, calls={sym['call_in_degree']}]"
                    if sym["signature"]:
                        sym_line += f": {sym['signature']}"
                    if sym["summary"]:
                        sym_line += f" — {_truncate_text(sym['summary'], 90)}"
                    current = "\n".join(lines)
                    candidate = f"{current}\n{sym_line}" if current else sym_line
                    if len(candidate) > max_chars:
                        break
                    lines.append(sym_line)

        skeleton_text = "\n".join(lines)
        if len(skeleton_text) > max_chars:
            skeleton_text = skeleton_text[:max_chars].rstrip()

        estimated_tokens = (len(skeleton_text) + 3) // 4 if skeleton_text else 0
        return {
            "modules_count": total_modules,
            "modules": modules,
            "top_directories": top_directories,
            "top_symbols": top_symbols,
            "text": skeleton_text,
            "estimated_tokens": estimated_tokens,
        }

    # ===================================================================
    # MINE — Ingestion of files
    # ===================================================================

    def mine(
        self,
        project_uuid: Optional[str],
        source_path: str,
        auto_tag: bool = True,
        summarize: bool = False,
        time_budget_seconds: Optional[float] = None,
        embed_batch_size: int = 64,
        dry_run: bool = False,
    ) -> dict:
        """Runs the complete ingestion pipeline (concierge mine).

        Delegates to IngestionManager. Does not alter Primary Wing,
        preserving domain neutrality and explicit user classification.

        Args:
            project_uuid: Project UUID.
            source_path: Path to the source directory.
            auto_tag: Enable automatic tag detection.
            summarize: If True, run LLM L0 summarization during ingestion.
            time_budget_seconds: Optional time budget for batched embedding/repair.
            embed_batch_size: Sub-batch size for embedding & vector storage.

        Returns:
            Dict compatible with the MCP Tool concierge_mine response.
        """
        import inspect

        kwargs: dict[str, Any] = {}
        try:
            params = inspect.signature(self._ingestion.mine).parameters
            has_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            if has_var_kw or "summarize" in params:
                kwargs["summarize"] = summarize
            if has_var_kw or "time_budget_seconds" in params:
                kwargs["time_budget_seconds"] = time_budget_seconds
            if has_var_kw or "embed_batch_size" in params:
                kwargs["embed_batch_size"] = embed_batch_size
            if has_var_kw or "dry_run" in params:
                kwargs["dry_run"] = dry_run
        except (ValueError, TypeError):
            pass

        result = self._ingestion.mine(project_uuid, source_path, auto_tag, **kwargs)
        return result.to_dict()

    def summarize_project(self, project_uuid: str, limit: int = 50) -> dict:
        """Generates L0 LLM summaries for active nodes missing summaries."""
        return self._ingestion.summarize_project(project_uuid, limit=limit)

    # ===================================================================
    # SEARCH — Hybrid Search v4
    # ===================================================================

    def hybrid_search(
        self,
        query: str,
        project_uuid: str,
        top_k: Optional[int] = None,
        include_references: bool = False,
        all_wings: bool = False,
        node_type: Optional[str] = None,
        node_types: Optional[list[str]] = None,
    ) -> list[dict]:
        """Hybrid Search v4 — Complete Pipeline.

        Delegates tri-signal orchestration to HybridSearchEngine.
        Aligned with the MCP Tool concierge_search.

        Args:
            query: Search query.
            project_uuid: Anchor project UUID.
            top_k: Maximum results.
            include_references: Include Reference Wings.
            all_wings: Search in all wings.
            node_type: Surgical filter by node type.
            node_types: Optional list of allowed node types (combined with node_type).

        Returns:
            List of dicts with final_score and breakdown, sorted DESC.
        """
        return self._search_engine.search(
            query=query,
            project_uuid=project_uuid,
            top_k=top_k,
            include_references=include_references,
            all_wings=all_wings,
            node_type=node_type,
            node_types=node_types,
        )

    # ===================================================================
    # COMMIT — Consolidated changes registration
    # ===================================================================

    def apply_node_summaries_detailed(
        self,
        project_uuid: str,
        node_summaries: Optional[dict[Any, str]],
        max_summary_chars: int = 300,
    ) -> dict[str, Any]:
        """Applies optional 1-line $0 architectural summaries to active project nodes.

        Accepts file paths, symbol labels, or numeric node IDs (e.g. ``"1438"``),
        strictly scoped to ``project_uuid``, and reports ``unmatched_keys``.
        """
        if not node_summaries or not isinstance(node_summaries, dict):
            return {"updated_ids": [], "updated": 0, "unmatched_keys": []}

        updater_by_label = getattr(self._store, "update_node_summary_by_label", None)
        updater_by_id = getattr(self._store, "update_node_summary_by_id", None)
        if not callable(updater_by_label) and not callable(updater_by_id):
            return {
                "updated_ids": [],
                "updated": 0,
                "unmatched_keys": [str(k) for k in node_summaries.keys()],
            }

        updated_ids: list[int] = []
        seen: set[int] = set()
        unmatched_keys: list[str] = []

        for raw_key, raw_summary in node_summaries.items():
            if isinstance(raw_key, bool) or not isinstance(raw_key, (str, int)):
                unmatched_keys.append(str(raw_key))
                continue
            if not isinstance(raw_summary, str):
                unmatched_keys.append(str(raw_key))
                continue

            clean_target = str(raw_key).strip()
            clean_summary = re.sub(r"\s+", " ", raw_summary).strip()
            if not clean_target or not clean_summary:
                unmatched_keys.append(str(raw_key))
                continue
            if len(clean_summary) > max_summary_chars:
                clean_summary = clean_summary[:max_summary_chars].rstrip()

            node_id: Optional[int] = None
            try:
                if clean_target.isdigit() and callable(updater_by_id):
                    node_id = updater_by_id(project_uuid, int(clean_target), clean_summary)
                if node_id is None and callable(updater_by_label):
                    node_id = updater_by_label(project_uuid, clean_target, clean_summary)
            except Exception as e:
                logger.warning("Failed write-back summary for '%s': %s", clean_target, e)
                unmatched_keys.append(str(raw_key))
                continue

            if isinstance(node_id, int) and not isinstance(node_id, bool):
                if node_id not in seen:
                    seen.add(node_id)
                    updated_ids.append(node_id)
            else:
                unmatched_keys.append(str(raw_key))

        return {
            "updated_ids": updated_ids,
            "updated": len(updated_ids),
            "unmatched_keys": unmatched_keys,
        }

    def apply_node_summaries(
        self,
        project_uuid: str,
        node_summaries: Optional[dict[str, str]],
        max_summary_chars: int = 300,
        return_details: bool = False,
    ) -> list[int] | dict[str, Any]:
        """Applies optional 1-line $0 architectural summaries to active project nodes."""
        details = self.apply_node_summaries_detailed(
            project_uuid=project_uuid,
            node_summaries=node_summaries,
            max_summary_chars=max_summary_chars,
        )
        if return_details:
            return details
        return details["updated_ids"]

    def commit_memory(
        self,
        project_uuid: str,
        phase: str,
        technical_changes: str,
        updated_pointers: Optional[list[str]] = None,
        node_ids: Optional[list[int]] = None,
        node_summaries: Optional[dict[str, str]] = None,
        source_client: Optional[str] = None,
        decisions: Optional[list[str]] = None,
        discarded: Optional[list[str]] = None,
        next_steps: Optional[list[str]] = None,
    ) -> int:
        """Registers a memory commit in the graph (with optional cross-chat hand-off).

        Each commit saves technical changes and updated pointers.
        If node_ids or node_summaries are provided, updates node summaries
        ($0 write-back) and updates last_commit_at of affected nodes.

        Aligned with the MCP Tool concierge_commit.
        """
        commit_id = self._store.create_commit(
            project_uuid=project_uuid,
            phase=phase,
            technical_changes=technical_changes,
            updated_pointers=updated_pointers,
            source_client=source_client,
            decisions=decisions,
            discarded=discarded,
            next_steps=next_steps,
        )

        updated_ids = self.apply_node_summaries(project_uuid, node_summaries)
        merged_node_ids: list[int] = []
        seen_ids: set[int] = set()
        for nid in list(node_ids or []) + updated_ids:
            if nid not in seen_ids:
                seen_ids.add(nid)
                merged_node_ids.append(nid)

        # Update recency of affected nodes
        for nid in merged_node_ids:
            try:
                self._store.touch_node_commit(nid)
            except Exception as e:
                logger.warning("Failed to update recency for node %d: %s", nid, e)

        logger.info(
            "Commit registered: id=%d, project=%s, phase='%s', affected_nodes=%d",
            commit_id, project_uuid, phase, len(merged_node_ids),
        )
        return commit_id

    # ===================================================================
    # RESUME — Context Compass
    # ===================================================================

    def get_resume(self, project_uuid: str) -> str:
        """Returns the Context Compass (concise summary) of the project.

        Aligned with the MCP Tool concierge_resume.

        Args:
            project_uuid: Project UUID.

        Returns:
            String with the project summary (max ~300 tokens).
        """
        project = self._store.get_project(project_uuid)
        resume = project.get("summary", "")

        if not resume:
            stats = self._store.get_project_stats(project_uuid)
            resume = (
                f"Project '{project.get('folder_name', 'unknown')}' "
                f"with {stats.get('total_nodes', 0)} nodes and "
                f"{stats.get('total_edges', 0)} edges. "
                f"Wing: {project.get('primary_wing', 'general')}."
            )

        return resume

    # ===================================================================
    # LAZY LOAD — On-demand node loading
    # ===================================================================

    def lazy_load(self, node_id: int) -> dict:
        """Loads complete node data under demand.

        Updates the node's last_accessed to record the query.
        Aligned with the MCP Tool concierge_load.

        Args:
            node_id: ID of the node to load.

        Returns:
            Dict with all node fields + enriched outgoing and incoming edges.
        """
        node = self._store.get_node(node_id)

        # Update last_accessed (relevant for Selective Amnesia)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        self._store.update_node(node_id, last_accessed=now)

        # Load enriched outgoing and incoming edges for context
        edges_out = self._store.get_edges_from_enriched(node_id)
        edges_in = self._store.get_edges_to_enriched(node_id)

        result = {
            **node,
            "edges_out": edges_out,
            "edges_in": edges_in,
        }

        logger.debug(
            "Lazy Load: node=%d, edges_out=%d, edges_in=%d",
            node_id, len(edges_out), len(edges_in),
        )
        return result

    def lazy_load_batch(self, node_ids: list[int], max_batch: int = 20) -> dict:
        """Loads up to ``max_batch`` nodes in a single batch preserving deduplicated order."""
        if not isinstance(node_ids, list):
            raise ValueError("node_ids must be a non-empty list of integers (max 20).")

        deduped_ids: list[int] = []
        seen: set[int] = set()
        for raw_id in node_ids:
            if isinstance(raw_id, bool) or not isinstance(raw_id, int):
                raise ValueError(f"Invalid node_id {raw_id!r} in node_ids; expected integers.")
            if raw_id not in seen:
                seen.add(raw_id)
                deduped_ids.append(raw_id)

        if not deduped_ids:
            raise ValueError("node_ids must contain at least 1 node ID.")
        if len(deduped_ids) > max_batch:
            raise ValueError(
                f"node_ids accepts at most {max_batch} unique IDs per batch (got {len(deduped_ids)})."
            )

        loaded_nodes: list[dict] = []
        found_ids: list[int] = []
        not_found: list[int] = []
        for nid in deduped_ids:
            try:
                node = self._store.get_node(nid)
            except NodeNotFoundError:
                not_found.append(nid)
                continue
            edges_out = self._store.get_edges_from_enriched(nid)
            edges_in = self._store.get_edges_to_enriched(nid)
            loaded_nodes.append({
                **node,
                "edges_out": edges_out,
                "edges_in": edges_in,
            })
            found_ids.append(nid)

        if found_ids:
            touch_batch = getattr(self._store, "touch_nodes_accessed_batch", None)
            if callable(touch_batch):
                touch_batch(found_ids)
            else:
                now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                for nid in found_ids:
                    self._store.update_node(nid, last_accessed=now)

        return {
            "nodes": loaded_nodes,
            "not_found": not_found,
            "count": len(loaded_nodes),
        }

    # ===================================================================
    # DELETE — Project removal
    # ===================================================================

    def delete_project(self, project_uuid: str) -> None:
        """Removes a project and all associated data.

        Cascade: nodes, edges, trajectories, commits, and reference_wings.
        Also clears associated vectors in ChromaDB.

        Args:
            project_uuid: UUID of the project to remove.
        """
        # Remove vectors from ChromaDB before SQLite (needs node_ids)
        try:
            nodes = self._store.get_nodes_by_project(project_uuid)
            if nodes:
                doc_ids = [f"node_{n['id']}" for n in nodes]
                self._vector.delete_batch(doc_ids)
                logger.info("Vectors removed: %d embeddings from project %s", len(doc_ids), project_uuid)
        except Exception as e:
            logger.warning("Failed to clean vectors from project %s: %s", project_uuid, e)

        # Remove from SQLite (CASCADE handles nodes, edges, etc.)
        self._store.delete_project(project_uuid)
        logger.info("Project removed: %s", project_uuid)

    # ===================================================================
    # SIMILAR — Projects in the same wing
    # ===================================================================

    def find_similar(
        self,
        project_uuid: str,
        limit: int = 5,
        include_references: bool = False,
        all_wings: bool = False,
    ) -> list[dict]:
        """Searches similar projects by domain (same wing).

        Args:
            project_uuid: Anchor project UUID.
            limit: Maximum results.
            include_references: Include Reference Wings.
            all_wings: All wings.

        Returns:
            List of dicts with data of similar projects.
        """
        return self._project_index.find_similar_projects(
            project_uuid, limit, include_references, all_wings,
        )

    # ===================================================================
    # STATUS — Project statistics
    # ===================================================================

    def status(self, project_uuid: str) -> dict:
        """Returns complete project statistics.

        Aligned with the MCP Tool concierge_status.

        Args:
            project_uuid: Project UUID.

        Returns:
            Dict with counters for nodes, edges, commits, trajectories, etc.
        """
        project = self._store.get_project(project_uuid)
        stats = self._store.get_project_stats(project_uuid)
        ref_wings = self._project_index.get_reference_wings(project_uuid)
        last_phase = self._store.get_last_commit_phase(project_uuid)

        return {
            "project": project,
            "stats": stats,
            "reference_wings": ref_wings,
            "last_commit_phase": last_phase,
        }

    # ===================================================================
    # Submodule access (for advanced use / testing)
    # ===================================================================

    @property
    def project_index(self) -> ProjectIndex:
        """Access to ProjectIndex for advanced wing operations."""
        return self._project_index

    @property
    def search_engine(self) -> HybridSearchEngine:
        """Access to HybridSearchEngine for customized searches."""
        return self._search_engine

    @property
    def store(self) -> SqliteStore:
        """Access to SqliteStore (for advanced internal operations)."""
        return self._store

    def search_symbols(self, query: str, project_uuid: Optional[str] = None, limit: int = 50) -> list[dict]:
        """Performs quick symbol search on FTS5."""
        return self._store.search_symbols(query, project_uuid, limit)

    def get_implementations(self, symbol_id: int) -> dict:
        """Returns the exact AST code block stored in the node."""
        node = self._store.get_node(symbol_id)
        return {
            "id": node["id"],
            "label": node["label"],
            "type": node["type"],
            "project_uuid": node["project_uuid"],
            "content": node.get("content"),
            "file_hash": node.get("file_hash"),
        }

    def get_callers(self, symbol_id: int) -> list[dict]:
        """Queries edges to return all calls to the symbol."""
        return self._store.get_callers(symbol_id)

    def get_full_topology(self, project_uuid: Optional[str] = None) -> dict[str, list[dict]]:
        """Returns the complete topology (nodes and edges) in a lightweight format."""
        return self._store.get_lightweight_topology(project_uuid)

    # ===================================================================
    # STORE FACT — Storing Semantic Facts via SemanticExtractor
    # ===================================================================

    def _normalize_memory_scope(self, scope_type: str, scope_id: str) -> tuple[str, str]:
        """Normalizes memory/fact scopes, resolving 'project' strictly to ('project', project_uuid).

        Fails closed with ValueError when scope_type='project' references an unregistered project.
        """
        if not isinstance(scope_type, str) or not scope_type.strip():
            raise ValueError(
                f"Invalid scope_type '{scope_type}'. "
                f"Must be one of: {sorted(self._VALID_FACT_SCOPES)}"
            )
        if not isinstance(scope_id, str) or not scope_id.strip():
            raise ValueError("scope_id cannot be empty.")

        clean_type = scope_type.strip().lower()
        clean_id = scope_id.strip()

        if clean_type not in self._STORAGE_FACT_SCOPES:
            raise ValueError(
                f"Invalid scope_type '{scope_type}'. "
                f"Must be one of: {sorted(self._VALID_FACT_SCOPES)}"
            )

        if clean_type == "project":
            try:
                project = self._store.get_project(clean_id)
            except Exception as exc:
                raise ValueError(
                    f"Project '{clean_id}' not found for scope_type='project'. "
                    "Register the project first or pass a valid project UUID or folder_name."
                ) from exc
            resolved_uuid = str(project.get("uuid") or "").strip() if isinstance(project, dict) else ""
            if not resolved_uuid:
                raise ValueError(
                    f"Project '{clean_id}' not found for scope_type='project'."
                )
            return "project", resolved_uuid

        return clean_type, clean_id

    def _normalize_fact_scope(self, scope_type: str, scope_id: str) -> tuple[str, str]:
        """Backward-compatible wrapper delegating to _normalize_memory_scope."""
        return self._normalize_memory_scope(scope_type, scope_id)

    def store_fact(
        self,
        scope_type: str,
        scope_id: str,
        fact_statement: str,
        supersedes_fact_id: Optional[int] = None,
    ) -> list[dict]:
        """Stores a semantic fact in the graph via SemanticExtractor or atomic supersession.

        Aligned with the MCP Tool concierge_store_fact.
        """
        eff_scope_type, eff_scope_id = self._normalize_memory_scope(scope_type, scope_id)
        if not isinstance(fact_statement, str) or not fact_statement.strip():
            raise ValueError("fact_statement cannot be empty.")
        clean_stmt = fact_statement.strip()

        if supersedes_fact_id is not None:
            if isinstance(supersedes_fact_id, bool) or not isinstance(supersedes_fact_id, int) or supersedes_fact_id <= 0:
                raise ValueError("supersedes_fact_id must be a positive integer.")

            def _do_supersede(conn) -> list[dict]:
                from storage.semantic_logic import (
                    get_semantic_fact_by_id,
                    insert_semantic_fact,
                    invalidate_semantic_fact,
                )

                old_fact = get_semantic_fact_by_id(conn, supersedes_fact_id)
                if old_fact is None:
                    raise ValueError(
                        f"Cannot supersede fact #{supersedes_fact_id}: fact not found."
                    )
                if old_fact.get("t_invalid") is not None:
                    raise ValueError(
                        f"Cannot supersede fact #{supersedes_fact_id}: fact is already invalidated."
                    )
                if (
                    old_fact["scope_type"] != eff_scope_type
                    or old_fact["scope_id"] != eff_scope_id
                ):
                    raise ValueError(
                        f"Cross-scope supersession blocked: fact #{supersedes_fact_id} belongs to "
                        f"{old_fact['scope_type']}/{old_fact['scope_id']}, "
                        f"expected {eff_scope_type}/{eff_scope_id}."
                    )
                invalidate_semantic_fact(conn, supersedes_fact_id)
                new_id = insert_semantic_fact(conn, eff_scope_type, eff_scope_id, clean_stmt)
                return [{
                    "fact": clean_stmt,
                    "action": "UPDATE",
                    "target_id": supersedes_fact_id,
                    "superseded_fact_id": supersedes_fact_id,
                    "fact_id": new_id,
                }]

            results = self._store.write_callback(_do_supersede)
            logger.info(
                "store_fact (supersede): scope=%s/%s, superseded=%d, new_fact_id=%s",
                eff_scope_type, eff_scope_id, supersedes_fact_id, results[0].get("fact_id"),
            )
        elif self._semantic_extractor is None:
            def _do_direct_store(conn) -> list[dict]:
                from storage.semantic_logic import insert_semantic_fact
                fact_id = insert_semantic_fact(conn, eff_scope_type, eff_scope_id, clean_stmt)
                return [{
                    "fact": clean_stmt,
                    "action": "ADD",
                    "target_id": None,
                    "fact_id": fact_id
                }]
            results = self._store.write_callback(_do_direct_store)
            logger.info(
                "store_fact (direct fallback): scope=%s/%s, fact_id=%s",
                eff_scope_type, eff_scope_id, results[0].get("fact_id"),
            )
        else:
            def _do_store(conn) -> list[dict]:
                return self._semantic_extractor.evaluate_and_store_facts(
                    conn=conn,
                    scope_type=eff_scope_type,
                    scope_id=eff_scope_id,
                    new_facts=[clean_stmt],
                )

            results = self._store.write_callback(_do_store)
            logger.info(
                "store_fact: scope=%s/%s, results=%d",
                eff_scope_type, eff_scope_id, len(results),
            )

        # Episodic vector synchronization if vector backend is QdrantVectorStore
        try:
            from core.vector_backend import QdrantVectorStore
            if isinstance(self._vector, QdrantVectorStore) and self._embedder is not None and results:
                for fact in results:
                    fact_id = fact.get("fact_id")
                    statement = fact.get("updated_statement") or fact.get("fact")
                    if fact_id is not None and statement:
                        emb = self._embedder.embed(statement)
                        if emb:
                            metadata = {
                                "scope_type": eff_scope_type,
                                "scope_id": eff_scope_id,
                                "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                                "utility_alpha": 1.0,
                                "utility_beta": 1.0,
                                "fact_id": fact_id,
                                "fact_statement": statement
                            }
                            self._vector.store_embedding(
                                doc_id=f"fact_{fact_id}",
                                embedding=emb,
                                metadata=metadata
                            )
                            logger.info("Semantic fact %d synchronized in Qdrant (episodic_memory).", fact_id)
        except Exception as q_err:
            logger.warning("Failed to synchronize semantic fact in Qdrant: %s", q_err)

        if eff_scope_type == "project" and results:
            for item in results:
                if isinstance(item, dict):
                    item.setdefault("effective_scope_type", eff_scope_type)
                    item.setdefault("effective_scope_id", eff_scope_id)

        return results

    # ===================================================================
    # LIST FACTS — Retrieve active semantic facts for a scope
    # ===================================================================

    def list_facts(
        self,
        scope_type: str,
        scope_id: str,
    ) -> list[dict]:
        """Returns all active semantic facts for a given scope.

        Aligned with the MCP Tool concierge_list_facts.
        """
        from storage.semantic_logic import get_active_semantic_facts

        eff_scope_type, eff_scope_id = self._normalize_memory_scope(scope_type, scope_id)
        with self._store._conn_mgr.read() as conn:
            facts = get_active_semantic_facts(conn, eff_scope_type, eff_scope_id)

        logger.info(
            "list_facts: scope=%s/%s, active_count=%d",
            eff_scope_type, eff_scope_id, len(facts),
        )
        return facts

    # ===================================================================
    # USER CORE MEMORY — Patch 1 (Real 'project' scope in v4.0.0)
    # ===================================================================

    def set_core_memory(
        self,
        scope_type: str,
        scope_id: str,
        block_label: str,
        content: str,
    ) -> int:
        """Stores or updates a core memory block (project, user, session, agent, org)."""
        eff_scope_type, eff_scope_id = self._normalize_memory_scope(scope_type, scope_id)
        return self._store.set_core_memory(eff_scope_type, eff_scope_id, block_label, content)

    def get_core_memory_blocks(
        self,
        scope_type: str,
        scope_id: str,
        block_label: Optional[str] = None,
    ) -> list[dict]:
        """Returns core memory blocks for a scope (project, user, session, agent, org)."""
        eff_scope_type, eff_scope_id = self._normalize_memory_scope(scope_type, scope_id)
        if block_label:
            record = self._store.get_core_memory(eff_scope_type, eff_scope_id, block_label)
            return [record] if record else []
        return self._store.list_core_memory_blocks(eff_scope_type, eff_scope_id)

    # ===================================================================
    # BAYESIAN FEEDBACK LOOP — Patch 3 (+ optional revoke in v4.0.0)
    # ===================================================================

    def update_fact_utility(
        self,
        fact_id: int,
        was_useful: bool,
        revoke: bool = False,
    ) -> None:
        """Updates Bayesian utility of a semantic_fact and optionally revokes it (soft-delete)."""
        from storage.semantic_logic import (
            get_semantic_fact_by_id,
            invalidate_semantic_fact,
            update_memory_utility,
        )

        def _do_update(conn) -> None:
            if revoke:
                old_fact = get_semantic_fact_by_id(conn, fact_id)
                if old_fact is None:
                    raise ValueError(f"Semantic fact #{fact_id} not found.")
                if old_fact.get("t_invalid") is not None:
                    raise ValueError(f"Semantic fact #{fact_id} is already revoked.")
                invalidate_semantic_fact(conn, fact_id)
                if not was_useful:
                    update_memory_utility(conn, fact_id, False)
            else:
                update_memory_utility(conn, fact_id, was_useful)

        self._store.write_callback(_do_update)
        logger.info(
            "update_fact_utility: fact_id=%d, was_useful=%s, revoke=%s",
            fact_id, was_useful, revoke,
        )

    # ===================================================================
    # MCP ARSENAL — Backend-6.1: Life Cycle + Telemetry + Vector
    # ===================================================================

    def update_project(self, project_uuid: str, **fields: Any) -> None:
        """Updates allowed fields of a project (registry).

        Args:
            project_uuid: Project UUID.
            **fields: Fields to update (folder_name, primary_wing,
                      privacy_level, summary).
        """
        self._store.update_project(project_uuid, **fields)
        logger.info("update_project: %s → fields=%s", project_uuid, list(fields.keys()))

    def add_reference_wing(self, project_uuid: str, wing_name: str) -> None:
        """Associates a Reference Wing to the project.

        Rejects empty wing names and self-references to the project's Primary Wing.

        Args:
            project_uuid: Project UUID.
            wing_name: Wing name to associate.

        Raises:
            ValueError: If wing_name is empty or matches the project's Primary Wing.
        """
        if not isinstance(wing_name, str) or not wing_name.strip():
            raise ValueError("wing_name cannot be empty.")
        clean_wing = wing_name.strip()
        primary = self._project_index.get_primary_wing(project_uuid)
        if clean_wing == primary:
            raise ValueError(
                f"Reference Wing '{clean_wing}' cannot be identical to Primary Wing '{primary}'."
            )
        self._project_index.add_reference_wing(project_uuid, clean_wing)
        logger.info("add_reference_wing: %s → wing=%s", project_uuid, clean_wing)

    def remove_reference_wing(self, project_uuid: str, wing_name: str) -> None:
        """Removes a Reference Wing from the project.

        Args:
            project_uuid: Project UUID.
            wing_name: Wing name to remove.
        """
        self._store.remove_reference_wing(project_uuid, wing_name)
        logger.info("remove_reference_wing: %s → wing=%s", project_uuid, wing_name)

    def get_trajectories(self, project_uuid: str) -> list[dict]:
        """Retrieves the history of cognitive trajectories of the project.

        Args:
            project_uuid: Project UUID.

        Returns:
            List of dicts with the registered trajectories.
        """
        return self._store.get_trajectories(project_uuid)

    def count_embeddings(self, project_uuid: Optional[str] = None) -> int:
        """Returns the exact count of vectors in ChromaDB.

        Args:
            project_uuid: If provided, counts only for this project.

        Returns:
            Total number of stored embeddings.
        """
        return self._vector.count(project_uuid)

    def reset_collection(self) -> bool:
        """Destroys and recreates the vector collection (emergency repair).

        CAUTION: Destructive and irreversible operation. Will require re-ingestion.

        Returns:
            True if successful, False otherwise.
        """
        result = self._vector.reset_collection()
        if result:
            logger.warning("reset_collection: vector collection destroyed and recreated.")
        return result
