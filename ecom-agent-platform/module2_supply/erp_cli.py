"""模块二 —— ERP 只读对照命令行（只读快照 → 本地复算 → 与 ERP 建议值对照）。

用法：
  python -X utf8 -m module2_supply.erp_cli --list                    # 列出可算的 SKU
  python -X utf8 -m module2_supply.erp_cli --sku Sony-WH-1000 --verify-all --as-of 2026-12-25
  python -X utf8 -m module2_supply.erp_cli --sku Sony-WH-1000 --verify ERP-14 --verify ERP-15
"""
from __future__ import annotations

import argparse
import sys

from core.settings import get_settings
from module2_supply.erp_mapping import DEFAULT_BUDGET_CNY, build_store_from_erp
from module2_supply.erp_read import ErpReadClient
from module2_supply.replenishment import run_replenishment
from module2_supply.suppliers import build_recommendation, rank_suppliers


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ERP 只读对照（只发 GET，不写回）")
    parser.add_argument("--sku", default="", help="要复算的 SKU")
    parser.add_argument("--as-of", default="2026-12-25", help="观察日 YYYY-MM-DD")
    parser.add_argument("--verify", action="append", default=[], help="已核实合规的供应商 id（ERP-14 形式）")
    parser.add_argument("--verify-all", action="store_true", help="把所有生效报价都视为已核实合规")
    parser.add_argument("--budget", type=float, default=DEFAULT_BUDGET_CNY, help="本地预算参数")
    parser.add_argument("--list", action="store_true", help="列出可算 SKU")
    parser.add_argument("--top", type=int, default=15, help="--list 显示条数")
    args = parser.parse_args(argv)

    with ErpReadClient.from_settings(get_settings()) as client:
        snap = client.snapshot()
        print(f"只读快照：{snap.fetched_at} | {snap.base_url}")
        print("  拉取条数：", snap.raw_counts)
        if args.list or not args.sku:
            rows = client.candidates(snap, limit=args.top)
            print(f"\n可算 SKU（有补货建议行且有生效报价）前 {len(rows)} 条：")
            for r in rows:
                print(f"  {str(r.get('sku')):22} 建议 {str(r.get('suggested_qty')):>6} | 日均 {r.get('daily_sales')} "
                      f"| 生效报价 {r.get('effective_quotes')} 家 | {r.get('store_name')} | {r.get('status_text')}")
            if not args.sku:
                return 0

        bundle = client.bundle(snap, args.sku)
        if bundle.product is None:
            print(f"ERP 中找不到 SKU {args.sku} 的 products 主数据")
            return 2
        if not bundle.quotes:
            print(f"SKU {args.sku} 没有供应商报价")

        verified = set(args.verify)
        if args.verify_all:
            verified |= {
                f"ERP-{q.get('supplier_id')}" for q in bundle.quotes
                if q.get("status") == "effective" and q.get("enabled")
            }

        result = build_store_from_erp(bundle, as_of=args.as_of, verified_suppliers=verified, budget=args.budget)

        print(f"\n=== SKU {args.sku} | 观察日 {args.as_of} | 已核实合规：{sorted(verified) or '无'} ===")
        print("\n【供应商报价（合规需人工核实）】")
        for o in result.supplier_options:
            mark = "✔ 已核实" if o["verified"] else "○ 待核实"
            inc = "" if o["included"] else "（已排除）"
            print(f"  {o['supplier_id']:8} {o['name']:20} 单价 {o['price']} {o['currency']} | 交期 {o['lead_time_days']} 天 "
                  f"| MOQ {o['moq']} | {mark}{inc}")

        rep = run_replenishment(result.store, sku_key=args.sku, as_of=args.as_of, idempotency_key="erp-preview")
        outcome = rep["outcome"]
        calc = rep["calculation"] or {}
        print("\n【本地复算（按 9.2.1）】")
        if outcome["status"] == "stopped":
            print("  停止：", outcome["stop_reason"], "|", outcome["message"])
        else:
            print(f"  日均销量 {calc['daily_avg_sales']} | 目标库存 {calc['target_stock']} | 现存 {calc['on_hand']} | FBA {calc['fba']} "
                  f"| 有效在途 {calc['effective_in_transit']}")
            print(f"  净缺口 {calc['net_gap']} | 建议补货 {calc['suggested_qty']} 件 | 货值 ¥{calc['cargo_value_cny']:,.2f} "
                  f"| 路由 {outcome.get('approval_route')}")
            print(f"  预计到仓 {calc['target_arrival_date']} | 可售 {calc['available_days']} 天 | 预计断货 {calc['stockout_date']} "
                  f"| 断货风险 {calc['stockout_risk']}")

        ref = result.erp_reference
        print("\n【与 ERP 自己的建议值对照】")
        print(f"  ERP suggested_qty={ref['suggested_qty']} | suggested_purchase_date={ref['suggested_purchase_date']} "
              f"| stockout_date={ref['stockout_date']} | daily_sales={ref['daily_sales']} | lead={ref['lead_days']} "
              f"| safety={ref['safety_days']} | moq={ref['moq']}")
        if outcome["status"] != "stopped" and ref.get("suggested_qty") is not None:
            diff = calc["suggested_qty"] - int(ref["suggested_qty"])
            print(f"  差异：本地 {calc['suggested_qty']} − ERP {ref['suggested_qty']} = {diff:+d} 件")

        # 供应商评分
        ranking = rank_suppliers(result.store.suppliers.get(args.sku, []))
        if ranking["ranked"]:
            rec = build_recommendation(ranking["ranked"], ranking["excluded"])
            print("\n【供应商评分】")
            for r in ranking["ranked"]:
                print(f"  {r['supplier_id']:8} {r['name']:20} 得分 {r['score']:6} | 单价 {r['price']} | 交期 {r['lead_time_days']} | MOQ {r['moq']}")
            for e in ranking["excluded"]:
                print(f"  [剔除] {e['supplier_id']:8} {e['name']}（compliance={e['compliance']}）")
            print("  推荐理由：", rec["reason"])
        else:
            print("\n【供应商评分】无合规供应商：", ranking["reason"])

        if result.warnings:
            print("\n【口径差异 / 告警】")
            for w in result.warnings:
                print("  -", w)
        if result.missing:
            print("\n【缺失字段】", result.missing)
        print("\n【数据来源与假设】")
        for p in result.provenance:
            note = f"（{p['note']}）" if p.get("note") else ""
            print(f"  {p['field']}：{p['value']} ← {p['source']} {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
