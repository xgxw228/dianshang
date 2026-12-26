"""模块二 —— 控制面：风险分级 / 策略判定（自治矩阵）/ 审批状态机（FR-030/031/032/033）。

审批规则冲突的裁定（已与需求方确认）：
- 9.2.4 表格「<1 万 → auto 自动执行」与 8.2.9「采购单必然走审批」冲突；
- 以 8.2.9 + 15.1.2 示例（4800 元仍返回 approval）为准：采购单一律走审批，金额只决定审批链；
- auto 仅用于只读动作或自治档下的非采购单低风险动作。
"""
from __future__ import annotations

from enum import Enum

POLICY_VERSION = "policy-2026.12-v1"


class ActionType(str, Enum):
    READ = "read"
    DRAFT = "draft"
    PURCHASE_ORDER = "purchase_order"
    PAYMENT = "payment"


class AutonomyLevel(str, Enum):
    ASSIST = "辅助"
    SEMI_AUTO = "半自动"
    AUTONOMOUS = "自治"


class IllegalTransition(Exception):
    """非法状态迁移 / 越权审批人。"""


class PolicyDenied(Exception):
    """策略判定为 deny（如付款动作、辅助档下的写操作）。"""


APPROVERS: dict[str, list[str]] = {
    "approval": ["采购经理"],
    "multi_approval": ["采购经理", "财务", "负责人"],
}

MATRIX: dict[AutonomyLevel, dict[str, str]] = {
    AutonomyLevel.ASSIST: {"LOW": "deny", "MEDIUM": "deny", "HIGH": "deny"},
    AutonomyLevel.SEMI_AUTO: {"LOW": "approval", "MEDIUM": "approval", "HIGH": "multi_approval"},
    AutonomyLevel.AUTONOMOUS: {"LOW": "auto", "MEDIUM": "approval", "HIGH": "multi_approval"},
}

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "DRAFT": {"PENDING"},
    "PENDING": {"APPROVED", "REJECTED"},
    "APPROVED": {"EXECUTED"},
    "REJECTED": set(),
    "EXECUTED": set(),
}


def risk_level_for_value(value: float) -> str:
    """金额档位 → 风险等级：<1 万 LOW；1 万–50 万 MEDIUM；>50 万 HIGH。"""
    if value < 10_000:
        return "LOW"
    if value <= 500_000:
        return "MEDIUM"
    return "HIGH"


def approval_route_for_value(value: float) -> str:
    """货值 → 审批链（采购单一律审批，不走 auto）。"""
    return "approval" if value <= 500_000 else "multi_approval"


def decide(
    action: ActionType,
    value: float,
    autonomy: AutonomyLevel | str = AutonomyLevel.SEMI_AUTO,
) -> dict:
    """按 动作类型 × 风险等级 × 自治档 判定：auto / approval / multi_approval / deny。"""
    if isinstance(autonomy, str):
        autonomy = AutonomyLevel(autonomy)

    if action == ActionType.PAYMENT:
        return {"decision": "deny", "risk": risk_level_for_value(value), "approvers": [],
                "reason": "付款动作始终 deny（安全底线）"}
    if action == ActionType.READ:
        return {"decision": "auto", "risk": "LOW", "approvers": [], "reason": "只读动作始终 auto"}

    risk = risk_level_for_value(value)
    decision = MATRIX[autonomy][risk]
    reason = f"自治档「{autonomy.value}」× 风险 {risk} → {decision}"

    if action == ActionType.PURCHASE_ORDER and decision == "auto":
        decision = "approval"
        reason = (f"自治档「{autonomy.value}」× 风险 {risk} 本应 auto，但采购单是写操作、一律走审批"
                  f"（8.2.9），改判 approval；金额只决定审批链")

    approvers = list(APPROVERS.get(decision, []))
    return {"decision": decision, "risk": risk, "approvers": approvers, "reason": reason}


# ---------------- 审批状态机 ----------------

def _transition(req, target: str) -> None:
    if target not in ALLOWED_TRANSITIONS.get(req.state, set()):
        raise IllegalTransition(f"审批单 {req.approval_id} 不能从 {req.state} 迁移到 {target}")
    req.state = target


def submit(req) -> None:
    _transition(req, "PENDING")


def approve(req, approver: str) -> None:
    """审批人批准；多级会签需全部 required_approvers 批准后才进入 APPROVED。"""
    if approver not in req.required_approvers:
        raise IllegalTransition(f"越权审批人「{approver}」：该审批单需要 {req.required_approvers}")
    if approver not in req.approved_by:
        req.approved_by.append(approver)
    if req.state == "PENDING" and all(a in req.approved_by for a in req.required_approvers):
        _transition(req, "APPROVED")
    elif req.state != "PENDING":
        _transition(req, "APPROVED")  # 触发统一的非法迁移异常


def reject(req, approver: str) -> None:
    if approver not in req.required_approvers:
        raise IllegalTransition(f"越权审批人「{approver}」：该审批单需要 {req.required_approvers}")
    req.rejected_by = approver
    _transition(req, "REJECTED")


def mark_executed(req) -> None:
    _transition(req, "EXECUTED")
