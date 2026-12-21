"""
interface/mcp_server.py — Grafo Concierge v3.8.0 (Absolute Solidity)

MCP (Model Context Protocol) server exposing Grafo Concierge tools
to LLM agents via FastMCP.

v3.8 REFACTOR: Now consumes exclusively the Central Facade
(core.middleware.GrafoConcierge) instead of instantiating loose internal
dependencies. All business logic has been moved to core/.

v3.8.1 DRY REFACTOR: Extracted @_mcp_handler decorator eliminating timing/
error boilerplate duplicated across 24 handler methods. Added _validate_scope()
and aligned _handle_mine with _resolve_project_identifier().

Tools exposed (31 MCP tools — governed by MCPToolGovernor):
    Core memory & lifecycle:
        concierge_register, concierge_mine, concierge_search, concierge_commit,
        concierge_wakeup, concierge_resume, concierge_load, concierge_status,
        concierge_feedback, concierge_list_projects, update_project, delete_project
    Graph, topology & symbol intelligence:
        get_full_topology, get_trajectories, find_similar, search_symbols,
        get_implementations, get_callers, concierge_get_call_chain,
        add_reference_wing, remove_reference_wing
    Semantic facts, memory & vectors:
        concierge_store_fact, concierge_list_facts, concierge_set_memory,
        concierge_get_memory, count_embeddings, reset_collection
    Governance & durable checkpoints:
        concierge_set_state, agent_save_checkpoint, agent_get_checkpoint,
        agent_list_checkpoints

Architecture:
    This module is ONLY the MCP bridge ↔ Central Facade.
    No business logic resides here. All operations are delegated
    to the GrafoConcierge class (core/middleware.py).
"""

from __future__ import annotations

import functools
import hmac
import logging
import os
import secrets
import time
import traceback
import weakref
from typing import Any, Callable, Optional

from mcp.server.fastmcp import FastMCP

from core.middleware import GrafoConcierge
from services import JanitorService

logger = logging.getLogger("grafo-concierge.mcp")

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


def _is_loopback_host(host: Optional[str]) -> bool:
    """Returns True only for explicit loopback hosts (127.0.0.1, localhost, ::1)."""
    if host is None:
        return False
    normalized = str(host).strip().lower()
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1].strip()
    return normalized in _LOOPBACK_HOSTS


def _get_version() -> str:
    """Resolve package version dynamically via core.version."""
    from core.version import get_version

    return get_version()


# ---------------------------------------------------------------------------
# SDD-08 / SDD-21: Module-level sentinels for standalone MCP tool functions and governance.
# These are injectable by tests (setUp) or by the application bootstrap.
# ---------------------------------------------------------------------------
db_manager = None        # type: ignore[assignment]
checkpointer = None      # type: ignore[assignment]
graph_rag = None         # type: ignore[assignment]
governor = None          # type: ignore[assignment]
_gc = None               # type: ignore[assignment]

_MCP_INSTRUCTIONS: str = (
    "Grafo Concierge — Persistent Code & Memory Graph workflow:\n"
    "1. Preflight: before first mining a new project, run concierge_mine(dry_run=True) and add .conciergeignore if noisy (tests, vendored libs, generated files).\n"
    "2. Session start: call concierge_wakeup (accepts project UUID or folder_name) to restore Context Compass, ast_skeleton, commits, semantic facts, and core_memory.\n"
    "3. Investigation: call concierge_search (use node_types=['CLASS','FUNCTION','METHOD'] to target code) and concierge_load(node_id or node_ids=[...], max 20) before reading files.\n"
    "4. Durable memory: save architectural decisions with concierge_store_fact(scope_type='project', ...) and permanent rules with concierge_set_memory.\n"
    "5. Wrap-up: close milestones with concierge_commit (provide phase, updated_pointers, and optional node_summaries for $0 write-back).\n"
    "6. Governance: starts in PLANNING (read-only); mutations require EXECUTION and destructive tools (delete_project, reset_collection) require MAINTENANCE via GRAFO_DEFAULT_STATE."
)


# ---------------------------------------------------------------------------
# _mcp_handler — decorator for all _handle_* methods
# ---------------------------------------------------------------------------

