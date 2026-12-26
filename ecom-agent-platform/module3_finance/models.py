"""模块三 利润与对账 —— 数据对象（对齐规格 14.1.3）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


# ---------------------------------------------------------------- 输入对象

@dataclass(frozen=True)
class FxQuote:
    """汇率报价：方向固定 1 USD = rate CNY。"""
    base_currency: str = "USD"
    quote_currency: str = "CNY"
    rate: str = ""
    effective_date: str = ""
    fx_source: str = ""
    fx_date: str = ""
    direction: str = "1 USD = rate CNY"


@dataclass(frozen=True)
class FeeRateVersion:
    """费率版本（FR-051）。"""
    region: str
    fee_type: str
    effective_from: str
    effective_to: str
    version: str
    size_weight_tier: str = "standard"


@dataclass(frozen=True)
class OrderEconomics:
    """订单经济字段。金额单位为该订单币种的分币整数（默认 USD cents）。

    cogs_cny_cents：商品成本（人民币分），按该单保存的历史汇率折算 USD；
    fx_rate / fx_source / fx_date：该单保存的汇率元数据，缺失即停（不使用今天汇率/默认 1）。
    """
    order_no: str
    sku: str
    order_date: str
    period: str
    currency: str = "USD"
    gross_sales_cents: int = 0          # 标价销售
    discount_cents: int = 0             # 折扣
    refund_cents: int = 0               # 退款
    cogs_cny_cents: Optional[int] = None    # 商品成本（CNY 分）
    fx_rate: Optional[str] = None       # 该单保存汇率 1 USD = rate CNY
    fx_source: Optional[str] = None
    fx_date: Optional[str] = None
    platform_fee_cents: int = 0
    fulfillment_fee_cents: int = 0
    ad_fee_cents: int = 0

    # ---- 对账预期（订单明细 → 预期应结算） ----
    def expected_for(self, transaction_type: str) -> Optional[int]:
        """按交易类型返回「预期应结算/应扣」的正数金额（分）。"""
        if transaction_type == "sale":
            return self.gross_sales_cents - self.discount_cents
        if transaction_type == "refund":
            return self.refund_cents
        if transaction_type == "platform_fee":
            return self.platform_fee_cents
        if transaction_type == "fulfillment_fee":
            return self.fulfillment_fee_cents
        if transaction_type == "ad_fee":
            return self.ad_fee_cents
        return None


@dataclass(frozen=True)
class SettlementLine:
    """平台结算明细行（带符号：收入为正、扣款为负）。"""
    record_id: str
    order_no: str
    transaction_type: str          # sale / refund / platform_fee / fulfillment_fee / ad_fee / adjustment
    currency: str
    period: str                    # 结算周期 YYYY-MM
    amount_cents: int              # 带符号
    sign_semantics: str = ""       # 金额符号语义，只接受 "收入为正/扣款为负"
    fee_type: Optional[str] = None
    fee_rate_version: Optional[str] = None
    transaction_date: str = ""
    region: str = "US"
    product_spec: str = ""
    attachment: str = ""


@dataclass(frozen=True)
class RefundRecord:
    """退款记录（FR-052 退款成本回转）。"""
    refund_id: str
    order_no: str
    refund_type: str               # 退回可售 / 残次 / 仅退款不退货
    refund_cents: int = 0
    inspection_record: Optional[str] = None
    disposal_record: Optional[str] = None
    cost_return_evidence: Optional[str] = None


# ---------------------------------------------------------------- 输出对象

@dataclass
class ProfitBridge:
    """利润桥（14.1.3）：gross → discount → refund → net → 各项成本 → 贡献利润。"""
    order_no: str
    sku: str
    period: str
    currency: str = "USD"
    status: str = "ok"              # ok / no_rate / stopped
    stop_reason: Optional[str] = None
    gross_sales_cents: int = 0
    discount_cents: int = 0
    refund_cents: int = 0
    net_sales_cents: int = 0
    cogs_usd_cents: Optional[int] = None
    platform_fee_cents: int = 0
    fulfillment_fee_cents: int = 0
    ad_fee_cents: int = 0
    contribution_cents: Optional[int] = None
    contribution_rate: Optional[float] = None     # 百分比（如 35.29）
    fx_used: Optional[dict[str, Any]] = None
    charge_scope: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_no": self.order_no, "sku": self.sku, "period": self.period,
            "currency": self.currency, "status": self.status, "stop_reason": self.stop_reason,
            "gross_sales_cents": self.gross_sales_cents, "discount_cents": self.discount_cents,
            "refund_cents": self.refund_cents, "net_sales_cents": self.net_sales_cents,
            "cogs_usd_cents": self.cogs_usd_cents, "platform_fee_cents": self.platform_fee_cents,
            "fulfillment_fee_cents": self.fulfillment_fee_cents, "ad_fee_cents": self.ad_fee_cents,
            "contribution_cents": self.contribution_cents,
            "contribution_rate": self.contribution_rate,
            "fx_used": self.fx_used, "charge_scope": self.charge_scope,
        }


@dataclass
class DifferenceItem:
    """差异项（14.1.3 / FR-049）：每条差异可回溯到原单号与原记录 ID。"""
    source_order_no: str
    source_record_id: str
    transaction_type: str
    currency: str
    period: str
    expected_cents: int
    actual_cents: int
    difference_cents: int
    unit: str = "USD"
    fee_rate_version: Optional[str] = None
    fee_type: Optional[str] = None
    confirmed_cause: Optional[str] = None
    hypothesis: str = ""
    next_evidence: str = ""
    evidence_source: str = ""
    evidence_completeness: float = 0.0
    deadline: str = "T+7"
    actionability: str = "中"
    sign_semantics: str = ""
    row_expansion_flag: bool = False
    source_record_ids: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = dict(self.__dict__)
        return d
