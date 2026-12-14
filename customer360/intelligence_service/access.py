from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AccessGrant:
    principal_id: str
    role: str
    permissions: frozenset[str]
    all_access: bool
    agent_names: tuple[str, ...] = ()
    team_names: tuple[str, ...] = ()
    customer_ids: tuple[str, ...] | None = None
    restrictions: tuple["AccessGrant", ...] = ()

    def require(self, permission: str) -> None:
        if permission not in self.permissions:
            raise PermissionError(f"Missing permission: {permission}")


READ_PERMISSIONS = frozenset(
    {"customers.read", "calls.read", "events.read", "analytics.query"}
)
MEMORY_PERMISSIONS = frozenset({"memory.read", "memory.write"})
ACCESS_MANAGE_PERMISSION = "access.manage"
VALID_ROLES = frozenset(
    {
        "agent",
        "team_leader",
        "sales_manager",
        "operations",
        "other",
        "qa",
        "manager",
        "stakeholder",
        "strategy_admin",
        "admin",
    }
)
ROLE_PRESETS = (
    {
        "role": "agent",
        "label": "Agent",
        "identity_input": "crm_username",
        "scope_input": "current_ownership",
    },
    {
        "role": "team_leader",
        "label": "TL",
        "identity_input": "crm_username",
        "scope_input": "teams",
    },
    {
        "role": "sales_manager",
        "label": "Sales Manager",
        "identity_input": "none",
        "scope_input": "teams_or_all",
    },
    {
        "role": "operations",
        "label": "Operations",
        "identity_input": "none",
        "scope_input": "teams_or_all",
    },
    {
        "role": "other",
        "label": "Other",
        "identity_input": "none",
        "scope_input": "teams_or_all",
    },
    {
        "role": "admin",
        "label": "Access Administrator",
        "identity_input": "none",
        "scope_input": "all",
    },
)


def default_permissions(role: str) -> frozenset[str]:
    if role in {
        "agent", "team_leader", "sales_manager", "operations", "other",
        "qa", "manager", "stakeholder",
    }:
        return frozenset({*READ_PERMISSIONS, *MEMORY_PERMISSIONS})
    if role == "strategy_admin":
        return frozenset(
            {*READ_PERMISSIONS, *MEMORY_PERMISSIONS, "strategies.manage"}
        )
    if role == "admin":
        return frozenset(
            {
                *READ_PERMISSIONS,
                *MEMORY_PERMISSIONS,
                ACCESS_MANAGE_PERMISSION,
                "strategies.manage",
            }
        )
    return frozenset()
