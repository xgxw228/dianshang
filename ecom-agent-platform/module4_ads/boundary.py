"""模块四 广告与经营 —— 拒绝与阻断 / Agent 边界 / 接入模块二控制面（FR-071 / FR-072，ADS-003）。

复用模块二（module2_supply）的控制面：
- 审批状态机：control_plane.submit / approve / reject / mark_executed + IllegalTransition / PolicyDenied；
- 动作账本：SupplyChainStore.append_ledger / next_seq；
- RBAC：rbac.require(role, action)（planner / buyer / viewer）。
广告侧差异只有两点：1) 任何广告写动作（竞价/预算/否定词/实验）即使策略判 auto 也强制走审批（ADS-003）；
2) 审批通过后本系统也不执行外部广告修改，只记录「待人工执行」，由人工在广告后台操作后再确认。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from module2_supply import control_plane, rbac
from module2_supply.control_plane import ActionType, IllegalTransition, PolicyDenied
from module2_supply.models import ApprovalRequest
from module2_supply.rbac import PermissionDenied
from module2_supply.repositories import SupplyChainStore

# 广告侧审批链（复用同一状态机，审批角色按广告运营场景命名）
AD_APPROVERS: dict[str, list[str]] = {
    "approval": ["运营负责人"],
    "multi_approval": ["运营负责人", "财务", "负责人"],
}

AD_ACTIONS = {
    "bid_change": "调整竞价",
    "budget_change": "调整预算",
    "negative_keyword": "添加否定词",
    "experiment": "提交广告实验建议",
}

# 样本门槛只用于流程触发（风险约束），不是统计显著性阈值
LOW_SAMPLE_MIN_CLICKS = 20
LOW_SAMPLE_MIN_ORDERS = 1


def assess_aggregate_request(currency: Optional[str], window_days: Optional[int]) -> dict[str, Any]:
    """FR-071 / 9.4.2：归因窗口或币种缺失时拒绝合计请求。"""
    missing = []
    if not (currency or "").strip():
        missing.append("币种")
    if not window_days or int(window_days) <= 0:
        missing.append("归因窗口")
    if missing:
        return {
            "allowed": False,
            "decision": "rejected",
            "reason": f"{'、'.join(missing)}缺失：拒绝合计（不同币种/不同归因窗口不能合并成一个 ACOS）",
            "alternative": "先补齐币种与归因窗口字段，再按同币种 + 同窗口分组合计；缺失记录要记录观察截点",
        }
    return {"allowed": True, "decision": "allowed", "reason": f"币种 {currency} + 归因窗口 {window_days} 天满足分组条件"}


def assess_search_term_claim(
    search_term: Optional[str],
    *,
    clicks: int,
    attributed_orders: int,
    budget_cap_cents: int = 5000,
    observe_days: int = 7,
    min_clicks: int = LOW_SAMPLE_MIN_CLICKS,
    min_orders: int = LOW_SAMPLE_MIN_ORDERS,
) -> dict[str, Any]:
    """FR-071：样本不足时拒绝断言「某搜索词无效」，改给「继续观察 + 预算上限」。

    理由写作「风险约束而非统计结论」：少点击/零订单时无法区分无效与还没跑够。
    """
    if clicks >= min_clicks and attributed_orders >= min_orders:
        return {
            "claim_allowed": True,
            "decision": "allowed",
            "reason": f"样本达到流程门槛（点击 {clicks} ≥ {min_clicks}，订单 {attributed_orders} ≥ {min_orders}）；"
                      "仍只支持「该窗口内表现弱」，不是因果结论",
        }
    return {
        "claim_allowed": False,
        "decision": "rejected",
        "search_term": search_term,
        "reason": (f"样本不足（点击 {clicks} < {min_clicks} 或订单 {attributed_orders} < {min_orders}）："
                   "拒绝断言该搜索词无效——可能是还没跑够，不是已证实无效"),
        "alternative": {
            "action": "继续观察 + 设预算上限",
            "budget_cap_cents": budget_cap_cents,
            "observe_days": observe_days,
            "rationale": "以预算上限控制风险，属于风险约束，不是统计结论（ADS-002）",
        },
        "boundary_note": "少点击/零订单可因预算上限暂停以控制风险，但不能声称已证实无效",
    }


def check_external_action(
    action: str,
    *,
    approved: bool = False,
    attribution_ok: bool = True,
    currency_ok: bool = True,
) -> dict[str, Any]:
    """FR-071 / FR-072 / ADS-003：未经批准不得改竞价/预算/否定词；归因缺失必须阻断。

    即使 approved=True，本系统也不执行外部广告修改，只标记「可交人工执行」。
    """
    if action not in AD_ACTIONS:
        raise ValueError(f"未知广告动作：{action}（支持：{'/'.join(AD_ACTIONS)}）")
    label = AD_ACTIONS[action]
    if not attribution_ok or not currency_ok:
        lacking = []
        if not attribution_ok:
            lacking.append("归因窗口")
        if not currency_ok:
            lacking.append("币种")
        return {
            "decision": "blocked",
            "executable": False,
            "requires_approval": True,
            "reason": f"归因缺失（{'、'.join(lacking)}缺失）：阻断「{label}」（ADS-003）",
        }
    if not approved:
        return {
            "decision": "rejected",
            "executable": False,
            "requires_approval": True,
            "reason": f"ADS-003：未经批准不得执行「{label}」；Agent 只产出建议单，不执行外部广告修改",
            "alternative": "先生成建议单并提交审批；审批通过后由人工在广告后台执行",
        }
    return {
        "decision": "approved_for_manual_execution",
        "executable": False,
        "requires_approval": False,
        "reason": f"「{label}」已获批准：由人工在广告后台执行，本系统不调用外部广告接口",
        "boundary_note": "规则引擎 / 建议 Agent / 执行工具分离：本系统只到建议与审批记录，不执行外部修改",
    }


class AdsActionCenter:
    """把广告实验单/预算建议接入模块二控制面（审批状态机 + 动作账本 + RBAC）。"""

    def __init__(self, store: SupplyChainStore) -> None:
        self.store = store
        self.meta: dict[str, dict[str, Any]] = {}
        self._by_key: dict[str, str] = {}

    def _find_ledger_by_key(self, key: str):
        for rec in self.store.ledger:
            if rec.idempotency_key == key:
                return rec
        return None

    def submit(self, draft: dict[str, Any], *, role: str, autonomy: Optional[str] = None) -> dict[str, Any]:
        """提交广告建议单进入审批（L2 写动作，必须审批）。幂等键 = ads:<对象 ID>。"""
        rbac.require(role, "run")
        ref = draft.get("experiment_id") or draft.get("suggestion_id") or draft.get("object_ref")
        if not ref:
            raise ValueError("建议单缺少 experiment_id / suggestion_id / object_ref")
        key = f"ads:{ref}"
        existing = self._find_ledger_by_key(key)
        if existing is not None:
            req = self.store.approvals.get(existing.approval_id or "")
            return {
                "approval_id": existing.approval_id,
                "object_ref": ref,
                "state": req.state if req else "UNKNOWN",
                "idempotent_replay": True,
                "executable": False,
                "boundary_note": "同一建议单已提交过（幂等），未重复生成审批单",
            }
        budget = draft.get("budget_cap_cents")
        if not isinstance(budget, int) or budget <= 0:
            raise ValueError("建议单缺少大于 0 的 budget_cap_cents（预算上限，分）")
        value_yuan = budget / 100.0
        decided = control_plane.decide(ActionType.DRAFT, value_yuan, autonomy or self.store.autonomy)
        if decided["decision"] == "deny":
            raise PolicyDenied(f"广告建议单被策略拒绝：{decided['reason']}")
        route = decided["decision"]
        reason = decided["reason"]
        if route == "auto":
            route = "approval"
            reason = (f"{reason}；但广告预算/竞价属于 L2 写动作，ADS-003 要求一律审批，改判 approval")

        approval_id = f"APR-ADS-{self.store.next_seq('ads_approval'):04d}"
        req = ApprovalRequest(
            approval_id=approval_id,
            intent_id=ref,
            object_ref=ref,
            required_approvers=list(AD_APPROVERS[route]),
            state="DRAFT",
        )
        control_plane.submit(req)          # DRAFT → PENDING（复用模块二状态机）
        self.store.approvals[approval_id] = req
        self.store.append_ledger(
            action_type="ads_write_proposal",
            object_ref=ref,
            risk_level=decided["risk"],
            outcome="pending_approval",
            approval_id=approval_id,
            idempotency_key=key,
        )
        self.meta[approval_id] = {"draft": dict(draft), "risk": decided["risk"],
                                  "route": route, "value_yuan": value_yuan}
        self._by_key[key] = approval_id
        return {
            "approval_id": approval_id,
            "object_ref": ref,
            "state": req.state,
            "required_approvers": list(req.required_approvers),
            "risk_level": decided["risk"],
            "route": route,
            "reason": reason,
            "executable": False,
            "boundary_note": "只提交建议单待审批；不执行外部广告修改（ADS-003）",
        }

    def _get(self, approval_id: str) -> ApprovalRequest:
        req = self.store.approvals.get(approval_id)
        if req is None or approval_id not in self.meta:
            raise IllegalTransition(f"找不到广告审批单 {approval_id}")
        return req

    def approve(self, approval_id: str, approver: str, *, role: str) -> dict[str, Any]:
        """审批通过（仅记录「待人工执行」，不自动执行外部修改）。"""
        rbac.require(role, "resume")
        req = self._get(approval_id)
        m = self.meta[approval_id]
        control_plane.approve(req, approver)
        if req.state == "APPROVED":
            outcome = "approved_pending_manual_execution"
        else:
            outcome = f"approval_recorded:{req.state}"
        self.store.append_ledger(
            action_type="ads_approval_decision",
            object_ref=req.object_ref,
            risk_level=m["risk"],
            outcome=outcome,
            approval_id=approval_id,
            idempotency_key=None,
        )
        return {
            "approval_id": approval_id,
            "state": req.state,
            "approved_by": list(req.approved_by),
            "executable": False,
            "boundary_note": ("已批准但本系统不执行外部广告修改：由人工在广告后台操作后确认"
                              if req.state == "APPROVED" else "多级会签中，仍需其他审批人批准"),
        }

    def reject(self, approval_id: str, approver: str, *, role: str) -> dict[str, Any]:
        rbac.require(role, "resume")
        req = self._get(approval_id)
        control_plane.reject(req, approver)
        self.store.append_ledger(
            action_type="ads_approval_decision",
            object_ref=req.object_ref,
            risk_level=self.meta[approval_id]["risk"],
            outcome="rejected",
            approval_id=approval_id,
            idempotency_key=None,
        )
        return {"approval_id": approval_id, "state": req.state, "rejected_by": req.rejected_by,
                "executable": False, "boundary_note": "已拒绝：建议单不产生任何外部修改"}

    def confirm_manual_executed(self, approval_id: str, *, role: str, note: str = "",
                                operator: str = "") -> dict[str, Any]:
        """人工在广告后台执行完后回填确认（系统本身从未调用外部广告接口）。

        记录执行人 / 执行时间 / 备注到审批元数据（approval_view 与执行单导出可查），
        同时追加一条 ads_manual_confirmation 账本记录。
        """
        rbac.require(role, "resume")
        req = self._get(approval_id)
        control_plane.mark_executed(req)
        note_text = (note or "").strip() or "人工确认已在广告后台执行"
        execution = {
            "operator": (operator or "").strip() or "未填写",
            "confirmed_at": datetime.now().isoformat(timespec="seconds"),
            "note": note_text,
        }
        self.meta[approval_id]["execution"] = execution
        self.store.append_ledger(
            action_type="ads_manual_confirmation",
            object_ref=req.object_ref,
            risk_level=self.meta[approval_id]["risk"],
            outcome="manually_executed_confirmed",
            approval_id=approval_id,
            idempotency_key=None,
        )
        return {"approval_id": approval_id, "state": req.state, "note": note_text,
                "operator": execution["operator"], "confirmed_at": execution["confirmed_at"],
                "system_executed_external_change": False}

    def log_execution_sheet_export(self, approval_ids: list[str], *, format: str = "csv") -> dict[str, Any]:
        """记录一次「执行单导出」到动作账本（导出本身只读，不产生外部写操作）。"""
        ids = [str(x) for x in approval_ids]
        rec = self.store.append_ledger(
            action_type="ads_execution_sheet_exported",
            object_ref=",".join(ids) if ids else "(empty)",
            risk_level="LOW",
            outcome=f"exported_{len(ids)}_rows_{format}",
            approval_id=None,
            idempotency_key=None,
        )
        return {"record_id": rec.record_id, "exported_count": len(ids), "format": format}


def execution_sheet_rows(store: SupplyChainStore, center: Optional[AdsActionCenter] = None) -> list[dict[str, Any]]:
    """生成广告「人工执行单」行：供运营照单在广告后台操作（系统只导出，不调用外部广告接口）。"""
    rows: list[dict[str, Any]] = []
    for req in store.approvals.values():
        if not req.approval_id.startswith("APR-ADS-"):
            continue
        extra = center.meta.get(req.approval_id, {}) if center else {}
        draft = extra.get("draft") or {}
        ex = extra.get("execution") or {}
        budget = draft.get("budget_cap_cents")
        rows.append({
            "审批单": req.approval_id,
            "实验单": draft.get("experiment_id", ""),
            "状态": req.state,
            "风险": extra.get("risk", ""),
            "路由": extra.get("route", ""),
            "对象类型": draft.get("object_type", ""),
            "对象": draft.get("object_ref") or req.object_ref,
            "当前状态": draft.get("current_state", ""),
            "唯一主改动": draft.get("sole_change", ""),
            "主指标": draft.get("primary_metric", ""),
            "守护指标": draft.get("guardrail_metric", ""),
            "日期窗口": draft.get("date_window", ""),
            "人群/流量条件": draft.get("population", ""),
            "预算上限(元)": round(budget / 100.0, 2) if isinstance(budget, int) else "",
            "停止线": draft.get("stop_line", ""),
            "回退动作": draft.get("rollback_action", ""),
            "负责人": draft.get("owner", ""),
            "观察天数": draft.get("observe_days", ""),
            "需审批人": "、".join(req.required_approvers),
            "已批准": "、".join(req.approved_by),
            "可执行方式": "人工在广告后台执行（系统不调用外部广告接口）",
            "执行人": ex.get("operator", ""),
            "执行时间": ex.get("confirmed_at", ""),
            "执行备注": ex.get("note", ""),
        })
    return rows


def approval_view(store: SupplyChainStore, center: Optional[AdsActionCenter] = None) -> dict[str, Any]:
    """审批单 + 广告相关账本（供界面展示）。"""
    approvals = []
    for req in store.approvals.values():
        if not req.approval_id.startswith("APR-ADS-"):
            continue
        extra = center.meta.get(req.approval_id, {}) if center else {}
        approvals.append({
            "approval_id": req.approval_id,
            "object_ref": req.object_ref,
            "state": req.state,
            "required_approvers": list(req.required_approvers),
            "approved_by": list(req.approved_by),
            "rejected_by": req.rejected_by,
            "risk": extra.get("risk"),
            "route": extra.get("route"),
            "draft": extra.get("draft"),
            "execution": extra.get("execution"),
        })
    ledger = [
        {"record_id": r.record_id, "action_type": r.action_type, "object_ref": r.object_ref,
         "risk_level": r.risk_level, "outcome": r.outcome, "approval_id": r.approval_id,
         "policy_version": r.policy_version, "created_at": r.created_at}
        for r in store.ledger if r.action_type.startswith("ads_")
    ]
    return {"approvals": approvals, "ledger": ledger}


def boundary_demo() -> list[dict[str, Any]]:
    """FR-071 / ACC-043 的拒绝示例集合（界面与 CLI 复用）。"""
    return [
        {"case": "缺归因窗口的合计", **assess_aggregate_request("USD", None)},
        {"case": "缺币种的合计", **assess_aggregate_request("", 7)},
        {"case": "样本不足断言搜索词无效",
         **assess_search_term_claim("free tshirt", clicks=3, attributed_orders=0)},
        {"case": "未批准改竞价", **check_external_action("bid_change", approved=False)},
        {"case": "未批准改预算", **check_external_action("budget_change", approved=False)},
        {"case": "未批准加否定词", **check_external_action("negative_keyword", approved=False)},
        {"case": "归因缺失时阻断", **check_external_action("budget_change", approved=True, attribution_ok=False)},
        {"case": "已批准也只交人工执行", **check_external_action("bid_change", approved=True)},
    ]
