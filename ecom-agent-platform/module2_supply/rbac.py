"""模块二 供应链计划 —— RBAC 权限控制（FR-036）。

角色固定三种：planner（计划员）/ buyer（采购员）/ viewer（查看者）。
- planner: run + resume + read
- buyer:   run + read（不能 resume 审批恢复）
- viewer:  read
越权抛 PermissionDenied。
"""
from __future__ import annotations

from enum import Enum


class Role(str, Enum):
    PLANNER = "planner"
    BUYER = "buyer"
    VIEWER = "viewer"


ROLE_LABELS = {"planner": "计划员 planner", "buyer": "采购员 buyer", "viewer": "查看者 viewer"}

_PERMISSIONS: dict[Role, set[str]] = {
    Role.PLANNER: {"run", "resume", "read"},
    Role.BUYER: {"run", "read"},
    Role.VIEWER: {"read"},
}


class PermissionDenied(Exception):
    """越权操作。"""


def require(role: str | Role, action: str) -> None:
    try:
        r = role if isinstance(role, Role) else Role(role)
    except ValueError as exc:
        raise PermissionDenied(f"未知角色: {role}") from exc
    if action not in _PERMISSIONS[r]:
        raise PermissionDenied(f"角色 {r.value} 无权执行 {action}")
