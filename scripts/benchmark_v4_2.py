#!/usr/bin/env python
"""scripts/benchmark_v4_2.py — Reproducible $0 local benchmark for Concierge Graph v4.2.0.

Measures cold/delta mining, AST skeleton wakeup (< 300 tokens), code-filtered
hybrid search, token reduction vs. raw code files, and process RSS in an
isolated temporary directory without touching user databases or calling LLMs.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _get_rss_mb() -> Optional[float]:
    """Return current process RSS in MiB using OS-native stdlib APIs, or None."""
    try:
        if sys.platform == "win32":
            class _ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_ulong),
                    ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(_ProcessMemoryCounters)
            kernel32 = ctypes.windll.kernel32
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            proc_handle = kernel32.GetCurrentProcess()
            get_mem_info = getattr(kernel32, "K32GetProcessMemoryInfo", None)
            if get_mem_info is None:
                psapi = ctypes.windll.psapi
                get_mem_info = psapi.GetProcessMemoryInfo
            get_mem_info.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
            get_mem_info.restype = ctypes.c_int
            if get_mem_info(proc_handle, ctypes.byref(counters), counters.cb):
                return round(counters.WorkingSetSize / (1024.0 * 1024.0), 2)
            return None

        status_path = Path("/proc/self/status")
        if status_path.is_file():
            for line in status_path.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return round(int(parts[1]) / 1024.0, 2)

        if sys.platform == "darwin":
            import resource

            max_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            return round(max_rss / (1024.0 * 1024.0), 2)
    except Exception:
        return None
    return None


def _pick_search_query(
    ast_skeleton: dict[str, Any],
    nodes: list[dict[str, Any]],
) -> str:
    """Select a representative symbol query from mined project nodes."""
    top_symbols = ast_skeleton.get("top_symbols") or []
    for sym in top_symbols:
        label = str(sym.get("label") or "")
        sym_name = label.split("::")[-1].strip()
        if sym_name and sym_name != "<module>":
            return sym_name.replace("_", " ")

    for node in nodes:
        if node.get("node_type") in ("CLASS", "FUNCTION", "METHOD"):
            label = str(node.get("label") or "")
            sym_name = label.split("::")[-1].strip()
            if sym_name and sym_name != "<module>":
                return sym_name.replace("_", " ")

    return "function class method"


def _estimate_raw_code_tokens(target_root: Path, nodes: list[dict[str, Any]]) -> int:
    """Estimate raw source code token footprint (chars // 4) for mined code files."""
    from ingestion.crawler import EXTENSION_MAP, FileCategory

    total_chars = 0
    seen_paths: set[str] = set()
    for node in nodes:
        if node.get("node_type") != "MODULE":
            continue
        label = str(node.get("label") or "")
        rel_path = label[:-10] if label.endswith("::<module>") else label
        if not rel_path or rel_path in seen_paths:
            continue
        seen_paths.add(rel_path)
        ext = Path(rel_path).suffix.lower()
        if EXTENSION_MAP.get(ext) != FileCategory.CODE:
            continue
        candidate_file = target_root / rel_path
        try:
            if candidate_file.is_file():
                total_chars += len(candidate_file.read_text(encoding="utf-8", errors="replace"))
                continue
        except OSError:
            pass
        total_chars += len(str(node.get("content") or ""))

    return total_chars // 4


def _enrich_top5_results(store: Any, raw_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Format top-5 search results identically to the concierge_search MCP payload."""
    enriched: list[dict[str, Any]] = []
    for item in raw_results[:5]:
        nid = item.get("node_id")
        if nid is None:
            continue
        node = store.get_node(nid) or {}
        breakdown = item.get("score_breakdown", {})
        enriched.append(
            {
                "node_id": nid,
                "label": node.get("label", ""),
                "summary": node.get("summary", ""),
                "node_type": node.get("node_type", item.get("node_type", "")),
                "tags": node.get("tags", []),
                "hybrid_score": round(float(item.get("score_final", 0)), 4),
                "vector_score": round(float(breakdown.get("vetorial", 0)), 4),
                "fts_score": round(float(breakdown.get("frequencia", 0)), 4),
                "recency_score": round(float(breakdown.get("recencia", 0)), 4),
                "centrality_score": round(float(breakdown.get("centralidade", 0)), 4),
                "is_super_node": bool(item.get("is_super_node", False)),
            }
        )
    return enriched


def run_benchmark(target_path: str | Path, mode: str = "lightweight") -> dict[str, Any]:
    """Execute the isolated benchmark against target_path and return metrics."""
    if mode not in ("lightweight", "standard"):
        raise ValueError(f"Unsupported mode: {mode!r}. Expected 'lightweight' or 'standard'.")

    target_root = Path(target_path).resolve()
    if not target_root.is_dir():
        raise FileNotFoundError(f"Target directory not found: {target_root}")

    env_keys = (
        "GRAFO_DB_PATH",
        "GRAFO_CHROMA_PATH",
        "GRAFO_LLM_MODEL",
        "GRAFO_LIGHTWEIGHT_MODE",
        "GRAFO_LLM_API_KEY",
        "GEMINI_API_KEY",
    )
    saved_env = {k: os.environ.get(k) for k in env_keys}
    tmpdir = Path(tempfile.mkdtemp(prefix="grafo_bench_v42_"))
    store = None

    try:
        db_path = tmpdir / "bench.db"
        chroma_path = tmpdir / "chroma"
        os.environ["GRAFO_DB_PATH"] = str(db_path)
        os.environ["GRAFO_CHROMA_PATH"] = str(chroma_path)
        os.environ["GRAFO_LLM_MODEL"] = "none"
        os.environ["GRAFO_LLM_API_KEY"] = ""
        os.environ["GEMINI_API_KEY"] = ""
        os.environ["GRAFO_LIGHTWEIGHT_MODE"] = "true" if mode == "lightweight" else "false"

        from core.middleware import GrafoConcierge
        from ingestion.orchestrator import IngestionManager
        from ingestion.summarizer import LLMAdapter, ZoomSummarizer
        from storage.base_backend import EmbeddingTier
        from storage.store import SqliteStore
        from storage.vector_store import ChromaVectorStore, EmbeddingManager

        store = SqliteStore(str(db_path))
        embedder = EmbeddingManager(tier=EmbeddingTier.FLASH)
        vector_store = ChromaVectorStore(
            persist_dir=str(chroma_path),
            collection_name="benchmark_v4_2",
            embedding_manager=embedder,
        )
        llm_adapter = LLMAdapter(model_name="none")
        summarizer = ZoomSummarizer(llm_adapter=llm_adapter, sqlite_store=store)
        ingestion = IngestionManager(
            sqlite_store=store,
            vector_store=vector_store,
            embedding_manager=embedder,
            summarizer=summarizer,
        )
        gc = GrafoConcierge(
            sqlite_store=store,
            vector_store=vector_store,
            embedding_manager=embedder,
            ingestion_manager=ingestion,
        )

        project_uuid = gc.register_project(target_root.name or "benchmark-repo", wing="benchmark")

        t0 = time.perf_counter()
        cold_report = gc.mine(project_uuid, str(target_root), summarize=False)
        cold_mine_seconds = round(time.perf_counter() - t0, 4)

        t1 = time.perf_counter()
        gc.mine(project_uuid, str(target_root), summarize=False)
        delta_mine_seconds = round(time.perf_counter() - t1, 4)

        stats = store.get_project_stats(project_uuid)
        edges_count = int(stats.get("edges", 0))

        t2 = time.perf_counter()
        wakeup_res = gc.wake_up(project_uuid)
        wakeup_seconds = round(time.perf_counter() - t2, 4)

        ast_skeleton = wakeup_res.get("ast_skeleton") or {}
        ast_skeleton_tokens = int(ast_skeleton.get("estimated_tokens", 0))

        nodes = store.get_nodes_by_project(project_uuid)
        search_query = _pick_search_query(ast_skeleton, nodes)

        t3 = time.perf_counter()
        search_results = gc.hybrid_search(
            query=search_query,
            project_uuid=project_uuid,
            top_k=5,
            node_types=["CLASS", "FUNCTION", "METHOD"],
        )
        search_seconds = round(time.perf_counter() - t3, 4)

        raw_code_estimated_tokens = _estimate_raw_code_tokens(target_root, nodes)
        enriched_top5 = _enrich_top5_results(store, search_results)
        top5_json = json.dumps(enriched_top5, ensure_ascii=False)
        top5_tokens = (len(top5_json) + 3) // 4 if enriched_top5 else 0
        wakeup_plus_top5_tokens = ast_skeleton_tokens + top5_tokens

        if raw_code_estimated_tokens > 0:
            ratio = max(0.0, 1.0 - (wakeup_plus_top5_tokens / raw_code_estimated_tokens))
            token_reduction_ratio = round(ratio, 4)
        else:
            token_reduction_ratio = 0.0

        return {
            "mode": mode,
            "target_path": str(target_root),
            "cold_mine_seconds": cold_mine_seconds,
            "delta_mine_seconds": delta_mine_seconds,
            "files_processed": int(cold_report.get("files_processed", 0)),
            "nodes_created": int(cold_report.get("nodes_created", 0)),
            "edges_count": edges_count,
            "parse_quality": cold_report.get("parse_quality", {}),
            "wakeup_seconds": wakeup_seconds,
            "ast_skeleton_tokens": ast_skeleton_tokens,
            "search_query": search_query,
            "search_seconds": search_seconds,
            "search_results_count": len(enriched_top5),
            "raw_code_estimated_tokens": raw_code_estimated_tokens,
            "wakeup_plus_top5_tokens": wakeup_plus_top5_tokens,
            "token_reduction_ratio": token_reduction_ratio,
            "rss_mb": _get_rss_mb(),
        }
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                pass
        for key, prev_val in saved_env.items():
            if prev_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev_val
        shutil.rmtree(tmpdir, ignore_errors=True)


def _format_human_report(report: dict[str, Any]) -> str:
    pq = report.get("parse_quality") or {}
    rss = f"{report['rss_mb']} MB" if report.get("rss_mb") is not None else "null"
    pct = round(float(report["token_reduction_ratio"]) * 100.0, 2)
    lines = [
        "=== Concierge Graph v4.2.0 Reproducible Benchmark ===",
        f"Mode                   : {report['mode']}",
        f"Target path            : {report['target_path']}",
        f"Cold mine              : {report['cold_mine_seconds']:.4f}s "
        f"(files={report['files_processed']}, nodes={report['nodes_created']}, edges={report['edges_count']})",
        f"Delta mine             : {report['delta_mine_seconds']:.4f}s",
        f"Parse quality          : AST={pq.get('AST', 0)}, STRUCTURED={pq.get('STRUCTURED', 0)}, DEGRADED={pq.get('DEGRADED', 0)}",
        f"Wakeup                 : {report['wakeup_seconds']:.4f}s (ast_skeleton_tokens={report['ast_skeleton_tokens']})",
        f"Search (code symbols)  : {report['search_seconds']:.4f}s "
        f"(query={report['search_query']!r}, hits={report['search_results_count']})",
        f"Raw code tokens (est.) : {report['raw_code_estimated_tokens']}",
        f"Wakeup + Top-5 tokens  : {report['wakeup_plus_top5_tokens']} "
        f"(reduction={pct:.2f}%, ratio={report['token_reduction_ratio']})",
        f"Process RSS            : {rss}",
    ]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run reproducible $0 local benchmark for Concierge Graph v4.2.0.",
    )
    parser.add_argument(
        "--path",
        default=str(REPO_ROOT),
        help="Project directory to benchmark (default: repository root).",
    )
    parser.add_argument(
        "--mode",
        choices=("lightweight", "standard"),
        default="lightweight",
        help="Benchmark mode: 'lightweight' (FTS5, <5s) or 'standard' (embeddings). Default: lightweight.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output only clean JSON to stdout.",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=(logging.CRITICAL + 1) if args.json else logging.WARNING,
        format="%(levelname)s: %(message)s",
        stream=sys.stderr,
    )

    report = run_benchmark(args.path, mode=args.mode)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(_format_human_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
