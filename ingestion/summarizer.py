"""
ingestion/summarizer.py - Grafo Concierge v3.8.0 (Absolute Solidity)

Zoom Gear — Generation of recursive L0/L1/L2 summaries.

Responsibilities:
    - L0 (File): Generates individual summary of each file/chunk ingested.
    - L1 (Cluster): Aggregates L0 summaries into directory/topic/module summaries.
    - L2 (Compass): Generates global project summary (Context Compass).
    - Relevance Pruning (Selective Amnesia): In L2, discards nodes with
      relevance score below the threshold for giant projects.
    - Model Tiering: Uses Flash models (cheap) for L0/L1, preserving
      Elite models for execution tasks.

Heuristic Fallback & Retry Loop:
    Flash models have a higher failure rate in JSON extraction.
    The Summarizer implements:
        1. Normal attempt at JSON parsing.
        2. Regex fallback: raw extraction via \\{.*\\}.
        3. Up to 3 attempts.
        4. If all fail: "Dumb Summary" (truncated plain text).

Integration:
    - Receives ParsedChunk from parser.py.
    - Writes summaries to SqliteStore (nodes table, summary field).
    - L2 summaries feed concierge_resume / wake_up.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional

from core.config import ConciergeConfig, DEFAULT_CONFIG
from storage import SqliteStore
from ingestion.parser import ParsedChunk

logger = logging.getLogger("grafo-concierge.summarizer")


# ---------------------------------------------------------------------------
# Zoom Gear Settings
# ---------------------------------------------------------------------------

MAX_RETRY_LOOPS: int = 3
MAX_L0_TOKENS: int = DEFAULT_CONFIG.max_l0_tokens
MAX_L1_TOKENS: int = DEFAULT_CONFIG.max_l1_tokens
MAX_L2_TOKENS: int = DEFAULT_CONFIG.max_l2_tokens
L2_RELEVANCE_THRESHOLD: float = DEFAULT_CONFIG.l2_relevance_threshold

# Tags indicating high priority (relevance score boost)
HIGH_PRIORITY_TAGS: set[str] = {
    "fastapi", "flask", "django", "express", "react", "nextjs",
    "vue", "angular", "pytorch", "tensorflow", "graphql", "grpc",
    "auth", "jwt", "oauth", "database", "sqlalchemy", "prisma",
    "api", "security", "kubernetes", "docker",
}

# Regex to extract embedded JSON from LLM response
_JSON_BLOCK_RE = re.compile(r"\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", re.DOTALL)


# ---------------------------------------------------------------------------
# ZoomLevel
# ---------------------------------------------------------------------------

class ZoomLevel(str, Enum):
    """Hierarchical summary levels."""
    L0 = "L0"
    L1 = "L1"
    L2 = "L2"


# ---------------------------------------------------------------------------
# SummaryResult
# ---------------------------------------------------------------------------

@dataclass
class SummaryResult:
    """Result of a summarization operation."""
    level: ZoomLevel
    summary: str
    source_label: str
    source_chunks: int = 0
    tokens_used: int = 0
    model_used: str = ""
    is_dumb_summary: bool = False
    detected_tags: list[str] = field(default_factory=list)
    relevance_score: float = 1.0


# ---------------------------------------------------------------------------
# PROMPTS — Templates for each summary level
# ---------------------------------------------------------------------------

_L0_PROMPT_TEMPLATE = """You are a code analysis assistant. Summarize the following code/document chunk.
Return ONLY a valid JSON object with these fields:
- "summary": A concise description of what this code does (max 2 sentences).
- "tags": A list of detected technologies, frameworks, or key concepts.

Source file: {source_file}
Chunk type: {chunk_type}
Symbol: {symbol_name}

Content:
{armored_content}

Respond with ONLY the JSON object, no markdown fences, no extra text."""

_L1_PROMPT_TEMPLATE = """You are a software architect. Synthesize the following file summaries into a single module/directory description.
Return ONLY a valid JSON object with these fields:
- "summary": A cohesive description of this module's purpose and responsibilities (max 3 sentences).
- "tags": Consolidated list of key technologies and concepts.

Module: {cluster_label}
File summaries:
{summaries_block}

Respond with ONLY the JSON object, no markdown fences, no extra text."""

_L2_PROMPT_TEMPLATE = """You are a senior software architect. Create a high-level project overview (Compass) from the module summaries below.
Return ONLY a valid JSON object with these fields:
- "summary": A comprehensive project overview covering architecture, purpose, and key technologies (max 4 sentences).
- "tags": The most important technologies and architectural patterns.

Project: {project_name}
Module summaries:
{summaries_block}

