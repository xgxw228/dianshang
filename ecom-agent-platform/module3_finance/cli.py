"""模块三 利润与对账 —— CLI（快速验收/复算）。"""
from __future__ import annotations

import argparse

from core.money import fmt_cents
from module3_finance.data import load_golden
from module3_finance.service import bridge_view, reconcile_view, sensitivity_view


def _pct(value):
    return "—" if value is None else f"{value}%"


def main() -> None:
    ap = argparse.ArgumentParser(description="利润与对账  CLI")
    ap.add_argument("--sku", default="TEE-BK-M")
    ap.add_argument("--from", dest="date_from", default="2026-08-01")
    ap.add_argument("--to", dest="date_to", default="2026-12-31")
    ap.add_argument("--period", default=None, help="对账周期 YYYY-MM；缺省=全部")
    ap.add_argument("--delta", type=int, default=5000, help="敏感性单因素变动（分）")
    args = ap.parse_args()

    ds = load_golden()
    view = bridge_view(ds, args.sku, args.date_from, args.date_to)
    agg = view["aggregate"]
    print(f"== SKU {args.sku} | {args.date_from} ~ {args.date_to} ==")
    print(f"订单 {len(view['bridges'])} 条；计入合计 {agg['included_count']} 条，排除 {agg['excluded_count']} 条")
    print(f"净销售 {fmt_cents(agg['net_sales_cents'], '$')} | 贡献利润 {fmt_cents(agg['contribution_cents'], '$')} | "
          f"贡献率 {_pct(agg['contribution_rate'])} | 行均值(错误示例) {_pct(agg['naive_avg_rate'])}")
    if agg["note"]:
        print("说明:", agg["note"])
    for b in view["bridges"]:
        if b.status != "ok":
            print(f"  [{b.status}] {b.order_no}: {b.stop_reason}")
    print("\n单订单明细（前 5 条）:")
    for b in view["bridges"][:5]:
        if b.status == "ok":
            print(f"  {b.order_no} 净销售 {fmt_cents(b.net_sales_cents, '$'):>8}  "
                  f"贡献利润 {fmt_cents(b.contribution_cents, '$'):>8}  贡献率 {_pct(b.contribution_rate)}")

    if view["bridges"]:
        base = next((b for b in view["bridges"] if b.status == "ok"), None)
        if base:
            s = sensitivity_view(base, args.delta)
            print(f"\n敏感性（基于 {base.order_no}，单因素 +{fmt_cents(args.delta, '$')}）:")
            for r in s["rows"]:
                print(f"  {r['factor_label']:6} → 利润 {fmt_cents(r['resulting_profit_cents'], '$')} "
                      f"(贡献率 {_pct(r['resulting_contribution_rate'])}) | 责任动作: {r['responsible_action'][:30]}")

    rec = reconcile_view(ds, args.period)
    c = rec["counts"]
    print(f"\n== 对账（周期 {args.period or '全部'}）==")
    print(f"预期键 {c['orders_expected_keys']} | 匹配 {c['matched']} | 行膨胀 {c['row_expansion']} | "
          f"差异 {c['differences']} | 未匹配(预期) {c['unmatched_expected']} | 未匹配(实际) {c['unmatched_actual']} | 阻断 {c['blocked']}")
    print("差异清单（按金额影响排序，前 8 条）:")
    for d in rec["differences"][:8]:
        print(f"  [{d['impact_cents']:>6} 分] {d['source_order_no']} {d['transaction_type']:15} "
              f"预期 {d['expected_cents']:>6} 实际 {d['actual_cents']:>6} 差 {d['difference_cents']:>+6} | "
              f"费率版本={d['fee_rate_version'] or '缺失'} | {d['hypothesis'][:42]}")


if __name__ == "__main__":
    main()
