"""
core/project_index.py - Grafo Concierge v3.8.0 (Absolute Solidity)

Knowledge GPS — Wing and Scope Management with Domain Neutrality.

Responsibilities:
    1. Wing management: API to set/get Primary Wing and
       add/remove Reference Wings.
    2. List by Wing: Searches for projects in the same wing for
       find_similar_projects().
    3. Strict Scoping: Resolves UUID scopes for strict isolation
       and cross-domain reference wings.

Integration:
    - Reads and writes to the `projects` table via SqliteStore.
    - Reads and writes to the `reference_wings` table via SqliteStore.
"""

from __future__ import annotations

import logging
from typing import Optional

from storage.store import SqliteStore
from core.config import ConciergeConfig, DEFAULT_CONFIG

logger = logging.getLogger("grafo-concierge.project-index")


class ProjectIndex:
    """Knowledge GPS — manages project wings, scoping, and discovery.

    Args:
        sqlite_store: SqliteStore instance for persistence.
        config: System configurations (default: DEFAULT_CONFIG).
    """

    def __init__(
        self,
        sqlite_store: SqliteStore,
        config: ConciergeConfig = DEFAULT_CONFIG,
    ) -> None:
        self._store = sqlite_store
        self._config = config

    # ===================================================================
    # PRIMARY WING — Management
    # ===================================================================

    def get_primary_wing(self, project_uuid: str) -> str:
        """Returns the Primary Wing of a project.

        Args:
            project_uuid: Project UUID.

        Returns:
            Name of the Primary Wing.

        Raises:
            ProjectNotFoundError: If the project does not exist.
        """
        project = self._store.get_project(project_uuid)
        return project.get("primary_wing", self._config.default_wing)

    def set_primary_wing(self, project_uuid: str, wing: str) -> None:
        """Sets the Primary Wing of a project (manual override).

        Args:
            project_uuid: Project UUID.
            wing: Wing name to assign.

        Raises:
            ProjectNotFoundError: If the project does not exist.
        """
        # Validate that the project exists
        self._store.get_project(project_uuid)
        self._store.update_project(project_uuid, primary_wing=wing)
        logger.info("Primary Wing definida: projeto=%s, wing='%s'", project_uuid, wing)

    # ===================================================================
    # REFERENCE WINGS — Management
    # ===================================================================

    def get_reference_wings(self, project_uuid: str) -> list[str]:
        """Lists the Reference Wings of a project.

        Args:
            project_uuid: Project UUID.

        Returns:
            List of referenced wing names.
        """
        return self._store.get_reference_wings(project_uuid)

    def add_reference_wing(self, project_uuid: str, wing: str) -> None:
        """Adds a Reference Wing to the project.

        Reference Wings allow cross-disciplinary searches,
        exposing only summaries (not raw data) of the referenced wing.

        Args:
            project_uuid: Project UUID.
            wing: Wing name to reference.
        """
        primary = self.get_primary_wing(project_uuid)
        if wing == primary:
            logger.warning(
                "Reference Wing '%s' is identical to Primary Wing — ignoring.", wing
            )
            return

        self._store.add_reference_wing(project_uuid, wing)
        logger.info("Reference Wing added: project=%s, wing='%s'", project_uuid, wing)

    def remove_reference_wing(self, project_uuid: str, wing: str) -> None:
        """Removes a Reference Wing from the project.

        Args:
            project_uuid: Project UUID.
            wing: Wing name to remove.
        """
        self._store.remove_reference_wing(project_uuid, wing)
        logger.info("Reference Wing removida: projeto=%s, wing='%s'", project_uuid, wing)

    # ===================================================================
    # STRICT SCOPING — UUID Resolution for search
    # ===================================================================

    @staticmethod
    def _normalize_privacy_level(project: dict) -> str:
        """Returns normalized privacy_level ('PUBLIC', 'INTERNAL', or 'RESTRICTED')."""
        raw = str(project.get("privacy_level") or "PUBLIC").strip().upper()
        if raw in ("PUBLIC", "INTERNAL", "RESTRICTED"):
            return raw
        return "RESTRICTED"

    @classmethod
    def _is_restricted(cls, project: dict) -> bool:
        """Returns True when a project's privacy_level is RESTRICTED."""
        return cls._normalize_privacy_level(project) == "RESTRICTED"

    @classmethod
    def _is_internal(cls, project: dict) -> bool:
        """Returns True when a project's privacy_level is INTERNAL."""
        return cls._normalize_privacy_level(project) == "INTERNAL"

    def resolve_scoped_uuids(
        self,
        project_uuid: str,
        include_references: bool = False,
        all_wings: bool = False,
        include_wing_peers: bool = False,
    ) -> list[str]:
        """Resolves the list of project_uuids for Strict Scoping.

        Privacy matrix:
            - PUBLIC: visible in direct search, same `primary_wing`, explicit
              `reference_wings`, and global `all_wings=True` searches.
            - INTERNAL: blocked from external `all_wings=True` global discovery;
              visible only in direct self search, same `primary_wing` as the anchor,
              or when explicitly linked via `reference_wings` (`include_references=True`).
            - RESTRICTED: strictly isolated — visible only when targeted directly
              as the anchor project. Never exposed to peers, references, or `all_wings=True`.

        Rules:
            1. Anchor project (`project_uuid`) is always included when provided
               and registered (regardless of `privacy_level`).
            2. Default (`all_wings=False`, `include_wing_peers=False`): strict
               per-project isolation — never leaks peers sharing `primary_wing`.
               - If `include_references=True`, includes PUBLIC/INTERNAL projects
                 whose `primary_wing` is in the anchor's explicit `reference_wings`.
               - If `include_wing_peers=True`, includes PUBLIC/INTERNAL peers
                 sharing the same `primary_wing`.
            3. `all_wings=True`: includes anchor + all PUBLIC projects across all
               wings + INTERNAL projects only when in the anchor's `primary_wing`
               or (when `include_references=True`) in the anchor's `reference_wings`.
               Unanchored (`project_uuid=""`) returns PUBLIC projects only.

        Args:
            project_uuid: Anchor project UUID (may be empty when `all_wings=True`).
            include_references: Include explicit Reference Wings.
            all_wings: Include PUBLIC projects across all wings (plus authorized INTERNAL).
            include_wing_peers: Opt-in to include non-RESTRICTED peers in the
                same `primary_wing` (used by `find_similar_projects`).

        Returns:
            List of project UUIDs in the scope of the search.
        """
        all_projects = self._store.list_projects()

        if all_wings:
            scoped: list[str] = []
            seen: set[str] = set()
            anchor_project: Optional[dict] = None
            if project_uuid:
                for p in all_projects:
                    if p["uuid"] == project_uuid:
                        anchor_project = p
                        scoped.append(project_uuid)
                        seen.add(project_uuid)
                        break

            allowed_internal_wings: set[str] = set()
            if anchor_project is not None:
                allowed_internal_wings.add(
                    anchor_project.get("primary_wing", self._config.default_wing)
                )
                if include_references:
                    allowed_internal_wings.update(self.get_reference_wings(project_uuid))

            for p in all_projects:
                uid = p["uuid"]
                if uid in seen:
                    continue
                privacy = self._normalize_privacy_level(p)
                if privacy == "RESTRICTED":
                    continue
                if (
                    privacy == "INTERNAL"
                    and p.get("primary_wing", self._config.default_wing) not in allowed_internal_wings
                ):
                    continue
                scoped.append(uid)
                seen.add(uid)
            logger.debug(
                "Strict Scoping (all_wings): projeto=%s, projetos_no_escopo=%d",
                project_uuid, len(scoped),
            )
            return scoped

        # Validate anchor exists and resolve its Primary Wing
        primary = self.get_primary_wing(project_uuid)
        scoped = [project_uuid]
        seen = {project_uuid}

        allowed_peer_wings: set[str] = set()
        if include_wing_peers:
            allowed_peer_wings.add(primary)
        if include_references:
            allowed_peer_wings.update(self.get_reference_wings(project_uuid))

        if allowed_peer_wings:
            for p in all_projects:
                uid = p["uuid"]
                if uid in seen or self._is_restricted(p):
                    continue
                if p.get("primary_wing", self._config.default_wing) in allowed_peer_wings:
                    scoped.append(uid)
                    seen.add(uid)

        logger.debug(
            "Strict Scoping: projeto=%s, peer_wings=%s, projetos_no_escopo=%d",
            project_uuid, allowed_peer_wings, len(scoped),
        )
        return scoped

    # ===================================================================
    # DISCOVERY — Similar Projects
    # ===================================================================

    def find_similar_projects(
        self,
        project_uuid: str,
        limit: int = 5,
        include_references: bool = False,
        all_wings: bool = False,
    ) -> list[dict]:
        """Searches projects of the same wing (or expanded wings).

        Similarity is based on the wing: projects of the same Primary Wing
        are considered similar by domain.

        Args:
            project_uuid: Anchor project UUID.
            limit: Maximum projects to return.
            include_references: Include Reference Wings.
            all_wings: Include all wings.

        Returns:
            List of dicts with project data (excluding itself).
        """
        scoped_uuids = self.resolve_scoped_uuids(
            project_uuid,
            include_references=include_references,
            all_wings=all_wings,
            include_wing_peers=True,
        )

        # Remove the anchor project from the list
        scoped_uuids = [u for u in scoped_uuids if u != project_uuid]

        # Retrieve complete data of projects in scope
        results: list[dict] = []
        for uuid in scoped_uuids[:limit]:
            try:
                project = self._store.get_project(uuid)
                results.append(project)
            except Exception:
                continue

        logger.info(
            "find_similar_projects: projeto=%s, encontrados=%d (limit=%d)",
            project_uuid, len(results), limit,
        )
        return results
