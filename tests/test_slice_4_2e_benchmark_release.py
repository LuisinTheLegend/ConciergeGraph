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
        "def compute_score(value: int) -> int:\n"
        '    """Compute scaled score deterministically."""\n'
        "    return value * 2\n\n"
        "class ScoreRunner:\n"
        '    """Execute scoring pipeline."""\n'
        "    def run(self, value: int) -> int:\n"
        "        return compute_score(value)\n",
        encoding="utf-8",
    )
    (repo_dir / "pkg" / "api.py").write_text(
        "from pkg.engine import compute_score\n\n"
        "def handle_request(item: int) -> int:\n"
        '    """Handle incoming scoring request."""\n'
        "    return compute_score(item)\n",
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
    assert payload["files_processed"] >= 1
    assert payload["nodes_created"] >= 1
    assert payload["edges_count"] >= 1
    assert isinstance(payload["parse_quality"], dict)
    assert 0 <= payload["ast_skeleton_tokens"] < 300
    assert payload["token_reduction_ratio"] >= 0
    assert payload["cold_mine_seconds"] >= 0
    assert payload["delta_mine_seconds"] >= 0
    assert payload["wakeup_seconds"] >= 0
    assert payload["search_seconds"] >= 0
    assert payload["raw_code_estimated_tokens"] >= 1
    assert "rss_mb" in payload
    assert not sentinel_db.exists()
    assert not sentinel_chroma.exists()


def test_t2_public_vocabulary_hygiene_and_v420_metadata() -> None:
    """Validates v4.2.0 metadata, changelog, and absence of legacy vocabulary."""
    with open(REPO_ROOT / "pyproject.toml", "rb") as f:
        pyproject = tomllib.load(f)

    project = pyproject["project"]
    assert project["version"] == "4.2.0"
    assert "palace" not in project["description"].lower()

    changelog_text = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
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