Respond with ONLY the JSON object, no markdown fences, no extra text."""


# ---------------------------------------------------------------------------
# LLMAdapter — interface for LLM calls (Model Tiering)
# ---------------------------------------------------------------------------

_DISABLED_LLM_TOKENS = {"", "none", "off", "disabled", "false", "0"}

_PROVIDER_KEY_ENV_VARS: dict[str, tuple[str, ...]] = {
    "gemini": ("GRAFO_LLM_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "openai": ("GRAFO_LLM_API_KEY", "OPENAI_API_KEY"),
    "openrouter": ("GRAFO_LLM_API_KEY", "OPENROUTER_API_KEY"),
}


def _resolve_effective_api_key(provider: str, api_key: Optional[str]) -> Optional[str]:
    """Returns explicit api_key or first non-empty provider key env var, or None."""
    if api_key is not None and api_key.strip():
        return api_key.strip()
    for env_var in _PROVIDER_KEY_ENV_VARS.get(provider, ()):
        val = os.environ.get(env_var, "").strip()
        if val:
            return val
    return None


def resolve_llm_provider(
    model_name: Optional[str],
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    explicit: Optional[str] = None,
) -> str:
    """Resolves the target LLM provider without cross-provider fallbacks.

    Returns one of: 'disabled' | 'gemini' | 'openai' | 'openai_compatible' | 'openrouter'.
    """
    raw_explicit = explicit if explicit is not None else os.environ.get("GRAFO_LLM_PROVIDER", "")
    exp = (raw_explicit or "").strip().lower()
    model_clean = (model_name or "").strip().lower()
    base_clean = (base_url or "").strip()
    key_clean = (api_key or "").strip()

    if model_clean in _DISABLED_LLM_TOKENS:
        return "disabled"

    if exp:
        if exp in _DISABLED_LLM_TOKENS:
            return "disabled"
        if exp == "gemini":
            return "gemini"
        if exp == "openai":
            return "openai"
        if exp in ("openai-compatible", "openai_compatible"):
            if not base_clean:
                logger.warning(
                    "GRAFO_LLM_PROVIDER=%r requer GRAFO_LLM_BASE_URL definido; LLM desativado.",
                    raw_explicit,
                )
                return "disabled"
            return "openai_compatible"
        if exp == "openrouter":
            return "openrouter"
        logger.warning(
            "Valor inválido para GRAFO_LLM_PROVIDER=%r (defina GRAFO_LLM_PROVIDER como gemini, openai, "
            "openai-compatible, openrouter ou none); LLM desativado.",
            raw_explicit,
        )
        return "disabled"
    if model_clean.startswith("gemini-") and not base_clean:
        return "gemini"
    if base_clean:
        return "openai_compatible"
    if key_clean.startswith("sk-or-"):
        return "openrouter"

    logger.warning(
        "Modelo LLM %r sem provedor explícito e sem base_url: defina GRAFO_LLM_PROVIDER "
        "(ex.: GRAFO_LLM_PROVIDER=openai). LLM desativado por segurança.",
        model_name,
    )
    return "disabled"


class LLMAdapter:
    """Adapter for LLM calls with support for Model Tiering.

    Allows changing the model without altering the Summarizer logic.
    Accepts a custom call_fn for testing and alternative providers.

    Args:
        model_name: Model name (e.g. 'gemini-2.0-flash', 'gpt-4o-mini', 'none').
        api_key: Provider API key.
        base_url: Custom OpenAI-compatible base URL.
        call_fn: Custom call function.
                 Signature: (prompt: str, max_tokens: int) -> str
        provider: Explicit provider override (GRAFO_LLM_PROVIDER).
    """

    def __init__(
        self,
        model_name: str = "gemini-2.0-flash",
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        call_fn: Optional[Callable[[str, int], str]] = None,
        provider: Optional[str] = None,
    ) -> None:
        self._model_name = model_name
        self._api_key = api_key
        effective_base_url = base_url if base_url is not None else (os.environ.get("GRAFO_LLM_BASE_URL") or None)
        if effective_base_url is not None:
            effective_base_url = effective_base_url.strip() or None
        self._base_url = effective_base_url
        self._call_fn = call_fn

        if call_fn is not None:
            self._provider = "custom"
            self._is_enabled = True
        else:
            self._provider = resolve_llm_provider(
                model_name=self._model_name,
                api_key=self._api_key,
                base_url=self._base_url,
                explicit=provider,
            )
            if self._provider == "disabled":
                self._is_enabled = False
            elif self._provider in _PROVIDER_KEY_ENV_VARS:
                effective_key = _resolve_effective_api_key(self._provider, self._api_key)
                if not effective_key:
                    self._is_enabled = False
                    logger.info(
                        "Zero-cost mode: no LLM API key configured for provider '%s'; "
                        "LLM summarization disabled.",
                        self._provider,
                    )
                else:
                    self._api_key = effective_key
                    self._is_enabled = True
            else:
                self._is_enabled = True

        logger.info(
            "LLMAdapter inicializado: model=%s, provider=%s, enabled=%s, custom_fn=%s",
            model_name, self._provider, self._is_enabled, call_fn is not None,
        )

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def provider(self) -> str:
        return self._provider

    @property
    def is_enabled(self) -> bool:
        return self._is_enabled

    def generate(self, prompt: str, max_tokens: int = 300) -> str:
        """Sends prompt to the resolved LLM provider and returns the response.

        Dispatches strictly to the resolved provider without cross-provider fallback.

        Raises:
            RuntimeError: If LLM is disabled or the resolved backend fails.
        """
        if self._call_fn is not None:
            return self._call_fn(prompt, max_tokens)

        if not self._is_enabled:
            raise RuntimeError(
                f"LLM is disabled (provider={self._provider}, model={self._model_name!r})."
            )

        if self._provider == "gemini":
            try:
                from google import genai
                client = genai.Client(api_key=self._api_key) if self._api_key else genai.Client()
                response = client.models.generate_content(
                    model=self._model_name,
                    contents=prompt,
                )
                return response.text or ""
            except ImportError:
                try:
                    import warnings
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        import google.generativeai as legacy_genai
                    if self._api_key:
                        legacy_genai.configure(api_key=self._api_key)
                    model = legacy_genai.GenerativeModel(self._model_name)
                    response = model.generate_content(
                        prompt,
                        generation_config=legacy_genai.GenerationConfig(max_output_tokens=max_tokens),
                    )
                    return response.text or ""
                except ImportError as exc:
                    raise RuntimeError(
                        "Google Gemini SDK ('google-genai' or 'google-generativeai') is not installed."
                    ) from exc
                except Exception as e:
                    logger.error("Failed to call legacy Gemini (%s): %s", self._model_name, e)
                    raise RuntimeError(f"LLM call failed: {e}") from e
            except Exception as e:
                logger.error("Failed to call Google GenAI (%s): %s", self._model_name, e)
                raise RuntimeError(f"LLM call failed: {e}") from e

        if self._provider in ("openai", "openai_compatible", "openrouter"):
            try:
                import openai
            except ImportError as exc:
                raise RuntimeError(
                    f"OpenAI SDK is not installed for provider '{self._provider}'."
                ) from exc

            try:
                target_base_url = self._base_url
                if not target_base_url and self._provider == "openrouter":
                    target_base_url = "https://openrouter.ai/api/v1"

                if target_base_url:
                    client_ctx = openai.OpenAI(
                        api_key=self._api_key,
                        base_url=target_base_url,
                    )
                else:
                    client_ctx = openai.OpenAI(api_key=self._api_key)

                with client_ctx as client:
                    response = client.chat.completions.create(
                        model=self._model_name,
                        messages=[{"role": "user", "content": prompt}],
                        max_tokens=max_tokens,
                    )
                    return response.choices[0].message.content or ""
            except Exception as e:
                logger.error("Failed to call OpenAI/Compatible Provider (%s): %s", self._model_name, e)
                raise RuntimeError(f"LLM call failed: {e}") from e

        raise RuntimeError(f"Unsupported LLM provider: {self._provider!r}")

    async def generate_async(self, prompt: str, max_tokens: int = 300) -> str:
        """Asynchronous version of generate() for high throughput.

        Dispatches strictly to the resolved provider without cross-provider fallback,
        and always closes AsyncOpenAI clients via 'async with'.
        """
        import asyncio

        if self._call_fn is not None:
            return await asyncio.to_thread(self._call_fn, prompt, max_tokens)

        if not self._is_enabled:
            raise RuntimeError(
                f"Async LLM is disabled (provider={self._provider}, model={self._model_name!r})."
            )

        if self._provider == "gemini":
            return await asyncio.to_thread(self.generate, prompt, max_tokens)

        if self._provider in ("openai", "openai_compatible", "openrouter"):
            try:
                import openai
            except ImportError as exc:
                raise RuntimeError(
                    f"OpenAI SDK is not installed for provider '{self._provider}'."
                ) from exc

            try:
                target_base_url = self._base_url
                if not target_base_url and self._provider == "openrouter":
                    target_base_url = "https://openrouter.ai/api/v1"

                if target_base_url:
                    client_ctx = openai.AsyncOpenAI(
                        api_key=self._api_key,
                        base_url=target_base_url,
                    )
                else:
                    client_ctx = openai.AsyncOpenAI(api_key=self._api_key)

                async with client_ctx as client:
                    response = await client.chat.completions.create(
                        model=self._model_name,
                        messages=[{"role": "user", "content": prompt}],
                        max_tokens=max_tokens,
                    )
                    return response.choices[0].message.content or ""
            except Exception as e:
                logger.error("Async: Failed to call OpenAI/Provider (%s): %s", self._model_name, e)
                raise RuntimeError(f"Async LLM call failed: {e}") from e

        raise RuntimeError(f"Unsupported async LLM provider: {self._provider!r}")



# ---------------------------------------------------------------------------
# ZoomSummarizer — Zoom Gear Engine
# ---------------------------------------------------------------------------

class ZoomSummarizer:
    """Zoom Gear Engine — generates recursive summaries L0 → L1 → L2.

    Heuristic Fallback:
        If LLM returns invalid JSON, attempts regex + up to 3 retries.
        If all fails, generates Dumb Summary (truncated plain text).

    Relevance Pruning (Selective Amnesia):
        In L2, nodes with relevance_score < L2_RELEVANCE_THRESHOLD are
        discarded from synthesis to keep the Compass concise.
    """

    MAX_L0_TOKENS: int = DEFAULT_CONFIG.max_l0_tokens
    MAX_L1_TOKENS: int = DEFAULT_CONFIG.max_l1_tokens
    MAX_L2_TOKENS: int = DEFAULT_CONFIG.max_l2_tokens
    L2_RELEVANCE_THRESHOLD: float = DEFAULT_CONFIG.l2_relevance_threshold

    def __init__(
        self,
        llm_adapter: LLMAdapter,
        sqlite_store: Optional[SqliteStore] = None,
        config: Optional[ConciergeConfig] = None,
    ) -> None:
        self._llm = llm_adapter
        self._store = sqlite_store
        self._config = config or DEFAULT_CONFIG
        self._max_l0_tokens = self._config.max_l0_tokens
        self._max_l1_tokens = self._config.max_l1_tokens
        self._max_l2_tokens = self._config.max_l2_tokens
        self._l2_relevance_threshold = self._config.l2_relevance_threshold
        if config is not None:
            self.MAX_L0_TOKENS = config.max_l0_tokens
            self.MAX_L1_TOKENS = config.max_l1_tokens
            self.MAX_L2_TOKENS = config.max_l2_tokens
            self.L2_RELEVANCE_THRESHOLD = config.l2_relevance_threshold

    @property
    def is_enabled(self) -> bool:
        return bool(getattr(self._llm, "is_enabled", True))

    # ===================================================================
    # L0 — Summary of individual chunk
    # ===================================================================

    def summarize_l0(self, chunk: ParsedChunk) -> SummaryResult:
        """Generates L0 summary for an individual chunk/file."""
        prompt = _L0_PROMPT_TEMPLATE.format(
            source_file=chunk.source_file,
            chunk_type=chunk.chunk_type.value,
            symbol_name=chunk.symbol_name,
            armored_content=chunk.armored_content,
        )

        # Retry loop with Heuristic Fallback
        for attempt in range(1, MAX_RETRY_LOOPS + 1):
            try:
                raw_response = self._llm.generate(prompt, max_tokens=self._max_l0_tokens)
                parsed = self._extract_json_with_fallback(raw_response)

                if parsed and "summary" in parsed:
                    summary_text = parsed["summary"]
                    tags = parsed.get("tags", [])
                    if isinstance(tags, list):
                        tags = [str(t).lower() for t in tags]
                    else:
                        tags = []

                    return SummaryResult(
                        level=ZoomLevel.L0,
                        summary=summary_text,
                        source_label=chunk.source_file,
                        source_chunks=1,
                        tokens_used=self._estimate_tokens(summary_text),
                        model_used=self._llm.model_name,
                        is_dumb_summary=False,
                        detected_tags=sorted(set(chunk.detected_tags + tags)),
                        relevance_score=1.0,
                    )

                logger.warning(
                    "L0 attempt %d/%d: invalid JSON for %s",
                    attempt, MAX_RETRY_LOOPS, chunk.source_file,
                )

            except Exception as e:
                logger.warning(
                    "L0 attempt %d/%d failed for %s: %s",
                    attempt, MAX_RETRY_LOOPS, chunk.source_file, e,
                )

        # Dumb Summary — last resort
        logger.error("L0: all attempts failed for %s — generating Dumb Summary.", chunk.source_file)
        dumb = self._generate_dumb_summary(chunk.content, self._max_l0_tokens)
        return SummaryResult(
            level=ZoomLevel.L0,
            summary=dumb,
            source_label=chunk.source_file,
            source_chunks=1,
            tokens_used=self._estimate_tokens(dumb),
            model_used="dumb_fallback",
            is_dumb_summary=True,
            detected_tags=chunk.detected_tags,
            relevance_score=0.5,
        )

    def summarize_l0_batch(self, chunks: list[ParsedChunk]) -> list[SummaryResult]:
        """Generates L0 summaries for multiple chunks with Semantic Fallback."""
        results: list[SummaryResult] = []
        for i, chunk in enumerate(chunks):
            try:
                result = self.summarize_l0(chunk)
                results.append(result)
                logger.debug("L0 [%d/%d] OK: %s", i + 1, len(chunks), chunk.source_file)
            except Exception as e:
                logger.error("L0 batch fallback — skip chunk %s: %s", chunk.source_file, e)
                # Generates Dumb Summary to not lose the chunk
                dumb = self._generate_dumb_summary(chunk.content, self._max_l0_tokens)
                results.append(SummaryResult(
                    level=ZoomLevel.L0,
                    summary=dumb,
                    source_label=chunk.source_file,
                    source_chunks=1,
                    tokens_used=self._estimate_tokens(dumb),
                    model_used="dumb_fallback",
                    is_dumb_summary=True,
                    detected_tags=chunk.detected_tags,
                    relevance_score=0.5,
                ))
        return results

    async def summarize_l0_async(self, chunk: ParsedChunk) -> SummaryResult:
        """Asynchronous version of summarize_l0 for use with asyncio.gather."""
        prompt = _L0_PROMPT_TEMPLATE.format(
            source_file=chunk.source_file,
            chunk_type=chunk.chunk_type.value,
            symbol_name=chunk.symbol_name,
            armored_content=chunk.armored_content,
        )

        for attempt in range(1, MAX_RETRY_LOOPS + 1):
            try:
                raw_response = await self._llm.generate_async(prompt, max_tokens=self._max_l0_tokens)
                parsed = self._extract_json_with_fallback(raw_response)

                if parsed and "summary" in parsed:
                    summary_text = parsed["summary"]
                    tags = parsed.get("tags", [])
                    if isinstance(tags, list):
                        tags = [str(t).lower() for t in tags]
                    else:
                        tags = []

                    return SummaryResult(
                        level=ZoomLevel.L0,
                        summary=summary_text,
                        source_label=chunk.source_file,
                        source_chunks=1,
                        tokens_used=self._estimate_tokens(summary_text),
                        model_used=self._llm.model_name,
                        is_dumb_summary=False,
                        detected_tags=sorted(set(chunk.detected_tags + tags)),
                        relevance_score=1.0,
                    )

                logger.warning(
                    "L0 async attempt %d/%d: invalid JSON for %s",
                    attempt, MAX_RETRY_LOOPS, chunk.source_file,
                )

            except Exception as e:
                logger.warning(
                    "L0 async attempt %d/%d failed for %s: %s",
                    attempt, MAX_RETRY_LOOPS, chunk.source_file, e,
                )

        # Dumb Summary — last resort
        logger.error("L0 async: all attempts failed for %s — generating Dumb Summary.", chunk.source_file)
        dumb = self._generate_dumb_summary(chunk.content, self._max_l0_tokens)
        return SummaryResult(
            level=ZoomLevel.L0,
            summary=dumb,
            source_label=chunk.source_file,
            source_chunks=1,
            tokens_used=self._estimate_tokens(dumb),
            model_used="dumb_fallback",
            is_dumb_summary=True,
            detected_tags=chunk.detected_tags,
            relevance_score=0.5,
        )

    # ===================================================================
    # L0 Grouped — Grouping of small chunks in a single prompt
    # ===================================================================

    _L0_GROUPED_PROMPT = """You are a code analysis assistant. Summarize each of the following code chunks individually.
