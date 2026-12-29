"""模块四（广告与经营）的 API 层：指标分组、维度读取、异常下钻、实验单与审批、拒绝与边界。"""
from __future__ import annotations

import csv
import io
import json
from typing import Any

from core.money import fmt_cents, to_cents
from module2_supply.control_plane import AutonomyLevel, IllegalTransition, PolicyDenied
from module2_supply.rbac import PermissionDenied, ROLE_LABELS
from module4_ads import data as m4_data, service as m4_service
from module4_ads.boundary import approval_view as ads_approval_view, execution_sheet_rows
from module4_ads.experiment import demo_experiment

from . import blocks as B

SUBS = {
    "m4_metrics": "指标与加权合计",
    "m4_dimension": "维度读取与诊断",
    "m4_drill": "异常下钻",
    "m4_experiment": "实验单与审批",
    "m4_boundary": "拒绝与边界",
}
MODE_GOLDEN = "内置金样数据"
MODE_UPLOAD = "上传本地 CSV / JSON"
ROLES = ["planner", "buyer", "viewer"]
BIZ_MODES = ["铺货", "精品", "品牌"]
OBJECT_TYPES = ["keyword", "search_term", "campaign", "budget", "placement"]


def _toast(kind: str, text: str, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"toast": {"kind": kind, "text": text}}
    out.update(extra)
    return out


def _init(state: dict) -> None:
    if state.get("m4_dataset") is None:
        state["m4_dataset"] = m4_data.load_golden()
    state.setdefault("m4_mode", MODE_GOLDEN)
    state.setdefault("m4_upload_sig", "")
    if state.get("m4_store") is None:
        store, center = m4_service.new_action_center()
        state["m4_store"] = store
        state["m4_center"] = center
    state.setdefault("m4_role", "planner")
    state.setdefault("m4_autonomy", AutonomyLevel.SEMI_AUTO.value)
    state.setdefault("m4_draft", None)
    state.setdefault("m4_submit_result", None)
    state.setdefault("m4_biz_mode", BIZ_MODES[0])


def _pct(value: Any, suffix: str = "%") -> str:
    return "—" if value is None else f"{value}{suffix}"


def _metric_cells(row: dict[str, Any]) -> dict[str, Any]:
    f = row["funnel"]
    sym = "$" if row.get("currency") == "USD" else ""
    return {
        "曝光": f["impressions"], "点击": f["clicks"], "订单": f["attributed_orders"],
        "花费": fmt_cents(f["spend_cents"], sym), "归因销售": fmt_cents(f["attributed_sales_cents"], sym),
        "CTR": _pct(f["ctr"]), "CPC": _pct(f["cpc"], ""), "CVR": _pct(f["cvr"]),
        "ACOS": _pct(f["acos"]), "ROAS": _pct(f["roas"], ""),
        "null 指标": "、".join(k.upper() for k in f["null_flags"]) or "无",
    }


def _source_blocks(state: dict) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [B.form("m4_source_form", [
        B.field("mode", "数据源", "select", state.get("m4_mode", MODE_GOLDEN),
                options=[MODE_GOLDEN, MODE_UPLOAD], live=True, span=2),
    ], [], live=True, auto_action="m4_set_source", layout="inline")]
    if state.get("m4_mode") == MODE_UPLOAD:
        out.append(B.form("m4_upload_form", [
            B.field("m4_file", "上传广告事实 CSV 或 JSON（含 facts 数组）", "file", None,
                    accept=".csv,.json,text/csv,application/json", span=2),
        ], [B.button("导入文件", "m4_upload")]))
        out.append(B.details("广告事实 CSV 模板（分币整数；keyword/search_term 留空 = null，不拿活动名填充）", [
            B.code(m4_data.ADS_CSV_TEMPLATE, "csv")]))
    ds = state["m4_dataset"]
    cs = "、".join(ds.currencies()) or "—"
    ws = "、".join(str(w) + "天" for w in ds.windows()) or "—"
    out.append(B.caption(f"当前数据源：{ds.source}｜事实 {len(ds.facts)} 条｜活动 {len(ds.campaigns())} 个｜"
                         f"币种 {cs}｜归因窗口 {ws}"))
    return out


