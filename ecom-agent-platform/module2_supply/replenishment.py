"""模块二 —— 补货数量计算 / 停止条件 / 在途抵扣 / 幂等（FR-019 ~ FR-022，9.2.1 / 9.2.3 / 9.2.7）。

公式（9.2.1）：
- 日均销量 = 自然销售窗口（剔除取消与活动峰值，取最长窗口）净销量 ÷ 窗口天数
- 目标库存 = 日均销量 ×（交期 + 安全天数）
- 净缺口 = max(0, 目标库存 − 现存 − FBA − 有效在途)
- 建议补货量 = ceil(max(净缺口, MOQ) ÷ 箱规) × 箱规（净缺口为 0 时暂不补）
"""
from __future__ import annotations

from datetime import date, timedelta
from math import ceil, floor
from typing import Any, Optional

from module2_supply.control_plane import approval_route_for_value, risk_level_for_value
from module2_supply.models import (
    InTransitShipment,
    InventorySnapshot,
    ReplenishmentRule,
    SalesWindow,
)
from module2_supply.repositories import SupplyChainStore, now_iso

STOP_REASONS: dict[str, str] = {
    "missing_sales": "销量缺失（没有可用的自然销售窗口）",
    "negative_inventory": "库存为负",
    "invalid_carton": "箱规为 0，无法按箱取整",
    "budget_conflict": "货值超预算（不擅自减量）",
    "idempotency_conflict": "同一幂等键提交了不同数量",
    "no_compliant_supplier": "无合规供应商（compliance ≠ ok 全部剔除）",
}


def pick_natural_window(windows: list[SalesWindow]) -> Optional[SalesWindow]:
    """自然销售窗口：非活动（is_promo=False）、窗口天数 > 0，取最长的一个。"""
    natural = [w for w in windows if not w.is_promo and w.window_days > 0]
    if not natural:
        return None
    return max(natural, key=lambda w: w.window_days)


def effective_in_transit(shipments: list[InTransitShipment], target_arrival: date) -> tuple[int, list[dict]]:
    """有效在途：按货件号去重；仅 confirmed；仅 预计可售日 ≤ 目标到仓日。"""
    seen: set[str] = set()
    total = 0
    detail: list[dict] = []
    for s in shipments:
        if s.shipment_id in seen:
            detail.append({"shipment_id": s.shipment_id, "qty": s.qty, "eta_available": s.eta_available,
                           "confirmed": s.confirmed, "counted": False, "note": "货件号重复，去重跳过"})
            continue
        seen.add(s.shipment_id)
        eta = date.fromisoformat(s.eta_available)
        if not s.confirmed:
            note, counted = "未确认（confirmed=False），不抵扣", False
        elif eta > target_arrival:
            note, counted = f"预计可售日 {s.eta_available} 晚于目标到仓日 {target_arrival.isoformat()}，不抵扣", False
        else:
            note, counted = "有效在途，抵扣", True
        if counted:
            total += s.qty
        detail.append({"shipment_id": s.shipment_id, "qty": s.qty, "eta_available": s.eta_available,
                       "confirmed": s.confirmed, "counted": counted, "note": note})
    return total, detail


def _stopped(reason: str, message: str, calculation: Optional[dict] = None) -> dict:
    return {"status": "stopped", "stop_reason": reason, "message": message, "calculation": calculation}