def _mcp_handler(tool_name: str) -> Callable:
    """Decorator factory that wraps a _handle_* method with timing + error envelope.

    Injects automatically into every decorated handler:
      - Timing: ``"duration_seconds"`` key added to the returned dict.
      - Error envelope: on any unhandled exception returns
        ``{"success": False, "error": str(e), "duration_seconds": ...}``
        and logs via ``logger.error``.
      - ``"success": True`` set via ``setdefault`` when not already present.

    The handler body only needs to return the success payload dict.
    It does NOT need to manage ``t0``, ``elapsed``, or ``except Exception``.

    Args:
        tool_name: Name of the MCP tool (used in the error log message).
    """
    def decorator(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def wrapper(self, *args, **kwargs) -> dict:
            t0 = time.perf_counter()
            try:
                result = fn(self, *args, **kwargs)
                elapsed = time.perf_counter() - t0
                if isinstance(result, dict):
                    result.setdefault("success", True)
                    result["duration_seconds"] = round(elapsed, 3)
                    return result
                # Scalar / non-dict return — wrap transparently
                return {
                    "success": True,
                    "result": result,
                    "duration_seconds": round(elapsed, 3),
                }
            except Exception as e:
                elapsed = time.perf_counter() - t0
                logger.error("%s FAILED: %s", tool_name, e)
                return {
                    "success": False,
                    "error": str(e),
                    "duration_seconds": round(elapsed, 3),
                }
        return wrapper
    return decorator


# ---------------------------------------------------------------------------
# GrafoConciergeServer — Encapsulation of FastMCP + Central Facade
# ---------------------------------------------------------------------------

class GrafoConciergeServer:
    """MCP Server of Grafo Concierge.

    Encapsulates FastMCP and registers tools with access to the Central Facade.
    Each tool is a closure that delegates to the GrafoConcierge instance.

    Args:
        concierge: Instance of the GrafoConcierge Central Facade.
        janitor: Instance of JanitorService (autonomous maintenance).
    """

    # Valid scope types for core memory and semantic facts operations (Schema v4.0.0).
    _VALID_SCOPES: frozenset[str] = frozenset({"project", "user", "session", "agent", "org"})
    _VALID_FACT_SCOPES: frozenset[str] = frozenset({"project", "user", "session", "agent", "org"})

    def __init__(
        self,
        concierge: GrafoConcierge,
        janitor: Optional[JanitorService] = None,
    ) -> None:
        self._gc = concierge
        self._janitor = janitor

        # Read environment variables for host and port (if any)
        host = os.environ.get("GRAFO_HOST", "127.0.0.1")
        self._host: str = host
        try:
            port = int(os.environ.get("GRAFO_PORT", "8000"))
        except ValueError:
            port = 8000

        # Initialize sentinels for checkpoint, graph tools, and governor if not injected
        global db_manager, checkpointer, graph_rag, governor
        if governor is None:
            from core.mcp_governor import get_shared_governor
            governor = get_shared_governor()

        self._governor = governor

        if db_manager is None:
            from core.database import ConciergeDatabaseManager
            from storage.connection import ConnectionManager

            resolved_db_path = None
            shared_conn_mgr = None
            store_obj = getattr(self._gc, "_store", None)
            if store_obj is not None:
                candidate = getattr(store_obj, "connection_manager", None)
                if not isinstance(candidate, ConnectionManager):
                    candidate = getattr(store_obj, "_conn_mgr", None)
                if isinstance(candidate, ConnectionManager):
                    shared_conn_mgr = candidate
                    resolved_db_path = str(candidate._db_path)
                elif candidate is not None:
                    raw_path = getattr(candidate, "_db_path", None)
                    if isinstance(raw_path, (str, os.PathLike)):
                        resolved_db_path = str(raw_path)
            if not resolved_db_path:
                resolved_db_path = os.environ.get("GRAFO_DB_PATH", "data/concierge.db")
            db_manager = ConciergeDatabaseManager(
                resolved_db_path,
                connection_manager=shared_conn_mgr,
            )

        self._db_manager = db_manager

        if checkpointer is None and db_manager is not None:
            from core.checkpointer import AgnosticCheckpointer
            checkpointer = AgnosticCheckpointer(db_manager)

        if graph_rag is None and db_manager is not None:
            from core.graph_rag import GraphRAGEngine
            graph_rag = GraphRAGEngine(db_manager)

        # Creates the FastMCP server
        self._mcp = FastMCP(
            "Grafo Concierge",
            instructions=_MCP_INSTRUCTIONS,
            host=host,
            port=port,
        )
        self._transport_sessions: weakref.WeakKeyDictionary[Any, str] = weakref.WeakKeyDictionary()
        self._session_owner_tokens: weakref.WeakKeyDictionary[Any, str] = weakref.WeakKeyDictionary()
        self._fallback_owner_token: str = secrets.token_hex(32)

        # Enables CORS and optional API Key Authentication on Starlette sse_app
        original_sse_app = self._mcp.sse_app
        def custom_sse_app(*args, **kwargs):
            api_key = self._validate_sse_security()
            app = original_sse_app(*args, **kwargs)
            from starlette.middleware.cors import CORSMiddleware
            from starlette.responses import JSONResponse

            async def health_check(request):
                return JSONResponse({"status": "ok"}, status_code=200)

            app.add_route("/health", health_check, methods=["GET", "HEAD"])

            cfg = getattr(self._gc, "config", None)
            cors_origins_env = os.environ.get("GRAFO_CORS_ORIGINS")
            if cors_origins_env:
                origins = [o.strip() for o in cors_origins_env.split(",") if o.strip()]
            elif cfg and hasattr(cfg, "cors_origins"):
                origins = list(cfg.cors_origins)
            else:
                origins = ["*"]

            # 1. API Key Authentication Pure ASGI Middleware (if configured)
            if api_key:
                from starlette.datastructures import Headers

                expected_key = api_key

                class _BearerAuthASGIMiddleware:
                    def __init__(self, inner_app):
                        self.app = inner_app

                    async def __call__(self, scope, receive, send):
                        if scope.get("type") != "http":
                            await self.app(scope, receive, send)
                            return

                        method = scope.get("method", "")
                        path = scope.get("path", "")
                        raw_path = scope.get("raw_path")
                        if (
                            method in ("GET", "HEAD")
                            and path == "/health"
                            and (raw_path is None or raw_path == b"" or raw_path == b"/health")
                        ):
                            await self.app(scope, receive, send)
                            return

                        # Validate exclusively Authorization: Bearer <key> in constant time
                        auth_header = Headers(scope=scope).get("Authorization", "")
                        is_valid = False
                        if auth_header[:7].lower() == "bearer ":
                            provided_tok = auth_header[7:].strip()
                            if provided_tok:
                                is_valid = hmac.compare_digest(
                                    provided_tok.encode("utf-8"),
                                    expected_key.encode("utf-8"),
                                )

                        if not is_valid:
                            resp = JSONResponse(
                                {"error": "Unauthorized access to Grafo Concierge MCP"},
                                status_code=401,
                            )
                            await resp(scope, receive, send)
                            return

                        await self.app(scope, receive, send)

                app.add_middleware(_BearerAuthASGIMiddleware)

            # 2. CORS Middleware
            allow_creds = True if origins != ["*"] else False
            app.add_middleware(
                CORSMiddleware,
                allow_origins=origins,
                allow_credentials=allow_creds,
                allow_methods=["*"],
                allow_headers=["*"],
            )
            return app
        self._mcp.sse_app = custom_sse_app

        # Registers the tools
        self._register_tools()

        # SDD-21: Configures tool governance and progressive disclosure
        self._setup_tool_governance()

        tool_count = len(self._mcp._tool_manager.list_tools())
        logger.info("GrafoConciergeServer initialized — %d tools registered.", tool_count)

    @property
    def mcp(self) -> FastMCP:
        """Direct access to FastMCP (for run/mount)."""
        return self._mcp

    @property
    def governor(self):
        """Access to the active MCPToolGovernor on the server."""
        return self._governor

    def _resolve_transport_session_id(self) -> str:
        """Resolves a server-side session identifier bound strictly to the MCP transport session."""
        from core.mcp_governor import SecurityException

        try:
            req_ctx = self._mcp._mcp_server.request_context
        except (AttributeError, LookupError):
            req_ctx = None

        if req_ctx is None:
            return "default"

        session_obj = getattr(req_ctx, "session", None)
        if session_obj is None:
            return "default"

        try:
            sid = self._transport_sessions.get(session_obj)
            if sid is None:
                sid = f"mcp-sess-{secrets.token_hex(16)}"
                self._transport_sessions[session_obj] = sid
            return sid
        except TypeError as exc:
            raise SecurityException(
                "Access denied: MCP transport session does not support weak-reference binding."
            ) from exc

    def _resolve_checkpoint_owner_token(self) -> str:
        """Resolves the checkpoint ownership token strictly from transport/server context."""
        from core.mcp_governor import SecurityException

        try:
            req_ctx = self._mcp._mcp_server.request_context
        except (AttributeError, LookupError):
            req_ctx = None

        if req_ctx is not None:
            request_obj = getattr(req_ctx, "request", None)
            session_obj = getattr(req_ctx, "session", None)
            if request_obj is not None:
                headers = getattr(request_obj, "headers", None)
                agent_hdr = ""
                if headers is not None:
                    if hasattr(headers, "items") and isinstance(headers, dict):
                        lower_map = {str(k).lower(): str(v) for k, v in headers.items()}
                        agent_hdr = lower_map.get("x-grafo-agent-token", "").strip()
                    else:
                        agent_hdr = str(
                            headers.get("X-Grafo-Agent-Token")
                            or headers.get("x-grafo-agent-token")
                            or ""
                        ).strip()
                if agent_hdr:
                    return agent_hdr
            else:
                env_tok = os.environ.get("GRAFO_AGENT_TOKEN", "").strip()
                if env_tok:
                    return env_tok

            if session_obj is not None:
                try:
                    tok = self._session_owner_tokens.get(session_obj)
                    if tok is None:
                        tok = secrets.token_hex(32)
                        self._session_owner_tokens[session_obj] = tok
                    return tok
                except TypeError as exc:
                    raise SecurityException(
                        "Access denied: MCP transport session does not support weak-reference binding."
                    ) from exc

        env_tok = os.environ.get("GRAFO_AGENT_TOKEN", "").strip()
        if env_tok:
            return env_tok
        return self._fallback_owner_token

    def _setup_tool_governance(self) -> None:
        """Configures FastMCP listing and execution interceptors under MCPToolGovernor."""
        from core.mcp_governor import SecurityException

        original_tm_call_tool = self._mcp._tool_manager.call_tool

        async def governed_call_tool(name: str, arguments: Any = None, *args, **kwargs):
            session_id = self._resolve_transport_session_id()
            if arguments is None:
                arguments = {}
            elif not isinstance(arguments, dict):
                raise SecurityException(
                    f"Access denied: invalid arguments payload type '{type(arguments).__name__}' for tool '{name}'."
                )

            # Second Layer: Active execution validation (strictly transport-bound session)
            self._governor.validate_tool_execution(session_id, name)

            # Strict schema parameter allowlist: reject undeclared kwargs before FastMCP silently drops them
            tool = self._mcp._tool_manager.get_tool(name)
            if tool is not None:
                declared = set((tool.parameters or {}).get("properties", {}).keys())
                extra = sorted(set(arguments.keys()) - declared)
                if extra:
                    raise SecurityException(
                        f"Access denied: undeclared arguments {extra} rejected for tool '{name}'."
                    )

            return await original_tm_call_tool(name, arguments, *args, **kwargs)

        self._mcp._tool_manager.call_tool = governed_call_tool

        original_mcp_list_tools = self._mcp.list_tools

        async def governed_list_tools():
            tools = await original_mcp_list_tools()
            session_id = self._resolve_transport_session_id()
            return self._governor.filter_tools(session_id, tools)

        self._mcp.list_tools = governed_list_tools
        self._mcp._mcp_server.list_tools()(governed_list_tools)

    # ===================================================================
    # TOOL REGISTRATION
    # ===================================================================

    def _register_tools(self) -> None:
        """Registers all MCP tools as closures with access to self."""

        server = self

        # --- concierge_register ---
        @self._mcp.tool(
            name="concierge_register",
            description=(
                "Registers a new project and defines Privacy Level."
            ),
        )
        def concierge_register(
            project_path: str,
            wing: str = "geral",
            privacy_level: str = "PUBLIC",
            summary: Optional[str] = None,
        ) -> dict:
            """Registers a new project in Grafo Concierge.

            Args:
                project_path: Path or directory name of the project.
                wing: Main wing (Primary Wing). Default: "geral".
                privacy_level: Privacy level (PUBLIC, INTERNAL, RESTRICTED).
                summary: Optional description.

            Returns:
                Dictionary with the generated UUID and status.
            """
            return server._handle_register(project_path, wing, privacy_level, summary)

        # --- concierge_list_projects ---
        @self._mcp.tool(
            name="concierge_list_projects",
            description=(
                "Returns the list of all registered projects in Grafo Concierge, "
                "mapping Project Name -> UUID and Update Date."
            ),
        )
        def concierge_list_projects() -> dict:
            """Returns all Name -> UUID matches of the projects."""
            return server._handle_list_projects()

        # --- concierge_mine ---
        @self._mcp.tool(
            name="concierge_mine",
            description=(
                "Ingests a project from the filesystem into the Memory Graph using a "
                "100% local and deterministic pipeline by default (summarize=False). "
                "Pass dry_run=True for a fast, 100% read-only preflight inventory and "
                ".conciergeignore suggestions before indexing. Otherwise crawls, parses "
                "AST/semantic chunks into SQLite + FTS5, and persists embeddings in "
                "resumable batches to ChromaDB within time_budget_seconds (default 90.0s). "
                "If status == 'partial', call concierge_mine again to resume."
            ),
        )
        def concierge_mine(
            path: str,
            project_identifier: str,
            auto_tag: bool = True,
            time_budget_seconds: Optional[float] = 90.0,
            summarize: bool = False,
            dry_run: bool = False,
        ) -> dict:
            """Ingests a project in the Memory Graph (or runs a read-only preflight when dry_run=True).

            Args:
                path: Absolute path of the directory to ingest.
                project_identifier: Readable name of the project or its UUID.
                auto_tag: If True, extracts tags automatically from files.
                time_budget_seconds: Time budget in seconds for batched embedding/repair (default 90.0).
                summarize: If True, runs LLM L0 summarization during ingestion (default False).
                dry_run: If True, runs a read-only preflight without writing to SQLite/ChromaDB (default False).

            Returns:
                Dictionary with ingestion or preflight report (MCP-compatible).
            """
            return server._handle_mine(
                path,
                project_identifier,
                auto_tag,
                time_budget_seconds=time_budget_seconds,
                summarize=summarize,
                dry_run=dry_run,
            )

        # --- concierge_search ---
        @self._mcp.tool(
            name="concierge_search",
            description=(
                "Call before reading multiple files to run a hybrid search in the Memory Graph "
                "combining vector similarity (cosine), frequency (FTS5/BM25), and graph signals "
                "(recency, centrality). Use node_types (e.g., ['CLASS', 'FUNCTION', 'METHOD']) "
                "to focus on code symbols."
            ),
        )
        def concierge_search(
            query: str,
            project_identifier: str = "",
            top_k: int = 10,
            node_type: Optional[str] = None,
            include_references: bool = False,
            all_wings: bool = False,
            node_types: Optional[list[str]] = None,
        ) -> dict:
            """Hybrid search in the Memory Graph.

            Args:
                query: Natural language query text.
                project_identifier: UUID or name of the project for Strict Scoping.
                                   Optional when all_wings=True.
                top_k: Maximum number of results (default: 10).
                node_type: Optional single filter for node type (FACT, CLASS, FUNCTION, etc.).
                include_references: Include Reference Wings in scope.
                all_wings: Search in all wings (ignores Strict Scoping).
                node_types: Optional list of node types (e.g., ['CLASS', 'FUNCTION', 'METHOD']).

            Returns:
                Dictionary with ranked results and metadata.
            """
            return server._handle_search(
                query, project_identifier, top_k, node_type,
                include_references, all_wings, node_types,
            )

        # --- concierge_commit ---
        @self._mcp.tool(
            name="concierge_commit",
            description=(
                "Call after completing a task or milestone to register consolidated changes "
                "in the Memory Graph. Writes to the commit_log table, updates recency "
                "of affected nodes, and optionally persists 1-line architectural node_summaries ($0 write-back)."
            ),
        )
        def concierge_commit(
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
        ) -> dict:
            """Registers an audited memory commit (with optional cross-chat hand-off).

            Args:
                project_uuid: Project UUID or folder_name.
                phase: Current phase (e.g., "planning", "build", "review", "done").
                technical_changes: Description of the technical changes.
                updated_pointers: Optional list of updated pointers (required for code projects without hand-off fields).
                node_ids: IDs of the affected nodes (updates recency).
                node_summaries: Optional map of file path, node label, or numeric node ID (e.g., {"core/middleware.py": "Facade...", "1438": "Auth handler"}) to concise 1-line architectural summary for $0 write-back.
                source_client: Optional originating client name (e.g., "claude-desktop", "cursor", "antigravity", "codex").
                decisions: Optional list of architectural/conceptual decisions made.
                discarded: Optional list of rejected/discarded approaches.
                next_steps: Optional list of concrete next steps for hand-off.

            Returns:
                Dictionary with commit ID, status, summaries_updated count, and unmatched_keys.
            """
            return server._handle_commit(
                project_uuid,
                phase,
                technical_changes,
                updated_pointers,
                node_ids,
                node_summaries,
                source_client=source_client,
                decisions=decisions,
                discarded=discarded,
                next_steps=next_steps,
            )

        # --- concierge_set_state ---
        @self._mcp.tool(
            name="concierge_set_state",
            description=(
                "Transitions agent operational state in MCPToolGovernor within configured "
                "privilege bounds for the active transport session."
            ),
        )
        def concierge_set_state(
            state_name: str,
        ) -> dict:
            """Transitions active transport session operational state.

            Args:
                state_name: Target state (e.g. PLANNING, EXECUTION, MAINTENANCE).
            """
            active_sid = server._resolve_transport_session_id()
            upper_state = state_name.upper()
            server._governor.set_session_state(active_sid, upper_state)
            return {
                "success": True,
                "session_id": active_sid,
                "active_state": server._governor.get_session_state(active_sid),
            }

        # --- concierge_wakeup ---
        @self._mcp.tool(
            name="concierge_wakeup",
            description=(
                "Call at the start of every session to reactivate cross-chat consciousness. "
                "When project_uuid is omitted, returns global ('user'/'default') memory and active projects. "
                "When project_uuid (UUID or folder_name) is provided, returns Context Compass, Reference Wings, "
                "latest commits/hand-offs, stats, project semantic facts & core memory, global_memory, "
                "ast_skeleton, summarized_nodes, and optional privacy-safe focus_query matches within token_budget."
            ),
        )
        def concierge_wakeup(
            project_uuid: Optional[str] = None,
            include_global: bool = True,
            focus_query: Optional[str] = None,
            token_budget: int = 1500,
        ) -> dict:
            """Agent consciousness reactivation (global-only or project-scoped).

            Args:
                project_uuid: Optional project UUID or folder_name. Omit for global cross-chat wakeup.
                include_global: Include global ('user', 'default') memory in the payload (default True).
                focus_query: Optional query for compact, privacy-safe hybrid matches.
                token_budget: Target token budget (clamped to [200, 8000], default 1500).

            Returns:
                Dictionary with wakeup context and budget telemetry.
            """
            return server._handle_wakeup(
                project_uuid=project_uuid,
                include_global=include_global,
                focus_query=focus_query,
                token_budget=token_budget,
            )

        # --- concierge_resume ---
        @self._mcp.tool(
            name="concierge_resume",
            description=(
                "Returns the Context Compass (concise summary) of the project. "
                "Accepts project UUID or folder_name. Ideal for system prompt injection."
            ),
        )
        def concierge_resume(project_uuid: str) -> dict:
            """Context Compass of the project.

            Args:
                project_uuid: Project UUID or folder_name.

            Returns:
                Dictionary with summary and basic statistics.
            """
            return server._handle_resume(project_uuid)

        # --- concierge_load ---
        @self._mcp.tool(
            name="concierge_load",
            description=(
                "Loads complete node data on demand (Lazy Load) for a single node_id or "
                "a batch of node_ids (max 20). Returns content, tags, metadata, and "
                "enriched edges_out/edges_in (with target_label/target_node_type and "
                "source_label/source_node_type)."
            ),
        )
        def concierge_load(
            node_id: Optional[int] = None,
            node_ids: Optional[list[int]] = None,
        ) -> dict:
            """Loads one node or a batch of up to 20 nodes on demand.

            Args:
                node_id: Single node ID to load (backward-compatible single mode).
                node_ids: Optional list of node IDs to load in batch (max 20 unique IDs).

            Returns:
                Dictionary with node/nodes and enriched edges_out/edges_in.
            """
            return server._handle_load(node_id=node_id, node_ids=node_ids)

        # --- concierge_status ---
        @self._mcp.tool(
            name="concierge_status",
            description=(
                "Returns health status of Grafo Concierge: "
                "project statistics, active vector store (ChromaDB or Qdrant) health, "
                "governance state, LLM status, and latest Janitor report."
            ),
        )
        def concierge_status(
            project_uuid: Optional[str] = None,
        ) -> dict:
            """System health status.

            Args:
                project_uuid: Project UUID or folder_name (optional). If omitted,
                              returns global status.

            Returns:
                Dictionary with health metrics and statistics.
            """
            return server._handle_status(project_uuid)

        # --- search_symbols ---
        @self._mcp.tool(
            name="search_symbols",
            description=(
                "Performs fast search of symbol signatures (classes/functions) "
                "in the FTS5 index of Grafo Concierge."
            ),
        )
        def search_symbols(
            query: str,
            project_uuid: Optional[str] = None,
        ) -> dict:
            """Searches code symbols by name in the FTS5 index.

            Args:
                query: Text or symbol name to search.
                project_uuid: Project UUID or folder_name (optional).

            Returns:
                Dictionary with list of symbols and details.
            """
            return server._handle_search_symbols(query, project_uuid)

        # --- get_implementations ---
        @self._mcp.tool(
            name="get_implementations",
            description=(
                "Returns implementation (AST code block) corresponding to a symbol node."
            ),
        )
        def get_implementations(symbol_id: int) -> dict:
            """Returns the implementation of a symbol node.

            Args:
                symbol_id: Numeric ID of the symbol node.

            Returns:
                Dictionary with the symbol implementation (code).
            """
            return server._handle_get_implementations(symbol_id)

        # --- get_callers ---
        @self._mcp.tool(
            name="get_callers",
            description=(
                "Returns all callers of a symbol node by analyzing the Graph edges."
            ),
        )
        def get_callers(symbol_id: int) -> dict:
            """Returns callers of a symbol.

            Args:
                symbol_id: Numeric ID of the symbol node.

            Returns:
                Dictionary with callers and relationship details.
            """
            return server._handle_get_callers(symbol_id)

        # --- concierge_store_fact ---
        @self._mcp.tool(
            name="concierge_store_fact",
            description=(
                "Writes a semantic fact to the Memory Graph via SemanticExtractor or atomic supersession. "
                "Accepted scope_type values: 'project' (keyed by project_uuid; "
                "scope_id accepts UUID or folder_name and survives folder renames), "
                "'user', 'session', 'agent', 'org'. Optionally pass supersedes_fact_id to atomically "
                "invalidate an active fact in the same scope and replace it with the new statement."
            ),
        )
        def concierge_store_fact(
            scope_type: str,
            scope_id: str,
            fact_statement: str,
            supersedes_fact_id: Optional[int] = None,
        ) -> dict:
            """Writes a semantic fact to the graph.

            Args:
                scope_type: Scope type ('project', 'user', 'session', 'agent', 'org').
                scope_id: Unique identifier of scope (project UUID or folder_name when scope_type='project').
                fact_statement: Fact/preference text to write.
                supersedes_fact_id: Optional active fact ID in the same scope to atomically invalidate and replace.

            Returns:
                Dictionary with decisions made (and superseded_fact_id when provided).
            """
            return server._handle_store_fact(
                scope_type, scope_id, fact_statement, supersedes_fact_id=supersedes_fact_id
            )

        # --- concierge_list_facts ---
        @self._mcp.tool(
            name="concierge_list_facts",
            description=(
                "Lists all active semantic facts for a given scope. "
                "Accepted scope_type values: 'project' (scope_id accepts project UUID or folder_name), "
                "'user', 'session', 'agent', 'org'. "
                "IMPORTANT: Each fact object contains a stable 'id' field (the database primary key). "
                "Always reference facts by this 'id' (e.g., 'Fact #<id>'). "
                "Never use list position or sequential counting — IDs may have gaps due to "
                "bi-temporal invalidation of superseded facts."
            ),
        )
        def concierge_list_facts(
            scope_type: str,
            scope_id: str,
        ) -> dict:
            """Lists active semantic facts for a scope.

            Args:
                scope_type: Scope type ('project', 'user', 'session', 'agent', 'org').
                scope_id: Unique identifier of scope (project UUID or folder_name when scope_type='project').

            Returns:
                Dictionary with success, facts list, and count.
            """
            return server._handle_list_facts(scope_type, scope_id)

        # --- concierge_set_memory ---
        @self._mcp.tool(
            name="concierge_set_memory",
            description=(
                "Writes or updates a persistent core memory block (user_core_memory). "
                "Accepted scope_type values: 'project' (scope_id accepts UUID or folder_name), "
                "'user', 'session', 'agent', 'org'."
            ),
        )
        def concierge_set_memory(
            scope_type: str,
            scope_id: str,
            block_label: str,
            content: str,
        ) -> dict:
            """Writes a persistent core memory block.

            Args:
                scope_type: Scope type ('project', 'user', 'session', 'agent', 'org').
                scope_id: Unique identifier of scope (project UUID or folder_name when scope_type='project').
                block_label: Block label (e.g. 'preferred_language', 'persona_name').
                content: Content to store in the block.

            Returns:
                Dictionary with success and memory_id of the record.
            """
            return server._handle_set_memory(scope_type, scope_id, block_label, content)

        # --- concierge_get_memory ---
        @self._mcp.tool(
            name="concierge_get_memory",
            description=(
                "Queries persistent core memory blocks. "
                "Accepted scope_type values: 'project' (scope_id accepts UUID or folder_name), "
                "'user', 'session', 'agent', 'org'. "
                "If block_label is provided, returns only that block; otherwise returns all blocks of the scope."
            ),
        )
        def concierge_get_memory(
            scope_type: str,
            scope_id: str,
            block_label: Optional[str] = None,
        ) -> dict:
            """Queries core memory blocks.

            Args:
                scope_type: Scope type ('project', 'user', 'session', 'agent', 'org').
                scope_id: Unique identifier of scope (project UUID or folder_name when scope_type='project').
                block_label: Specific label (optional). If absent, returns all.

            Returns:
                Dictionary with success and list of blocks.
            """
            return server._handle_get_memory(scope_type, scope_id, block_label)

        # --- concierge_feedback ---
        @self._mcp.tool(
            name="concierge_feedback",
            description=(
                "Registers utility feedback on a semantic fact (semantic_fact). "
                "Triggers Bayesian learning: increments utility_alpha (success) or "
                "utility_beta (failure). Optionally set revoke=True to perform an auditable "
                "bi-temporal soft-delete (sets t_invalid)."
            ),
        )
        def concierge_feedback(
            fact_id: int,
            was_useful: bool,
            revoke: bool = False,
        ) -> dict:
            """Registers utility feedback (and optional revocation) of a semantic fact.

            Args:
                fact_id: ID of the semantic_fact to evaluate (id field returned by concierge_store_fact).
                was_useful: True if the fact was useful in the response, False otherwise.
                revoke: If True, invalidates (soft-deletes) the fact by setting t_invalid.

            Returns:
                Dictionary with success, fact_id, was_useful, revoked, and message.
            """
            return server._handle_feedback(fact_id, was_useful, revoke=revoke)

        # --- get_full_topology ---
        @self._mcp.tool(
            name="get_full_topology",
            description=(
                "Returns the complete topology of nodes and edges (call graph, "
                "symbols, files and dependencies) in an ultra-lean way. "
                "Used by the Web Dashboard for real-time 3D visualizations. "
                "Does not include text summaries or embeddings."
            ),
        )
        def get_full_topology(
            project_identifier: Optional[str] = None,
        ) -> dict:
            """Returns the complete topology of nodes and edges in the database.

            Args:
                project_identifier: Optional project UUID or name to filter the data.

            Returns:
                Dictionary containing success, list of nodes and list of edges.
            """
            return server._handle_get_full_topology(project_identifier)

        # --- delete_project ---
        @self._mcp.tool(
            name="delete_project",
            description=(
                "Physically removes a project and all linked records, "
                "including nodes, edges, commits, trajectories and associated embeddings."
            ),
        )
        def delete_project(project_identifier: str) -> dict:
            """Removes a project and all its cascading data.

            Args:
                project_identifier: UUID or directory name of the project.
            """
            return server._handle_delete_project(project_identifier)

        # --- update_project ---
        @self._mcp.tool(
            name="update_project",
            description=(
                "Updates permitted cadastral fields of a project "
                "(folder_name, primary_wing, privacy_level, summary)."
            ),
        )
        def update_project(
            project_identifier: str,
            folder_name: Optional[str] = None,
            primary_wing: Optional[str] = None,
            privacy_level: Optional[str] = None,
            summary: Optional[str] = None,
        ) -> dict:
            """Updates a project registration.

            Args:
                project_identifier: UUID or directory name of the project.
                folder_name: New directory name (optional).
                primary_wing: New primary wing of the project (optional).
                privacy_level: Privacy level (PUBLIC, INTERNAL, RESTRICTED) (optional).
                summary: New descriptive summary of the project (optional).
            """
            return server._handle_update_project(
                project_identifier, folder_name, primary_wing, privacy_level, summary
            )

        # --- add_reference_wing ---
        @self._mcp.tool(
            name="add_reference_wing",
            description="Associates a recommended reference wing (Reference Wing) with a project.",
        )
        def add_reference_wing(project_identifier: str, wing_name: str) -> dict:
            """Associates a recommended wing with the project.

            Args:
                project_identifier: UUID or directory name of the project.
                wing_name: Name of the wing to associate.
            """
            return server._handle_add_reference_wing(project_identifier, wing_name)

        # --- remove_reference_wing ---
        @self._mcp.tool(
            name="remove_reference_wing",
            description="Removes an associated reference wing (Reference Wing) from a project.",
        )
        def remove_reference_wing(project_identifier: str, wing_name: str) -> dict:
            """Removes an associated wing from the project.

            Args:
                project_identifier: UUID or directory name of the project.
                wing_name: Name of the wing to remove.
            """
            return server._handle_remove_reference_wing(project_identifier, wing_name)

        # --- find_similar ---
        @self._mcp.tool(
            name="find_similar",
            description="Searches other registered projects that share the same domain of technical expertise.",
        )
        def find_similar(
            project_identifier: str,
            limit: int = 5,
            include_references: bool = False,
            all_wings: bool = False,
        ) -> dict:
            """Searches similar projects in the same technical wing.

            Args:
                project_identifier: UUID or directory name of the anchor project.
                limit: Maximum limit of projects returned (default: 5).
                include_references: If True, includes reference wings in search.
                all_wings: If True, searches in all wings indistinctly.
            """
            return server._handle_find_similar(project_identifier, limit, include_references, all_wings)

        # --- get_trajectories ---
        @self._mcp.tool(
            name="get_trajectories",
            description="Retrieves the detailed history of cognitive trajectories and previous navigation steps of the project.",
        )
        def get_trajectories(project_identifier: str) -> dict:
            """Retrieves history of cognitive trajectories.

            Args:
                project_identifier: UUID or directory name of the project.
            """
            return server._handle_get_trajectories(project_identifier)

        # --- count_embeddings ---
        @self._mcp.tool(
            name="count_embeddings",
            description="Returns the exact count of vectors (embeddings) stored in the vector collection.",
        )
        def count_embeddings(project_identifier: Optional[str] = None) -> dict:
            """Counts collection vectors.

            Args:
                project_identifier: If provided, filters and counts only vectors of this project.
            """
            return server._handle_count_embeddings(project_identifier)

        # --- reset_collection ---
        @self._mcp.tool(
            name="reset_collection",
            description=(
                "Destroys and recreates the physical vector collection (emergency repair). "
                "WARNING: Irreversible operation that deletes ALL vectors!"
            ),
        )
        def reset_collection() -> dict:
            """Destroys and recreates the collection of vectors."""
            return server._handle_reset_collection()

        # --- concierge_get_call_chain ---
        @self._mcp.tool(
            name="concierge_get_call_chain",
            description=(
                "Resolves recursive call chains over canonical 'edges' and 'nodes' tables in SQLite WAL. "
                "Traverses relations where relation_type = 'calls', valid_to_commit IS NULL and status = 'ACTIVE'. "
                "Note: Call edges are extracted from AST parsers based on symbol names (confidence_tag='EXTRACTED'), "
                "not full static type checking; name collisions between functions in different files may cause false positives. "
                "Excludes root start node from results. Scope is confined to a single project."
            ),
        )
        def tool_concierge_get_call_chain(
            start_node: str,
            depth_limit: int = 5,
            project_identifier: Optional[str] = None,
        ) -> list:
            """Resolves recursive call chain dependencies via GraphRAGEngine.

            Args:
                start_node: Root file path (e.g. 'src/core.py') or symbol ('src/core.py::my_func').
                depth_limit: Maximum traversal recursion depth (1 to 10). Default: 5.
                project_identifier: Optional project UUID or folder_name. Required if start_node exists in multiple projects.

            Returns:
                Flat list of connected child file paths, ordered by depth then path, excluding root.
            """
            return concierge_get_call_chain(start_node, depth_limit, project_identifier)

        # --- agent_save_checkpoint ---
        @self._mcp.tool(
            name="agent_save_checkpoint",
            description=(
                "Persists arbitrary AI agent state dictionaries as JSON blobs in SQLite WAL "
                "under composite primary key (agent_id, session_id, checkpoint_id)."
            ),
        )
        def tool_agent_save_checkpoint(
            agent_id: str,
            session_id: str,
            checkpoint_id: str,
            state_dict: dict,
        ) -> str:
            """Persists agent state in SQLite WAL via AgnosticCheckpointer.

            Args:
                agent_id: Identifier of the agent (e.g. primary_agent, cognitive_agent).
                session_id: Unique session run identifier.
                checkpoint_id: Identifier of the step/checkpoint (e.g. init, step_1).
                state_dict: Arbitrary dictionary containing agent variables, memory, and state.

            Returns:
                JSON string with 'success' (bool) and 'message' (str).
            """
            return agent_save_checkpoint(
                agent_id,
                session_id,
                checkpoint_id,
                state_dict,
                owner_token=server._resolve_checkpoint_owner_token(),
            )

        # --- agent_get_checkpoint ---
        @self._mcp.tool(
            name="agent_get_checkpoint",
            description=(
                "Retrieves and decodes the persisted state dictionary for a specific agent step."
            ),
        )
        def tool_agent_get_checkpoint(
            agent_id: str,
            session_id: str,
            checkpoint_id: str,
        ) -> dict:
            """Retrieves agent state from SQLite WAL via AgnosticCheckpointer.

            Args:
                agent_id: Identifier of the agent.
                session_id: Session run identifier.
                checkpoint_id: Step identifier.

            Returns:
                Decoded state dictionary, or {} if not found.
            """
            return agent_get_checkpoint(
                agent_id,
                session_id,
                checkpoint_id,
                owner_token=server._resolve_checkpoint_owner_token(),
            )

        # --- agent_list_checkpoints ---
        @self._mcp.tool(
            name="agent_list_checkpoints",
            description=(
                "Returns the chronological timeline of checkpoints for Time-Travel navigation."
            ),
        )
        def tool_agent_list_checkpoints(
            agent_id: str,
            session_id: str,
        ) -> list:
            """Returns chronological timeline of checkpoints.

            Args:
                agent_id: Identifier of the agent.
                session_id: Session run identifier.

            Returns:
                List of dicts with 'checkpoint_id' and 'created_at' ordered ASC.
            """
            return agent_list_checkpoints(
                agent_id,
                session_id,
                owner_token=server._resolve_checkpoint_owner_token(),
            )

    @staticmethod
    def _is_syntactic_uuid(value: str) -> bool:
        """Returns True iff value is a valid syntactic UUID string."""
        if not isinstance(value, str):
            return False
        cleaned = value.strip()
        if not cleaned:
            return False
        import uuid
        try:
            uuid.UUID(cleaned)
            return True
        except (ValueError, AttributeError, TypeError):
            return False

    @classmethod
    def _derive_new_project_name(cls, project_identifier: str, path: str) -> str:
        """Derives the project folder_name for auto-registration or dry_run.

        Preserves an explicit non-UUID project_identifier so different project names
        pointing to the same directory never collide with existing projects.
        """
        cleaned = (project_identifier or "").strip() if isinstance(project_identifier, str) else ""
        if cleaned and not cls._is_syntactic_uuid(cleaned):
            return cleaned
        return os.path.basename(path.rstrip(r"\/")) or cleaned

    def _resolve_project_identifier(self, project_identifier: str) -> str:
        """Resolves project_identifier (UUID or folder_name) to project_uuid.
        
        Raises ValueError if the name is not found in the database.
        """
        import uuid
        try:
            uuid.UUID(project_identifier)
            return project_identifier
        except ValueError:
            pass

        try:
            project = self._gc.store.get_project(project_identifier)
            return project["uuid"]
        except Exception:
            raise ValueError(
                f"Project '{project_identifier}' not found. "
                "Please list available projects using concierge_list_projects."
            )

    def _validate_scope(self, scope_type: str, scope_id: str) -> None:
        """Validates scope_type against _VALID_SCOPES and scope_id for non-emptiness."""
        self._normalize_memory_scope(scope_type, scope_id)

    def _normalize_memory_scope(self, scope_type: str, scope_id: str) -> tuple[str, str]:
        """Validates and normalizes memory/fact scopes (project resolves strictly to UUID)."""
        normalizer = getattr(self._gc, "_normalize_memory_scope", None)
        if callable(normalizer):
            normalized = normalizer(scope_type, scope_id)
            if isinstance(normalized, tuple) and len(normalized) == 2:
                return normalized

        if not isinstance(scope_type, str) or scope_type.strip().lower() not in self._VALID_FACT_SCOPES:
            raise ValueError(
                f"Invalid scope_type '{scope_type}'. "
                f"Must be one of: {sorted(self._VALID_FACT_SCOPES)}"
            )
        if not isinstance(scope_id, str) or not scope_id.strip():
            raise ValueError("scope_id cannot be empty.")
        clean_type = scope_type.strip().lower()
        clean_id = scope_id.strip()
        if clean_type == "project":
            try:
                proj = self._gc.store.get_project(clean_id)
            except Exception as exc:
                raise ValueError(
                    f"Project '{clean_id}' not found for scope_type='project'. "
                    "Register the project first or pass a valid project UUID or folder_name."
                ) from exc
            resolved_uuid = str(proj.get("uuid") or "").strip() if isinstance(proj, dict) else ""
            if not resolved_uuid:
                raise ValueError(f"Project '{clean_id}' not found for scope_type='project'.")
            return "project", resolved_uuid
        return clean_type, clean_id

    def _normalize_fact_scope(self, scope_type: str, scope_id: str) -> tuple[str, str]:
        """Backward-compatible wrapper delegating to _normalize_memory_scope."""
        return self._normalize_memory_scope(scope_type, scope_id)

    # ===================================================================
    # HANDLER: concierge_list_projects
    # ===================================================================

    @_mcp_handler("concierge_list_projects")
    def _handle_list_projects(self) -> dict:
        """Handler for concierge_list_projects."""
        projects = self._gc.store.list_projects()
        formatted = {}
        for p in projects:
            name = p["folder_name"]
            updated = p["updated_at"][:10] if p["updated_at"] else ""
            formatted[name] = {"uuid": p["uuid"], "updated_at": updated}
        return {"projects": formatted}

    # ===================================================================
    # HANDLER: concierge_register
    # ===================================================================

    @_mcp_handler("concierge_register")
    def _handle_register(
        self, project_path: str, wing: str, privacy_level: str, summary: Optional[str]
    ) -> dict:
        """Handler for concierge_register — delegates to Facade."""
        folder_name = os.path.basename(project_path.strip(r"\/")) or project_path

        project_uuid = self._gc.register_project(
            folder_name=folder_name,
            wing=wing,
            privacy_level=privacy_level,
            summary=summary or f"Project registered via MCP: {folder_name}",
        )

        logger.info(
            "concierge_register OK: %s → %s (wing=%s, privacy=%s)",
            folder_name, project_uuid, wing, privacy_level,
        )

        return {
            "success": True,
            "project_uuid": project_uuid,
            "folder_name": folder_name,
            "wing": wing,
            "privacy_level": privacy_level,
        }

    # ===================================================================
    # HANDLER: concierge_mine  (manual — error dict includes traceback + path)
    # ===================================================================

    def _handle_mine(
        self,
        path: str,
        project_identifier: str,
        auto_tag: bool = True,
        time_budget_seconds: Optional[float] = 90.0,
        summarize: bool = False,
        dry_run: bool = False,
    ) -> dict:
        """Handler for concierge_mine — delegates to Facade."""
        t0 = time.perf_counter()

        try:
            from storage.store import ProjectNotFoundError

            # Resolve project: existing UUID/name → auto-register if not found (skipped on dry_run)
            cleaned_identifier = (
                project_identifier.strip() if isinstance(project_identifier, str) else ""
            )
            is_uuid_identifier = self._is_syntactic_uuid(cleaned_identifier)
            try:
                project_uuid = self._resolve_project_identifier(
                    cleaned_identifier or project_identifier
                )
                project = self._gc.store.get_project(project_uuid)
                project_name = project.get("folder_name", cleaned_identifier or project_identifier)
            except (ValueError, ProjectNotFoundError, KeyError) as resolve_err:
                if is_uuid_identifier:
                    if dry_run:
                        project_uuid = None
                        project_name = self._derive_new_project_name(cleaned_identifier, path)
                    else:
                        raise ValueError(
                            f"Project UUID '{cleaned_identifier}' not found. "
                            "Provide a project name to auto-register or register it first."
                        ) from resolve_err
                else:
                    project_name = self._derive_new_project_name(cleaned_identifier, path)
                    if dry_run:
                        project_uuid = None
                    else:
                        project_uuid = self._gc.register_project(
                            folder_name=project_name,
                            summary=f"Project ingested from: {path}",
                        )

            # Signals Idle-Lock for the Janitor only on real ingestion
            if not dry_run and self._janitor:
                self._janitor.signal_mine_start()

            try:
                result = self._gc.mine(
                    project_uuid,
                    path,
                    auto_tag=auto_tag,
                    summarize=summarize,
                    time_budget_seconds=time_budget_seconds,
                    dry_run=dry_run,
                )
            finally:
                if not dry_run and self._janitor:
                    self._janitor.signal_mine_end()

            elapsed = time.perf_counter() - t0
            result.update({
                "success": True,
                "project_uuid": project_uuid,
                "project_name": project_name,
                "path": path,
                "duration_seconds": round(elapsed, 3),
            })

            logger.info(
                "concierge_mine OK: %s → %d files, %d nodes, %.2fs (dry_run=%s)",
                project_name,
                result.get("files_eligible", result.get("files_processed", 0)),
                result.get("nodes_created", 0),
                elapsed,
                dry_run,
            )
            return result

        except Exception as e:
            elapsed = time.perf_counter() - t0
            logger.error("concierge_mine FAILED: %s — %s", project_identifier, e)
            return {
                "success": False,
                "error": str(e),
                "traceback": traceback.format_exc(),
                "project_name": project_identifier,
                "path": path,
                "duration_seconds": round(elapsed, 3),
            }

    # ===================================================================
    # HANDLER: concierge_search  (manual — error dict includes query + results)
    # ===================================================================

    def _handle_search(
        self,
        query: str,
        project_identifier: str,
        top_k: int,
        node_type: Optional[str],
        include_references: bool,
        all_wings: bool,
        node_types: Optional[list[str]] = None,
    ) -> dict:
        """Handler for concierge_search — delegates to Facade."""
        t0 = time.perf_counter()

        logger.info(
            "[concierge_search] query='%.60s' project_identifier=%r "
            "top_k=%d all_wings=%s",
            query, project_identifier, top_k, all_wings,
        )

        try:
            # When all_wings=True and no project_identifier is given, skip
            # UUID resolution — the search spans every wing anyway.
            if all_wings and not project_identifier:
                project_uuid = ""
            else:
                # Transparent resolution of project_identifier
                project_uuid = self._resolve_project_identifier(project_identifier)

            results = self._gc.hybrid_search(
                query=query,
                project_uuid=project_uuid,
                top_k=top_k,
                include_references=include_references,
                all_wings=all_wings,
                node_type=node_type,
                node_types=node_types,
            )

            # Enriches with node data for MCP response (defense-in-depth scope check)
            allowed_uuids: Optional[set[str]] = None
            if hasattr(self._gc, "project_index"):
                allowed_uuids = set(
                    self._gc.project_index.resolve_scoped_uuids(
                        project_uuid,
                        include_references=include_references,
                        all_wings=all_wings,
                    )
                )

            enriched = []
            for item in results:
                try:
                    node = self._gc.store.get_node(item["node_id"])
                    if node.get("status") != "ACTIVE":
                        continue
                    if allowed_uuids is not None and node.get("project_uuid") not in allowed_uuids:
                        continue
                    breakdown = item.get("score_breakdown", {})
                    enriched.append({
                        "node_id": item["node_id"],
                        "label": node.get("label", ""),
                        "summary": node.get("summary", ""),
                        "node_type": node.get("node_type", ""),
                        "tags": node.get("tags", []),
                        "hybrid_score": round(item.get("score_final", 0), 4),
                        "vector_score": round(breakdown.get("vetorial", 0), 4),
                        "fts_score": round(breakdown.get("frequencia", 0), 4),
                        "recency_score": round(breakdown.get("recencia", 0), 4),
                        "centrality_score": round(breakdown.get("centralidade", 0), 4),
                        "is_super_node": item.get("is_super_node", False),
                    })
                except Exception:
                    logger.debug("Node %d not found in enrichment.", item.get("node_id"))

            elapsed = time.perf_counter() - t0

            logger.info(
                "concierge_search OK: query='%.40s' → %d results, %.3fs",
                query, len(enriched), elapsed,
            )

            return {
                "success": True,
                "query": query,
                "project_uuid": project_uuid,
                "results_count": len(enriched),
                "results": enriched,
                "duration_seconds": round(elapsed, 3),
            }

        except Exception as e:
            elapsed = time.perf_counter() - t0
            logger.error("concierge_search FAILED: %s", e)
            return {
                "success": False,
                "error": str(e),
                "query": query,
                "project_uuid": project_identifier,
                "results": [],
                "duration_seconds": round(elapsed, 3),
            }

    # ===================================================================
    # HANDLER: concierge_commit
    # ===================================================================

    @_mcp_handler("concierge_commit")
    def _handle_commit(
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
    ) -> dict:
        """Handler for concierge_commit — delegates to Facade."""
        resolved_uuid = self._resolve_project_identifier(project_uuid)

        applied_ids: list[int] = []
        unmatched_keys: list[str] = []
        if node_summaries:
            detailed_fn = getattr(self._gc, "apply_node_summaries_detailed", None)
            if callable(detailed_fn):
                summary_res = detailed_fn(resolved_uuid, node_summaries)
                applied_ids = list(summary_res.get("updated_ids", []))
                unmatched_keys = list(summary_res.get("unmatched_keys", []))
            elif hasattr(self._gc, "apply_node_summaries"):
                applied_ids = self._gc.apply_node_summaries(resolved_uuid, node_summaries)

        effective_pointers = (
            list(updated_pointers)
            if updated_pointers
            else (
                [str(k) for k in node_summaries.keys()]
                if isinstance(node_summaries, dict) and node_summaries
                else []
            )
        )

        merged_node_ids: Optional[list[int]]
        if applied_ids or node_ids:
            seen: set[int] = set()
            merged: list[int] = []
            for nid in list(node_ids or []) + applied_ids:
                if nid not in seen:
                    seen.add(nid)
                    merged.append(nid)
            merged_node_ids = merged
        else:
            merged_node_ids = node_ids

        commit_id = self._gc.commit_memory(
            project_uuid=resolved_uuid,
            phase=phase,
            technical_changes=technical_changes,
            updated_pointers=effective_pointers,
            node_ids=merged_node_ids,
            node_summaries=None,
            source_client=source_client,
            decisions=decisions,
            discarded=discarded,
            next_steps=next_steps,
        )
        logger.info(
            "concierge_commit OK: id=%d, project=%s, phase='%s', summaries_updated=%d, unmatched=%d",
            commit_id, resolved_uuid, phase, len(applied_ids), len(unmatched_keys),
        )
        return {
            "success": True,
            "commit_id": commit_id,
            "project_uuid": resolved_uuid,
            "phase": phase,
            "summaries_updated": len(applied_ids),
            "unmatched_keys": unmatched_keys,
        }

    # ===================================================================
    # HANDLER: concierge_wakeup
    # ===================================================================

    @_mcp_handler("concierge_wakeup")
    def _handle_wakeup(
        self,
        project_uuid: Optional[str] = None,
        include_global: bool = True,
        focus_query: Optional[str] = None,
        token_budget: int = 1500,
    ) -> dict:
        """Handler for concierge_wakeup — global-only or project-scoped."""
        resolved_uuid: Optional[str] = None
        if isinstance(project_uuid, str) and project_uuid.strip():
            resolved_uuid = self._resolve_project_identifier(project_uuid.strip())
        result = self._gc.wake_up(
            project_uuid=resolved_uuid,
            include_global=include_global,
            focus_query=focus_query,
            token_budget=token_budget,
        )
        result["success"] = True
        logger.info("concierge_wakeup OK: project=%s, mode=%s", resolved_uuid or "<global>", result.get("mode"))
        return result

    # ===================================================================
    # HANDLER: concierge_resume
    # ===================================================================

    @_mcp_handler("concierge_resume")
    def _handle_resume(self, project_uuid: str) -> dict:
        """Handler for concierge_resume — delegates to Facade."""
        resolved_uuid = self._resolve_project_identifier(project_uuid)
        resume = self._gc.get_resume(resolved_uuid)
        project = self._gc.store.get_project(resolved_uuid)
        stats = self._gc.store.get_project_stats(resolved_uuid)
        logger.info("concierge_resume OK: project=%s", resolved_uuid)
        return {
            "success": True,
            "project_uuid": resolved_uuid,
            "folder_name": project.get("folder_name", ""),
            "primary_wing": project.get("primary_wing", "geral"),
            "resume": resume,
            "stats": stats,
        }

    # ===================================================================
    # HANDLER: concierge_load
    # ===================================================================

    @_mcp_handler("concierge_load")
    def _handle_load(
        self,
        node_id: Optional[int] = None,
        node_ids: Optional[list[int]] = None,
    ) -> dict:
        """Handler for concierge_load — supports single node_id or batch node_ids (max 20)."""
        if node_ids is not None:
            if not isinstance(node_ids, list) or not node_ids:
                return {
                    "success": False,
                    "error": "node_ids must be a non-empty list of integers (max 20).",
                }
            if len(node_ids) > 20:
                return {
                    "success": False,
                    "error": f"node_ids accepts at most 20 items per batch (got {len(node_ids)}).",
                }
            batch = self._gc.lazy_load_batch(node_ids, max_batch=20)
            items = [
                {
                    "node": item,
                    "edges_out": item.get("edges_out", []),
                    "edges_in": item.get("edges_in", []),
                }
                for item in batch["nodes"]
            ]
            logger.info(
                "concierge_load batch OK: loaded=%d, not_found=%d",
                batch["count"], len(batch["not_found"]),
            )
            return {
                "success": True,
                "nodes": items,
                "not_found": batch["not_found"],
                "count": batch["count"],
            }

        if node_id is None:
            return {
                "success": False,
                "error": "Provide either node_id or node_ids (max 20).",
            }

        result = self._gc.lazy_load(node_id)
        logger.info("concierge_load OK: node_id=%d", node_id)
        return {
            "success": True,
            "node": result,
            "edges_out": result.get("edges_out", []),
            "edges_in": result.get("edges_in", []),
        }

    # ===================================================================
    # HANDLER: concierge_status
    # ===================================================================

    @staticmethod
    def _safe_raw_attr(obj: Any, name: str) -> Any:
        """Reads an attribute or property without triggering MagicMock child creation."""
        if obj is None:
            return None
        try:
            obj_dict = object.__getattribute__(obj, "__dict__")
            if name in obj_dict:
                return obj_dict[name]
        except AttributeError:
            pass
        cls_attr = getattr(type(obj), name, None)
        if isinstance(cls_attr, property):
            try:
                return getattr(obj, name)
            except Exception:
                return None
        return None

    def _inspect_vector_store_status(self) -> dict:
        """Collects active vector store health defensively without touching secrets."""
        vector = self._safe_raw_attr(self._gc, "vector")
        if vector is None:
            vector = self._safe_raw_attr(self._gc, "_vector")
        backend = type(vector).__name__ if vector is not None else "none"
        avail_raw = self._safe_raw_attr(vector, "_available")
        if isinstance(avail_raw, (bool, int)):
            available = bool(avail_raw)
        else:
            conn_raw = self._safe_raw_attr(vector, "_connected")
            available = bool(conn_raw) if isinstance(conn_raw, (bool, int)) else False
        lightweight_mode = (
            os.environ.get("GRAFO_LIGHTWEIGHT_MODE", "false").strip().lower() == "true"
        )
        return {
            "backend": backend,
            "available": available,
            "lightweight_mode": lightweight_mode,
        }

    def _inspect_llm_status(self) -> dict:
        """Collects LLM adapter status defensively without ever exposing API keys."""
        ingestion = self._safe_raw_attr(self._gc, "_ingestion")
        if ingestion is None:
            ingestion = self._safe_raw_attr(self._gc, "ingestion")
        summarizer = self._safe_raw_attr(ingestion, "_summarizer")
        if summarizer is None:
            summarizer = self._safe_raw_attr(ingestion, "summarizer")
        llm = self._safe_raw_attr(summarizer, "_llm")
        if llm is None:
            llm = self._safe_raw_attr(summarizer, "llm_adapter")
        if llm is None:
            sem = self._safe_raw_attr(self._gc, "_semantic_extractor")
            llm = self._safe_raw_attr(sem, "_llm")

        if llm is not None:
            enabled = self._safe_raw_attr(llm, "is_enabled")
            if not isinstance(enabled, bool):
                enabled = self._safe_raw_attr(llm, "_is_enabled")
            provider = self._safe_raw_attr(llm, "provider")
            if not isinstance(provider, str):
                provider = self._safe_raw_attr(llm, "_provider")
            model = self._safe_raw_attr(llm, "model_name")
            if not isinstance(model, str):
                model = self._safe_raw_attr(llm, "_model_name")
            if isinstance(enabled, bool) and isinstance(provider, str) and isinstance(model, str):
                return {
                    "enabled": enabled,
                    "provider": provider,
                    "model": model,
                }

        from ingestion.summarizer import (
            _PROVIDER_KEY_ENV_VARS,
            _resolve_effective_api_key,
            resolve_llm_provider,
        )

        model = os.environ.get("GRAFO_LLM_MODEL", "gemini-2.0-flash").strip() or "gemini-2.0-flash"
        explicit_provider = os.environ.get("GRAFO_LLM_PROVIDER", "")
        base_url = os.environ.get("GRAFO_LLM_BASE_URL", "")
        api_key = os.environ.get("GRAFO_LLM_API_KEY", "")
        provider = resolve_llm_provider(
            model_name=model,
            api_key=api_key or None,
            base_url=base_url or None,
            explicit=explicit_provider or None,
        )
        if provider == "disabled":
            enabled = False
        elif provider in _PROVIDER_KEY_ENV_VARS:
            enabled = bool(_resolve_effective_api_key(provider, api_key or None))
        else:
            enabled = True
        return {
            "enabled": bool(enabled),
            "provider": str(provider),
            "model": str(model),
        }

    @_mcp_handler("concierge_status")
    def _handle_status(self, project_uuid: Optional[str]) -> dict:
        """Handler for concierge_status — delegates to Facade + components."""
        resolved_uuid: Optional[str] = None
        if project_uuid:
            resolved_uuid = self._resolve_project_identifier(project_uuid)

        status: dict = {
            "success": True,
            "system": f"Grafo Concierge v{_get_version()}",
            "components": {},
        }

        # --- SQLite Health ---
        try:
            projects = self._gc.store.list_projects()
            status["components"]["sqlite"] = {
                "status": "healthy",
                "total_projects": len(projects),
            }
        except Exception as e:
            status["components"]["sqlite"] = {
                "status": "degraded",
                "error": str(e),
            }

        # --- Janitor ---
        if self._janitor:
            last = self._janitor.last_reports
            janitor_status = {
                "status": "active" if self._janitor.is_running else "idle",
                "total_runs": len(last),
            }
            if last:
                janitor_status["last_report"] = last[-1].to_dict()
            status["components"]["janitor"] = janitor_status
        else:
            status["components"]["janitor"] = {"status": "not_configured"}

        # --- Governance ---
        try:
            session_id = self._resolve_transport_session_id()
        except Exception:
            session_id = "default"
        status["components"]["governance"] = {
            "default_state": getattr(self._governor, "default_state", "PLANNING"),
            "max_state": getattr(self._governor, "max_state", "PLANNING"),
            "session_state": (
                self._governor.get_session_state(session_id)
                if hasattr(self._governor, "get_session_state")
                else "PLANNING"
            ),
        }

        # --- Vector Store ---
        status["components"]["vector_store"] = self._inspect_vector_store_status()

        # --- LLM ---
        status["components"]["llm"] = self._inspect_llm_status()

        # --- Project Stats (if UUID/name provided) ---
        if resolved_uuid:
            try:
                project_status = self._gc.status(resolved_uuid)
                status["project"] = project_status
            except Exception as e:
                status["project"] = {
                    "uuid": resolved_uuid,
                    "error": str(e),
                }

        logger.info("concierge_status OK")
        return status

    # ===================================================================
    # HANDLER: search_symbols
    # ===================================================================

    @_mcp_handler("search_symbols")
    def _handle_search_symbols(self, query: str, project_uuid: Optional[str] = None) -> dict:
        """Handler for search_symbols."""
        resolved_uuid: Optional[str] = None
        if project_uuid is not None and str(project_uuid).strip():
            resolved_uuid = self._resolve_project_identifier(str(project_uuid).strip())
            # Fail fast if a well-formed UUID does not exist in projects table
            self._gc.store.get_project(resolved_uuid)

        results = self._gc.store.search_symbols(query, project_uuid=resolved_uuid)
        formatted = [
            {
                "id": r["id"],
                "label": r["label"],
                "node_type": r.get("node_type") or str(r.get("type") or "").upper(),
                "file_path": r.get("label", ""),
                "summary": r.get("summary") or "",
            }
            for r in results
        ]
        return {"success": True, "symbols": formatted}

    # ===================================================================
    # HANDLER: get_implementations
    # ===================================================================

    @_mcp_handler("get_implementations")
    def _handle_get_implementations(self, symbol_id: int) -> dict:
        """Handler for get_implementations — delegates to Central Facade."""
        impl = self._gc.get_implementations(symbol_id)
        return {
            "success": True,
            "symbol_id": symbol_id,
            "label": impl.get("label", ""),
            "type": impl.get("type", ""),
            "implementation": impl.get("content", ""),
            "project_uuid": impl.get("project_uuid", ""),
        }

    # ===================================================================
    # HANDLER: get_callers
    # ===================================================================

    @_mcp_handler("get_callers")
    def _handle_get_callers(self, symbol_id: int) -> dict:
        """Handler for get_callers — strictly filters relation_type='calls' on active nodes."""
        rows = self._gc.store.get_callers(symbol_id)
        callers = [
            {
                "id": row["id"],
                "label": row["label"],
                "node_type": row.get("node_type") or str(row.get("type") or "").upper(),
                "relation_type": row.get("relation_type", "calls"),
            }
            for row in rows
        ]
        return {"success": True, "symbol_id": symbol_id, "callers": callers}

    # ===================================================================
    # HANDLER: concierge_store_fact
    # ===================================================================

    @_mcp_handler("concierge_store_fact")
    def _handle_store_fact(
        self,
        scope_type: str,
        scope_id: str,
        fact_statement: str,
        supersedes_fact_id: Optional[int] = None,
    ) -> dict:
        """Handler for concierge_store_fact — delegates to Facade with fail-fast validation."""
        eff_scope_type, eff_scope_id = self._normalize_memory_scope(scope_type, scope_id)
        if not fact_statement or not fact_statement.strip():
            raise ValueError("fact_statement cannot be empty.")

        results = self._gc.store_fact(
            scope_type=scope_type,
            scope_id=scope_id,
            fact_statement=fact_statement,
            supersedes_fact_id=supersedes_fact_id,
        )
        logger.info(
            "concierge_store_fact OK: scope=%s/%s (effective=%s/%s), decisions=%d, superseded=%s",
            scope_type, scope_id, eff_scope_type, eff_scope_id, len(results), supersedes_fact_id,
        )
        payload: dict[str, Any] = {
            "success": True,
            "scope_type": scope_type,
            "scope_id": scope_id,
            "decisions": results,
        }
        if results and isinstance(results[0], dict) and results[0].get("fact_id") is not None:
            payload["fact_id"] = results[0]["fact_id"]
        if supersedes_fact_id is not None:
            payload["superseded_fact_id"] = supersedes_fact_id
        if eff_scope_type == "project":
            payload["effective_scope_type"] = eff_scope_type
            payload["effective_scope_id"] = eff_scope_id
        return payload

    # ===================================================================
    # HANDLER: concierge_list_facts
    # ===================================================================

    @_mcp_handler("concierge_list_facts")
    def _handle_list_facts(
        self, scope_type: str, scope_id: str,
    ) -> dict:
        """Handler for concierge_list_facts — delegates to Facade."""
        eff_scope_type, eff_scope_id = self._normalize_memory_scope(scope_type, scope_id)
        facts = self._gc.list_facts(scope_type=scope_type, scope_id=scope_id)
        logger.info(
            "concierge_list_facts OK: scope=%s/%s (effective=%s/%s), count=%d",
            scope_type, scope_id, eff_scope_type, eff_scope_id, len(facts),
        )
        payload: dict[str, Any] = {
            "success": True,
            "scope_type": scope_type,
            "scope_id": scope_id,
            "facts_count": len(facts),
            "facts": facts,
        }
        if eff_scope_type == "project":
            payload["effective_scope_type"] = eff_scope_type
            payload["effective_scope_id"] = eff_scope_id
        return payload

    # ===================================================================
    # RUN — Server initialization
    # ===================================================================

    def _resolve_sse_api_key(self) -> str:
        """Resolves non-empty SSE API key from config or GRAFO_API_KEY env var."""
        cfg = getattr(self._gc, "config", None)
        cfg_key = getattr(cfg, "api_key", None) if cfg is not None else None
        if isinstance(cfg_key, str) and cfg_key.strip():
            return cfg_key.strip()
        env_key = os.environ.get("GRAFO_API_KEY")
        if isinstance(env_key, str) and env_key.strip():
            return env_key.strip()
        return ""

    def _validate_sse_security(self) -> str:
        """Enforces fail-closed SSE startup outside loopback when GRAFO_API_KEY is unset."""
        settings = getattr(self._mcp, "settings", None)
        host = getattr(settings, "host", None)
        if not isinstance(host, str):
            host = self._host
        api_key = self._resolve_sse_api_key()
        if not _is_loopback_host(host) and not api_key:
            raise RuntimeError(
                f"Refusing to start SSE transport on non-loopback GRAFO_HOST={host!r} "
                "without GRAFO_API_KEY configured. Set a non-empty GRAFO_API_KEY "
                "or bind GRAFO_HOST to a loopback address (127.0.0.1, localhost, ::1)."
            )
        return api_key

    def run(self, transport: str = "stdio") -> None:
        """Starts the MCP server.

        Args:
            transport: Transport type ('stdio' or 'sse').
        """
        import asyncio
        if transport == "sse":
            self._validate_sse_security()
        logger.info("Starting Grafo Concierge MCP Server (transport=%s)...", transport)

        async def _run_server():
            if transport == "sse":
                await self._mcp.run_sse_async()
            else:
                await self._mcp.run_stdio_async()

        try:
            asyncio.run(_run_server())
        except KeyboardInterrupt:
            logger.info("Server stopped by user interrupt.")

    # ===================================================================
    # HANDLER: concierge_set_memory
    # ===================================================================

    @_mcp_handler("concierge_set_memory")
    def _handle_set_memory(
        self,
        scope_type: str,
        scope_id: str,
        block_label: str,
        content: str,
    ) -> dict:
        """Handler for concierge_set_memory — delegates to Facade with fail-fast validation."""
        eff_scope_type, eff_scope_id = self._normalize_memory_scope(scope_type, scope_id)
        if not block_label or not block_label.strip():
            raise ValueError("block_label cannot be empty.")
        if not content or not content.strip():
            raise ValueError("content cannot be empty.")

        memory_id = self._gc.set_core_memory(
            scope_type=scope_type,
            scope_id=scope_id,
            block_label=block_label,
            content=content,
        )
        logger.info(
            "concierge_set_memory OK: scope=%s/%s (effective=%s/%s), label=%s, id=%s",
            scope_type, scope_id, eff_scope_type, eff_scope_id, block_label, memory_id,
        )
        payload: dict[str, Any] = {
            "success": True,
            "memory_id": memory_id,
            "scope_type": scope_type,
            "scope_id": scope_id,
            "block_label": block_label,
        }
        if eff_scope_type == "project":
            payload["effective_scope_type"] = eff_scope_type
            payload["effective_scope_id"] = eff_scope_id
        return payload

    # ===================================================================
    # HANDLER: concierge_get_memory
    # ===================================================================

    @_mcp_handler("concierge_get_memory")
    def _handle_get_memory(
        self,
        scope_type: str,
        scope_id: str,
        block_label: Optional[str],
    ) -> dict:
        """Handler for concierge_get_memory — delegates to Facade with fail-fast validation."""
        eff_scope_type, eff_scope_id = self._normalize_memory_scope(scope_type, scope_id)
        blocks = self._gc.get_core_memory_blocks(
            scope_type=scope_type,
            scope_id=scope_id,
            block_label=block_label,
        )
        logger.info(
            "concierge_get_memory OK: scope=%s/%s (effective=%s/%s), label=%s, blocks=%d",
            scope_type, scope_id, eff_scope_type, eff_scope_id, block_label or '*', len(blocks),
        )
        payload: dict[str, Any] = {
            "success": True,
            "scope_type": scope_type,
            "scope_id": scope_id,
            "block_label": block_label,
            "blocks": blocks,
        }
        if eff_scope_type == "project":
            payload["effective_scope_type"] = eff_scope_type
            payload["effective_scope_id"] = eff_scope_id
        return payload

    # ===================================================================
    # HANDLER: concierge_feedback
    # ===================================================================

    @_mcp_handler("concierge_feedback")
    def _handle_feedback(
        self,
        fact_id: int,
        was_useful: bool,
        revoke: bool = False,
    ) -> dict:
        """Handler for concierge_feedback — Bayesian learning + optional bi-temporal revocation."""
        self._gc.update_fact_utility(fact_id=fact_id, was_useful=was_useful, revoke=revoke)
        if revoke:
            updated_field = "t_invalid,utility_beta" if not was_useful else "t_invalid"
            message = f"Fact {fact_id} revoked (t_invalid set)."
            if not was_useful:
                message = f"Fact {fact_id} revoked (t_invalid set) and utility_beta incremented."
        else:
            updated_field = "utility_alpha" if was_useful else "utility_beta"
            message = f"{updated_field} incremented for fact {fact_id}."
        logger.info(
            "concierge_feedback OK: fact_id=%d, was_useful=%s, revoke=%s, %s",
            fact_id, was_useful, revoke, updated_field,
        )
        return {
            "success": True,
            "fact_id": fact_id,
            "was_useful": was_useful,
            "revoked": bool(revoke),
            "updated_field": updated_field,
            "message": message,
        }

    # ===================================================================
    # HANDLER: get_full_topology
    # ===================================================================

    @_mcp_handler("get_full_topology")
    def _handle_get_full_topology(self, project_identifier: Optional[str] = None) -> dict:
        """Handler for get_full_topology."""
        project_uuid = None
        if project_identifier:
            project_uuid = self._resolve_project_identifier(project_identifier)

        topology = self._gc.get_full_topology(project_uuid)
        logger.info(
            "get_full_topology OK: project=%s, nodes=%d, edges=%d",
            project_identifier or "ALL",
            len(topology.get("nodes", [])),
            len(topology.get("edges", [])),
        )
        return {
            "success": True,
            "nodes": topology.get("nodes", []),
            "edges": topology.get("edges", []),
        }

    # ===================================================================
    # HANDLER: delete_project
    # ===================================================================

    @_mcp_handler("delete_project")
    def _handle_delete_project(self, project_identifier: str) -> dict:
        """Handler for delete_project."""
        project_uuid = self._resolve_project_identifier(project_identifier)
        self._gc.delete_project(project_uuid)
        logger.info("delete_project OK: %s", project_uuid)
        return {"success": True, "project_uuid": project_uuid}

    # ===================================================================
    # HANDLER: update_project
    # ===================================================================

    @_mcp_handler("update_project")
    def _handle_update_project(
        self,
        project_identifier: str,
        folder_name: Optional[str] = None,
        primary_wing: Optional[str] = None,
        privacy_level: Optional[str] = None,
        summary: Optional[str] = None,
    ) -> dict:
        """Handler for update_project."""
        project_uuid = self._resolve_project_identifier(project_identifier)
        fields = {}
        if folder_name is not None:
            fields["folder_name"] = folder_name
        if primary_wing is not None:
            fields["primary_wing"] = primary_wing
        if privacy_level is not None:
            fields["privacy_level"] = privacy_level
        if summary is not None:
            fields["summary"] = summary

        self._gc.update_project(project_uuid, **fields)
        logger.info(
            "update_project OK: %s with fields=%s",
            project_uuid, list(fields.keys()),
        )
        return {
            "success": True,
            "project_uuid": project_uuid,
            "updated_fields": list(fields.keys()),
        }

    # ===================================================================
    # HANDLER: add_reference_wing
    # ===================================================================

    @_mcp_handler("add_reference_wing")
    def _handle_add_reference_wing(self, project_identifier: str, wing_name: str) -> dict:
        """Handler for add_reference_wing."""
        project_uuid = self._resolve_project_identifier(project_identifier)
        self._gc.add_reference_wing(project_uuid, wing_name)
        logger.info("add_reference_wing OK: %s -> %s", project_uuid, wing_name)
        return {"success": True, "project_uuid": project_uuid, "wing_name": wing_name}

    # ===================================================================
    # HANDLER: remove_reference_wing
    # ===================================================================

    @_mcp_handler("remove_reference_wing")
    def _handle_remove_reference_wing(self, project_identifier: str, wing_name: str) -> dict:
        """Handler for remove_reference_wing."""
        project_uuid = self._resolve_project_identifier(project_identifier)
        self._gc.remove_reference_wing(project_uuid, wing_name)
        logger.info("remove_reference_wing OK: %s -> %s", project_uuid, wing_name)
        return {"success": True, "project_uuid": project_uuid, "wing_name": wing_name}

    # ===================================================================
    # HANDLER: find_similar
    # ===================================================================

    @_mcp_handler("find_similar")
    def _handle_find_similar(
        self,
        project_identifier: str,
        limit: int = 5,
        include_references: bool = False,
        all_wings: bool = False,
    ) -> dict:
        """Handler for find_similar."""
        project_uuid = self._resolve_project_identifier(project_identifier)
        similar = self._gc.find_similar(
            project_uuid=project_uuid,
            limit=limit,
            include_references=include_references,
            all_wings=all_wings,
        )
        logger.info("find_similar OK: %s (limit=%d)", project_uuid, limit)
        return {
            "success": True,
            "project_uuid": project_uuid,
            "similar_projects": similar,
        }

    # ===================================================================
    # HANDLER: get_trajectories
    # ===================================================================

    @_mcp_handler("get_trajectories")
    def _handle_get_trajectories(self, project_identifier: str) -> dict:
        """Handler for get_trajectories."""
        project_uuid = self._resolve_project_identifier(project_identifier)
        trajectories = self._gc.get_trajectories(project_uuid)
        logger.info("get_trajectories OK: %s", project_uuid)
        return {
            "success": True,
            "project_uuid": project_uuid,
            "trajectories": trajectories,
        }

    # ===================================================================
    # HANDLER: count_embeddings
    # ===================================================================

    @_mcp_handler("count_embeddings")
    def _handle_count_embeddings(self, project_identifier: Optional[str] = None) -> dict:
        """Handler for count_embeddings."""
        project_uuid = None
        if project_identifier:
            project_uuid = self._resolve_project_identifier(project_identifier)

        count = self._gc.count_embeddings(project_uuid)
        logger.info(
            "count_embeddings OK: project=%s, count=%d",
            project_uuid or "ALL", count,
        )
        return {"success": True, "project_uuid": project_uuid, "count": count}

    # ===================================================================
    # HANDLER: reset_collection
    # ===================================================================

    @_mcp_handler("reset_collection")
    def _handle_reset_collection(self) -> dict:
        """Handler for reset_collection."""
        success = self._gc.reset_collection()
        logger.info("reset_collection OK: %s", success)
        return {"success": success}


# ===================================================================
# SDD-08: STANDALONE MODULE-LEVEL MCP TOOL FUNCTIONS
# ===================================================================
# These functions are callable directly as module-level functions
# (e.g., mcp_server.agent_save_checkpoint(...)) and delegate to the
# module-level sentinel instances (checkpointer, graph_rag).
# They serve as JSON-RPC bridge functions for external agent integration.
# ===================================================================

import json as _json
import re as _re


def agent_save_checkpoint(
    agent_id: str,
    session_id: str,
    checkpoint_id: str,
    state_dict: dict,
    owner_token: Optional[str] = None,
) -> str:
    """MCP Tool: Persists agent state in SQLite WAL via AgnosticCheckpointer.

    Returns a JSON string with 'success' (bool) and 'message' (str).
    """
    save_fn = getattr(checkpointer, "save_checkpoint_detailed", None)
    if callable(save_fn):
        if owner_token is not None:
            success, raw_err = save_fn(
                agent_id,
                session_id,
                checkpoint_id,
                state_dict,
                owner_token=owner_token,
            )
        else:
            success, raw_err = save_fn(agent_id, session_id, checkpoint_id, state_dict)
    else:
        if owner_token is not None:
            success = checkpointer.save_checkpoint(
                agent_id,
                session_id,
                checkpoint_id,
                state_dict,
                owner_token=owner_token,
            )
        else:
            success = checkpointer.save_checkpoint(
                agent_id, session_id, checkpoint_id, state_dict
            )
        raw_err = getattr(checkpointer, "last_error", None)

    if success:
        msg = f"Checkpoint '{checkpoint_id}' saved successfully for agent '{agent_id}'"
    else:
        if raw_err:
            clean_err = _re.sub(r'[A-Za-z]:\\[^\s:;,\'"]+|/[^\s:;,\'"]+', '<path>', str(raw_err))
            clean_err = " ".join(clean_err.strip().split())
            msg = f"Failed to save checkpoint '{checkpoint_id}' for agent '{agent_id}': {clean_err}"
        else:
            msg = f"Failed to save checkpoint '{checkpoint_id}' for agent '{agent_id}'"

    return _json.dumps({
        "success": success,
        "message": msg,
    })


def agent_get_checkpoint(
    agent_id: str,
    session_id: str,
    checkpoint_id: str,
    owner_token: Optional[str] = None,
) -> dict:
    """MCP Tool: Retrieves agent state from SQLite WAL via AgnosticCheckpointer.

    Returns the decoded state dictionary, or {} if not found.
    """
    if owner_token is not None:
        return checkpointer.get_checkpoint(
            agent_id, session_id, checkpoint_id, owner_token=owner_token
        )
    return checkpointer.get_checkpoint(agent_id, session_id, checkpoint_id)


def agent_list_checkpoints(
    agent_id: str,
    session_id: str,
    owner_token: Optional[str] = None,
) -> list:
    """MCP Tool: Returns the chronological timeline of checkpoints for Time-Travel.

    Returns a list of dicts with 'checkpoint_id' and 'created_at', ordered ASC.
    """
    if owner_token is not None:
        return checkpointer.list_checkpoints(
            agent_id, session_id, owner_token=owner_token
        )
    return checkpointer.list_checkpoints(agent_id, session_id)


def concierge_get_call_chain(
    start_node: str,
    depth_limit: int = 5,
    project_identifier: Optional[str] = None,
) -> list:
    """MCP Tool: Resolves recursive call chain dependencies via GraphRAGEngine.

    Returns a flat list of file paths connected to the start node.
    """
    return graph_rag.get_call_chain_recursive(start_node, depth_limit, project_identifier)