def build_page(state: dict, sub: str = "m4_metrics") -> dict[str, Any]:
    _init(state)
    out: list[dict[str, Any]] = [B.hero(
        "MODULE 04 · ADS & GROWTH", "广告与经营 Agent",
        "别被平均数骗了：同币种 + 同归因窗口分组 → 先加金额再相除 → 漏斗诊断给方向不下因果结论 → 单变量实验单只出建议，"
        "预算/竞价/否定词调整一律走审批（ADS-003），本系统不执行外部广告修改。",
        SUBS.get(sub, sub),
    )]
    ds = state["m4_dataset"]
    out.extend(_source_blocks(state))

    if sub == "m4_metrics":
        cls = m4_service.classroom_view()
        out.append(B.markdown("### 课堂漏斗（10000 曝光 / 200 点击 / 20 单 / 花费 $100 / 归因销售 $800）"))
        f = cls["funnel"]
        out.append(B.metrics([("CTR", _pct(f["ctr"])), ("CPC", _pct(f["cpc"], "")), ("CVR", _pct(f["cvr"])),
                              ("ACOS", _pct(f["acos"])), ("ROAS", _pct(f["roas"], ""))]))
        out.append(B.caption("CTR=Σ点击÷Σ曝光；CVR=Σ订单÷Σ点击；CPC=Σ花费÷Σ点击；ACOS=Σ花费÷Σ归因销售；ROAS=Σ归因销售÷Σ花费；分母为 0 返回 null。"))
        w = cls["weighted"]
        out.append(B.markdown("### 加权合计 vs 行均值（两行同窗 USD：花费 100+25，销售 800+50）"))
        out.append(B.metrics([("正确加权合计 ACOS", _pct(w["aggregate"]["acos"])),
                              ("各行 ACOS 算术平均（错误示例）", _pct(w["naive_row_avg_acos"]))]))
        out.append(B.caption(w["note"] + f"｜各行 ACOS：{w['row_acoses']}"))

        out.append(B.markdown("### 按 币种 + 归因窗口 分组（FR-059；7 天与 14 天分开、USD 与 CNY 不相加）"))
        date_min, date_max = ds.date_range()
        date_from = state.get("m4_sum_from", str(date_min))
        date_to = state.get("m4_sum_to", str(date_max))
        store_opts = ["全部"] + ds.stores()
        camp_opts = ["全部"] + ds.campaigns()
        store_sel = state.get("m4_sum_store") if state.get("m4_sum_store") in store_opts else "全部"
        camp_sel = state.get("m4_sum_camp") if state.get("m4_sum_camp") in camp_opts else "全部"
        out.append(B.form("m4_sum_filter", [
            B.field("sum_from", "开始日期", "text", date_from, live=True),
            B.field("sum_to", "结束日期", "text", date_to, live=True),
            B.field("sum_store", "店铺", "select", store_sel, options=store_opts, live=True),
            B.field("sum_camp", "活动", "select", camp_sel, options=camp_opts, live=True),
        ], [], live=True, auto_action="m4_set_filters", layout="inline"))
        summary = m4_service.summary_view(
            ds, date_from=(date_from or "").strip() or None, date_to=(date_to or "").strip() or None,
            store_id=None if store_sel == "全部" else store_sel,
            campaign_id=None if camp_sel == "全部" else camp_sel,
        )
        if summary["groups"]:
            rows = []
            for g in summary["groups"]:
                r = {"币种": g["currency"], "归因窗口(天)": g["attribution_window_days"], "行数": g["fact_count"]}
                r.update(_metric_cells({"funnel": g["metrics"], "currency": g["currency"]}))
                r.update({"加权ACOS": _pct(g["weighted_acos"]), "行均值(错误)": _pct(g["naive_row_avg_acos"]),
                          "窗口成熟度": g["maturity"], "观察截点": g["observation_cutoff"],
                          "成熟度说明": g["maturity_note"]})
                rows.append(r)
            keys = list(rows[0].keys())
            out.append(B.table([{"key": k, "label": k} for k in keys], rows))
        else:
            out.append(B.alert("info", "当前筛选范围内没有可分组的事实。"))
        if summary["blocked"]:
            out.append(B.alert("warning", f"被阻断 {summary['blocked_count']} 条（缺币种/缺归因窗口：阻断金额分析并记录观察截点）"))
            out.append(B.table([{"key": "fact_id", "label": "事实ID"}, {"key": "reason", "label": "阻断原因"},
                                {"key": "observation_cutoff", "label": "观察截点"}], summary["blocked"]))
        out.append(B.caption(summary["note"]))

    elif sub == "m4_dimension":
        out.append(B.markdown("### 维度读取（keywords / search-terms / placement）"))
        dims = ["keywords", "search-terms", "placement"]
        dim = state.get("m4_dim") if state.get("m4_dim") in dims else "keywords"
        camp_opts = ["全部"] + ds.campaigns()
        store_opts = ["全部"] + ds.stores()
        win_opts = ["全部"] + [str(w) for w in ds.windows()]
        ccy_opts = ["全部"] + (ds.currencies() or ["USD"])
        sku_opts = ["全部"] + ds.skus()
        camp2 = state.get("m4_dim_camp") if state.get("m4_dim_camp") in camp_opts else "全部"
        store2 = state.get("m4_dim_store") if state.get("m4_dim_store") in store_opts else "全部"
        win_sel = state.get("m4_dim_win") if state.get("m4_dim_win") in win_opts else "全部"
        ccy_sel = state.get("m4_dim_ccy") if state.get("m4_dim_ccy") in ccy_opts else "全部"
        sku_sel = state.get("m4_dim_sku") if state.get("m4_dim_sku") in sku_opts else "全部"
        out.append(B.form("m4_dim_filter", [
            B.field("dim", "维度", "select", dim, options=dims, live=True),
            B.field("dim_camp", "活动", "select", camp2, options=camp_opts, live=True),
            B.field("dim_store", "店铺", "select", store2, options=store_opts, live=True),
            B.field("dim_win", "归因窗口", "select", win_sel, options=win_opts, live=True),
            B.field("dim_ccy", "币种", "select", ccy_sel, options=ccy_opts, live=True),
            B.field("dim_sku", "SKU", "select", sku_sel, options=sku_opts, live=True),
        ], [], live=True, auto_action="m4_set_filters", layout="inline"))
        dv = m4_service.dimension_view(
            ds, dim, campaign_id=None if camp2 == "全部" else camp2,
            store_id=None if store2 == "全部" else store2,
            window_days=None if win_sel == "全部" else int(win_sel),
            currency=None if ccy_sel == "全部" else ccy_sel,
            sku=None if sku_sel == "全部" else sku_sel,
        )
        out.append(B.caption(dv["note"]))
        if dv["rows"]:
            rows = []
            for r in dv["rows"]:
                row = {"维度值": r["group_label"], "币种": r["currency"],
                       "窗口(天)": r["attribution_window_days"]}
                row.update(_metric_cells(r))
                row["诊断阶段"] = r["diagnosis"]["stage"]
                row["调查方向"] = "；".join(r["diagnosis"]["directions"])
                rows.append(row)
            out.append(B.table([{"key": k, "label": k} for k in rows[0].keys()], rows))
            for r in dv["rows"]:
                inner = [B.markdown("**调查方向：**"), B.list_items(r["diagnosis"]["directions"]),
                         B.markdown("**下一步取数清单：**"), B.list_items(r["diagnosis"]["next_data"])]
                for n in r["diagnosis"]["notes"]:
                    inner.append(B.caption(n))
                if r["funnel"]["null_note"]:
                    inner.append(B.alert("info", r["funnel"]["null_note"]))
                out.append(B.details(f"诊断与下一步取数：{r['group_label']}（{r['diagnosis']['stage']}）", inner))
        else:
            out.append(B.alert("info", "当前筛选条件下没有维度数据。"))
        if dv["blocked"]:
            out.append(B.alert("warning", f"被阻断 {dv['blocked_count']} 条："))
            rows = [{k: (v if isinstance(v, (str, int, float)) or v is None else json.dumps(v, ensure_ascii=False))
                     for k, v in b.items()} for b in dv["blocked"]]
            keys: list[str] = []
            for b in rows:
                for k in b:
                    if k not in keys:
                        keys.append(k)
            out.append(B.table([{"key": k, "label": k} for k in keys], rows))

    elif sub == "m4_drill":
        out.append(B.markdown("### 异常下钻（保持原筛选条件 → 逐级 keywords / search-terms / placement）"))
        camps = ds.campaigns()
        win_opts = ["全部"] + [str(w) for w in ds.windows()]
        ccy_opts = ["全部"] + (ds.currencies() or ["USD"])
        store_opts = ["全部"] + ds.stores()
        sku_opts = ["全部"] + ds.skus()
        date_min, date_max = ds.date_range()
        camp3 = state.get("m4_drill_camp") if state.get("m4_drill_camp") in camps else camps[0]
        win3 = state.get("m4_drill_win") if state.get("m4_drill_win") in win_opts else "全部"
        ccy3 = state.get("m4_drill_ccy") if state.get("m4_drill_ccy") in ccy_opts else "全部"
        store3 = state.get("m4_drill_store") if state.get("m4_drill_store") in store_opts else "全部"
        drill_from = state.get("m4_drill_from", str(date_min))
        drill_to = state.get("m4_drill_to", str(date_max))
        sku3 = state.get("m4_drill_sku") if state.get("m4_drill_sku") in sku_opts else "全部"
        out.append(B.form("m4_drill_filter", [
            B.field("drill_camp", "异常活动", "select", camp3, options=camps, live=True),
            B.field("drill_win", "归因窗口", "select", win3, options=win_opts, live=True),
            B.field("drill_ccy", "币种", "select", ccy3, options=ccy_opts, live=True),
            B.field("drill_store", "店铺", "select", store3, options=store_opts, live=True),
            B.field("drill_from", "开始日期", "text", drill_from, live=True),
            B.field("drill_to", "结束日期", "text", drill_to, live=True),
            B.field("drill_sku", "SKU", "select", sku3, options=sku_opts, live=True),
        ], [], live=True, auto_action="m4_set_filters", layout="inline"))
        dr = m4_service.drill_view(
            ds, camp3, date_from=(drill_from or "").strip() or None, date_to=(drill_to or "").strip() or None,
            store_id=None if store3 == "全部" else store3, sku=None if sku3 == "全部" else sku3,
            window_days=None if win3 == "全部" else int(win3),
            currency=None if ccy3 == "全部" else ccy3,
        )
        out.append(B.alert("info", dr["preserved_note"]))
        sc = dr["scope_summary"]
        f0 = sc["metrics"]
        out.append(B.metrics([("范围内事实", sc["fact_count"]), ("曝光", f0["impressions"]), ("点击", f0["clicks"]),
                              ("ACOS", _pct(f0["acos"])), ("诊断阶段", sc["diagnosis"]["stage"])]))
        out.append(B.caption(f"诊断方向：{'；'.join(sc['diagnosis']['directions'])}｜{dr['scope_summary']['diagnosis']['caveat']}"))
        out.append(B.caption(dr["excluded_note"]))
        for lv, lv_view in dr["levels"].items():
            out.append(B.markdown(f"**{lv_view['dimension_label']}（{lv}）**：{lv_view['note']}"))
            if lv_view["rows"]:
                rows = []
                for r in lv_view["rows"]:
                    row = {"维度值": r["group_label"], "币种": r["currency"],
                           "窗口(天)": r["attribution_window_days"]}
                    row.update(_metric_cells(r))
                    row["诊断阶段"] = r["diagnosis"]["stage"]
                    rows.append(row)
                out.append(B.table([{"key": k, "label": k} for k in rows[0].keys()], rows))
            else:
                out.append(B.caption("该层没有数据。"))

    elif sub == "m4_experiment":
        out.append(B.markdown("### 经营模式差异化决策（FR-065：框架，不是统一阈值）"))
        mode = state.get("m4_biz_mode") if state.get("m4_biz_mode") in BIZ_MODES else BIZ_MODES[0]
        role = state.get("m4_role") if state.get("m4_role") in ROLES else "planner"
        autonomy = state.get("m4_autonomy", AutonomyLevel.SEMI_AUTO.value)
        out.append(B.form("m4_exp_ctx", [
            B.field("biz_mode", "经营模式", "select", mode, options=BIZ_MODES, live=True),
            B.field("role", "当前角色（RBAC，复用模块二）", "select", role,
                    options=[(r, ROLE_LABELS[r]) for r in ROLES], live=True),
            B.field("autonomy", "自治档位（广告写动作一律审批）", "select", autonomy,
                    options=[x.value for x in AutonomyLevel], live=True),
        ], [], live=True, auto_action="m4_set_exp_ctx", layout="inline"))
        md = m4_service.mode_view(mode)
        out.append(B.details(f"{mode}：{md['goal']}", [
            B.markdown("**决策依据：**" + "；".join(md["decision_basis"])),
            B.markdown("**动作建议：**"), B.list_items(md["actions"]),
            B.markdown("**注意：**" + "；".join(md["cautions"])),
            B.caption(md["diff_from_others"] + "｜" + md["note"]),
        ], open=True))
        out.append(B.markdown("### 单变量实验建议单（FR-066 / ADS-003：只出建议，不执行外部修改）"))
        if state.get("m4_draft") is None:
            state["m4_draft"] = demo_experiment(mode)
        d = state["m4_draft"]
        obj_opts = OBJECT_TYPES
        obj_type = d.get("object_type", "keyword")
        if obj_type not in obj_opts:
            obj_type = "keyword"
        out.append(B.form("m4_exp_form", [
            B.field("mode", "", "hidden", mode),
            B.field("object_ref", "实验对象", "text", d.get("object_ref", "kw-tee-mens-cotton")),
            B.field("object_type", "对象类型", "select", obj_type, options=obj_opts, span=2),
            B.field("sole_change", "唯一主改动（只改一个因素）", "text", d.get("sole_change", ""), span=2),
            B.field("current_state", "现状", "text", d.get("current_state", ""), span=2),
            B.field("date_window", "实验日期窗口", "text", d.get("date_window", "2026-12-01 ~ 2026-12-07")),
            B.field("population", "人群 / 流量条件", "text", d.get("population", "")),
            B.field("primary_metric", "主指标（固定）", "text", d.get("primary_metric", "ACOS（同 7 天归因窗口、USD）")),
            B.field("guardrail_metric", "守护指标（固定）", "text", d.get("guardrail_metric", "CTR 不低于 1.5%")),
            B.field("budget_yuan", "预算上限（元）", "number", float(d.get("budget_cap_cents", 15000)) / 100.0, min=1.0, step=10.0),
            B.field("observe_days", "观察天数", "number", int(d.get("observe_days", 7)), min=1, step=1),
            B.field("owner", "负责人", "text", d.get("owner", "广告运营")),
            B.field("stop_line", "停止线（什么证据说明该停止）", "text", d.get("stop_line", ""), span=2),
            B.field("rollback_action", "回退动作", "text", d.get("rollback_action", "")),
            B.field("why", "为什么改", "text", d.get("why", "")),
        ], [B.button("生成 / 校验实验建议单", "m4_generate_experiment")]))
        draft = state.get("m4_draft") or {}
        if draft.get("status") == "rejected":
            out.append(B.alert("error", "实验建议单被拒绝：" + "；".join(draft.get("reasons", []))))
        else:
            out.append(B.table([
                {"key": "experiment_id", "label": "实验单"}, {"key": "object", "label": "对象"},
                {"key": "sole_change", "label": "唯一主改动"}, {"key": "primary_metric", "label": "主指标"},
                {"key": "guardrail_metric", "label": "守护指标"}, {"key": "budget", "label": "预算上限"},
                {"key": "stop_line", "label": "停止线"}, {"key": "rollback_action", "label": "回退动作"},
                {"key": "owner", "label": "负责人"}, {"key": "observe_days", "label": "观察天数"},
                {"key": "executable", "label": "可执行"},
            ], [{"experiment_id": draft.get("experiment_id"),
                 "object": f"{draft.get('object_type')} / {draft.get('object_ref')}",
                 "sole_change": draft.get("sole_change"), "primary_metric": draft.get("primary_metric"),
                 "guardrail_metric": draft.get("guardrail_metric"),
                 "budget": fmt_cents(draft.get("budget_cap_cents"), "¥"),
                 "stop_line": draft.get("stop_line"), "rollback_action": draft.get("rollback_action"),
                 "owner": draft.get("owner"), "observe_days": draft.get("observe_days"),
                 "executable": "否（只出建议单，需审批 + 人工在广告后台执行）"}]))
            out.append(B.caption(draft.get("boundary_note", "")))
            out.append(B.caption("干扰与观察限制标注：" + "；".join(draft.get("interference_notes", []))))
            out.append(B.actions([B.button("提交审批（进入模块二控制面）", "m4_submit_experiment")]))
            sub_res = state.get("m4_submit_result")
            if sub_res:
                if sub_res.get("error"):
                    out.append(B.alert("error", f"提交被拒：{sub_res['error']}"))
                else:
                    out.append(B.alert("success",
                                       f"已提交：{sub_res['approval_id']}｜提交回执（提交时状态 {sub_res['state']}）｜路由 {sub_res.get('route')}｜"
                                       f"风险 {sub_res.get('risk_level')}｜审批人 {'、'.join(sub_res.get('required_approvers', []))}"
                                       + ("（幂等重放，未重复建单）" if sub_res.get("idempotent_replay") else "")))
                    out.append(B.caption(sub_res.get("reason") or sub_res.get("boundary_note", "")))

        store = state["m4_store"]
        center = state["m4_center"]
        ap = ads_approval_view(store, center)
        out.append(B.markdown("**广告审批单（同一套审批状态机 + 动作账本 + RBAC）**"))
        if ap["approvals"]:
            out.append(B.table([
                {"key": "id", "label": "审批单"}, {"key": "obj", "label": "对象"}, {"key": "state", "label": "状态"},
                {"key": "risk", "label": "风险"}, {"key": "route", "label": "路由"},
                {"key": "req", "label": "需审批人"}, {"key": "ok", "label": "已批准"},
                {"key": "rej", "label": "拒绝人"}, {"key": "op", "label": "执行人"}, {"key": "at", "label": "执行时间"},
            ], [{"id": a["approval_id"], "obj": a["object_ref"], "state": a["state"], "risk": a.get("risk"),
                 "route": a.get("route"), "req": "、".join(a["required_approvers"]),
                 "ok": "、".join(a["approved_by"]) or "—", "rej": a.get("rejected_by") or "—",
                 "op": (a.get("execution") or {}).get("operator", "—"),
                 "at": (a.get("execution") or {}).get("confirmed_at", "—")} for a in ap["approvals"]]))
            for a in ap["approvals"]:
                if a["state"] == "PENDING":
                    pending_opts = a.get("required_approvers") or ["planner"]
                    out.append(B.details(f"处理待审批：{a['approval_id']}（{a['object_ref']}）", [
                        B.form(f"m4_approval_form_{a['approval_id']}", [
                            B.field("approval_id", "", "hidden", a["approval_id"]),
                            B.field("approver", "审批人", "select", pending_opts[0], options=pending_opts),
                        ], [B.button("批准", "m4_approve"), B.button("拒绝", "m4_reject", kind="danger")], layout="inline")
                    ], open=True))
                elif a["state"] == "APPROVED":
                    out.append(B.details(f"已批准待人工执行：{a['approval_id']}（本系统不执行外部广告修改）", [
                        B.form(f"m4_confirm_form_{a['approval_id']}", [
                            B.field("approval_id", "", "hidden", a["approval_id"]),
                            B.field("operator", "执行人", "text", "广告运营"),
                            B.field("note", "执行备注（广告后台操作说明）", "text", "", span=2),
                        ], [B.button("确认已在广告后台人工执行", "m4_confirm_executed")])
                    ]))
        else:
            out.append(B.caption("还没有广告审批单：生成实验建议单后点「提交审批」。"))
        sheet_rows = execution_sheet_rows(store, center)
        if sheet_rows:
            out.append(B.markdown("**人工执行单导出（只导出文件，不调用外部广告接口）**"))
            out.append(B.caption(f"共 {len(sheet_rows)} 条审批单（含状态/执行人/执行时间列）；运营照单在广告后台执行后，"
                                 "回来点「确认已在广告后台人工执行」回填。导出动作记入动作账本。"))
            out.append(B.actions([
                B.button("导出执行单 CSV", "m4_export", {"format": "csv"}, kind="default"),
                B.button("导出执行单 JSON", "m4_export", {"format": "json"}, kind="default"),
            ]))
        if ap["ledger"]:
            rename = {"record_id": "记录ID", "action_type": "动作类型", "object_ref": "对象",
                      "risk_level": "风险", "outcome": "结果", "approval_id": "审批单",
                      "policy_version": "策略版本", "created_at": "时间"}
            cols = [{"key": k, "label": rename.get(k, k)} for k in ap["ledger"][0].keys()]
            out.append(B.details(f"广告动作账本（{len(ap['ledger'])} 条）", [
                B.table(cols, [{k: ("" if v is None else str(v)) for k, v in row.items()} for row in ap["ledger"]])]))

    elif sub == "m4_boundary":
        out.append(B.markdown("### 拒绝与阻断（FR-071 / FR-072）"))
        bv = m4_service.boundary_view()
        out.append(B.list_items(bv["boundary_rules"]))
        out.append(B.table([{"key": "case", "label": "场景"}, {"key": "decision", "label": "判定"},
                            {"key": "reason", "label": "原因"}, {"key": "alternative", "label": "替代建议"}],
                           [{"case": c["case"], "decision": c.get("decision", ""), "reason": c.get("reason", ""),
                             "alternative": (c.get("alternative") if isinstance(c.get("alternative"), str)
                                             else (c.get("alternative") or {}).get("action", ""))}
                            for c in bv["cases"]]))
        out.append(B.caption("拒绝未批准的竞价 / 预算 / 否定词修改；即使批准，本系统也只记录审批、由人工在广告后台执行。"
                             "归因/币种缺失必须阻断；样本不足只给继续观察 + 预算上限（风险约束，不是统计结论）。"))
    return B.page(SUBS.get(sub, sub), out)