Return ONLY a valid JSON array of objects. Each object must have:
- "index": The chunk index number (integer, starting from the values given).
- "summary": A concise description of what this code does (max 2 sentences).
- "tags": A list of detected technologies, frameworks, or key concepts.

Chunks:
{chunks_block}

Respond with ONLY the JSON array, no markdown fences, no extra text."""

    def summarize_l0_grouped(
        self,
        chunks: list[ParsedChunk],
        indices: list[int],
    ) -> list[tuple[int, SummaryResult]]:
        """Summarizes multiple small chunks in a single LLM call.

        Optimization for getter/setter functions and chunks < 50 tokens,
        reducing the total number of HTTP calls to the provider.

        Args:
            chunks: List of small ParsedChunks to group.
            indices: Original indices of each chunk in the global list.

        Returns:
            List of tuples (original_index, SummaryResult).
        """
        chunks_block = ""
        for idx, chunk in zip(indices, chunks):
            chunks_block += (
                f"\n--- Chunk index={idx} file={chunk.source_file} "
                f"type={chunk.chunk_type.value} symbol={chunk.symbol_name} ---\n"
                f"{chunk.armored_content}\n"
            )

        prompt = self._L0_GROUPED_PROMPT.format(chunks_block=chunks_block)

        # Estimates response tokens: ~200 tokens per chunk in the group
        estimated_response_tokens = min(len(chunks) * 200, 4000)

        for attempt in range(1, MAX_RETRY_LOOPS + 1):
            try:
                raw_response = self._llm.generate(prompt, max_tokens=estimated_response_tokens)

                # Tries to parse as JSON array
                parsed_array = None
                try:
                    parsed_array = json.loads(raw_response)
                except json.JSONDecodeError:
                    # Tries to extract array from within markdown fences
                    import re
                    array_match = re.search(r'\[.*\]', raw_response, re.DOTALL)
                    if array_match:
                        try:
                            parsed_array = json.loads(array_match.group())
                        except json.JSONDecodeError:
                            pass

                if isinstance(parsed_array, list) and len(parsed_array) > 0:
                    results: list[tuple[int, SummaryResult]] = []
                    for item in parsed_array:
                        if not isinstance(item, dict) or "summary" not in item:
                            continue
                        item_idx = item.get("index", -1)
                        if item_idx not in indices:
                            continue

                        chunk_pos = indices.index(item_idx)
                        chunk = chunks[chunk_pos]
                        tags = item.get("tags", [])
                        if isinstance(tags, list):
                            tags = [str(t).lower() for t in tags]
                        else:
                            tags = []

                        results.append((item_idx, SummaryResult(
                            level=ZoomLevel.L0,
                            summary=item["summary"],
                            source_label=chunk.source_file,
                            source_chunks=1,
                            tokens_used=self._estimate_tokens(item["summary"]),
                            model_used=self._llm.model_name,
                            is_dumb_summary=False,
                            detected_tags=sorted(set(chunk.detected_tags + tags)),
                            relevance_score=1.0,
                        )))

                    if results:
                        logger.info("L0 grouped: %d/%d summaries extracted successfully.", len(results), len(chunks))
                        return results

                logger.warning(
                    "L0 grouped attempt %d/%d: invalid response (%d chunks).",
                    attempt, MAX_RETRY_LOOPS, len(chunks),
                )

            except Exception as e:
                logger.warning(
                    "L0 grouped attempt %d/%d failed: %s",
                    attempt, MAX_RETRY_LOOPS, e,
                )

        # Fallback: returns empty list, caller will perform individual summaries
        logger.error("L0 grouped: all attempts failed for %d chunks.", len(chunks))
        return []

    # ===================================================================
    # L1 — Summary of cluster (folder/module)
    # ===================================================================

    def summarize_l1(
        self,
        l0_summaries: list[SummaryResult],
        cluster_label: str,
    ) -> SummaryResult:
        """Generates L1 summary from grouped L0 summaries."""
        # Assemble block of summaries for the prompt
        summaries_block = "\n".join(
            f"- [{s.source_label}]: {s.summary}" for s in l0_summaries
        )

        # Consolidate tags
        all_tags: set[str] = set()
        for s in l0_summaries:
            all_tags.update(s.detected_tags)

        prompt = _L1_PROMPT_TEMPLATE.format(
            cluster_label=cluster_label,
            summaries_block=summaries_block,
        )

        for attempt in range(1, MAX_RETRY_LOOPS + 1):
            try:
                raw_response = self._llm.generate(prompt, max_tokens=self._max_l1_tokens)
                parsed = self._extract_json_with_fallback(raw_response)

                if parsed and "summary" in parsed:
                    summary_text = parsed["summary"]
                    tags = parsed.get("tags", [])
                    if isinstance(tags, list):
                        all_tags.update(str(t).lower() for t in tags)

                    return SummaryResult(
                        level=ZoomLevel.L1,
                        summary=summary_text,
                        source_label=cluster_label,
                        source_chunks=len(l0_summaries),
                        tokens_used=self._estimate_tokens(summary_text),
                        model_used=self._llm.model_name,
                        is_dumb_summary=False,
                        detected_tags=sorted(all_tags),
                        relevance_score=self._calculate_relevance_from_parts(l0_summaries),
                    )

                logger.warning(
                    "L1 attempt %d/%d: invalid JSON for cluster %s",
                    attempt, MAX_RETRY_LOOPS, cluster_label,
                )

            except Exception as e:
                logger.warning(
                    "L1 attempt %d/%d failed for cluster %s: %s",
                    attempt, MAX_RETRY_LOOPS, cluster_label, e,
                )

        # Dumb Summary L1
        logger.error("L1: all attempts failed for %s — Dumb Summary.", cluster_label)
        dumb = self._generate_dumb_summary(summaries_block, self._max_l1_tokens)
        return SummaryResult(
            level=ZoomLevel.L1,
            summary=dumb,
            source_label=cluster_label,
            source_chunks=len(l0_summaries),
            tokens_used=self._estimate_tokens(dumb),
            model_used="dumb_fallback",
            is_dumb_summary=True,
            detected_tags=sorted(all_tags),
            relevance_score=self._calculate_relevance_from_parts(l0_summaries),
        )

    def build_l1_clusters(
        self,
        l0_summaries: list[SummaryResult],
    ) -> dict[str, list[SummaryResult]]:
        """Groups L0 summaries by parent directory (natural cluster)."""
        clusters: dict[str, list[SummaryResult]] = {}

        for s in l0_summaries:
            # Strip ::symbol_name before splitting parent directory so slashes in
            # symbol names or Markdown headings (e.g. docs/guide.md::CI/CD) stay intact.
            file_path = s.source_label.split("::", 1)[0].replace("\\", "/")
            if "/" in file_path:
                parent = file_path.rsplit("/", 1)[0]
            else:
                parent = "<root>"

            if parent not in clusters:
                clusters[parent] = []
            clusters[parent].append(s)

        logger.debug("L1 clusters built: %d clusters from %d L0s.", len(clusters), len(l0_summaries))
        return clusters

    # ===================================================================
    # L2 — Context Compass (global summary)
    # ===================================================================

    def summarize_l2(
        self,
        l1_summaries: list[SummaryResult],
        project_name: str,
        project_uuid: Optional[str] = None,
    ) -> SummaryResult:
        """Generates Context Compass (L2) from L1 summaries.

        Applies Relevance Pruning (Selective Amnesia) before synthesis.
        """
        target_project_id = project_uuid or project_name
        # Pruning — remove trivial modules
        pruned = self._prune_low_relevance(l1_summaries)
        pruned_count = len(l1_summaries) - len(pruned)
        if pruned_count > 0:
            logger.info(
                "Selective Amnesia: %d/%d modules pruned (threshold=%.2f).",
                pruned_count, len(l1_summaries), self._l2_relevance_threshold,
            )

        # Assemble block of summaries
        summaries_block = "\n".join(
            f"- [{s.source_label}] (relevance={s.relevance_score:.2f}): {s.summary}"
            for s in pruned
        )

        all_tags: set[str] = set()
        for s in pruned:
            all_tags.update(s.detected_tags)

        prompt = _L2_PROMPT_TEMPLATE.format(
            project_name=project_name,
            summaries_block=summaries_block,
        )

        for attempt in range(1, MAX_RETRY_LOOPS + 1):
            try:
                raw_response = self._llm.generate(prompt, max_tokens=self._max_l2_tokens)
                parsed = self._extract_json_with_fallback(raw_response)

                if parsed and "summary" in parsed:
                    summary_text = parsed["summary"]
                    tags = parsed.get("tags", [])
                    if isinstance(tags, list):
                        all_tags.update(str(t).lower() for t in tags)

                    result = SummaryResult(
                        level=ZoomLevel.L2,
                        summary=summary_text,
                        source_label=project_name,
                        source_chunks=len(pruned),
                        tokens_used=self._estimate_tokens(summary_text),
                        model_used=self._llm.model_name,
                        is_dumb_summary=False,
                        detected_tags=sorted(all_tags),
                        relevance_score=1.0,
                    )

                    # Persists Compass in SqliteStore (if available)
                    if self._store is not None:
                        self._persist_l2(target_project_id, result)

                    return result

                logger.warning(
                    "L2 attempt %d/%d: invalid JSON for project %s",
                    attempt, MAX_RETRY_LOOPS, project_name,
                )

            except Exception as e:
                logger.warning(
                    "L2 attempt %d/%d failed for project %s: %s",
                    attempt, MAX_RETRY_LOOPS, project_name, e,
                )

        # Dumb Summary L2
        logger.error("L2: all attempts failed for %s — Dumb Summary.", project_name)
        dumb = self._generate_dumb_summary(summaries_block, self._max_l2_tokens)
        result = SummaryResult(
            level=ZoomLevel.L2,
            summary=dumb,
            source_label=project_name,
            source_chunks=len(pruned),
            tokens_used=self._estimate_tokens(dumb),
            model_used="dumb_fallback",
            is_dumb_summary=True,
            detected_tags=sorted(all_tags),
            relevance_score=1.0,
        )
        if self._store is not None:
            self._persist_l2(target_project_id, result)
        return result

    def _persist_l2(self, project_uuid: str, result: SummaryResult) -> None:
        """Writes the L2 Compass in the summary field of the project in SqliteStore."""
        try:
            resolved_uuid = project_uuid
            if hasattr(self._store, "get_project"):
                project = self._store.get_project(project_uuid)
                if isinstance(project, dict) and project.get("uuid"):
                    resolved_uuid = project["uuid"]
            self._store.update_project(resolved_uuid, summary=result.summary)
            logger.info("L2 Compass persisted for project %s.", resolved_uuid)
        except Exception as e:
            logger.error("Failed to persist L2 Compass for %s: %s", project_uuid, e)

    # ===================================================================
    # HEURISTIC FALLBACK & RETRY LOOP
    # ===================================================================

    def _extract_json_with_fallback(self, raw_response: str) -> Optional[dict]:
        """Attempts to extract JSON from LLM response with progressive fallback."""
        if not raw_response or not raw_response.strip():
            return None

        text = raw_response.strip()

        # Removes markdown fences if present (```json ... ```)
        if text.startswith("```"):
            lines = text.splitlines()
            # Removes first and last line if they are fences
            if lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            text = "\n".join(lines).strip()

        # Attempt 1: direct json.loads
        try:
            return json.loads(text)
        except (json.JSONDecodeError, ValueError):
            pass

        # Attempt 2: regex to extract embedded JSON
        matches = _JSON_BLOCK_RE.findall(text)
        for match in matches:
            try:
                return json.loads(match)
            except (json.JSONDecodeError, ValueError):
                continue

        # Attempt 3: simple search for outermost { ... }
        first_brace = text.find("{")
        last_brace = text.rfind("}")
        if first_brace != -1 and last_brace > first_brace:
            candidate = text[first_brace:last_brace + 1]
            try:
                return json.loads(candidate)
            except (json.JSONDecodeError, ValueError):
                pass

        logger.debug("JSON extraction failed for response: %.100s...", text)
        return None

    def _generate_dumb_summary(self, content: str, max_tokens: int) -> str:
        """Generates a Dumb Summary (truncated plain text) as a last resort."""
        max_chars = max_tokens * 4
        # Remove excess empty lines
        lines = [line for line in content.splitlines() if line.strip()]
        clean = "\n".join(lines)

        if len(clean) <= max_chars:
            return f"[DUMB] {clean}"

        truncated = clean[:max_chars].rsplit(" ", 1)[0]
        return f"[DUMB] {truncated}..."

    # ===================================================================
    # RELEVANCE PRUNING (Selective Amnesia)
    # ===================================================================

    def _calculate_relevance(self, summary: SummaryResult) -> float:
        """Calculates relevance score for L2 pruning.

        Factors (normalized weights to [0.0, 1.0]):
            - source_chunks: More chunks = larger module = more relevant (40%).
            - high_priority_tags: Core frameworks/APIs tags (40%).
            - is_dumb_summary: Penalizes dumb summaries (20%).
        """
        score = 0.0

        # Factor 1: Module size (normalized via log-ish mapping)
        chunk_score = min(1.0, summary.source_chunks / 10.0)
        score += chunk_score * 0.4

        # Factor 2: Presence of high priority tags
        if summary.detected_tags:
            high_count = sum(1 for t in summary.detected_tags if t in HIGH_PRIORITY_TAGS)
            tag_score = min(1.0, high_count / 3.0)
            score += tag_score * 0.4
        else:
            score += 0.0

        # Factor 3: Penalty for Dumb Summary
        if summary.is_dumb_summary:
            score += 0.0  # total penalty
        else:
            score += 0.2

        return round(min(1.0, max(0.0, score)), 3)

    def _calculate_relevance_from_parts(self, l0_summaries: list[SummaryResult]) -> float:
        """Calculates relevance of a cluster from its L0s."""
        if not l0_summaries:
            return 0.0

        # Creates a temporary SummaryResult for the calculation
        all_tags: set[str] = set()
        has_dumb = False
        for s in l0_summaries:
            all_tags.update(s.detected_tags)
            if s.is_dumb_summary:
                has_dumb = True

        temp = SummaryResult(
            level=ZoomLevel.L1,
            summary="",
            source_label="",
            source_chunks=len(l0_summaries),
            detected_tags=sorted(all_tags),
            is_dumb_summary=has_dumb,
        )
        return self._calculate_relevance(temp)

    def _prune_low_relevance(
        self,
        summaries: list[SummaryResult],
        threshold: Optional[float] = None,
    ) -> list[SummaryResult]:
        """Removes L1 summaries with relevance below the threshold."""
        if threshold is None:
            threshold = self._l2_relevance_threshold
        result: list[SummaryResult] = []

        for s in summaries:
            # Calculates relevance if not yet calculated
            if s.relevance_score == 1.0:
                s.relevance_score = self._calculate_relevance(s)

            if s.relevance_score >= threshold:
                result.append(s)
            else:
                logger.debug(
                    "Selective Amnesia: pruned '%s' (score=%.3f < threshold=%.2f)",
                    s.source_label, s.relevance_score, threshold,
                )

        # Safety: never prunes all — keeps at least the top-1
        if not result and summaries:
            best = max(summaries, key=lambda s: s.relevance_score)
            result.append(best)
            logger.warning("Selective Amnesia: kept at least '%s' (score=%.3f).", best.source_label, best.relevance_score)

        return result

    # ===================================================================
    # UTILITIES
    # ===================================================================

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        """Estimates tokens: ~4 characters per token."""
        return max(1, len(text) // 4)