def compute_replenishment(
    *,
    sku_key: str,
    as_of: str,
    windows: list[SalesWindow],
    snapshot: Optional[InventorySnapshot],
    shipments: list[InTransitShipment],
    rule: Optional[ReplenishmentRule],
) -> dict[str, Any]:
    """纯确定性计算（不调用模型）。"""
    if snapshot is None:
        raise ValueError("缺少库存快照，无法计算补货量")
    if rule is None:
        raise ValueError("缺少补货规则，无法计算补货量")

    as_of_date = date.fromisoformat(as_of)

    # ---- 计算前检测（FR-020）----
    natural = pick_natural_window(windows)
    if natural is None:
        return _stopped("missing_sales", f"{sku_key} 没有可用的自然销售窗口（活动窗口不算），无法计算日均销量")
    if snapshot.on_hand < 0 or snapshot.fba < 0:
        return _stopped("negative_inventory", f"库存为负（现存 {snapshot.on_hand}，FBA {snapshot.fba}），停止计算")
    if rule.carton <= 0:
        return _stopped("invalid_carton", f"箱规为 {rule.carton}，无法按箱取整，停止计算")

    daily_avg = natural.net_qty / natural.window_days
    target_arrival = as_of_date + timedelta(days=rule.lead_time_days)
    target_stock = daily_avg * (rule.lead_time_days + rule.safety_days)
    eff_transit, transit_detail = effective_in_transit(shipments, target_arrival)
    net_gap = max(0.0, target_stock - snapshot.on_hand - snapshot.fba - eff_transit)

    # ---- 取整（MOQ 是下限、箱规是取整步长）----
    if net_gap <= 1e-9:
        suggested_qty = 0
        cargo_value = 0.0
    else:
        raw_units = max(net_gap, float(rule.moq))
        suggested_qty = ceil(raw_units / rule.carton - 1e-9) * rule.carton
        cargo_value = round(suggested_qty * rule.unit_cost, 2)

    # ---- 计算后检测（FR-020）----
    if suggested_qty > 0 and cargo_value > rule.budget:
        calc = {
            "sku_key": sku_key, "as_of": as_of,
            "daily_avg_sales": round(daily_avg, 2),
            "target_stock": round(target_stock, 2),
            "effective_in_transit": eff_transit,
            "net_gap": round(net_gap, 2),
            "attempted_suggested_qty": suggested_qty,
            "attempted_cargo_value_cny": cargo_value,
            "budget": rule.budget,
            "target_arrival_date": target_arrival.isoformat(),
        }
        return _stopped(
            "budget_conflict",
            f"建议补货 {suggested_qty} 件，货值 ¥{cargo_value:,.2f} 超预算 ¥{rule.budget:,.2f}；不擅自减量，请调整预算或数量",
            calculation=calc,
        )

    available_units = snapshot.on_hand + snapshot.fba + eff_transit
    available_days: Optional[float] = available_units / daily_avg if daily_avg > 0 else None
    stockout_date: Optional[str] = None
    if available_days is not None:
        stockout_date = (as_of_date + timedelta(days=floor(available_days))).isoformat()

    order_now = suggested_qty > 0
    stockout_risk = bool(order_now and stockout_date and target_arrival.isoformat() > stockout_date)

    calc = {
        "sku_key": sku_key,
        "as_of": as_of,
        "daily_avg_sales": round(daily_avg, 2),
        "window_used": {"window_days": natural.window_days, "net_qty": natural.net_qty,
                        "qty_sold": natural.qty_sold, "qty_cancelled": natural.qty_cancelled},
        "lead_time_days": rule.lead_time_days,
        "safety_days": rule.safety_days,
        "moq": rule.moq,
        "carton": rule.carton,
        "unit_cost": rule.unit_cost,
        "target_arrival_date": target_arrival.isoformat(),
        "target_stock": round(target_stock, 2),
        "on_hand": snapshot.on_hand,
        "fba": snapshot.fba,
        "effective_in_transit": eff_transit,
        "in_transit_detail": transit_detail,
        "net_gap": round(net_gap, 2),
        "suggested_qty": suggested_qty,
        "cargo_value_cny": cargo_value,
        "budget": rule.budget,
        "order_now": order_now,
        "suggested_order_date": as_of if order_now else None,
        "available_days": round(available_days, 1) if available_days is not None else None,
        "stockout_date": stockout_date,
        "stockout_risk": stockout_risk,
    }
    return {"status": "ok", "stop_reason": None, "message": "", "calculation": calc}


def run_replenishment(
    store: SupplyChainStore, *, sku_key: str, as_of: str, idempotency_key: str
) -> dict[str, Any]:
    """FR-019 + FR-022：计算 + 草稿幂等校验。返回 15.1.2 约定的 {calculation, outcome} 形状。"""
    if sku_key not in store.rules or sku_key not in store.skus:
        raise ValueError(f"SKU「{sku_key}」不存在或缺少补货规则")
    if not idempotency_key:
        raise ValueError("缺少幂等键（idempotency_key）")

    out = compute_replenishment(
        sku_key=sku_key, as_of=as_of,
        windows=store.sales_windows.get(sku_key, []),
        snapshot=store.inventory.get(sku_key),
        shipments=store.in_transit.get(sku_key, []),
        rule=store.rules.get(sku_key),
    )
    if out["status"] == "stopped":
        return {
            "calculation": out.get("calculation"),
            "outcome": {"status": "stopped", "stop_reason": out["stop_reason"], "message": out["message"]},
        }

    calc = out["calculation"]
    if calc["suggested_qty"] <= 0:
        return {
            "calculation": calc,
            "outcome": {"status": "ok", "approval_route": None, "duplicated": False, "draft": None,
                        "note": "净缺口为 0，暂不补货"},
        }

    existing = store.drafts.get(idempotency_key)
    if existing is not None:
        if existing["suggested_qty"] != calc["suggested_qty"]:
            return {
                "calculation": calc,
                "outcome": {
                    "status": "stopped",
                    "stop_reason": "idempotency_conflict",
                    "message": (f"幂等键 {idempotency_key} 已提交过 {existing['suggested_qty']} 件，"
                                f"本次算出 {calc['suggested_qty']} 件；停止，不覆盖原草稿"),
                    "existing_draft": existing,
                },
            }
        return {"calculation": calc,
                "outcome": {"status": "ok", "approval_route": existing["approval_route"],
                            "duplicated": True, "draft": existing}}

    route = approval_route_for_value(calc["cargo_value_cny"])
    draft = {
        "idempotency_key": idempotency_key,
        "sku_key": sku_key,
        "as_of": as_of,
        "suggested_qty": calc["suggested_qty"],
        "cargo_value_cny": calc["cargo_value_cny"],
        "approval_route": route,
        "created_at": now_iso(),
    }
    store.drafts[idempotency_key] = draft
    store.append_ledger(
        action_type="replenishment.draft", object_ref=sku_key,
        risk_level=risk_level_for_value(calc["cargo_value_cny"]), outcome="ok",
        idempotency_key=idempotency_key,
    )
    return {"calculation": calc,
            "outcome": {"status": "ok", "approval_route": route, "duplicated": False, "draft": draft}}