# ----------------------------- 动作 -----------------------------

def act_set_source(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    mode = p.get("mode") or MODE_GOLDEN
    state["m4_mode"] = mode
    if mode == MODE_GOLDEN and state.get("m4_upload_sig"):
        state["m4_dataset"] = m4_data.load_golden()
        state["m4_upload_sig"] = ""
    return {}


def act_upload(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    file = p.get("m4_file") or {}
    if not isinstance(file, dict) or not file.get("content"):
        return _toast("warning", "请先选择要上传的 CSV / JSON 文件。")
    name = str(file.get("filename") or "upload")
    try:
        state["m4_dataset"] = m4_data.load_uploaded(name, str(file.get("content")))
        state["m4_upload_sig"] = name
        state["m4_mode"] = MODE_UPLOAD
        return _toast("success", f"已导入：{name}")
    except Exception as exc:  # noqa: BLE001
        return _toast("error", f"导入失败：{exc}")


def act_set_filters(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    mapping = {
        "sum_from": "m4_sum_from", "sum_to": "m4_sum_to", "sum_store": "m4_sum_store", "sum_camp": "m4_sum_camp",
        "dim": "m4_dim", "dim_camp": "m4_dim_camp", "dim_store": "m4_dim_store", "dim_win": "m4_dim_win",
        "dim_ccy": "m4_dim_ccy", "dim_sku": "m4_dim_sku",
        "drill_camp": "m4_drill_camp", "drill_win": "m4_drill_win", "drill_ccy": "m4_drill_ccy",
        "drill_store": "m4_drill_store", "drill_from": "m4_drill_from", "drill_to": "m4_drill_to",
        "drill_sku": "m4_drill_sku",
    }
    for k, sk in mapping.items():
        if k in p and p[k] is not None:
            state[sk] = p[k]
    return {}


def act_set_exp_ctx(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    changed_mode = False
    if p.get("biz_mode") in BIZ_MODES:
        if p["biz_mode"] != state.get("m4_biz_mode"):
            changed_mode = True
        state["m4_biz_mode"] = p["biz_mode"]
    if p.get("role") in ROLES:
        state["m4_role"] = p["role"]
    if p.get("autonomy"):
        state["m4_autonomy"] = p["autonomy"]
    if changed_mode and state.get("m4_draft") is None:
        state["m4_draft"] = demo_experiment(state["m4_biz_mode"])
    return {}


def act_generate_experiment(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    d = state.get("m4_draft") or {}
    mode = p.get("mode") or state.get("m4_biz_mode") or BIZ_MODES[0]
    try:
        budget_yuan = float(p.get("budget_yuan") or 0)
        observe_days = int(float(p.get("observe_days") or 7))
    except (TypeError, ValueError):
        return _toast("error", "预算上限 / 观察天数必须是数字。")
    payload = {
        "experiment_id": d.get("experiment_id", "EXP-ADS-2026-001"),
        "object_type": p.get("object_type") or "keyword",
        "object_ref": p.get("object_ref") or "",
        "current_state": p.get("current_state") or "",
        "sole_change": p.get("sole_change") or "",
        "date_window": p.get("date_window") or "",
        "population": p.get("population") or "",
        "primary_metric": p.get("primary_metric") or "",
        "guardrail_metric": p.get("guardrail_metric") or "",
        "budget_cap_cents": to_cents(budget_yuan),
        "stop_line": p.get("stop_line") or "",
        "owner": p.get("owner") or "",
        "rollback_action": p.get("rollback_action") or "",
        "observe_days": observe_days,
        "why": p.get("why") or "",
        "mode": mode,
    }
    res = m4_service.experiment_view(payload=payload)
    state["m4_draft"] = res
    state["m4_submit_result"] = None
    if res.get("status") == "rejected":
        return _toast("warning", "实验建议单被拒绝：" + "；".join(res.get("reasons", [])))
    return _toast("success", "实验建议单已生成并通过校验（只出建议，不执行外部修改）。")


def act_submit_experiment(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    draft = state.get("m4_draft")
    if not draft:
        return _toast("warning", "请先生成实验建议单。")
    role = state.get("m4_role", "planner")
    autonomy = state.get("m4_autonomy", AutonomyLevel.SEMI_AUTO.value)
    try:
        state["m4_submit_result"] = state["m4_center"].submit(draft, role=role, autonomy=autonomy)
    except (PermissionDenied, PolicyDenied, ValueError) as exc:
        state["m4_submit_result"] = {"error": str(exc)}
        return _toast("error", f"提交被拒：{exc}")
    return {}


def act_approve(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    role = state.get("m4_role", "planner")
    try:
        state["m4_center"].approve(str(p.get("approval_id")), str(p.get("approver") or ""), role=role)
    except (PermissionDenied, IllegalTransition) as exc:
        return _toast("error", str(exc))
    return _toast("success", f"{p.get('approver')} 已批准 {p.get('approval_id')}")


def act_reject(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    role = state.get("m4_role", "planner")
    try:
        state["m4_center"].reject(str(p.get("approval_id")), str(p.get("approver") or ""), role=role)
    except (PermissionDenied, IllegalTransition) as exc:
        return _toast("error", str(exc))
    return _toast("warning", f"{p.get('approver')} 已拒绝 {p.get('approval_id')}")


def act_confirm_executed(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    role = state.get("m4_role", "planner")
    try:
        state["m4_center"].confirm_manual_executed(str(p.get("approval_id")), role=role,
                                                   note=str(p.get("note") or ""),
                                                   operator=str(p.get("operator") or ""))
    except (PermissionDenied, IllegalTransition) as exc:
        return _toast("error", str(exc))
    return _toast("success", f"已确认人工执行 {p.get('approval_id')}")


def act_export(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    store = state["m4_store"]
    center = state["m4_center"]
    rows = execution_sheet_rows(store, center)
    if not rows:
        return _toast("warning", "还没有可导出的审批单。")
    fmt = str(p.get("format") or "csv").lower()
    ids = [r["审批单"] for r in rows]
    if fmt == "json":
        content = json.dumps(rows, ensure_ascii=False, indent=2)
        filename, mime = "广告人工执行单.json", "application/json"
    else:
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
        content = "\ufeff" + buf.getvalue()
        filename, mime = "广告人工执行单.csv", "text/csv"
    center.log_execution_sheet_export(ids, format=fmt)
    return {"download": {"filename": filename, "mime": mime, "content": content},
            "toast": {"kind": "success", "text": f"已导出 {len(rows)} 条执行单（{fmt.upper()}），导出动作已记入动作账本。"}}


ACTIONS = {
    "m4_set_source": act_set_source,
    "m4_upload": act_upload,
    "m4_set_filters": act_set_filters,
    "m4_set_exp_ctx": act_set_exp_ctx,
    "m4_generate_experiment": act_generate_experiment,
    "m4_submit_experiment": act_submit_experiment,
    "m4_approve": act_approve,
    "m4_reject": act_reject,
    "m4_confirm_executed": act_confirm_executed,
    "m4_export": act_export,
}
