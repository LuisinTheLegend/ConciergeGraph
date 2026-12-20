"""
ingestion/orchestrator.py - Grafo Concierge v3.8.0 (Absolute Solidity)

IngestionManager — Orchestrator of the Apex Ingestion Engine.

This is the engine behind the `concierge mine` command.
Coordinates the complete flow: Crawl → Parse → Summarize → Store (SQLite + Vector).

Execution Flow:
    1. CRAWL: ProjectCrawler scans the filesystem, detects deltas (SHA256).
    2. PARSE: FileParser splits new/modified files into semantic chunks.
    3. SUMMARIZE: ZoomSummarizer generates L0 summaries for each chunk.
    4. EMBED: EmbeddingManager generates vectors for each chunk.
    5. STORE (SQLite): Creates nodes, structural edges, and commit_log.
    6. STORE (Vector): QdrantVectorStore/ChromaVectorStore stores embeddings in batch.
    7. GARBAGE COLLECTION: Removes nodes and vectors of deleted files.
    8. ZOOM GEAR (async/optional): Generates L1 and L2 summaries.

Return:
    Dict compatible with the concierge_mine MCP tool response:
    {
        "files_processed": int,
        "categories": {"code": int, "doc": int, "config": int, "conversation": int},
        "nodes_created": int,
        "embeddings_stored": int,
        "tags_applied": list[str]
    }

Integration:
    - storage.store.SqliteStore → Relational persistence.
    - storage.vector_store.ChromaVectorStore/QdrantVectorStore → Vector persistence.
    - storage.vector_store.EmbeddingManager → Embedding generation.
    - ingestion.crawler.ProjectCrawler → Filesystem scanning.
    - ingestion.parser.FileParser → Semantic chunking.
    - ingestion.summarizer.ZoomSummarizer → Zoom Gear.
"""

from __future__ import annotations

import logging
import os
import posixpath
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from core.config import ConciergeConfig, DEFAULT_CONFIG
from storage import SqliteStore, ChromaVectorStore, EmbeddingManager
from ingestion.crawler import ProjectCrawler, CrawlReport, CrawlResult, FileCategory
from ingestion.parser import FileParser, ParsedChunk
from ingestion.summarizer import ZoomSummarizer, SummaryResult, ZoomLevel

logger = logging.getLogger("grafo-concierge.orchestrator")


_LANG_FAMILY_MAP: dict[str, str] = {
    ".py": "python",
    ".js": "js_ts",
    ".jsx": "js_ts",
    ".ts": "js_ts",
    ".tsx": "js_ts",
    ".mjs": "js_ts",
    ".cjs": "js_ts",
    ".go": "go",
    ".rs": "rust",
}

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

_GENERIC_METHOD_NAMES: frozenset[str] = frozenset({
    "get", "set", "new", "init", "run", "start", "stop", "close", "open",
    "read", "write", "next", "string", "error", "len", "add", "delete",
    "remove", "update", "save", "load", "find", "create", "reset", "clear",
    "clone", "copy", "check", "parse", "format", "render", "handle", "apply",
    "call", "exec", "push", "pop", "keys", "values", "items", "tostring",
    "valueof", "json", "bind", "send", "emit", "log", "info", "warn",
    "debug", "hash", "equal", "equals", "compare", "validate",
})


def _get_language_family(source_file: str) -> str:
    """Maps a source file path to its normalized language family."""
    file_part = source_file.split("::", 1)[0].replace("\\", "/")
    ext = posixpath.splitext(file_part)[1].lower()
    if not ext:
        return ""
    return _LANG_FAMILY_MAP.get(ext, ext)


def _is_test_or_noise_path(path: str) -> bool:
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


def _pick_best_global_candidate(
    candidates: list[tuple[int, str, bool]],
    caller_node_id: int,
    caller_dir: str,
    imported_files: set[str],
    imported_dirs: set[str],
    caller_lang: str,
) -> Optional[int]:
    """Selects the best same-language symbol candidate with production-first ranking."""
    viable = [c for c in candidates if c[0] != caller_node_id]
    if not viable:
        return None

    def _rank(cand: tuple[int, str, bool]) -> tuple[int, int, int, int, str]:
        nid, sf, is_noise = cand
        cand_dir = posixpath.dirname(sf)
        is_imported = sf in imported_files or (caller_lang == "go" and cand_dir in imported_dirs)
        return (
            1 if is_noise else 0,
            0 if cand_dir == caller_dir else 1,
            0 if is_imported else 1,
            nid,
            sf,
        )

    return min(viable, key=_rank)[0]


# ---------------------------------------------------------------------------
# IngestionResult — standardized return of concierge mine
# ---------------------------------------------------------------------------

@dataclass
class IngestionResult:
    """Consolidated result of the ingestion pipeline.

    Compatible with the response of the concierge_mine MCP Tool (v3.8).
    """
    files_processed: int = 0
    categories: dict[str, int] = field(default_factory=lambda: {
        "code": 0, "doc": 0, "config": 0, "conversation": 0
    })
    nodes_created: int = 0
    embeddings_stored: int = 0
    embeddings_failed: int = 0
    embeddings_repaired: int = 0
    tags_applied: list[str] = field(default_factory=list)
    files_skipped: int = 0
    files_deleted: int = 0
    summaries_generated: int = 0
    errors: list[str] = field(default_factory=list)
    status: str = "completed"
    embeddings_pending: int = 0
    resume_hint: Optional[str] = None
    parse_quality: dict[str, int] = field(default_factory=lambda: {
        "AST": 0, "DEGRADED": 0, "STRUCTURED": 0
    })
    dry_run: bool = False
    files_eligible: int = 0
    has_conciergeignore: bool = False
    estimated_bytes: int = 0
    top_directories: list[dict[str, Any]] = field(default_factory=list)
    extensions_breakdown: dict[str, int] = field(default_factory=dict)
    suggested_ignores: list[dict[str, Any]] = field(default_factory=list)
    advisory: Optional[str] = None

    def to_dict(self) -> dict:
        """Converts to dict compatible with MCP response."""
        payload: dict[str, Any] = {
            "files_processed": self.files_processed,
            "categories": self.categories,
            "nodes_created": self.nodes_created,
            "embeddings_stored": self.embeddings_stored,
            "embeddings_failed": self.embeddings_failed,
            "embeddings_repaired": self.embeddings_repaired,
            "tags_applied": self.tags_applied,
            "files_skipped": self.files_skipped,
            "files_deleted": self.files_deleted,
            "summaries_generated": self.summaries_generated,
            "errors": self.errors,
            "status": self.status,
            "embeddings_pending": self.embeddings_pending,
            "resume_hint": self.resume_hint,
            "parse_quality": self.parse_quality,
            "dry_run": self.dry_run,
        }
        if self.dry_run:
            payload.update({
                "files_eligible": self.files_eligible,
                "has_conciergeignore": self.has_conciergeignore,
                "estimated_bytes": self.estimated_bytes,
                "top_directories": self.top_directories,
                "extensions_breakdown": self.extensions_breakdown,
                "suggested_ignores": self.suggested_ignores,
                "advisory": self.advisory,
            })
        return payload


def build_vector_metadata(
    node_id: int,
    project_uuid: str,
    source_file: str,
    chunk_type: str,
    symbol_name: str,
) -> dict:
    """Builds standard vector metadata for Chroma storage.

    Shared between standard ingestion and vector repair to guarantee identical metadata keys.
    """
    return {
        "node_id": node_id,
        "project_uuid": project_uuid,
        "source_file": source_file,
        "chunk_type": chunk_type,
        "symbol_name": symbol_name,
    }


# ---------------------------------------------------------------------------
# IngestionManager — Pipeline Orchestrator
# ---------------------------------------------------------------------------

