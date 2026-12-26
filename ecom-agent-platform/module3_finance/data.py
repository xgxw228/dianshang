"""模块三 利润与对账 —— 金样数据加载与本地 CSV/JSON 导入。"""
from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Optional, TypeVar

from module3_finance.models import (
    FeeRateVersion,
    FxQuote,
    OrderEconomics,
    RefundRecord,
    SettlementLine,
)

GOLDEN_PATH = Path(__file__).parent / "data" / "golden_finance.json"
T = TypeVar("T")

ORDERS_CSV_TEMPLATE = (
    "order_no,sku,order_date,period,currency,gross_sales_cents,discount_cents,refund_cents,"
    "cogs_cny_cents,fx_rate,fx_source,fx_date,platform_fee_cents,fulfillment_fee_cents,ad_fee_cents\n"
    "SO-DEMO-0001,TEE-BK-M,2026-08-03,2026-08,USD,2600,130,0,3800,7.10,BOC 月度中间价,2026-08-01,371,420,50\n"
)

SETTLEMENTS_CSV_TEMPLATE = (
    "record_id,order_no,transaction_type,currency,period,amount_cents,sign_semantics,fee_type,"
    "fee_rate_version,transaction_date,region,product_spec,attachment\n"
    "STL-DEMO-0001,SO-DEMO-0001,sale,USD,2026-08,2470,收入为正/扣款为负,,,2026-08-03,US,M,平台结算明细.pdf\n"
    "STL-DEMO-0002,SO-DEMO-0001,platform_fee,USD,2026-08,-371,收入为正/扣款为负,referral,US-REF-2026-V1,2026-08-03,US,M,平台费用明细.pdf\n"
)


@dataclass
class FinanceDataset:
    orders: list[OrderEconomics]
    settlements: list[SettlementLine]
    fee_rate_versions: list[FeeRateVersion]
    refunds: list[RefundRecord]
    fx_history: list[dict[str, Any]]
    meta: dict[str, Any]
    source: str = "内置金样数据（文档课堂基准 + 金样订单）"

    def skus(self) -> list[str]:
        seen: list[str] = []
        for o in self.orders:
            if o.sku not in seen:
                seen.append(o.sku)
        return seen

    def orders_for(self, sku: str, date_from: Optional[str] = None, date_to: Optional[str] = None) -> list[OrderEconomics]:
        out = [o for o in self.orders if o.sku == sku]
        if date_from:
            out = [o for o in out if o.order_date >= date_from]
        if date_to:
            out = [o for o in out if o.order_date <= date_to]
        return sorted(out, key=lambda o: (o.order_date, o.order_no))

    def orders_by_no(self) -> dict[str, OrderEconomics]:
        return {o.order_no: o for o in self.orders}

    def periods(self) -> list[str]:
        return sorted({o.period for o in self.orders} | {s.period for s in self.settlements})

    def fx_for_date(self, date: str) -> Optional[dict[str, Any]]:
        for row in self.fx_history:
            if row.get("date") == date:
                return row
        return None


# ---------------------------------------------------------------- dict → dataclass

def _filter_kwargs(cls: type[T], raw: dict[str, Any]) -> dict[str, Any]:
    allowed = {f.name for f in fields(cls)}
    return {k: v for k, v in raw.items() if k in allowed}


def _build(cls: type[T], rows: list[dict[str, Any]]) -> list[T]:
    return [cls(**_filter_kwargs(cls, r)) for r in rows]


def _to_optional_int(v: Any) -> Optional[int]:
    if v is None:
        return None
    s = str(v).strip()
    if s == "":
        return None
    return int(float(s))


def _to_int(v: Any, default: int = 0) -> int:
    if v is None:
        return default
    s = str(v).strip()
    if s == "":
        return default
    return int(float(s))


def dataset_from_dict(raw: dict[str, Any], *, source: str = "导入的 JSON 数据集") -> FinanceDataset:
    if "orders" not in raw:
        raise ValueError("JSON 数据集缺少 orders 字段（需按 golden_finance.json 结构）")
    return FinanceDataset(
        orders=_build(OrderEconomics, raw.get("orders") or []),
        settlements=_build(SettlementLine, raw.get("settlements") or []),
        fee_rate_versions=_build(FeeRateVersion, raw.get("fee_rate_versions") or []),
        refunds=_build(RefundRecord, raw.get("refunds") or []),
        fx_history=list(raw.get("fx_history") or []),
        meta=dict(raw.get("meta") or {}),
        source=source,
    )


def load_dataset_from_dict(raw: dict[str, Any], *, source: str = "导入的 JSON 数据集") -> FinanceDataset:
    return dataset_from_dict(raw, source=source)


# ---------------------------------------------------------------- 金样

