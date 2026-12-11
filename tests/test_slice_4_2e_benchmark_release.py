"""tests/test_slice_4_2e_benchmark_release.py — TDD suite for Slice 4.2-E.

Covers:
  T1: Reproducible benchmark in --mode lightweight --json over a temp mini-project
      with zero side effects on user GRAFO_DB_PATH / GRAFO_CHROMA_PATH.
  T2: Public vocabulary hygiene and v4.2.0 metadata/changelog checks.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib  # type: ignore


REPO_ROOT = Path(__file__).resolve().parent.parent


def test_t1_reproducible_benchmark_lightweight_json_isolated(tmp_path: Path) -> None:
    """Runs scripts/benchmark_v4_2.py --mode lightweight --json on a temp mini-project."""
    repo_dir = tmp_path / "mini_repo"
    (repo_dir / "pkg").mkdir(parents=True, exist_ok=True)
    (repo_dir / "pkg" / "engine.py").write_text(
        "from typing import Any\n\n"
        "def normalize_input(raw_value: float, factor: float = 1.0) -> float:\n"
        '    """Normalize raw input signal before scoring."""\n'
        "    clamped = max(0.0, float(raw_value))\n"
        "    scaled = clamped * factor\n"
        "    return round(scaled, 4)\n\n"
        "def compute_score(value: int, weight: float = 2.0) -> int:\n"
        '    """Compute scaled score deterministically."""\n'
        "    normalized = normalize_input(value, factor=weight)\n"
        "    return int(round(normalized))\n\n"
        "class ScoreRunner:\n"
        '    """Execute multi-step scoring pipeline with deterministic checks."""\n\n'
        "    def __init__(self, threshold: int = 10, scale: float = 2.0) -> None:\n"
        "        self.threshold = threshold\n"
        "        self.scale = scale\n\n"
        "    def validate_payload(self, payload: dict[str, Any]) -> bool:\n"
        '        """Validate scoring payload fields and numeric bounds."""\n'
        "        if not isinstance(payload, dict):\n"
        "            return False\n"
        '        val = payload.get("value")\n'
        "        return isinstance(val, (int, float)) and val >= 0\n\n"
        "    def run(self, value: int) -> dict[str, Any]:\n"
        '        """Compute score and attach threshold diagnostics."""\n'
        "        score = compute_score(value, weight=self.scale)\n"
        "        passed = score >= self.threshold\n"
        '        return {"score": score, "passed": passed, "threshold": self.threshold}\n\n'
        "    def run_batch(self, items: list[int]) -> list[dict[str, Any]]:\n"
        '        """Process a batch of integer inputs through ScoreRunner."""\n'
        "        results: list[dict[str, Any]] = []\n"
        "        for item in items:\n"
        "            if item < 0:\n"
        '                results.append({"score": 0, "passed": False, "threshold": self.threshold})\n'
        "                continue\n"
        "            results.append(self.run(item))\n"
        "        return results\n",
        encoding="utf-8",
    )
    (repo_dir / "pkg" / "api.py").write_text(
        "from typing import Any\n"
        "from pkg.engine import ScoreRunner, compute_score\n\n"
        "def parse_request_item(raw: dict[str, Any]) -> int:\n"
        '    """Extract and validate integer scoring item from request."""\n'
        '    candidate = raw.get("item", 0)\n'
        "    if not isinstance(candidate, int):\n"
        '        raise ValueError("item must be an integer")\n'
        "    return max(0, candidate)\n\n"
        "def handle_request(item: int) -> int:\n"
        '    """Handle incoming scoring request."""\n'
        "    return compute_score(item)\n\n"
        "def handle_detailed_request(raw: dict[str, Any], threshold: int = 10) -> dict[str, Any]:\n"
        '    """Execute full scoring request using ScoreRunner."""\n'
        "    item = parse_request_item(raw)\n"
        "    runner = ScoreRunner(threshold=threshold)\n"
        '    if not runner.validate_payload({"value": item}):\n'
        '        return {"ok": False, "score": 0}\n'
        "    outcome = runner.run(item)\n"
        '    return {"ok": True, **outcome}\n\n'
        "def handle_batch_request(items: list[int], threshold: int = 10) -> dict[str, Any]:\n"
        '    """Run batch scoring request and summarize pass rate."""\n'
        "    runner = ScoreRunner(threshold=threshold)\n"
        "    outcomes = runner.run_batch(items)\n"
        '    passed_count = sum(1 for row in outcomes if row.get("passed"))\n'
        '    return {"count": len(outcomes), "passed": passed_count, "results": outcomes}\n',
        encoding="utf-8",
    )

    sentinel_db = tmp_path / "user_sentinel.db"
    sentinel_chroma = tmp_path / "user_sentinel_chroma"
    env = os.environ.copy()
    env["GRAFO_DB_PATH"] = str(sentinel_db)
    env["GRAFO_CHROMA_PATH"] = str(sentinel_chroma)

    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "benchmark_v4_2.py"),
            "--path",
            str(repo_dir),
            "--mode",
            "lightweight",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)

    assert payload["mode"] == "lightweight"
    assert payload["files_processed"] == 2
    assert payload["nodes_created"] >= 1
    assert payload["edges_count"] >= 1
    assert isinstance(payload["parse_quality"], dict)
    assert payload["parse_quality"]["AST"] > 0
    assert payload["parse_quality"]["DEGRADED"] == 0
    assert 0 < payload["ast_skeleton_tokens"] < 300
    assert payload["token_reduction_ratio"] > 0
    assert payload["cold_mine_seconds"] >= 0
    assert payload["delta_mine_seconds"] >= 0
    assert payload["wakeup_seconds"] >= 0
    assert payload["search_seconds"] >= 0
    assert payload["raw_code_estimated_tokens"] >= 1
    assert "rss_mb" in payload
    assert not sentinel_db.exists()
    assert not sentinel_chroma.exists()


def test_t2_public_vocabulary_hygiene_and_v420_metadata() -> None:
    """Validates current package metadata, changelog, and absence of legacy vocabulary."""
    from core.version import get_version

    with open(REPO_ROOT / "pyproject.toml", "rb") as f:
        pyproject = tomllib.load(f)

    project = pyproject["project"]
    assert project["version"] == get_version()
    assert "palace" not in project["description"].lower()

    changelog_text = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"## [{project['version']}]" in changelog_text
    assert "## [4.2.0]" in changelog_text

    forbidden_pattern = re.compile(
        r"AAAK|Pal[aá]cio|Palace|<\s*35\s*MB|17\s+(?:tools|ferramentas|READ_ONLY)",
        re.IGNORECASE,
    )
    public_files = (
        REPO_ROOT / "README.md",
        REPO_ROOT / "README.pt-BR.md",
        REPO_ROOT / ".env.example",
        REPO_ROOT / "docs-grafo-concierge" / "README.md",
    )
    for path in public_files:
        text = path.read_text(encoding="utf-8")
        match = forbidden_pattern.search(text)
        assert match is None, f"Legacy term {match.group(0)!r} found in {path.name}"