class IngestionManager:
    """Orchestrator of the Apex Ingestion Engine (concierge mine).

    Coordinates the flow Crawl → Parse → Summarize → Embed → Store → GC.
    Each step is isolated and resilient (Semantic Fallback).
    """

    GC_BATCH_SIZE: int = 500

    def __init__(
        self,
        sqlite_store: SqliteStore,
        vector_store: ChromaVectorStore,
        embedding_manager: EmbeddingManager,
        summarizer: Optional[ZoomSummarizer] = None,
        crawler: Optional[ProjectCrawler] = None,
        parser: Optional[FileParser] = None,
        config: Optional[ConciergeConfig] = None,
    ) -> None:
        self._store = sqlite_store
        self._vector = vector_store
        self._embedder = embedding_manager
        self._summarizer = summarizer
        self._config = config or DEFAULT_CONFIG
        self._crawler = crawler or ProjectCrawler(sqlite_store, config=self._config)
        self._parser = parser or FileParser()

        logger.info(
            "IngestionManager inicializado: summarizer=%s, embedder_tier=%s",
            "ON" if summarizer else "OFF",
            embedding_manager.tier.value if hasattr(embedding_manager, 'tier') else "unknown",
        )

    # ===================================================================
    # MINE — Entry Point (concierge mine)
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
    ) -> IngestionResult:
        """Executes the complete ingestion pipeline (or read-only preflight if dry_run=True)."""
        if dry_run:
            return self._dry_run_preflight(source_path)

        t0 = time.perf_counter()
        result = IngestionResult()
        embed_batch_size = max(1, int(embed_batch_size))
        deadline: Optional[float] = (
            (t0 + time_budget_seconds)
            if (time_budget_seconds is not None and time_budget_seconds > 0)
            else None
        )

        logger.info("=" * 60)
        logger.info("MINE STARTED: project=%s, source=%s", project_uuid, source_path)
        logger.info("=" * 60)

        # --- Validation: project exists? ---
        try:
            self._store.get_project(project_uuid)
        except Exception as e:
            raise ValueError(f"Project not found: {project_uuid}") from e

        # --- STEP 1: CRAWL ---
        logger.info("[1/7] CRAWL — Filesystem scanning...")
        crawl_report = self._step_crawl(source_path, project_uuid)
        result.files_processed = len(crawl_report.new_files)
        result.files_skipped = len(crawl_report.unchanged_files)
        result.categories = crawl_report.categories
        logger.info(
            "[1/7] CRAWL completed: %d new, %d unchanged, %d deleted.",
            result.files_processed, result.files_skipped, len(crawl_report.deleted_node_ids),
        )

        lightweight_mode = os.environ.get("GRAFO_LIGHTWEIGHT_MODE", "false").strip().lower() == "true"

        # --- GARBAGE COLLECTION (batched & deadline-aware, before new parsing/embedding) ---
        if crawl_report.deleted_node_ids:
            logger.info("[2/8] GC — Removing %d orphan nodes...", len(crawl_report.deleted_node_ids))
            gc_incomplete = self._step_garbage_collection(
                crawl_report.deleted_node_ids,
                project_uuid,
                result,
                deadline=deadline,
            )
            if gc_incomplete:
                result.files_processed = 0
                elapsed = time.perf_counter() - t0
                logger.info(
                    "MINE PAUSED (partial GC) in %.2fs: %d orphan files cleaned.",
                    elapsed,
                    result.files_deleted,
                )
                return result
            logger.info("[2/8] GC completed: %d orphan files cleaned.", result.files_deleted)

        # --- REPAIR: repair any missing vectors before noop short-circuit ---
        if not lightweight_mode and (deadline is None or time.perf_counter() < deadline):
            self.repair_missing_vectors(
                project_uuid,
                result,
                deadline=deadline,
                batch_size=embed_batch_size,
            )

        # --- Short-circuit: nothing new to parse/store ---
        if not crawl_report.new_files:
            elapsed = time.perf_counter() - t0
            if result.status == "partial":
                logger.info(
                    "MINE PAUSED (partial resume) in %.2fs: %d repaired, %d pending.",
                    elapsed, result.embeddings_repaired, result.embeddings_pending,
                )
            else:
                logger.info("No change detected — ending pipeline.")
                logger.info("MINE COMPLETED in %.2fs (noop).", elapsed)
            return result

        # --- STEP 2: PARSE ---
        chunks: list[ParsedChunk] = []
        if crawl_report.new_files:
            logger.info("[2/8] PARSE — Semantic chunking of %d files...", len(crawl_report.new_files))
            chunks = self._step_parse(crawl_report.new_files, result)
            degraded_code = 0
            for c in chunks:
                q = getattr(c, "parse_quality", "AST")
                if q in result.parse_quality:
                    result.parse_quality[q] += 1
                else:
                    result.parse_quality[q] = 1
                if q == "DEGRADED" and c.category == FileCategory.CODE:
                    degraded_code += 1
            if degraded_code > 0:
                logger.info(
                    "PARSE: %d code chunks processed in DEGRADED mode. "
                    "For full polyglot AST support, install optional extra: pip install \"concierge-graph[ast]\"",
                    degraded_code,
                )
            logger.info("[2/8] PARSE completed: %d chunks extracted.", len(chunks))

        # --- STEP 2.5: DELTA CACHE ---
        cached_count = 0
        if chunks:
            logger.info("[2.5/8] DELTA CACHE — Checking unchanged chunks...")
            cached_count = self._detect_cached_chunks(chunks, project_uuid)
            logger.info(
                "[2.5/8] DELTA CACHE completed: %d cached, %d new for LLM.",
                cached_count, len(chunks) - cached_count,
            )

        # --- STEP 3: SUMMARIZE (L0) ---
        uncached_chunks = [c for c in chunks if not c.cached]
        summaries: list[SummaryResult] = []
        if not summarize:
            logger.info(
                "[3/8] SUMMARIZE — Skipped (local-first mode; pass summarize=True or run 'concierge summarize' for LLM summaries)."
            )
        else:
            summarizer_enabled = bool(self._summarizer and getattr(self._summarizer, "is_enabled", True))
            if self._summarizer and not summarizer_enabled:
                logger.info("LLM desativado: sumários L0 não gerados")
            elif uncached_chunks and summarizer_enabled:
                logger.info("[3/8] SUMMARIZE — Generating %d L0 summaries (skipping %d cached)...",
                            len(uncached_chunks), cached_count)
                summaries = self._step_summarize(uncached_chunks, result)
                result.summaries_generated = len(summaries)
                logger.info("[3/8] SUMMARIZE completed: %d L0 summaries generated.", len(summaries))
            else:
                logger.info("[3/8] SUMMARIZE — Ignored (summarizer=%s, new=%d).",
                            "OFF" if not summarizer_enabled else "ON", len(uncached_chunks))

        # --- STEP 4: STORE SQLite ---
        if chunks:
            logger.info("[4/8] STORE SQLite — Persisting %d chunks...", len(chunks))
            nodes_created = self._step_store_sqlite(chunks, project_uuid, auto_tag, result)
            result.nodes_created = nodes_created
            logger.info("[4/8] STORE SQLite completed: %d nodes created.", nodes_created)

        # Update file_hash of cached nodes to avoid Garbage Collection
        if cached_count > 0:
            self._apply_cache_updates(chunks, project_uuid)

        # Remove obsolete nodes of files that were modified
        if crawl_report.new_files:
            for f in crawl_report.new_files:
                try:
                    self._store.cleanup_obsolete_nodes(project_uuid, f.relative_path, f.file_hash)
                    logger.debug("Cleanup post-ingestion: obsolete nodes of %s removed.", f.relative_path)
                except Exception as e:
                    logger.warning("Failed post-ingestion cleanup for %s: %s", f.relative_path, e)

        # --- STEP 5: EMBED & STEP 6: STORE Vector (batched + resumable) ---
        step5_had_failures = False
        if lightweight_mode:
            if chunks:
                logger.info("[5/8] EMBED — Skipped (GRAFO_LIGHTWEIGHT_MODE=true).")
                logger.info("[6/8] STORE Vector — Skipped (GRAFO_LIGHTWEIGHT_MODE=true).")
        else:
            pending_chunks = [c for c in chunks if not c.cached and c.node_id is not None]
            initial_repair_pending = result.embeddings_pending
            if pending_chunks:
                logger.info(
                    "[5-6/8] EMBED & STORE Vector — Processing %d chunks in batches of %d...",
                    len(pending_chunks), embed_batch_size,
                )
                for batch_start in range(0, len(pending_chunks), embed_batch_size):
                    if deadline is not None and time.perf_counter() >= deadline:
                        remaining = initial_repair_pending + (len(pending_chunks) - batch_start)
                        result.status = "partial"
                        result.embeddings_pending = remaining
                        result.resume_hint = (
                            f"Time budget ({time_budget_seconds}s) reached with {remaining} "
                            "embeddings pending. Call concierge_mine again to resume."
                        )
                        logger.info(
                            "[5-6/8] EMBED & STORE Vector — Paused by time budget: %d stored, %d pending.",
                            result.embeddings_stored, remaining,
                        )
                        break

                    batch_chunks = pending_chunks[batch_start:batch_start + embed_batch_size]
                    failed_before = result.embeddings_failed
                    embed_items = self._step_embed(batch_chunks, project_uuid, result)
                    batch_failed = result.embeddings_failed - failed_before

                    if embed_items:
                        stored = self._step_store_vector(embed_items, result)
                        result.embeddings_stored += stored

                    if batch_failed > 0:
                        step5_had_failures = True
                        remaining_unattempted = len(pending_chunks) - (batch_start + len(batch_chunks))
                        if remaining_unattempted > 0:
                            result.embeddings_failed += remaining_unattempted
                        logger.warning(
                            "Stopping batched embedding after failure (%d failed in batch, %d skipped).",
                            batch_failed, remaining_unattempted,
                        )
                        break

            # --- REPAIR: repair any missing vectors after step 6 in normal flow ---
            # If Step 5 already experienced embedding failures or budget is already exhausted,
            # skip immediate retry in the same cycle.
            if (
                not step5_had_failures
                and result.status != "partial"
                and (deadline is None or time.perf_counter() < deadline)
            ):
                self.repair_missing_vectors(
                    project_uuid,
                    result,
                    deadline=deadline,
                    batch_size=embed_batch_size,
                )
            elif step5_had_failures:
                logger.info("Skipping immediate vector repair in this cycle because Step 5 experienced embedding failures.")

        # --- Tag consolidation ---
        result.tags_applied = self._consolidate_tags(chunks)

        elapsed = time.perf_counter() - t0
        logger.info("=" * 60)
        logger.info(
            "MINE COMPLETED in %.2fs: %d processed, %d nodes, %d embeddings, %d errors.",
            elapsed, result.files_processed, result.nodes_created,
            result.embeddings_stored, len(result.errors),
        )
        logger.info("=" * 60)

        return result

    # ===================================================================
    # ETAPAS DO PIPELINE
    # ===================================================================

    def _dry_run_preflight(self, source_path: str) -> IngestionResult:
        """100% read-only preflight scan returning eligibility inventory and ignore suggestions."""
        entries, has_conciergeignore = self._crawler.scan_eligible(source_path)

        categories: dict[str, int] = {"code": 0, "doc": 0, "config": 0, "unknown": 0}
        dir_stats: dict[str, list[int]] = {}
        ext_counts: dict[str, int] = {}
        estimated_bytes = 0

        for entry in entries:
            rel = entry["relative_path"]
            size = int(entry["size_bytes"])
            cat_val = entry["category"].value if hasattr(entry["category"], "value") else str(entry["category"])
            ext = entry["extension"] or "<no_ext>"

            estimated_bytes += size
            categories[cat_val] = categories.get(cat_val, 0) + 1
            ext_counts[ext] = ext_counts.get(ext, 0) + 1

            top_dir = rel.split("/", 1)[0] if "/" in rel else "."
            if top_dir not in dir_stats:
                dir_stats[top_dir] = [0, 0]
            dir_stats[top_dir][0] += 1
            dir_stats[top_dir][1] += size

        top_directories = [
            {"dir": d, "files": stats[0], "bytes": stats[1]}
            for d, stats in sorted(
                dir_stats.items(),
                key=lambda item: (-item[1][0], -item[1][1], item[0]),
            )[:10]
        ]
        extensions_breakdown = dict(
            sorted(ext_counts.items(), key=lambda item: (-item[1], item[0]))[:12]
        )

        # Deterministic ignore suggestions (up to 8)
        files_eligible = len(entries)
        suggestions: list[dict[str, Any]] = []

        test_buckets: dict[str, set[str]] = {
            "*_test.go": set(),
            "*.test.*": set(),
            "*.spec.*": set(),
            "tests/": set(),
            "__tests__/": set(),
        }
        dts_files: list[tuple[str, int]] = []
        high_vol_dirs: dict[str, int] = {
            "examples": 0,
            "fixtures": 0,
            "testdata": 0,
            "migrations": 0,
            "docs": 0,
        }
        large_files: list[tuple[str, int]] = []

        for entry in entries:
            rel = entry["relative_path"]
            size = int(entry["size_bytes"])
            lower_rel = rel.lower()
            parts = lower_rel.split("/")
            base = parts[-1]

            if base.endswith("_test.go"):
                test_buckets["*_test.go"].add(rel)
            if ".test." in base:
                test_buckets["*.test.*"].add(rel)
            if ".spec." in base:
                test_buckets["*.spec.*"].add(rel)
            if "tests" in parts[:-1]:
                test_buckets["tests/"].add(rel)
            if "__tests__" in parts[:-1]:
                test_buckets["__tests__/"].add(rel)

            if lower_rel.endswith(".d.ts"):
                dts_files.append((rel, size))

            for d_name in high_vol_dirs:
                if d_name in parts[:-1]:
                    high_vol_dirs[d_name] += 1

            if size > 100 * 1024:
                large_files.append((rel, size))

        unique_test_files: set[str] = set().union(*test_buckets.values())
        if len(unique_test_files) >= 10 or (
            files_eligible > 0 and (len(unique_test_files) / files_eligible) >= 0.20
        ):
            for pat, matched in sorted(
                test_buckets.items(),
                key=lambda item: (-len(item[1]), item[0]),
            ):
                if matched:
                    suggestions.append({
                        "pattern": pat,
                        "reason": f"Test files add volume ({len(matched)} files) — exclude if focusing on runtime code",
                        "files_affected": len(matched),
                    })

        if len(dts_files) >= 3 or any(sz > 50 * 1024 for _, sz in dts_files):
            suggestions.append({
                "pattern": "*.d.ts",
                "reason": f"TypeScript declaration files detected ({len(dts_files)} files)",
                "files_affected": len(dts_files),
            })

        for d_name, count in sorted(high_vol_dirs.items(), key=lambda item: (-item[1], item[0])):
            if count >= 15:
                suggestions.append({
                    "pattern": f"{d_name}/",
                    "reason": f"High-volume directory '{d_name}/' ({count} files)",
                    "files_affected": count,
                })

        for rel, size in sorted(large_files, key=lambda item: (-item[1], item[0]))[:3]:
            suggestions.append({
                "pattern": rel,
                "reason": f"Large file ({round(size / 1024, 1)} KB) — likely generated, vendored, or fixture data",
                "files_affected": 1,
            })

        suggestions = suggestions[:8]
        advisory: Optional[str] = None
        if not has_conciergeignore and suggestions:
            advisory = (
                "No .conciergeignore found at project root. Consider creating .conciergeignore "
                "with the suggested patterns before running full concierge_mine."
            )

        return IngestionResult(
            status="dry_run",
            dry_run=True,
            files_eligible=files_eligible,
            has_conciergeignore=has_conciergeignore,
            estimated_bytes=estimated_bytes,
            categories=categories,
            top_directories=top_directories,
            extensions_breakdown=extensions_breakdown,
            suggested_ignores=suggestions,
            advisory=advisory,
        )

    def _step_crawl(self, source_path: str, project_uuid: str) -> CrawlReport:
        """Step 1: Filesystem scan."""
        return self._crawler.crawl(source_path, project_uuid)

    def _step_parse(self, new_files: list[CrawlResult], result: IngestionResult) -> list[ParsedChunk]:
        """Step 2: Semantic Chunking via parse_batch (native Semantic Fallback).

        Delegates to self._parser.parse_batch() which already implements the same
        Semantic Fallback per file, eliminating loop duplication.
        """
        try:
            return self._parser.parse_batch(new_files)
        except Exception as e:
            error_msg = f"parse_batch failed: {e}"
            logger.error(error_msg)
            result.errors.append(error_msg)
            return []

    def _detect_cached_chunks(self, chunks: list[ParsedChunk], project_uuid: str) -> int:
        """Step 2.5: Delta Cache — detects chunks whose content has not changed.

        Compares each parsed chunk with existing nodes in SQLite by label
        (source_file::symbol_name). If the textual content is identical,
        marks the chunk as cached and copies existing summary/tags.

        Returns:
            Number of chunks marked as cached.
        """
        try:
            existing_nodes = self._store.get_nodes_by_project(project_uuid)
        except Exception as e:
            logger.warning("Delta Cache: failed to fetch existing nodes: %s", e)
            return 0

        if not existing_nodes:
            return 0

        # Builds map: label → {content, summary, tags, id, file_hash}
        import json as _json
        node_map: dict[str, dict] = {}
        for node in existing_nodes:
            if node.get("type") in ("directory", "cluster", "project"):
                continue
            label = node.get("label", "")
            if not label:
                continue

            tags = node.get("tags", [])
            if isinstance(tags, str):
                try:
                    tags = _json.loads(tags)
                except Exception:
                    tags = []

            node_map[label] = {
                "content": node.get("content", ""),
                "summary": node.get("summary", ""),
                "tags": tags if isinstance(tags, list) else [],
                "id": node["id"],
                "file_hash": node.get("file_hash", ""),
            }

        cached_count = 0
        for chunk in chunks:
            label = f"{chunk.source_file}::{chunk.symbol_name}"
            existing = node_map.get(label)

            if existing and existing["content"] and existing["content"] == chunk.content:
                # Content identical — reuse summary and tags
                chunk.cached = True
                chunk.node_id = existing["id"]
                chunk.cached_summary = existing["summary"]
                chunk.cached_tags = existing["tags"]
                cached_count += 1
                logger.debug("Delta Cache HIT: %s (node_id=%d)", label, existing["id"])

        return cached_count

    def _apply_cache_updates(self, chunks: list[ParsedChunk], project_uuid: str) -> None:
        """Updates file_hash of cached nodes to the new file hash.

        When a file changes hash (file content changed) but a specific chunk
        remained identical, we need to update the file_hash of this node
        to the new hash, otherwise the Garbage Collector will consider it orphan.
        """
        updates: list[tuple[int, str]] = []
        for chunk in chunks:
            if chunk.cached and chunk.node_id is not None:
                updates.append((chunk.node_id, chunk.file_hash))

        if updates:
            try:
                updated = self._store.update_nodes_file_hash_bulk(updates)
                logger.info("Delta Cache: %d nodes with updated file_hash.", updated)
            except Exception as e:
                logger.error("Delta Cache: failed to update file_hash: %s", e)


    def generate_community_summary(self, nodes_block: str) -> Optional[dict]:
        """Generates a community summary via LLM if the summarizer is configured.

        Public API that encapsulates LLM access, preventing JanitorService
        from accessing self._ingestion._summarizer._llm directly (violation of Law of Demeter).

        Args:
            nodes_block: Text with the community nodes to summarize.

        Returns:
            Dict with 'summary' (str) and 'tags' (list[str]), or None if LLM
            is not configured or fails.
        """
        if (
            not self._summarizer
            or not hasattr(self._summarizer, "_llm")
            or not self._summarizer._llm
            or not getattr(self._summarizer._llm, "is_enabled", True)
        ):
            return None
        try:
            prompt = (
                "You are a software architect. Synthesize the following node descriptions belonging "
                "to a logical community in the project graph into a single cohesive community summary.\n"
                "Return ONLY a valid JSON object with these fields:\n"
                '- "summary": A cohesive description of this community\'s purpose (max 3 sentences).\n'
                '- "tags": Consolidated list of key technologies and concepts.\n\n'
                f"Nodes in community:\n{nodes_block}\n\n"
                "Respond with ONLY the JSON object, no markdown fences, no extra text."
            )
            raw = self._summarizer._llm.generate(prompt, max_tokens=300)
            parsed = self._summarizer._extract_json_with_fallback(raw)
            if parsed and "summary" in parsed:
                return {
                    "summary": parsed["summary"],
                    "tags": parsed.get("tags", []) if isinstance(parsed.get("tags"), list) else [],
                }
        except Exception as e:
            logger.warning("generate_community_summary: LLM failed: %s", e)
        return None


    def _step_summarize(self, chunks: list[ParsedChunk], result: IngestionResult) -> list[SummaryResult]:
        """Step 3: L0 summaries generation — async + grouping + fallback.

        Optimization pipeline:
            1. Groups small chunks (< 50 tokens) into batched prompts.
            2. Sends remaining chunks via asyncio.gather with Semaphore.
            3. Fallback to ThreadPoolExecutor if asyncio fails.
        """
        import asyncio

        SMALL_CHUNK_THRESHOLD = 50  # tokens
        GROUP_SIZE = 5  # chunks per grouped prompt
        MAX_CONCURRENCY = 20  # semaphore limit

        # --- Phase 1: Separate small chunks for grouping ---
        small_chunks: list[tuple[int, ParsedChunk]] = []
        regular_chunks: list[tuple[int, ParsedChunk]] = []

        for idx, chunk in enumerate(chunks):
            if chunk.estimated_tokens < SMALL_CHUNK_THRESHOLD and chunk.estimated_tokens > 0:
                small_chunks.append((idx, chunk))
            else:
                regular_chunks.append((idx, chunk))

        results = [None] * len(chunks)

        # --- Phase 2: Process small groups (batching in prompt) ---
        if small_chunks and self._summarizer:
            logger.info("Grouping: %d small chunks into groups of %d.", len(small_chunks), GROUP_SIZE)
            for batch_start in range(0, len(small_chunks), GROUP_SIZE):
                batch = small_chunks[batch_start:batch_start + GROUP_SIZE]
                batch_indices = [idx for idx, _ in batch]
                batch_chunks = [chunk for _, chunk in batch]

                try:
                    grouped_results = self._summarizer.summarize_l0_grouped(batch_chunks, batch_indices)
                    for orig_idx, summary in grouped_results:
                        results[orig_idx] = summary
                except Exception as e:
                    logger.warning("Grouped summarization failed, individual fallback: %s", e)

                # Chunks not resolved by the group → move to regular
                for idx, chunk in batch:
                    if results[idx] is None:
                        regular_chunks.append((idx, chunk))

        # --- Phase 3: Process regular chunks via asyncio ---
        if regular_chunks:
            async def _run_async_summaries():
                sem = asyncio.Semaphore(MAX_CONCURRENCY)

                async def _bounded_summarize(idx: int, chunk: ParsedChunk):
                    async with sem:
                        try:
                            s = await self._summarizer.summarize_l0_async(chunk)
                            return idx, s, None
                        except Exception as e:
                            return idx, None, f"Async L0 failed for {chunk.source_file}: {e}"

                tasks = [_bounded_summarize(idx, chunk) for idx, chunk in regular_chunks]
                return await asyncio.gather(*tasks)

            try:
                # Tenta usar loop existente ou criar novo
                try:
                    loop = asyncio.get_running_loop()
                    # Already inside a loop — use to_thread for the whole block
                    import concurrent.futures
                    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                        async_results = pool.submit(
                            lambda: asyncio.run(_run_async_summaries())
                        ).result()
                except RuntimeError:
                    # No loop running — create a new one
                    async_results = asyncio.run(_run_async_summaries())

                for idx, summary, error_msg in async_results:
                    if error_msg:
                        logger.error(error_msg)
                        result.errors.append(error_msg)
                    if summary:
                        results[idx] = summary

            except Exception as e:
                logger.warning("Async summarization failed, ThreadPool fallback: %s", e)
                # Fallback to ThreadPoolExecutor
                self._step_summarize_threaded(regular_chunks, results, result)

        # Assign generated summaries and tags to their corresponding chunks
        genuine_summaries: list[SummaryResult] = []
        for idx, chunk in enumerate(chunks):
            res = results[idx]
            if res is not None:
                # Only persist and count genuine LLM summaries, omitting [DUMB] truncation fallbacks
                summary_text = getattr(res, "summary", None)
                if (
                    isinstance(summary_text, str)
                    and summary_text.strip()
                    and not getattr(res, "is_dumb_summary", False)
                ):
                    chunk.cached_summary = summary_text
                    genuine_summaries.append(res)
                if getattr(res, "detected_tags", None):
                    chunk.detected_tags = list(set(chunk.detected_tags + res.detected_tags))

        return genuine_summaries

    def _step_summarize_threaded(
        self,
        indexed_chunks: list[tuple[int, ParsedChunk]],
        results: list,
        result: IngestionResult,
    ) -> None:
        """Fallback: summarization via ThreadPoolExecutor (if asyncio fails)."""
        from concurrent.futures import ThreadPoolExecutor

        def process_chunk(index: int, chunk: ParsedChunk):
            try:
                s = self._summarizer.summarize_l0(chunk)
                return index, s, None
            except Exception as e:
                return index, None, f"Summarize L0 failed for {chunk.source_file}: {e}"

        with ThreadPoolExecutor(max_workers=16) as executor:
            futures = [executor.submit(process_chunk, idx, chunk) for idx, chunk in indexed_chunks]
            for future in futures:
                idx, summary, error_msg = future.result()
                if error_msg:
                    logger.error(error_msg)
                    result.errors.append(error_msg)
                if summary:
                    results[idx] = summary


    def _step_store_sqlite(
        self,
        chunks: list[ParsedChunk],
        project_uuid: str,
        auto_tag: bool,
        result: IngestionResult,
    ) -> int:
        """Step 4: Persistence in SQLite (nodes + edges) via Bulk Insert (WAL-friendly).

        Separates already cached nodes (keeping their IDs) from new nodes, inserting
        only the new ones in SQLite, while mapping and creating structural and call edges
        for ALL chunks (new and cached).
        """
        if not chunks:
            return 0

        # Collects existing nodes in project to cache directories and map global symbols
        try:
            existing_nodes = self._store.get_nodes_by_project(project_uuid)
        except Exception as e:
            logger.warning("Error fetching existing nodes for cache: %s", e)
            existing_nodes = []

        dir_node_cache = {n["label"]: n["id"] for n in existing_nodes if n.get("type") == "directory"}
        
        # 1. PREPARE NODES FOR BULK CREATION
        nodes_to_create = []
        new_dirs = set()

        for chunk in chunks:
            parent_dir = chunk.source_file.replace("\\", "/")
            if "/" in parent_dir:
                parent_dir = parent_dir.rsplit("/", 1)[0]
            else:
                parent_dir = "<root>"
                
            if parent_dir not in dir_node_cache:
                new_dirs.add(parent_dir)

        # Adds new directories first
        for d in sorted(new_dirs):
            nodes_to_create.append({
                "project_uuid": project_uuid,
                "label": d,
                "summary": None,
                "content": None,
                "node_type": "FACT",
                "type": "directory",
                "tags": None,
                "file_hash": None,
                "status": "ACTIVE"
            })

        # Adds only new (not cached) code/doc chunks
        new_chunks = [c for c in chunks if not c.cached]
        dir_offset = len(nodes_to_create)
        from ingestion.parser import ChunkType
        
        for chunk in new_chunks:
            summary_text = chunk.cached_summary
            
            ntype = "FACT"
            if chunk.chunk_type in (ChunkType.CLASS, ChunkType.FUNCTION, ChunkType.METHOD, ChunkType.MODULE):
                ntype = chunk.chunk_type.value.upper()
            
            tags = chunk.detected_tags if auto_tag else None
            nodes_to_create.append({
                "project_uuid": project_uuid,
                "label": f"{chunk.source_file}::{chunk.symbol_name}",
                "summary": summary_text,
                "content": chunk.content,
                "node_type": ntype,
                "type": chunk.chunk_type.value,
                "tags": tags,
                "file_hash": chunk.file_hash,
                "status": "ACTIVE"
            })

        # Executes bulk insert of nodes (new directories + new chunks)
        node_ids = []
        if nodes_to_create:
            try:
                node_ids = self._store.create_nodes_and_edges_bulk(nodes_to_create, [])
            except Exception as e:
                error_msg = f"Bulk insert of nodes failed: {e}"
                logger.error(error_msg)
                result.errors.append(error_msg)
                raise RuntimeError(error_msg) from e

        # Updates directory caches with the new generated IDs
        for idx, d in enumerate(sorted(new_dirs)):
            if idx < len(node_ids):
                dir_node_cache[d] = node_ids[idx]

        # Associates new IDs to the created chunks
        chunk_node_ids = node_ids[dir_offset:]
        for i, chunk in enumerate(new_chunks):
            if i < len(chunk_node_ids):
                chunk.node_id = chunk_node_ids[i]

        # 2. RESOLVE SYMBOL MAPS FOR EDGE MAPPING (new + cached, language-isolated)
        project_symbol_map: dict[tuple[str, str], int] = {}
        global_symbol_map: dict[tuple[str, str], list[tuple[int, str, bool]]] = {}
        method_suffix_map: dict[tuple[str, str], list[tuple[int, str, str, bool]]] = {}
        seen_global_keys: set[tuple[str, str, int]] = set()
        seen_suffix_keys: set[tuple[str, str, int]] = set()

        def _register_symbol(nid: int, sf: str, sym: str) -> None:
            project_symbol_map[(sf, sym)] = nid
            if not sym or sym == "<module>":
                return
            norm_sf = sf.replace("\\", "/")
            lang_family = _get_language_family(norm_sf)
            if not lang_family:
                return
            is_noise = _is_test_or_noise_path(norm_sf)
            g_dedup = (lang_family, sym, nid)
            if g_dedup not in seen_global_keys:
                seen_global_keys.add(g_dedup)
                global_symbol_map.setdefault((lang_family, sym), []).append(
                    (nid, norm_sf, is_noise)
                )
            if "." in sym:
                method_name = sym.rsplit(".", 1)[-1]
                if method_name:
                    m_dedup = (lang_family, method_name, nid)
                    if m_dedup not in seen_suffix_keys:
                        seen_suffix_keys.add(m_dedup)
                        method_suffix_map.setdefault((lang_family, method_name), []).append(
                            (nid, norm_sf, sym, is_noise)
                        )

        # Maps pre-existing nodes in the database
        for n in existing_nodes:
            label = n["label"]
            nid = n["id"]
            sf = label
            sym = ""
            if "::" in label:
                sf, sym = label.split("::", 1)
            _register_symbol(nid, sf, sym)

        # Maps all chunks (new and cached) of the current batch
        for chunk in chunks:
            nid = chunk.node_id
            if nid is None:
                continue
            _register_symbol(nid, chunk.source_file, chunk.symbol_name)

        # 3. PREPARE EDGES FOR BULK CREATION (new + cached)
        edges_to_create = []
        seen_edge_keys: set[tuple[int, int, str]] = set()
        file_module_map: dict[str, int] = {}
        module_id_to_file: dict[int, str] = {}

        # Include pre-existing MODULE nodes so incremental mine() resolves imports
        for n in existing_nodes:
            if n.get("type") == "module" or n.get("node_type") == "MODULE":
                label = n.get("label", "")
                sf = label.split("::", 1)[0] if "::" in label else label
                norm_sf = sf.replace("\\", "/")
                if norm_sf:
                    file_module_map[norm_sf] = n["id"]
                    module_id_to_file[n["id"]] = norm_sf

        # Maps modules (files) of the current batch
        for chunk in chunks:
            if chunk.chunk_type.value == "module" and chunk.node_id is not None:
                norm_sf = chunk.source_file.replace("\\", "/")
                file_module_map[norm_sf] = chunk.node_id
                module_id_to_file[chunk.node_id] = norm_sf

        def _append_edge(src: int, tgt: int, rel_type: str, weight: float = 1.0) -> None:
            key = (src, tgt, rel_type)
            if key not in seen_edge_keys:
                seen_edge_keys.add(key)
                edges_to_create.append({
                    "source_id": src,
                    "target_id": tgt,
                    "relation_type": rel_type,
                    "weight": weight,
                })

        module_imported_files: dict[str, set[str]] = {}

        # Pass A: structural 'contains' edges + module 'imports' edges
        for chunk in chunks:
            chunk_node_id = chunk.node_id
            if chunk_node_id is None:
                continue

            norm_sf = chunk.source_file.replace("\\", "/")
            if "/" in norm_sf:
                parent_dir = norm_sf.rsplit("/", 1)[0]
            else:
                parent_dir = "<root>"

            dir_id = dir_node_cache.get(parent_dir, -1)

            if chunk.chunk_type.value == "module":
                if dir_id > 0:
                    _append_edge(dir_id, chunk_node_id, "contains", 1.0)
            else:
                module_id = file_module_map.get(norm_sf)
                if module_id:
                    _append_edge(module_id, chunk_node_id, "contains", 1.0)
                elif dir_id > 0:
                    _append_edge(dir_id, chunk_node_id, "contains", 1.0)

            if chunk.chunk_type.value == "module":
                for import_spec in getattr(chunk, "imports", []):
                    target_mod_id = self._resolve_import_target(norm_sf, import_spec, file_module_map)
                    if target_mod_id and target_mod_id != chunk_node_id:
                        _append_edge(chunk_node_id, target_mod_id, "imports", 1.0)
                        target_sf = module_id_to_file.get(target_mod_id)
                        if target_sf:
                            module_imported_files.setdefault(norm_sf, set()).add(target_sf)

        # Pass B: language-isolated 'calls' edges + conservative interface dispatch
        for chunk in chunks:
            chunk_node_id = chunk.node_id
            if chunk_node_id is None:
                continue

            calls = getattr(chunk, "calls", [])
            if not calls:
                continue

            norm_sf = chunk.source_file.replace("\\", "/")
            caller_lang = _get_language_family(norm_sf)
            caller_dir = posixpath.dirname(norm_sf)
            imported_files = module_imported_files.get(norm_sf, set())
            imported_dirs = {posixpath.dirname(f) for f in imported_files}

            for call_name in calls:
                target_node_id: Optional[int] = None

                # Check 1: Symbol lookup in the same file
                if (chunk.source_file, call_name) in project_symbol_map:
                    target_node_id = project_symbol_map[(chunk.source_file, call_name)]

                # Check 1b: Same-owner method lookup (e.g., self.step() inside Engine.run)
                if not target_node_id and "." in chunk.symbol_name and "." not in call_name:
                    owner = chunk.symbol_name.split(".", 1)[0]
                    if (chunk.source_file, f"{owner}.{call_name}") in project_symbol_map:
                        target_node_id = project_symbol_map[(chunk.source_file, f"{owner}.{call_name}")]

                # Check 2: Dotted path (ex: Class.method or util.assist) — language-isolated
                if not target_node_id and "." in call_name:
                    parts = call_name.split(".")
                    if (chunk.source_file, call_name) in project_symbol_map:
                        target_node_id = project_symbol_map[(chunk.source_file, call_name)]
                    else:
                        last_part = parts[-1]
                        if (chunk.source_file, last_part) in project_symbol_map:
                            target_node_id = project_symbol_map[(chunk.source_file, last_part)]
                        elif caller_lang:
                            dotted_cands = global_symbol_map.get((caller_lang, call_name), [])
                            if dotted_cands:
                                target_node_id = _pick_best_global_candidate(
                                    dotted_cands,
                                    chunk_node_id,
                                    caller_dir,
                                    imported_files,
                                    imported_dirs,
                                    caller_lang,
                                )
                            if not target_node_id:
                                last_cands = global_symbol_map.get((caller_lang, last_part), [])
                                if last_cands:
                                    target_node_id = _pick_best_global_candidate(
                                        last_cands,
                                        chunk_node_id,
                                        caller_dir,
                                        imported_files,
                                        imported_dirs,
                                        caller_lang,
                                    )

                # Check 3: Global symbol lookup in the project — language-isolated
                if not target_node_id and caller_lang:
                    cands = global_symbol_map.get((caller_lang, call_name), [])
                    if cands:
                        target_node_id = _pick_best_global_candidate(
                            cands,
                            chunk_node_id,
                            caller_dir,
                            imported_files,
                            imported_dirs,
                            caller_lang,
                        )

                # Check 4: Conservative fallback for interface/receiver method dispatch
                if not target_node_id and caller_lang:
                    method_name = call_name.split(".")[-1]
                    if len(method_name) >= 4 and method_name.lower() not in _GENERIC_METHOD_NAMES:
                        raw_cands = [
                            c
                            for c in method_suffix_map.get((caller_lang, method_name), [])
                            if c[0] != chunk_node_id
                        ]
                        if raw_cands:
                            prod_cands = [c for c in raw_cands if not c[3]]
                            pool = prod_cands if prod_cands else raw_cands
                            if len(pool) == 1:
                                target_node_id = pool[0][0]
                            elif len(pool) > 1:
                                same_dir = [
                                    c for c in pool if posixpath.dirname(c[1]) == caller_dir
                                ]
                                if len(same_dir) == 1:
                                    target_node_id = same_dir[0][0]
                                else:
                                    by_import_file = [c for c in pool if c[1] in imported_files]
                                    if len(by_import_file) == 1:
                                        target_node_id = by_import_file[0][0]
                                    elif not by_import_file and caller_lang == "go":
                                        by_import_dir = [
                                            c
                                            for c in pool
                                            if posixpath.dirname(c[1]) in imported_dirs
                                        ]
                                        if len(by_import_dir) == 1:
                                            target_node_id = by_import_dir[0][0]

                if target_node_id and target_node_id != chunk_node_id:
                    _append_edge(chunk_node_id, target_node_id, "calls", 1.0)

        # Executes bulk insert of edges
        if edges_to_create:
            try:
                self._store.create_nodes_and_edges_bulk([], edges_to_create)
            except Exception as e:
                logger.warning("Failed to persist edges in bulk (non-fatal): %s", e)

        return len(new_chunks)

    @staticmethod
    def _resolve_import_target(
        source_file: str,
        import_spec: str,
        file_module_map: dict[str, int],
    ) -> Optional[int]:
        """Resolves an internal import specifier to a project MODULE node ID.

        External dependencies (stdlib/third-party) return None silently.
        """
        if not import_spec or not file_module_map:
            return None

        norm_source = source_file.replace("\\", "/")
        ext = posixpath.splitext(norm_source)[1].lower()
        src_dir = posixpath.dirname(norm_source)
        spec = import_spec.strip().strip("'\"`")
        if not spec:
            return None

        # Python (.py)
        if ext == ".py":
            candidates: list[str] = []
            if spec.startswith("."):
                dots = len(spec) - len(spec.lstrip("."))
                rest = spec[dots:].replace(".", "/")
                cur_dir = src_dir
                for _ in range(dots - 1):
                    cur_dir = posixpath.dirname(cur_dir)
                joined = posixpath.normpath(posixpath.join(cur_dir, rest)) if cur_dir else rest
                if joined and joined != ".":
                    candidates.extend([f"{joined}.py", f"{joined}/__init__.py"])
                if cur_dir:
                    candidates.append(f"{cur_dir}/__init__.py")
                else:
                    candidates.append("__init__.py")
                for cand in candidates:
                    if cand in file_module_map:
                        return file_module_map[cand]
                return None

            mod_path = spec.replace(".", "/")
            candidates.extend([f"{mod_path}.py", f"{mod_path}/__init__.py"])
            for cand in candidates:
                if cand in file_module_map:
                    return file_module_map[cand]
            for key in sorted(file_module_map):
                if key.endswith(f"/{mod_path}.py") or key.endswith(f"/{mod_path}/__init__.py"):
                    return file_module_map[key]
            return None

        # JS / TS (.js, .jsx, .ts, .tsx, .mjs, .cjs)
        if ext in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
            if not spec.startswith("."):
                return None
            base = posixpath.normpath(posixpath.join(src_dir, spec)) if src_dir else posixpath.normpath(spec)
            candidates = [base]
            stem, base_ext = posixpath.splitext(base)
            if base_ext in (".js", ".jsx", ".mjs", ".cjs"):
                candidates.extend([f"{stem}.ts", f"{stem}.tsx"])
            for suf in (
                ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
                "/index.ts", "/index.tsx", "/index.js", "/index.jsx",
            ):
                candidates.append(f"{base}{suf}")
            for cand in candidates:
                if cand in file_module_map:
                    return file_module_map[cand]
            return None

        # Go (.go)
        if ext == ".go":
            parts = [p for p in spec.split("/") if p]
            if not parts:
                return None
            sorted_keys = sorted(file_module_map)
            for idx in range(len(parts)):
                cand = "/".join(parts[idx:])
                for key in sorted_keys:
                    if key == f"{cand}.go" or key.endswith(f"/{cand}.go"):
                        return file_module_map[key]
                for key in sorted_keys:
                    if key.endswith(".go"):
                        kdir = posixpath.dirname(key)
                        if kdir == cand or kdir.endswith(f"/{cand}"):
                            return file_module_map[key]
            return None

        # Rust (.rs)
        if ext == ".rs":
            if spec.startswith(("std::", "core::", "alloc::")):
                return None
            sorted_keys = sorted(file_module_map)
            segs = [s for s in spec.split("::") if s]
            if not segs:
                return None

            base_dir = src_dir
            if segs[0] == "crate":
                segs = segs[1:]
                marker = f"/{norm_source}"
                if "/src/" in marker:
                    idx = marker.index("/src/")
                    base_dir = marker[1:idx + 4]
            elif segs[0] == "self":
                segs = segs[1:]
            elif segs[0] == "super":
                while segs and segs[0] == "super":
                    segs = segs[1:]
                    base_dir = posixpath.dirname(base_dir)
            else:
                return None

            if not segs:
                return None

            for end in (len(segs), max(1, len(segs) - 1)):
                sub = "/".join(segs[:end])
                local_base = posixpath.normpath(posixpath.join(base_dir, sub)) if base_dir else sub
                for cand in (f"{local_base}.rs", f"{local_base}/mod.rs"):
                    if cand in file_module_map:
                        return file_module_map[cand]
                for key in sorted_keys:
                    if key.endswith(f"/{sub}.rs") or key.endswith(f"/{sub}/mod.rs"):
                        return file_module_map[key]
            return None

        return None

    def _step_embed(self, chunks: list[ParsedChunk], project_uuid: str, result: IngestionResult) -> list[dict]:
        """Step 5: Batch embedding generation (only for new chunks)."""
        new_chunks = [c for c in chunks if not c.cached]
        if not new_chunks:
            return []

        # Collects texts for batch embedding
        texts = [c.content for c in new_chunks]

        try:
            embeddings = self._embedder.embed_batch(texts)
        except Exception as e:
            error_msg = f"Embed batch failed: {e}"
            logger.error(error_msg)
            result.errors.append(error_msg)
            embeddings = [None] * len(new_chunks)

        none_count = sum(1 for e in embeddings if e is None)
        if none_count > 0:
            result.embeddings_failed += none_count
            error_msg = f"{none_count} chunks without vectors (probable cause: model unavailable or Semantic Fallback)."
            if error_msg not in result.errors:
                result.errors.append(error_msg)

        # Assemble items for vector store
        items: list[dict] = []
        for chunk, embedding in zip(new_chunks, embeddings):
            node_id = chunk.node_id
            if node_id is None:
                continue

            metadata = build_vector_metadata(
                node_id=node_id,
                project_uuid=project_uuid,
                source_file=chunk.source_file,
                chunk_type=chunk.chunk_type.value,
                symbol_name=chunk.symbol_name,
            )
            items.append({
                "doc_id": f"node_{node_id}",
                "embedding": embedding,  # can be None (Semantic Fallback)
                "metadata": metadata,
            })

        return items

    def _step_store_vector(self, embed_items: list[dict], result: IngestionResult) -> int:
        """Step 6: Persistence in the vector backend (batch)."""
        try:
            stored = self._vector.store_embeddings_batch(embed_items)
            return stored
        except Exception as e:
            error_msg = f"Store Vector batch failed: {e}"
            logger.error(error_msg)
            result.errors.append(error_msg)
            return 0

    def _step_garbage_collection(
        self,
        deleted_node_ids: list[int],
        project_uuid: str,
        result: IngestionResult,
        deadline: Optional[float] = None,
        batch_size: Optional[int] = None,
    ) -> bool:
        """Step 7: Batched, deadline-aware Garbage Collection for orphan nodes and vectors.

        Returns:
            True if GC paused early due to deadline expiration (status='partial'),
            False when all orphan batches finished.
        """
        unique_ids = list(dict.fromkeys(int(nid) for nid in deleted_node_ids))
        if not unique_ids:
            return False

        # Resolve node labels to group orphan nodes by source file for accurate resume
        labels_by_id: dict[int, str] = {}
        get_labels_batch = getattr(self._store, "get_node_labels_batch", None)
        if callable(get_labels_batch):
            try:
                labels_by_id = get_labels_batch(unique_ids)
            except Exception as e:
                logger.debug("GC label lookup fallback: %s", e)
        elif hasattr(self._store, "get_nodes_by_ids"):
            try:
                for node in self._store.get_nodes_by_ids(unique_ids):
                    labels_by_id[int(node["id"])] = str(node.get("label") or "")
            except Exception as e:
                logger.debug("GC get_nodes_by_ids fallback: %s", e)

        file_groups: dict[str, list[int]] = {}
        for nid in unique_ids:
            label = labels_by_id.get(nid, "")
            file_key = label.split("::", 1)[0] if label else f"__node_{nid}"
            file_groups.setdefault(file_key, []).append(nid)

        effective_batch_size = max(1, min(int(batch_size or self.GC_BATCH_SIZE), 500))
        batches: list[tuple[list[str], list[int]]] = []
        cur_files: list[str] = []
        cur_ids: list[int] = []

        for file_key in sorted(file_groups.keys()):
            group_ids = file_groups[file_key]
            if cur_ids and len(cur_ids) + len(group_ids) > effective_batch_size:
                batches.append((cur_files, cur_ids))
                cur_files = []
                cur_ids = []
            cur_files.append(file_key)
            cur_ids.extend(group_ids)

        if cur_ids:
            batches.append((cur_files, cur_ids))

        delete_nodes_batch_fn = getattr(self._store, "delete_nodes_batch", None)
        delete_vec_batch_fn = getattr(self._vector, "delete_batch", None)
        vector_available = bool(getattr(self._vector, "_available", True))
        files_cleaned = 0

        for batch_idx, (batch_files, batch_ids) in enumerate(batches):
            if batch_idx > 0 and deadline is not None and time.perf_counter() >= deadline:
                remaining_files = sum(len(bf) for bf, _ in batches[batch_idx:])
                remaining_nodes = sum(len(bi) for _, bi in batches[batch_idx:])
                result.status = "partial"
                result.resume_hint = (
                    f"Time budget reached during garbage collection "
                    f"({files_cleaned} files cleaned, {remaining_files} files / "
                    f"{remaining_nodes} orphan nodes pending). Call concierge_mine again to resume."
                )
                logger.info(
                    "GC paused by time budget: %d files cleaned, %d files (%d nodes) pending.",
                    files_cleaned,
                    remaining_files,
                    remaining_nodes,
                )
                return True

            try:
                if callable(delete_nodes_batch_fn):
                    delete_nodes_batch_fn(batch_ids)
                else:
                    for nid in batch_ids:
                        self._store.delete_node(nid)

                if vector_available:
                    doc_ids = [f"node_{nid}" for nid in batch_ids]
                    if callable(delete_vec_batch_fn):
                        try:
                            delete_vec_batch_fn(doc_ids)
                        except Exception as ve:
                            logger.debug("GC: vector batch delete warning (ok): %s", ve)
                    else:
                        for doc_id in doc_ids:
                            try:
                                self._vector.delete(doc_id)
                            except Exception as ve:
                                logger.debug("GC: vector %s not found (ok): %s", doc_id, ve)

                files_cleaned += len(batch_files)
                result.files_deleted += len(batch_files)
            except Exception as e:
                error_msg = f"GC batch failed ({len(batch_files)} files, {len(batch_ids)} nodes): {e}"
                logger.error(error_msg)
                result.errors.append(error_msg)

        return False

    def repair_missing_vectors(
        self,
        project_uuid: str,
        result: Optional[IngestionResult] = None,
        deadline: Optional[float] = None,
        batch_size: int = 64,
    ) -> tuple[int, int, int]:
        """Detects and repairs missing vectors for active nodes with content in SQLite.

        Reuses the vector reconciliation logic with batch embedding and
        metadata identical to standard ingestion.

        Args:
            project_uuid: Target project identifier.
            result: Optional IngestionResult to update with repair metrics and errors.
            deadline: Optional perf_counter deadline for resumable repair.
            batch_size: Sub-batch size for embedding & storage.

        Returns:
            Tuple of (found_missing, repaired, failed).
        """
        if not getattr(self._vector, "_available", True):
            logger.warning("Vector store is unavailable; skipping vector repair.")
            return (0, 0, 0)
        if hasattr(self._vector, "health_check") and not self._vector.health_check():
            logger.warning("Vector store health check failed; skipping vector repair.")
            return (0, 0, 0)

        if not hasattr(self._vector, "get_all_stored_node_ids") or not hasattr(self._embedder, "embed_batch"):
            return (0, 0, 0)

        try:
            if hasattr(self._store, "get_active_node_ids_with_content"):
                sqlite_ids = self._store.get_active_node_ids_with_content(project_uuid)
            else:
                nodes = self._store.get_nodes_by_project(project_uuid, status="ACTIVE")
                sqlite_ids = {n["id"] for n in nodes if n.get("content") and n["content"].strip()}
        except Exception as e:
            logger.warning("repair_missing_vectors: failed to query SQLite nodes: %s", e)
            return (0, 0, 0)

        if not sqlite_ids:
            if result is not None:
                result.embeddings_pending = 0
                result.status = "completed"
                result.resume_hint = None
            return (0, 0, 0)

        stored_ids = self._vector.get_all_stored_node_ids()
        missing_ids = sqlite_ids - stored_ids
        found_missing = len(missing_ids)
        if not missing_ids:
            if result is not None:
                result.embeddings_pending = 0
                result.status = "completed"
                result.resume_hint = None
            return (0, 0, 0)

        logger.info(
            "repair_missing_vectors: %d nodes without vectors detected for project %s. Repairing...",
            found_missing, project_uuid,
        )

        if hasattr(self._store, "get_nodes_by_ids"):
            missing_nodes = self._store.get_nodes_by_ids(missing_ids)
        else:
            nodes = self._store.get_nodes_by_project(project_uuid, status="ACTIVE")
            missing_nodes = [n for n in nodes if n["id"] in missing_ids]
        repaired = 0
        failed = 0
        stopped_by_budget = False

        effective_batch_size = max(1, int(batch_size))
        for i in range(0, len(missing_nodes), effective_batch_size):
            if deadline is not None and time.perf_counter() >= deadline:
                remaining_count = len(missing_nodes) - i
                if result is not None:
                    result.status = "partial"
                    result.embeddings_pending = remaining_count
                    result.resume_hint = (
                        f"Time budget reached during vector repair with {remaining_count} "
                        "embeddings pending. Call concierge_mine again to resume."
                    )
                logger.info(
                    "repair_missing_vectors: paused by time budget (%d repaired, %d pending).",
                    repaired, remaining_count,
                )
                stopped_by_budget = True
                break

            batch = missing_nodes[i:i + effective_batch_size]
            texts = [n["content"] for n in batch]
            try:
                embeddings = self._embedder.embed_batch(texts)
            except Exception as e:
                logger.error("repair_missing_vectors: embed_batch failed: %s", e)
                embeddings = [None] * len(batch)

            items_to_store: list[dict] = []
            for n, emb in zip(batch, embeddings):
                if emb is None:
                    failed += 1
                    continue

                label = n.get("label", "")
                if "::" in label:
                    source_file, symbol_name = label.split("::", 1)
                else:
                    source_file, symbol_name = label, ""

                chunk_type = n.get("type", "raw")
                metadata = build_vector_metadata(
                    node_id=n["id"],
                    project_uuid=project_uuid,
                    source_file=source_file,
                    chunk_type=chunk_type,
                    symbol_name=symbol_name,
                )
                items_to_store.append({
                    "doc_id": f"node_{n['id']}",
                    "embedding": emb,
                    "metadata": metadata,
                })

            if items_to_store:
                try:
                    stored = self._vector.store_embeddings_batch(items_to_store)
                    repaired += stored
                    failed += (len(items_to_store) - stored)
                except Exception as e:
                    logger.error("repair_missing_vectors: store_embeddings_batch failed: %s", e)
                    failed += len(items_to_store)

        if result is not None:
            result.embeddings_repaired += repaired
            result.embeddings_failed += failed
            if failed > 0:
                err_msg = f"{failed} missing vectors could not be repaired (probable cause: model unavailable)."
                if err_msg not in result.errors:
                    result.errors.append(err_msg)
            if not stopped_by_budget:
                result.embeddings_pending = 0
                result.status = "completed"
                result.resume_hint = None

        return (found_missing, repaired, failed)

    def summarize_project(self, project_uuid: str, limit: int = 50) -> dict:
        """Generates L0 LLM summaries on demand for active nodes without summaries."""
        try:
            project = self._store.get_project(project_uuid)
        except Exception as e:
            raise ValueError(f"Project not found: {project_uuid}") from e

        resolved_uuid = project.get("uuid", project_uuid)
        nodes = self._store.get_nodes_by_project(resolved_uuid, status="ACTIVE")
        pending_nodes = [
            n
            for n in nodes
            if n.get("type") not in ("directory", "cluster", "project")
            and n.get("content") is not None
            and (n.get("summary") is None or not str(n.get("summary")).strip())
        ]
        total_missing = len(pending_nodes)

        if not self._summarizer or not getattr(self._summarizer, "is_enabled", False):
            return {
                "project_uuid": resolved_uuid,
                "llm_enabled": False,
                "summarized": 0,
                "remaining": total_missing,
                "message": "LLM summarizer is disabled (configure GRAFO_LLM_API_KEY/GRAFO_LLM_PROVIDER to enable).",
            }

        from ingestion.parser import ChunkType

        target_nodes = pending_nodes[: max(0, int(limit))]
        summarized = 0
        errors: list[str] = []

        for node in target_nodes:
            label = node.get("label", "")
            if "::" in label:
                source_file, symbol_name = label.split("::", 1)
            else:
                source_file, symbol_name = label, ""

            raw_type = str(node.get("type") or "raw").lower()
            try:
                chunk_type = ChunkType(raw_type)
            except ValueError:
                chunk_type = ChunkType.RAW

            content = node.get("content") or ""
            armored = self._parser._apply_prompt_armor(content)
            chunk = ParsedChunk(
                content=content,
                armored_content=armored,
                chunk_type=chunk_type,
                chunk_index=0,
                source_file=source_file,
                file_hash=node.get("file_hash") or "",
                category=FileCategory.CODE,
                symbol_name=symbol_name,
                node_id=node["id"],
            )
            try:
                res = self._summarizer.summarize_l0(chunk)
                summary_text = getattr(res, "summary", None)
                if (
                    isinstance(summary_text, str)
                    and summary_text.strip()
                    and not getattr(res, "is_dumb_summary", False)
                ):
                    self._store.update_node(node["id"], summary=summary_text)
                    summarized += 1
            except Exception as e:
                err_msg = f"Failed to summarize node_id={node['id']}: {e}"
                logger.warning(err_msg)
                errors.append(err_msg)

        remaining = max(0, total_missing - summarized)
        return {
            "project_uuid": resolved_uuid,
            "llm_enabled": True,
            "summarized": summarized,
            "remaining": remaining,
            "errors": errors,
        }

    # ===================================================================
    # ZOOM GEAR (L1/L2)
    # ===================================================================

    def generate_project_context(self, project_uuid: str) -> dict:
        """Generates L1 and L2 summaries for the project (complete Zoom Gear).

        Can be called after mine() or by the Background Janitor.

        Returns:
            Dict with l1_count, l2_summary, and l2_tags.
        """
        if not self._summarizer:
            logger.warning("generate_project_context: summarizer not configured.")
            return {"l1_count": 0, "l2_summary": None, "l2_tags": []}

        logger.info("ZOOM GEAR started for project %s...", project_uuid)

        # Fetch nodes with populated summary (L0s already generated)
        all_nodes = self._store.get_nodes_by_project(project_uuid)
        l0_summaries: list[SummaryResult] = []

        for node in all_nodes:
            if node.get("type") in ("directory", "cluster", "project") or not node.get("summary"):
                continue

            tags = node.get("tags", [])
            if isinstance(tags, str):
                import json
                try:
                    tags = json.loads(tags)
                except Exception:
                    tags = []

            l0_summaries.append(SummaryResult(
                level=ZoomLevel.L0,
                summary=node["summary"],
                source_label=node.get("label", "unknown"),
                source_chunks=1,
                detected_tags=tags if isinstance(tags, list) else [],
            ))

        if not l0_summaries:
            logger.warning("ZOOM GEAR: nenhum resumo L0 encontrado para %s.", project_uuid)
            return {"l1_count": 0, "l2_summary": None, "l2_tags": []}

        # Group into clusters and generate L1
        clusters = self._summarizer.build_l1_clusters(l0_summaries)
        l1_summaries: list[SummaryResult] = []

        for cluster_label, cluster_l0s in clusters.items():
            try:
                l1 = self._summarizer.summarize_l1(cluster_l0s, cluster_label)
                l1_summaries.append(l1)
                logger.debug("L1 generated: %s (%d L0s)", cluster_label, len(cluster_l0s))
            except Exception as e:
                logger.error("L1 failed for cluster %s: %s", cluster_label, e)

        # Generate L2 (Compass)
        project = self._store.get_project(project_uuid)
        resolved_uuid = project.get("uuid", project_uuid)
        project_name = project.get("folder_name", resolved_uuid)

        try:
            l2 = self._summarizer.summarize_l2(
                l1_summaries,
                project_name,
                project_uuid=resolved_uuid,
            )
            logger.info("L2 Compass generated: %s", l2.summary[:80])
        except Exception as e:
            logger.error("L2 (Compass) failed for %s: %s", project_name, e)
            l2 = SummaryResult(level=ZoomLevel.L2, summary="", source_label=project_name)

        result = {
            "l1_count": len(l1_summaries),
            "l2_summary": l2.summary,
            "l2_tags": l2.detected_tags,
        }

        logger.info(
            "ZOOM GEAR completed: %d L1 generated, L2 Compass = %.60s...",
            len(l1_summaries), l2.summary,
        )

        return result

    # ===================================================================
    # UTILITIES
    # ===================================================================

    def _consolidate_tags(self, chunks: list[ParsedChunk]) -> list[str]:
        """Consolidates unique tags from all chunks."""
        tags: set[str] = set()
        for c in chunks:
            tags.update(c.detected_tags)
        return sorted(tags)

    def _consolidate_categories(self, chunks: list[ParsedChunk]) -> dict[str, int]:
        """Counts chunks by category."""
        cats: dict[str, int] = {"code": 0, "doc": 0, "config": 0, "conversation": 0}
        for c in chunks:
            key = c.category.value
            if key in cats:
                cats[key] += 1
        return cats