def load_golden() -> FinanceDataset:
    raw = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    ds = dataset_from_dict(raw, source="内置金样数据（文档课堂基准 + 金样订单）")
    ds.fx_history = list(raw.get("fx_history") or [])
    return ds


# ---------------------------------------------------------------- CSV 导入

def parse_orders_csv(text: str) -> list[OrderEconomics]:
    """订单经济 CSV → OrderEconomics。缺少列按默认值；cogs_cny_cents 留空 = 缺成本。"""
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if not reader.fieldnames:
        raise ValueError("CSV 为空或没有表头")
    required = {"order_no", "sku", "order_date", "period"}
    missing = required - set(reader.fieldnames)
    if missing:
        raise ValueError(f"订单 CSV 缺少必要列: {sorted(missing)}")
    out: list[OrderEconomics] = []
    for row in reader:
        if not (row.get("order_no") or "").strip():
            continue
        out.append(OrderEconomics(
            order_no=row["order_no"].strip(),
            sku=row["sku"].strip(),
            order_date=row["order_date"].strip(),
            period=row["period"].strip(),
            currency=(row.get("currency") or "USD").strip() or "USD",
            gross_sales_cents=_to_int(row.get("gross_sales_cents")),
            discount_cents=_to_int(row.get("discount_cents")),
            refund_cents=_to_int(row.get("refund_cents")),
            cogs_cny_cents=_to_optional_int(row.get("cogs_cny_cents")),
            fx_rate=(row.get("fx_rate") or "").strip() or None,
            fx_source=(row.get("fx_source") or "").strip() or None,
            fx_date=(row.get("fx_date") or "").strip() or None,
            platform_fee_cents=_to_int(row.get("platform_fee_cents")),
            fulfillment_fee_cents=_to_int(row.get("fulfillment_fee_cents")),
            ad_fee_cents=_to_int(row.get("ad_fee_cents")),
        ))
    return out


def parse_settlements_csv(text: str) -> list[SettlementLine]:
    """结算明细 CSV → SettlementLine（amount_cents 带符号：收入为正、扣款为负）。"""
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if not reader.fieldnames:
        raise ValueError("CSV 为空或没有表头")
    required = {"record_id", "order_no", "transaction_type", "currency", "period", "amount_cents"}
    missing = required - set(reader.fieldnames)
    if missing:
        raise ValueError(f"结算明细 CSV 缺少必要列: {sorted(missing)}")
    out: list[SettlementLine] = []
    for row in reader:
        if not (row.get("record_id") or "").strip():
            continue
        out.append(SettlementLine(
            record_id=row["record_id"].strip(),
            order_no=row["order_no"].strip(),
            transaction_type=row["transaction_type"].strip(),
            currency=row["currency"].strip(),
            period=row["period"].strip(),
            amount_cents=_to_int(row.get("amount_cents")),
            sign_semantics=(row.get("sign_semantics") or "").strip(),
            fee_type=(row.get("fee_type") or "").strip() or None,
            fee_rate_version=(row.get("fee_rate_version") or "").strip() or None,
            transaction_date=(row.get("transaction_date") or "").strip(),
            region=(row.get("region") or "US").strip() or "US",
            product_spec=(row.get("product_spec") or "").strip(),
            attachment=(row.get("attachment") or "").strip(),
        ))
    return out


def load_uploaded(name: str, content: bytes, *, base: Optional[FinanceDataset] = None) -> FinanceDataset:
    """导入本地文件：JSON（完整金样结构）或 CSV（订单经济 / 结算明细，缺失部分沿用金样）。"""
    base = base or load_golden()
    lower = name.lower()
    if lower.endswith(".json"):
        raw = json.loads(content.decode("utf-8-sig"))
        ds = dataset_from_dict(raw, source=f"导入文件：{name}")
        return ds
    if lower.endswith(".csv"):
        text = content.decode("utf-8-sig")
        header = text.splitlines()[0] if text.strip() else ""
        cols = {c.strip().lstrip("\ufeff") for c in header.split(",")}
        if "record_id" in cols:
            settlements = parse_settlements_csv(text)
            return FinanceDataset(
                orders=base.orders, settlements=settlements,
                fee_rate_versions=base.fee_rate_versions, refunds=base.refunds,
                fx_history=base.fx_history, meta=base.meta,
                source=f"金样订单 + 导入结算明细：{name}",
            )
        if "order_no" in cols and "gross_sales_cents" in cols:
            orders = parse_orders_csv(text)
            return FinanceDataset(
                orders=orders, settlements=[],
                fee_rate_versions=base.fee_rate_versions, refunds=base.refunds,
                fx_history=base.fx_history, meta=base.meta,
                source=f"导入订单经济：{name}（未随附结算明细，对账将全部显示应结未结）",
            )
        raise ValueError("CSV 需为「订单经济」（含 gross_sales_cents）或「结算明细」（含 record_id）模板")
    raise ValueError("仅支持 .json / .csv 文件")
