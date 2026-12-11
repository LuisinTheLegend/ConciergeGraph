"""core/version.py — Single source of truth for Grafo Concierge package version.

Priority order:
  1. Local ``pyproject.toml`` next to ``core/`` when running from a source clone
     (verified to belong to ``concierge-graph``).
  2. Installed distribution metadata via ``importlib.metadata.version("concierge-graph")``
     (used when installed from a wheel where ``pyproject.toml`` is not shipped).
  3. Safe development fallback ``"0.0.0-dev"``.

Python 3.10+ compatible: uses ``tomllib`` on 3.11+ and a strict ``[project]``
section regex parser on Python 3.10.
"""

from __future__ import annotations

import importlib.metadata
import re
from pathlib import Path
from typing import Optional

PACKAGE_NAME = "concierge-graph"
FALLBACK_VERSION = "0.0.0-dev"

_NAME_LINE_RE = re.compile(r'^name\s*=\s*["\']([^"\']+)["\'](?:\s*#.*)?$')
_VERSION_LINE_RE = re.compile(r'^version\s*=\s*["\']([^"\']+)["\'](?:\s*#.*)?$')


def _parse_pyproject_project_section_regex(content: str) -> tuple[Optional[str], Optional[str]]:
    """Extracts (name, version) strictly from the [project] section without tomllib."""
    in_project = False
    pkg_name: Optional[str] = None
    pkg_version: Optional[str] = None

    for raw_line in content.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            in_project = stripped == "[project]"
            continue
        if not in_project:
            continue

        if pkg_name is None:
            name_match = _NAME_LINE_RE.match(stripped)
            if name_match:
                pkg_name = name_match.group(1).strip()
                continue

        if pkg_version is None:
            ver_match = _VERSION_LINE_RE.match(stripped)
            if ver_match:
                pkg_version = ver_match.group(1).strip()

    return pkg_name, pkg_version


def _read_local_pyproject_version(
    pyproject_path: Path,
    *,
    use_tomllib: bool = True,
) -> Optional[str]:
    """Reads version from a local pyproject.toml if it declares concierge-graph."""
    if not pyproject_path.is_file():
        return None

    try:
        content = pyproject_path.read_text(encoding="utf-8")
    except Exception:
        return None

    if use_tomllib:
        try:
            import tomllib  # Python 3.11+

            data = tomllib.loads(content)
            project = data.get("project", {})
            if isinstance(project, dict) and project.get("name") == PACKAGE_NAME:
                ver = project.get("version")
                if isinstance(ver, str) and ver.strip():
                    return ver.strip()
            return None
        except ImportError:
            pass
        except Exception:
            return None

    pkg_name, pkg_version = _parse_pyproject_project_section_regex(content)
    if pkg_name == PACKAGE_NAME and pkg_version:
        return pkg_version
    return None


def get_version(pyproject_path: Optional[Path] = None) -> str:
    """Resolves package version with local source priority over installed metadata."""
    local_path = (
        pyproject_path
        if pyproject_path is not None
        else Path(__file__).resolve().parent.parent / "pyproject.toml"
    )
    local_ver = _read_local_pyproject_version(local_path)
    if local_ver:
        return local_ver

    try:
        meta_ver = importlib.metadata.version(PACKAGE_NAME)
        if isinstance(meta_ver, str) and meta_ver.strip():
            return meta_ver.strip()
    except Exception:
        pass

    return FALLBACK_VERSION
