English · [Português (Brasil)](README.pt-BR.md)
---

# Concierge Graph (V4 Core)

**Open-Source, Local-First Long-Term Memory (LTM), Hybrid Search & MCP Governance Server for AI Agents and IDEs**

[![MIT License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
[![Protocol MCP](https://img.shields.io/badge/Protocol-MCP-purple.svg)](https://modelcontextprotocol.io/)
[![MCP Tools](https://img.shields.io/badge/MCP%20Tools-31-blue.svg)](docs-grafo-concierge/README.md)
[![Tests Passing](https://img.shields.io/badge/Tests-486%20Passed-brightgreen.svg)](tests/)

Concierge Graph is a local-first memory and polyglot AST code graph server built around the **Model Context Protocol (MCP)** that gives AI coding assistants (Cursor, Claude Desktop, and autonomous agents) persistent project memory, hybrid retrieval, a `$0` architectural skeleton on wakeup, recursive call-chain queries, durable agent checkpoints, and least-privilege governed tool disclosure — backed by **SQLite WAL (with FTS5)** and pluggable vector storage (**ChromaDB** by default, optional **Qdrant**).

> **V4 Core Consolidation Note:** Experimental modules from earlier iterations have been moved to quarantine under [`archive/v4-experimental/`](archive/v4-experimental/) so that the active V4 core remains lean, deterministic, and audited.

---

## Core Capabilities (V4.3)

1. **SQLite WAL + FTS5 Relational Graph (`storage/`)**: Stores projects, code nodes, composite-keyed `calls`/`imports` edges (schema `4.0.0`), semantic facts with native `scope_type="project"` isolation keyed by `project_uuid`, memory commits, and durable agent checkpoints (`agent_checkpoints`) in a local SQLite database with WAL mode and full-text indexing.
2. **Tri-Signal Hybrid Search v4 (`core/hybrid_search.py`)**: Blends dense vector similarity (`sentence-transformers` + ChromaDB/Qdrant), SQLite FTS5 BM25 lexical scoring, and topological/recency signals with strict project/wing scoping, query-time orphan vector filtering, and `node_types` filtering in `concierge_search` (e.g., `["CLASS", "FUNCTION", "METHOD"]`).
3. **Optional Polyglot AST & Resumable Local-First Ingestion (`ingestion/`, `services/janitor.py`)**: Core installation parses Python natively; install `pip install "concierge-graph[ast]"` for polyglot `tree-sitter` AST support across **Python, TypeScript/JavaScript/TSX, Go, and Rust** with `calls` + `imports` edges and explicit `parse_quality` (`AST`, `STRUCTURED`, `DEGRADED`). `concierge_mine` runs 100% locally without external LLM calls by default (`summarize=False`), writes SQLite first, processes embeddings in sub-batches with `time_budget_seconds` (`90s` default in MCP), and resumes cleanly if it returns `status: "partial"`; explicit LLM summarization is available via `concierge summarize`.
4. **`$0` AST Skeleton, Cross-Chat Wakeup & Write-Back Summaries (`core/middleware.py`, `interface/mcp_server.py`)**: `concierge_wakeup` includes a deterministic `$0` `ast_skeleton` (`< 300 tokens`) highlighting indexed modules and top symbols by `call_in_degree`, and supports cross-chat operation: omitting `project_uuid` runs global mode returning `active_projects` and `PUBLIC`-only `focus_query` results, while project mode supports `include_global`, `focus_query`, and `token_budget` with deterministic pruning. Bi-temporal memory hygiene runs at `$0` via `supersedes_fact_id` and `concierge_feedback(..., revoke=True)`. `concierge_commit` supports session hand-offs (`source_client`, `decisions`, `discarded`, `next_steps`) and optional 1-line `node_summaries` written back into SQLite + FTS5 with zero external LLM API calls.
5. **Native MCP AX & Observability (`interface/mcp_server.py`)**: Exposes native `instructions` during the MCP handshake, resolves projects by UUID or `folder_name` in `concierge_wakeup`, `concierge_commit`, `concierge_resume`, and `concierge_status`, and includes `governance`, `vector_store`, and `llm` observability blocks in `concierge_status`.
6. **Recursive Call-Chain GraphRAG (`core/graph_rag.py`)**: Traverses multi-hop `calls` dependencies over SQLite `edges` using `WITH RECURSIVE` CTEs protected by strict pipe-delimited cycle guards (`|node|`).
7. **Durable Agent Checkpoints with Ownership Binding (`core/checkpointer.py`)**: Persists and retrieves structured agent state dictionaries in `agent_checkpoints` via `agent_save_checkpoint`, `agent_get_checkpoint`, and `agent_list_checkpoints` with strict argument resolution, corrupt-JSON detection, and SHA-256 `owner_hash` namespace verification (`GRAFO_AGENT_TOKEN` over `stdio`, or `X-Grafo-Agent-Token` over HTTP/SSE decoupled from `Authorization: Bearer`, falling back to an ephemeral per-`ServerSession` secret).
8. **Least-Privilege MCP Governance & Tool Profiles (`core/mcp_governor.py`)**: Classifies all **31 live MCP tools** across a 3-state hierarchy (**18 `READ_ONLY` in `PLANNING` / 29 tools in `EXECUTION` / 31 tools in `MAINTENANCE`**), defaulting to `PLANNING` (`GRAFO_DEFAULT_STATE`) as a hard privilege ceiling (`max_state`). Optional `GRAFO_TOOL_PROFILE` restricts exposed and callable tools to `full` (default: 18/29/31), `brain` (6/12/12), or `code` (11/18/18) across `PLANNING`/`EXECUTION`/`MAINTENANCE`. Sessions are bound server-side to the MCP transport (`WeakKeyDictionary`), undeclared tool arguments are rejected, and both `list_tools` (`ListToolsRequest`) and runtime execution enforce fail-closed governance and profile filtering.
9. **Domain Neutrality & Optional Lightweight Mode**: Project wings are strictly free-form user/agent strings (`tests/test_domain_neutrality_guard.py`). Set `GRAFO_LIGHTWEIGHT_MODE=true` to operate using SQLite FTS5 BM25 (**~86 MB RSS** measured in the reproducible `lightweight` benchmark) without vector model overhead, and `LLMAdapter` automatically runs at **zero cost** (`is_enabled=False`) when no provider API key is configured or `GRAFO_LLM_MODEL=none`.

---

## Architecture Overview

```
    ┌───────────────────────────┐      ┌───────────────────────────┐
    │      Cursor / Windsurf    │      │       Claude Desktop      │
    └─────────────┬─────────────┘      └─────────────┬─────────────┘
                  │                                  │
                  │     MCP (stdio default / SSE)    │
                  └─────────────────┬────────────────┘
                                    │
                                    ▼
                     ┌─────────────────────────────┐      ┌─────────────────────┐
                     │  Concierge Graph MCP Server │      │   concierge CLI     │
                     │  concierge-mcp (Port 8000)  │      │   (11 subcommands)  │
                     └──────────────┬──────────────┘      └──────────┬──────────┘
                                    │                                │
                                    └───────────────┬────────────────┘
                                                    ▼
                                     ┌──────────────────────────────┐
                                     │   GrafoConcierge Facade      │
                                     │   + MCPToolGovernor (31)     │
                                     └──────────────┬───────────────┘
                                                    ▼
                                     ┌──────────────────────────────┐
                                     │  SQLite WAL/FTS5 + ChromaDB  │
                                     │  (or optional Qdrant)        │
                                     └──────────────────────────────┘
```

---

## Quick Start

### Quick Install (`v4.3.0`)

> **Release & PyPI Status:** Version `4.3.0` builds on `v4.2.2`, `v4.2.1`, and `v4.2.0` (following `v4.1.1` and `v4.1.0`, which superseded the legacy `v3.8.2` PyPI release and pre-audit `V4.0.0` GitHub tag).

1. **Install via pip (or from source in editable mode):**
   ```bash
   # Core package installation (Python AST built-in):
   pip install concierge-graph

   # With optional polyglot AST support (Python, TS/JS/TSX, Go, Rust):
   pip install "concierge-graph[ast]"

   # Or editable source checkout:
   git clone https://github.com/LuisinTheLegend/ConciergeGraph.git
   cd ConciergeGraph
   python -m venv .venv
   # Linux / macOS: source .venv/bin/activate
   # Windows PowerShell: .venv\Scripts\Activate.ps1
   pip install --upgrade pip
   pip install -e .
   ```
   For development and running tests (or install via `pip install -r requirements-dev.txt`; `requirements.txt` contains production runtime packages only):
   ```bash
   pip install -e ".[dev]"
   ```

2. **Configure environment variables (`.env`):**
   ```bash
   cp .env.example .env
   ```
   Minimal local-first configuration (zero external LLM cost when no API key is set; read-only `PLANNING` mode by default):
   ```env
   GRAFO_LLM_MODEL=none
   GRAFO_TRANSPORT=stdio
   GRAFO_DEFAULT_STATE=PLANNING   # 18 READ_ONLY / 29 EXECUTION / 31 MAINTENANCE; set EXECUTION to allow register/mine/commit/write tools
   GRAFO_TOOL_PROFILE=full        # full (18/29/31) | brain (6/12/12) | code (11/18/18) across PLANNING/EXECUTION/MAINTENANCE
   GRAFO_DB_PATH=./data/concierge.db
   GRAFO_CHROMA_PATH=./data/chroma
   ```
   > **Governance & env precedence tip:** MCP sessions start in `GRAFO_DEFAULT_STATE=PLANNING` (18 `READ_ONLY` tools). Set `GRAFO_DEFAULT_STATE=EXECUTION` (29 tools) to enable `concierge_register`, `concierge_mine`, `concierge_commit`, and memory writes, or `MAINTENANCE` (31 tools) for destructive tools. Set `GRAFO_TOOL_PROFILE` to `full` (default), `brain`, or `code` to narrow exposed and callable tools fail-closed. Remember that variables inside your MCP client's `"env"` block override the local `.env` file (`"GRAFO_LLM_MODEL": "none"` guarantees `$0` mode even when the working directory contains a `.env` with an API key).
   To run over HTTP/SSE instead of `stdio`:
   ```env
   GRAFO_TRANSPORT=sse
   GRAFO_HOST=127.0.0.1
   GRAFO_PORT=8000
   GRAFO_API_KEY=your_optional_bearer_token
   ```

3. **Run the MCP Server or CLI:**
   ```bash
   # Launch MCP server (uses GRAFO_TRANSPORT: stdio default, or sse on port 8000)
   concierge-mcp --help
   concierge-mcp --version
   concierge-mcp --transport sse

   # Or start via Docker Compose (non-root UID 10001, SSE + /health check)
   docker compose up -d --build

   # Use the terminal CLI (11 subcommands)
   concierge --help
   concierge register --name my-project --wing backend/core
   concierge mine --path /path/to/my-project --name my-project
   concierge summarize --project my-project --limit 50
   concierge search --query "authentication flow" --project <project-uuid>
   ```
   When running over HTTP/SSE, `GET /health` and `HEAD /health` return `200 {"status": "ok"}` without requiring `GRAFO_API_KEY`, while `/sse`, `/messages/`, and all other paths remain protected by pure ASGI `Authorization: Bearer` validation.

---

## MCP Tools (31 Live Tools)

| Category | Count | Tools |
| :--- | :---: | :--- |
| **`READ_ONLY`** | 18 | `concierge_search`, `concierge_wakeup`, `concierge_resume`, `concierge_load`, `concierge_status`, `concierge_list_projects`, `concierge_list_facts`, `concierge_get_memory`, `get_full_topology`, `get_trajectories`, `find_similar`, `search_symbols`, `get_implementations`, `get_callers`, `concierge_get_call_chain`, `count_embeddings`, `agent_get_checkpoint`, `agent_list_checkpoints` |
| **`LOCAL_MUTATION`** | 11 | `concierge_register`, `concierge_mine`, `concierge_commit`, `concierge_set_state`, `concierge_store_fact`, `concierge_set_memory`, `concierge_feedback`, `update_project`, `add_reference_wing`, `remove_reference_wing`, `agent_save_checkpoint` |
| **`DANGEROUS`** | 2 | `delete_project`, `reset_collection` |

See [`docs-grafo-concierge/README.md`](docs-grafo-concierge/README.md) for architecture details and the full list of CLI subcommands.

---

## Reproducible Benchmark (`$0` Local)

Run the isolated benchmark script against this repository (or any local project via `--path`):

```bash
python scripts/benchmark_v4_2.py
# Or JSON output / full embedding mode:
python scripts/benchmark_v4_2.py --mode lightweight --json
python scripts/benchmark_v4_2.py --mode standard
```

Example reproducible output measured on this repository (`--mode lightweight --json`, Windows x64, Python 3.13, `GRAFO_LLM_MODEL=none`):
- **Cold mine:** `1.2921s` (`44` files, `678` nodes, `1156` edges; `parse_quality`: `AST=563`, `STRUCTURED=114`, `DEGRADED=1`)
- **Delta mine:** `0.1921s`
- **Wakeup (`ast_skeleton`):** `0.0175s` (`230` tokens, `< 300` budget)
- **Code symbol search (`CLASS`, `FUNCTION`, `METHOD`, top-5):** `0.0032s`
- **Context footprint:** `596` tokens (`ast_skeleton` + top-5 results) vs. `161,784` raw code tokens (**`99.63%`** token reduction, `ratio=0.9963`)
- **Process RSS:** `86.15 MB`

---

## Testing & Verification

The active V4 core is covered by **486 passing automated tests** (verified in normal and `--reverse` order, plus CI across Linux, Windows, and real container `docker-smoke`):

```bash
python -m pytest tests/ -q
```

---

## Contributing & Lineage

- Read [`CONTRIBUTING.md`](CONTRIBUTING.md) for architectural pillars, testing rules, and MCP governance contracts.
- Read [`ATTRIBUTION_AND_LINEAGE.md`](ATTRIBUTION_AND_LINEAGE.md) for technical credits and the active vs. quarantined status matrix.
- Read [`CHANGELOG.md`](CHANGELOG.md) for recent changes and breaking-change migration notes.

## License

Distributed under the MIT License. See [`LICENSE`](LICENSE) for details.
