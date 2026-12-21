"""
core/mcp_governor.py — SDD-SURVIVAL-21 (Hardened V4 Governance)

Progressive Tool Disclosure on FastMCP Server.

Acts as a dynamic cognitive firewall for AI agents, intercepting
and filtering disclosed and executed tools based on the active
operational state and configured privilege ceiling (max_state).

Protection Layers:
  1. filter_tools: Passive listing filter (Discovery/Context Window Optimization).
  2. validate_tool_execution: Active execution barrier that blocks direct command injection
     and raises SecurityException (PermissionError) upon scope violations.
"""

import logging
from typing import Any, Dict, List, Optional, Union

logger = logging.getLogger(__name__)


class SecurityException(PermissionError):
    """Exception raised when an agent attempts to bypass tool governance rules."""
    pass


class MCPToolGovernor:
    """
    FastMCP progressive tool disclosure and governance controller.
    """

    STATE_PRIVILEGE_RANK: Dict[str, int] = {
        "PLANNING": 0,
        "EXECUTION": 1,
        "MAINTENANCE": 2,
    }

    # Static tool classification catalog (31 live MCP tools: 18 READ_ONLY, 11 LOCAL_MUTATION, 2 DANGEROUS)
    _BASE_TOOL_CLASSIFICATION: Dict[str, str] = {
        # READ_ONLY (18)
        "get_full_topology": "READ_ONLY",
        "get_trajectories": "READ_ONLY",
        "find_similar": "READ_ONLY",
        "concierge_search": "READ_ONLY",
        "concierge_wakeup": "READ_ONLY",
        "concierge_resume": "READ_ONLY",
        "concierge_load": "READ_ONLY",
        "concierge_status": "READ_ONLY",
        "concierge_list_facts": "READ_ONLY",
        "concierge_get_memory": "READ_ONLY",
        "concierge_list_projects": "READ_ONLY",
        "search_symbols": "READ_ONLY",
        "get_implementations": "READ_ONLY",
        "get_callers": "READ_ONLY",
        "count_embeddings": "READ_ONLY",
        "concierge_get_call_chain": "READ_ONLY",
        "agent_get_checkpoint": "READ_ONLY",
        "agent_list_checkpoints": "READ_ONLY",

        # LOCAL_MUTATION (11)
        "concierge_set_state": "LOCAL_MUTATION",
        "agent_save_checkpoint": "LOCAL_MUTATION",
        "concierge_register": "LOCAL_MUTATION",
        "concierge_mine": "LOCAL_MUTATION",
        "concierge_commit": "LOCAL_MUTATION",
        "concierge_store_fact": "LOCAL_MUTATION",
        "concierge_set_memory": "LOCAL_MUTATION",
        "concierge_feedback": "LOCAL_MUTATION",
        "add_reference_wing": "LOCAL_MUTATION",
        "remove_reference_wing": "LOCAL_MUTATION",
        "update_project": "LOCAL_MUTATION",

        # DANGEROUS (2)
        "reset_collection": "DANGEROUS",
        "delete_project": "DANGEROUS",
    }

    _BRAIN_PROFILE_TOOLS: frozenset[str] = frozenset({
        # READ_ONLY (6)
        "concierge_wakeup",
        "concierge_search",
        "concierge_load",
        "concierge_list_projects",
        "concierge_list_facts",
        "concierge_get_memory",
        # LOCAL_MUTATION (6)
        "concierge_register",
        "concierge_commit",
        "concierge_store_fact",
        "concierge_set_memory",
        "concierge_feedback",
        "update_project",
    })

    _CODE_PROFILE_TOOLS: frozenset[str] = _BRAIN_PROFILE_TOOLS | frozenset({
        "concierge_mine",
        "search_symbols",
        "get_callers",
        "get_implementations",
        "concierge_get_call_chain",
        "concierge_status",
    })

    TOOL_PROFILES: Dict[str, frozenset[str]] = {
        "full": frozenset(_BASE_TOOL_CLASSIFICATION.keys()),
        "brain": _BRAIN_PROFILE_TOOLS,
        "code": _CODE_PROFILE_TOOLS,
    }

    def __init__(
        self,
        default_state: Optional[str] = None,
        max_state: Optional[str] = None,
        tool_profile: Optional[str] = None,
    ):
        import os

        # Strict Visibility Matrix Definition (3 operational states)
        self.TOOL_DISCLOSURE_MATRIX: Dict[str, Dict[str, List[str]]] = {
            "PLANNING": {
                "allowed_categories": ["READ_ONLY"],
                "allowed_tools": [],
            },
            "EXECUTION": {
                "allowed_categories": ["READ_ONLY", "LOCAL_MUTATION"],
                "allowed_tools": [],
            },
            "MAINTENANCE": {
                "allowed_categories": ["READ_ONLY", "LOCAL_MUTATION", "DANGEROUS"],
                "allowed_tools": [],
            },
        }

        if default_state is not None:
            resolved_default = default_state.strip().upper()
        else:
            resolved_default = os.environ.get("GRAFO_DEFAULT_STATE", "PLANNING").strip().upper()

        if resolved_default not in self.TOOL_DISCLOSURE_MATRIX:
            raise ValueError(
                f"Invalid GRAFO_DEFAULT_STATE/default_state '{resolved_default}'. "
                f"Expected one of {sorted(self.TOOL_DISCLOSURE_MATRIX)}."
            )
        self.default_state = resolved_default

        if max_state is not None:
            resolved_max = max_state.strip().upper()
        else:
            resolved_max = self.default_state

        if resolved_max not in self.TOOL_DISCLOSURE_MATRIX:
            raise ValueError(
                f"Invalid max_state '{resolved_max}'. "
                f"Expected one of {sorted(self.TOOL_DISCLOSURE_MATRIX)}."
            )

        if self.STATE_PRIVILEGE_RANK[resolved_max] < self.STATE_PRIVILEGE_RANK[self.default_state]:
            raise ValueError(
                f"Invalid privilege bounds: max_state '{resolved_max}' cannot be lower than "
                f"default_state '{self.default_state}'."
            )
        self.max_state = resolved_max

        if tool_profile is not None:
            resolved_profile = tool_profile.strip().lower() or "full"
        else:
            resolved_profile = os.environ.get("GRAFO_TOOL_PROFILE", "").strip().lower() or "full"

        if resolved_profile not in self.TOOL_PROFILES:
            raise ValueError(
                f"Invalid GRAFO_TOOL_PROFILE/tool_profile '{resolved_profile}'. "
                f"Expected one of {sorted(self.TOOL_PROFILES)}."
            )
        self.tool_profile: str = resolved_profile
        self._active_profile_tools: frozenset[str] = self.TOOL_PROFILES[resolved_profile]

        # Active session state dict: {session_id: current_fsm_state}
        self.sessions_state: Dict[str, str] = {}

        # Static tool classification catalog (31 live MCP tools: 18 READ_ONLY, 11 LOCAL_MUTATION, 2 DANGEROUS)
        self.TOOL_CLASSIFICATION: Dict[str, str] = dict(self._BASE_TOOL_CLASSIFICATION)

    def set_session_state(self, session_id: str, state_name: str) -> None:
        """Sets active operational state for a session within the max_state privilege ceiling."""
        upper_state = state_name.strip().upper()
        if upper_state not in self.TOOL_DISCLOSURE_MATRIX:
            logger.warning(
                "[MCP-GOVERNOR] Unknown state '%s' for session '%s'. Preserving current state.",
                state_name,
                session_id,
            )
            return

        if self.STATE_PRIVILEGE_RANK[upper_state] > self.STATE_PRIVILEGE_RANK[self.max_state]:
            raise SecurityException(
                f"Access denied: cannot elevate session '{session_id}' to state '{upper_state}' "
                f"above configured privilege ceiling '{self.max_state}'."
            )

        self.sessions_state[session_id] = upper_state

    def get_session_state(self, session_id: str) -> str:
        """Retrieves active state of a session (or returns default_state)."""
        return self.sessions_state.get(session_id, self.default_state)

    def filter_tools(
        self, session_id: str, tools_list: List[Union[Dict[str, Any], Any]]
    ) -> List[Union[Dict[str, Any], Any]]:
        """
        Passive Layer (Discovery): Filters tool catalog disclosed to agent
        based on active FSM state rules.

        Supports both dictionaries (e.g. `{'name': 'concierge_commit'}`) and Tool instances.
        """
        current_state = self.get_session_state(session_id)
        rules = self.TOOL_DISCLOSURE_MATRIX[current_state]

        filtered = []
        for tool in tools_list:
            if isinstance(tool, dict):
                tool_name = tool.get("name")
            else:
                tool_name = getattr(tool, "name", None)

            if not tool_name:
                continue

            if tool_name not in self._active_profile_tools:
                continue

            category = self.TOOL_CLASSIFICATION.get(tool_name, "DANGEROUS")

            if category in rules["allowed_categories"] or tool_name in rules["allowed_tools"]:
                filtered.append(tool)

        return filtered

    def validate_tool_execution(self, session_id: str, tool_name: str) -> bool:
        """
        Active Layer (Execution): Intercepts tool execution and raises SecurityException
        if a blocked tool is invoked.
        """
        current_state = self.get_session_state(session_id)
        rules = self.TOOL_DISCLOSURE_MATRIX[current_state]
        category = self.TOOL_CLASSIFICATION.get(tool_name, "DANGEROUS")

        if tool_name not in self._active_profile_tools:
            raise SecurityException(
                f"Access denied: tool '{tool_name}' (category '{category}') "
                f"is blocked by active tool profile '{self.tool_profile}' "
                f"(GRAFO_TOOL_PROFILE={self.tool_profile})."
            )

        if category in rules["allowed_categories"] or tool_name in rules["allowed_tools"]:
            return True

        msg = (
            f"Access denied: tool '{tool_name}' (category '{category}') "
            f"is blocked during state '{current_state}' for session '{session_id}'."
        )
        if current_state == "PLANNING" and category == "LOCAL_MUTATION":
            msg += (
                " To enable write/mutation tools, restart the MCP server "
                "with GRAFO_DEFAULT_STATE=EXECUTION."
            )
        elif category == "DANGEROUS":
            msg += (
                " To enable dangerous maintenance tools, restart the MCP server "
                "with GRAFO_DEFAULT_STATE=MAINTENANCE."
            )

        raise SecurityException(msg)


_shared_governor: Optional[MCPToolGovernor] = None


def get_shared_governor() -> MCPToolGovernor:
    """
    Retorna o singleton compartilhado de MCPToolGovernor por processo.
    Instanciação preguiçosa sem dependências externas.
    """
    global _shared_governor
    if _shared_governor is None:
        _shared_governor = MCPToolGovernor()
    return _shared_governor
