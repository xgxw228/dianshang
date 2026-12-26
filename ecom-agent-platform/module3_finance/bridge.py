"""模块三 利润与对账 —— 口径 / 利润桥 / 汇率 / 多 SKU 合计 / 口径穿透 / 敏感性。

覆盖 FR-042~047、FR-053（P0 + P1）。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Optional

from core.money import cny_to_usd_cents, fmt_cents, ratio_pct
from module3_finance.models import OrderEconomics, ProfitBridge

# ---------------------------------------------------------------- FR-042 四类口径

# 扣费范围表行：每项在四类口径下分别是「已扣 / 未扣 / 未知」；未知项不按 0 处理。
CHARGE_SCOPE_ROWS: list[dict[str, str]] = [
    {"item": "折扣", "order_amount": "未扣", "net_receipt": "已扣", "contribution": "已扣",
     "settlement": "已扣", "note": "订单额按标价销售；净实收按收款口径，已反映折扣"},
    {"item": "退款", "order_amount": "未扣", "net_receipt": "已扣", "contribution": "已扣",
     "settlement": "未知", "note": "结算以平台应付/实付为准，退款可能跨期结算"},
    {"item": "商品成本", "order_amount": "未扣", "net_receipt": "未扣", "contribution": "已扣",
     "settlement": "未扣", "note": "贡献利润按该单保存的历史汇率折算，其余口径不含成本"},
    {"item": "平台费", "order_amount": "未扣", "net_receipt": "未知", "contribution": "已扣",
     "settlement": "已扣", "note": "净实收是否已扣平台费取决于收款口径：未知不按 0"},
    {"item": "履约费", "order_amount": "未扣", "net_receipt": "未知", "contribution": "已扣",
     "settlement": "已扣", "note": "同上"},
    {"item": "广告费", "order_amount": "未扣", "net_receipt": "未知", "contribution": "已扣",
     "settlement": "未扣", "note": "广告费可能另行结算或跨期，结算口径未必已扣"},
    {"item": "头程物流", "order_amount": "未扣", "net_receipt": "未扣", "contribution": "未知",
     "settlement": "未扣", "note": "缺明细时未知，不按 0 处理"},
    {"item": "仓储费", "order_amount": "未扣", "net_receipt": "未扣", "contribution": "未知",
     "settlement": "未知", "note": "缺明细时未知，不按 0 处理"},
    {"item": "管理费", "order_amount": "未扣", "net_receipt": "未扣", "contribution": "未扣",
     "settlement": "未扣", "note": "非直接成本，不计入贡献利润"},
]

CALIBERS: list[dict[str, str]] = [
    {
        "key": "order_amount", "name": "订单额",
        "definition": "订单标价销售合计（商品交易规模）；不等同于净实收或银行到账",
        "evidence": "订单 / 销售报表（gross_sales）",
    },
    {
        "key": "net_receipt", "name": "净实收",
        "definition": "收款 − 已退款",
        "evidence": "收款流水 / 退款记录",
    },
    {
        "key": "contribution", "name": "贡献利润",
        "definition": "净销售 − 商品成本 − 平台费 − 履约费 − 广告费（净销售 = 标价销售 − 折扣 − 退款）",
        "evidence": "订单经济字段 + 该单历史汇率 + 费用明细",
    },
    {
        "key": "settlement", "name": "结算",
        "definition": "平台应付或实付（平台结算明细口径，可能跨期）",
        "evidence": "平台结算明细（交易 ID + 周期）",
    },
]


def charge_scope_for(caliber: str) -> list[dict[str, str]]:
    """某类口径的扣费范围表：[{item, status, note}]；未知项保留为「未知」，不按 0。"""
    if caliber not in ("order_amount", "net_receipt", "contribution", "settlement"):
        raise ValueError(f"未知口径: {caliber}")
    rows = []
    for r in CHARGE_SCOPE_ROWS:
        rows.append({"item": r["item"], "status": r[caliber], "note": r["note"]})
    return rows


def four_calibers() -> dict[str, Any]:
    """FR-042：四类口径定义 + 每类的扣费范围表（任何「利润」都要附）。"""
    out = []
    for c in CALIBERS:
        item = dict(c)
        item["charge_scope"] = charge_scope_for(c["key"])
        item["unknown_items"] = [r["item"] for r in item["charge_scope"] if r["status"] == "未知"]
        out.append(item)
    return {"calibers": out, "note": "未知项不按 0 处理；口径不同不能直接对比"}


# ---------------------------------------------------------------- FR-043 利润桥

def _stop(bridge: ProfitBridge, reason: str) -> ProfitBridge:
    bridge.status = "stopped"
    bridge.stop_reason = reason
    bridge.contribution_cents = None
    bridge.contribution_rate = None
    return bridge


def compute_bridge(order: OrderEconomics) -> ProfitBridge:
    """逐项计算从标价销售到贡献利润的利润桥；缺汇率 / 缺成本 / 净销售≤0 按规则停止或不出率。"""
    net_sales = order.gross_sales_cents - order.discount_cents - order.refund_cents
    bridge = ProfitBridge(
        order_no=order.order_no, sku=order.sku, period=order.period, currency=order.currency,
        gross_sales_cents=order.gross_sales_cents, discount_cents=order.discount_cents,
        refund_cents=order.refund_cents, net_sales_cents=net_sales,
        platform_fee_cents=order.platform_fee_cents,
        fulfillment_fee_cents=order.fulfillment_fee_cents,
        ad_fee_cents=order.ad_fee_cents,
        charge_scope=charge_scope_for("contribution"),
    )

    # 1) 汇率校验（FR-044）：缺任何一项都停，不使用今天汇率、不默认按 1
    missing_fx = [k for k in ("fx_rate", "fx_source", "fx_date") if not getattr(order, k)]
    if missing_fx:
        return _stop(bridge, f"缺历史汇率（{'/'.join(missing_fx)}）：停止折算，不使用今天汇率、也不默认按 1 换算")
    try:
        rate = Decimal(str(order.fx_rate))
    except (InvalidOperation, ValueError):
        return _stop(bridge, f"汇率无效（{order.fx_rate!r}）：无法折算")
    if rate <= 0:
        return _stop(bridge, f"汇率无效（{order.fx_rate!r} ≤ 0）：无法折算")

    # 2) 关键成本校验：缺成本不按 0
    if order.cogs_cny_cents is None:
        return _stop(bridge, "缺商品成本：关键成本缺失，不按 0 当完整利润")

    # 3) 折算 + 扣减
    cogs_usd = cny_to_usd_cents(order.cogs_cny_cents, rate)
    contribution = net_sales - cogs_usd - order.platform_fee_cents - order.fulfillment_fee_cents - order.ad_fee_cents
    bridge.cogs_usd_cents = cogs_usd
    bridge.contribution_cents = contribution
    bridge.fx_used = {
        "rate": str(order.fx_rate), "direction": "1 USD = rate CNY",
        "fx_source": order.fx_source, "fx_date": order.fx_date,
    }

    # 4) 净销售 ≤ 0：不输出正常贡献率，只标注原因
    if net_sales <= 0:
        bridge.status = "no_rate"
        bridge.stop_reason = "净销售 ≤ 0：不输出正常贡献率，只标注原因"
        bridge.contribution_rate = None
        return bridge

    bridge.contribution_rate = ratio_pct(contribution, net_sales)
    return bridge


def bridge_lines(bridge: ProfitBridge) -> list[dict[str, Any]]:
    """利润桥逐项明细（给界面/报告用）：从标价销售到贡献利润。"""
    if bridge.status == "stopped":
        return []

    def row(label: str, cents: int, kind: str, note: str = "") -> dict[str, Any]:
        return {"项目": label, "金额(USD)": fmt_cents(cents, "$"), "方向": kind, "说明": note}

    rows = [
        row("标价销售", bridge.gross_sales_cents, "起点"),
        row("− 折扣", -bridge.discount_cents, "扣"),
        row("− 退款", -bridge.refund_cents, "扣"),
        row("= 净销售", bridge.net_sales_cents, "小计"),
    ]
    if bridge.cogs_usd_cents is not None:
        rows.append(row("− 商品成本（历史汇率折算）", -bridge.cogs_usd_cents, "扣",
                        f"汇率 {bridge.fx_used['rate']}（{bridge.fx_used['fx_source']} / {bridge.fx_used['fx_date']}）" if bridge.fx_used else ""))
    rows += [
        row("− 平台费", -bridge.platform_fee_cents, "扣"),
        row("− 履约费", -bridge.fulfillment_fee_cents, "扣"),
        row("− 广告费", -bridge.ad_fee_cents, "扣"),
    ]
    if bridge.contribution_cents is not None:
        rows.append(row("= 贡献利润", bridge.contribution_cents, "结果",
                        "贡献率 —" if bridge.contribution_rate is None else f"贡献率 {bridge.contribution_rate:.2f}%"))
    return rows


# ---------------------------------------------------------------- FR-046 多 SKU 合计

def _to_dict(item: Any) -> dict[str, Any]:
    if hasattr(item, "to_dict"):
        return item.to_dict()
    return dict(item)


def aggregate_bridges(bridges: Iterable[Any]) -> dict[str, Any]:
    """多 SKU / 多订单合计：先汇总金额，再算比率；不得对各行比率取算术平均。"""
    rows = [_to_dict(b) for b in bridges]
    included = [r for r in rows if r.get("status", "ok") == "ok" and r.get("contribution_cents") is not None
                and r.get("net_sales_cents", 0) > 0]
    excluded = [r for r in rows if r not in included]

    sum_net = sum(int(r["net_sales_cents"]) for r in included)
    sum_contrib = sum(int(r["contribution_cents"]) for r in included)
    rate = ratio_pct(sum_contrib, sum_net) if sum_net > 0 else None

    # 反面示例：把各行贡献率直接算术平均（错误做法，仅用于提示）
    rates = [r["contribution_rate"] for r in included if r.get("contribution_rate") is not None]
    naive_avg = round(sum(rates) / len(rates), 2) if rates else None

    note = ""
    if not included:
        note = "无可合计的订单（缺成本 / 缺汇率 / 净销售 ≤ 0 全部被排除），不输出贡献率"
    elif excluded:
        note = f"已排除 {len(excluded)} 条异常记录（缺成本 / 缺汇率 / 净销售 ≤ 0），合计只含 {len(included)} 条有效记录"
    elif sum_net <= 0:
        note = "合计净销售 ≤ 0，不输出贡献率"

    return {
        "included_count": len(included),
        "excluded_count": len(excluded),
        "excluded_orders": [r.get("order_no") for r in excluded],
        "net_sales_cents": sum_net,
        "contribution_cents": sum_contrib,
        "contribution_rate": rate if included and sum_net > 0 else None,
        "naive_avg_rate": naive_avg,
        "note": note,
    }


# ---------------------------------------------------------------- FR-047 报表口径穿透

def online_caliber_penetration(
    *,
    online_net_settlement_cents: int,
    online_cogs_usd_cents: int,
    missing_detail_count: int = 0,
    missing_order_nos: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """线上报表口径（净结算 − 折算售出成本）与管理口径的差异说明 + 缺明细提示。"""
    online_profit = online_net_settlement_cents - online_cogs_usd_cents
    missing_orders = list(missing_order_nos or [])
    not_covered = ["广告费", "头程物流", "管理费用"]
    result = {
        "online_definition": "线上贡献利润 = 净结算 − 按历史汇率折算的售出成本",
        "classroom_definition": "贡献利润 = 净销售 − 商品成本 − 平台费 − 履约费 − 广告费",
        "online_profit_cents": online_profit,
        "not_covered_items": not_covered,
        "not_covered_note": "线上口径可能未扣广告、头程与管理费；与课堂/管理口径不是同一口径，不能直接对比",
        "comparable": False,
        "missing_detail_count": max(0, int(missing_detail_count)),
        "missing_order_nos": missing_orders,
        "warning": "缺成本按 0 得到的数字不是完整利润，不能当作完整贡献利润" if missing_detail_count > 0 else "",
        "orders_to_complete": missing_orders,
    }
    return result


# ---------------------------------------------------------------- FR-053 敏感性

SENSITIVITY_FACTORS: dict[str, dict[str, str]] = {
    "refund": {
        "label": "退款",
        "responsible_action": "售后 / 库存处置：核实退款原因、检验退回商品并决定回售/报废/索赔",
        "evidence_required": "退款单、检验记录、库存处置记录",
    },
    "ads": {
        "label": "广告",
        "responsible_action": "投放：核对投放词、预算与归因窗口，暂停无效投放前先看样本",
        "evidence_required": "广告投放事实（花费/归因销售/窗口）、投放变更记录",
    },
    "cost": {
        "label": "采购成本",
        "responsible_action": "采购 / 供应商：核价、谈判或更换供应商",
        "evidence_required": "采购单/报价单、汇率记录、供应商比价",
    },
}


def sensitivity_analysis(base: Any, delta_cents: int = 5000,
                         factors: Iterable[str] = ("refund", "ads", "cost")) -> dict[str, Any]:
    """单因素敏感性：每次只动一个因素，其余不变；给出对应责任动作。

    注意：退款变动会改变净销售（净销售 = 标价 − 折扣 − 退款），贡献率按新净销售重算；
    广告 / 成本只影响贡献利润，净销售不变。退款不自动冲回商品成本（FR-052）。
    """
    b = _to_dict(base)
    if b.get("status", "ok") == "stopped" or b.get("contribution_cents") is None:
        return {"rows": [], "note": "基准利润桥已停止（缺汇率/缺成本），无法做敏感性分析"}
    net = int(b["net_sales_cents"])
    contrib = int(b["contribution_cents"])
    rows: list[dict[str, Any]] = []
    for f in factors:
        if f not in SENSITIVITY_FACTORS:
            raise ValueError(f"未知敏感性因素: {f}")
        meta = SENSITIVITY_FACTORS[f]
        new_net = net - delta_cents if f == "refund" else net
        new_contrib = contrib - delta_cents
        rate = ratio_pct(new_contrib, new_net) if new_net > 0 else None
        rows.append({
            "factor": f,
            "factor_label": meta["label"],
            "delta_cents": delta_cents,
            "base_profit_cents": contrib,
            "resulting_profit_cents": new_contrib,
            "resulting_net_sales_cents": new_net,
            "resulting_contribution_rate": rate,
            "responsible_action": meta["responsible_action"],
            "evidence_required": meta["evidence_required"],
            "note": "退款变动不自动冲回商品成本（FR-052）" if f == "refund" else "",
        })
    return {
        "base_profit_cents": contrib,
        "base_contribution_rate": b.get("contribution_rate"),
        "delta_cents": delta_cents,
        "rows": rows,
        "note": "每次只动单一因素，其余保持不变；责任动作因因素不同而不同",
    }
