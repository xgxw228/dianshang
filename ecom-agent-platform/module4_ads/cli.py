"""模块四 广告与经营 —— CLI（快速验收/复算）。"""
from __future__ import annotations

import argparse

from module2_supply.rbac import PermissionDenied
from module2_supply.control_plane import AutonomyLevel, IllegalTransition
from module4_ads.boundary import AdsActionCenter
from module4_ads.data import load_golden
from module4_ads.experiment import demo_experiment
from module4_ads.service import (
    boundary_view,
    classroom_view,
    dimension_view,
    drill_view,
    new_action_center,
    summary_view,
)


def _print_metrics(tag: str, m: dict) -> None:
    print(f"  {tag}: CTR {m['ctr']}% | CPC {m['cpc']} | CVR {m['cvr']}% | ACOS {m['acos']}% | ROAS {m['roas']}"
          + (f" | null: {m['null_flags']}" if m["null_flags"] else ""))


def main() -> None:
    ap = argparse.ArgumentParser(description="广告与经营 CLI")
    ap.add_argument("--campaign", default="C-ADS-TEE-KW")
    ap.add_argument("--dimension", default="keywords", choices=["keywords", "search-terms", "placement"])
    ap.add_argument("--window", dest="window_days", type=int, default=7)
    ap.add_argument("--currency", default="USD")
    ap.add_argument("--from", dest="date_from", default="2026-12-01")
    ap.add_argument("--to", dest="date_to", default="2026-12-31")
    ap.add_argument("--flow", action="store_true", help="演示广告建议单 → 模块二控制面审批流转（内存）")
    args = ap.parse_args()

    ds = load_golden()
    print(f"== 数据源：{ds.source}（{len(ds.facts)} 条事实）==")

    cls = classroom_view()["funnel"]
    print("\n[FR-057] 课堂漏斗 10000 曝光 / 200 点击 / 20 单 / 花费 100 USD / 归因销售 800 USD:")
    _print_metrics("结果", cls)

    cv = classroom_view()["weighted"]
    print("\n[FR-058] 两行加权合计 (100+25)/(800+50):")
    print(f"  合计 ACOS = {cv['aggregate']['acos']}% | 行均值(错误示例) = {cv['naive_row_avg_acos']}% | 行 ACOS = {cv['row_acoses']}")

    s = summary_view(ds, date_from=args.date_from, date_to=args.date_to)
    print(f"\n[FR-059] 分组（{s['scope_facts']} 条事实，阻断 {s['blocked_count']} 条）:")
    for g in s["groups"]:
        _print_metrics(f"{g['currency']} / {g['attribution_window_days']}d / {g['fact_count']} 行 / {g['maturity']}",
                       g["metrics"])
        if g["maturity"] != "已成熟":
            print(f"    窗口说明: {g['maturity_note']}")
        if g["weighted_note"]:
            print(f"    加权 {g['weighted_acos']}% vs 行均值 {g['naive_row_avg_acos']}%（权重来自销售）")
    for b in s["blocked"]:
        print(f"  阻断 {b['fact_id']}: {b['reason']} | 观察截点 {b['observation_cutoff']}")

    dv = dimension_view(ds, args.dimension, date_from=args.date_from, date_to=args.date_to,
                        campaign_id=args.campaign, window_days=args.window_days, currency=args.currency)
    print(f"\n[FR-060] 维度 {args.dimension}（{dv['note']}）:")
    for r in dv["rows"]:
        _print_metrics(f"{r['group_label']} [{r['currency']}/{r['attribution_window_days']}d] "
                       f"阶段={r['diagnosis']['stage']}", r["funnel"])
        print(f"    方向: {'；'.join(r['diagnosis']['directions'])}")

    dr = drill_view(ds, args.campaign, date_from=args.date_from, date_to=args.date_to,
                    window_days=args.window_days, currency=args.currency)
    print(f"\n[FR-061] 异常活动 {args.campaign} 下钻（{dr['preserved_note']}）:")
    print(f"  范围汇总: {dr['scope_summary']['fact_count']} 条；诊断: {dr['scope_summary']['diagnosis']['stage']}；"
          f"排除 {dr['excluded_facts_outside_filters']} 条（{dr['excluded_note']}）")
    for lv, view in dr["levels"].items():
        print(f"  - {lv}: {len(view['rows'])} 组")

    exp = demo_experiment()
    print(f"\n[FR-066] 实验单 {exp['experiment_id']}（{exp['object_ref']}）:")
    print(f"  唯一主改动: {exp['sole_change']}")
    print(f"  主指标: {exp['primary_metric']} | 守护: {exp['guardrail_metric']}")
    print(f"  预算上限: {exp['budget_cap_cents']} 分 | 停止线: {exp['stop_line']} | 回退: {exp['rollback_action']}")
    print(f"  干扰标注: {len(exp['interference_notes'])} 条 | executable={exp['executable']}")

    print("\n[FR-071] 拒绝/阻断示例:")
    for c in boundary_view()["cases"]:
        print(f"  - {c['case']}: {c['decision']} | {c.get('reason', '')[:60]}")

    if args.flow:
        store, center = new_action_center()
        print("\n[ADS-003] 审批流转（复用模块二控制面，内存演示）:")
        sub = center.submit(exp, role="planner", autonomy=AutonomyLevel.AUTONOMOUS)
        print(f"  提交（planner / 全自动档）→ {sub['approval_id']} state={sub['state']} "
              f"route={sub['route']} 审批人={sub['required_approvers']} executable={sub['executable']}")
        print(f"  策略说明: {sub['reason']}")
        try:
            center.submit(exp, role="viewer")
        except PermissionDenied as exc:
            print(f"  越权拦截（viewer 提交）: {exc}")
        try:
            center.approve(sub["approval_id"], "运营负责人", role="buyer")
        except PermissionDenied as exc:
            print(f"  越权拦截（buyer 审批）: {exc}")
        try:
            center.approve(sub["approval_id"], "路人甲", role="planner")
        except IllegalTransition as exc:
            print(f"  越权审批人拦截: {exc}")
        r = center.approve(sub["approval_id"], "运营负责人", role="planner")
        print(f"  批准 → state={r['state']} | {r['boundary_note']}")
        done = center.confirm_manual_executed(sub["approval_id"], role="planner")
        print(f"  人工确认已在广告后台执行 → state={done['state']} system_executed_external_change={done['system_executed_external_change']}")


if __name__ == "__main__":
    main()
