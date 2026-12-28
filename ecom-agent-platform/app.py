"""跨境电商 Agent 平台 —— Streamlit Web 入口（选品调研 / 供应链计划 / 利润对账 / 广告经营）。

运行：
    streamlit run app.py
说明：
- 左侧功能栏按模块分组导航（选品调研 / 供应链计划 / 利润对账 / 广告经营），子页面直接进入；
  侧栏底部可一键清空本地缓存（内存 + 结果缓存 + 品牌缓存）。
- 模块一：输入自然语言或关键词 → 意图识别 → 9 步调研 Pipeline / 单工具 / 通用问答；
  真实抓取优先，失败自动用演示数据兜底并明确标记「演示数据 / 低置信度」；结果缓存 6 小时。
- 模块二：金样演示数据（或 ERP 只读快照）+ 6 个子页面（补货计算 / 供应商选择 / 采购单与审批 /
  ERP 与到货 / 端到端与恢复 / 审计账本），支持接收模块一「送入供应链计划」的字段（缺失字段手填）。
- 模块三利润对账、模块四广告经营：各自的数据源面板 + 子页面导航，复用模块二控制面 / 账本 / RBAC。
"""
from __future__ import annotations

import hashlib
import html
import json
from datetime import date
from typing import Any

import pandas as pd
import plotly.express as px
import streamlit as st

from core.llm import LLMClient
from core.settings import get_settings
from module1_research.cache import TTLCache
from module1_research.common import fx_table, money
from module1_research.handoff import build_handoff_from_result, build_store_from_handoff
from module1_research.intent import INTENT_LABELS, INTENTS, route
from module1_research.manual_quotes import (
    add_manual_quotes,
    clear_manual_quotes_for_keyword,
    load_manual_quotes,
    lowest_quote,
    manual_quote_cost_usd,
    manual_quotes_path,
    parse_manual_quotes_csv,
    quotes_for_keyword,
    validate_manual_quote,
)
from module1_research.pipeline import STAGE_DEFS, apply_cost_override
from module1_research.tools import (
    ResearchTools,
    annotate_competitor_flags,
    competitor_flag_note,
)
from module2_supply import control_plane, rbac
from module2_supply.control_plane import (
    APPROVERS,
    AutonomyLevel,
    IllegalTransition,
    PolicyDenied,
    approve,
    reject,
)
from module2_supply.erp_mapping import DEFAULT_BUDGET_CNY, build_store_from_erp
from module2_supply.erp_read import ErpReadClient, ErpReadError
from module2_supply.explain import explain_replenishment, explain_run
from module2_supply.orchestrator import resume_run, run_supply_chain, run_to_dict
from module2_supply.purchase import (
    approval_to_dict,
    create_purchase_order,
    execute_purchase_order,
    po_to_dict,
)
from module2_supply.rbac import PermissionDenied, ROLE_LABELS
from module2_supply.replenishment import STOP_REASONS, run_replenishment
from module2_supply.repositories import now_iso
from module2_supply.seed import AS_OF, DEMO_KEY, SCENARIOS, SKU, build_demo_store
from module2_supply.suppliers import build_recommendation, rank_suppliers
from module2_supply.tracking import track_arrival

from module3_finance import data as m3_data, service as m3_service
from module3_finance.bridge import bridge_lines
from module4_ads import data as m4_data, service as m4_service
from module4_ads.boundary import approval_view as ads_approval_view, execution_sheet_rows
from module4_ads.experiment import demo_experiment
from core.money import fmt_cents, to_cents

st.set_page_config(page_title="跨境电商 Agent 平台", page_icon="🛒", layout="wide")

STATUS_ICONS = {"completed": "✅", "failed": "⚠️", "skipped": "⏭️", "pending": "⬜", "running": "⏳"}
DIRECTION_CN = {"up": "上升", "stable": "稳定", "down": "下行"}

# =====================================================================
# 视觉样式 + 左侧功能导航
# =====================================================================

APP_CSS = """
<style>
:root {
  --ink: #0F172A;
  --muted: #64748B;
  --line: #E5EAF3;
  --brand: #2563EB;
  --brand-soft: #EFF6FF;
  --page: #F3F6FB;
}

html, body, .stApp, [data-testid="stAppViewContainer"] {
  font-family: "Inter", "PingFang SC", "HarmonyOS Sans SC", "Microsoft YaHei", "Segoe UI", sans-serif;
  color: var(--ink);
}
[data-testid="stAppViewContainer"] { background: var(--page); }
[data-testid="stMainBlockContainer"] { max-width: 1360px; padding: 1.35rem 2.2rem 3.2rem; }
#MainMenu, footer { visibility: hidden; }
[data-testid="stDecoration"], [data-testid="stStatusWidget"], [data-testid="stToolbarActions"],
[data-testid="stAppDeployButton"], [data-testid="stMainMenu"] { display: none !important; }
header[data-testid="stHeader"] { background: transparent; height: 0; pointer-events: none; }
[data-testid="stToolbar"] { pointer-events: none; }
[data-testid="stToolbar"] button { pointer-events: auto; }
[data-testid="stExpandSidebarButton"] {
  border-radius: 10px; background: #FFFFFF; border: 1px solid var(--line);
  box-shadow: 0 6px 16px -10px rgba(15, 23, 42, .35);
}
[data-testid="stExpandSidebarButton"]:hover { border-color: #BBD6FC; background: #F8FBFF; }

/* ---------- 侧栏 ---------- */
[data-testid="stSidebar"] {
  background: #FFFFFF;
  border-right: 1px solid var(--line);
  box-shadow: 6px 0 30px rgba(15, 23, 42, .035);
}
[data-testid="stSidebarHeader"] { padding: 0.7rem 1rem 0.1rem; height: auto; }
[data-testid="stSidebarContent"] { padding: 0.1rem 0.85rem 1.1rem; }

.side-brand { display: flex; align-items: center; gap: 11px; padding: 4px 6px 14px; }
.brand-logo {
  width: 40px; height: 40px; flex: 0 0 40px; border-radius: 12px;
  display: flex; align-items: center; justify-content: center; font-size: 19px;
  background: linear-gradient(135deg, #2563EB 0%, #0EA5E9 100%);
  box-shadow: 0 8px 18px -8px rgba(37, 99, 235, .65);
}
.brand-name { font-size: 15.5px; font-weight: 750; line-height: 1.25; letter-spacing: -.01em; color: var(--ink); white-space: nowrap; }
.brand-sub { margin-top: 2px; font-size: 10.5px; color: #94A3B8; letter-spacing: .02em; white-space: nowrap; }

.st-key-nav { gap: 1px !important; }
.st-key-nav [data-testid="stElementContainer"] { margin: 0 !important; }
.st-key-nav > [data-testid="stElementContainer"]:has(.nav-section) { height: 38px; flex: 0 0 38px; }
.st-key-nav .stButton { margin: 0 !important; }
.nav-section {
  display: flex; align-items: center; gap: 7px;
  padding: 14px 10px 4px; font-size: 11px; font-weight: 700;
  letter-spacing: .12em; color: #94A3B8;
}
.nav-section::before { content: ""; width: 3px; height: 10px; border-radius: 2px; background: #CBD5E1; }

[data-testid="stSidebar"] .st-key-nav button {
  width: 100%; justify-content: flex-start; text-align: left;
  padding: 7px 11px; min-height: 36px; border-radius: 10px;
  border: 1px solid transparent; background: transparent; color: #475569;
  box-shadow: none;
  transition: background .15s ease, color .15s ease, border-color .15s ease;
}
[data-testid="stSidebar"] .st-key-nav button > div { justify-content: flex-start; }
[data-testid="stSidebar"] .st-key-nav button p { font-size: 14px; font-weight: 520; line-height: 1.35; }
[data-testid="stSidebar"] .st-key-nav button:hover { background: #F1F5F9; color: #0F172A; border-color: #E2E8F0; }
[data-testid="stSidebar"] .st-key-nav button[data-testid="stBaseButton-primary"] {
  background: var(--brand-soft); color: #1D4ED8; border-color: #CDE0FD;
  box-shadow: inset 3px 0 0 var(--brand);
}
[data-testid="stSidebar"] .st-key-nav button[data-testid="stBaseButton-primary"]:hover {
  background: #E2EEFF; color: #1D4ED8; border-color: #BBD6FC;
}
[data-testid="stSidebar"] .st-key-nav button[data-testid="stBaseButton-primary"] p { font-weight: 650; color: #1D4ED8; }

.side-cache-label { margin-top: 14px; padding: 12px 8px 2px; border-top: 1px dashed #E2E8F0; font-size: 11px; font-weight: 700; letter-spacing: .1em; color: #94A3B8; }
[data-testid="stSidebar"] .stButton button[data-testid="stBaseButton-secondary"] {
  width: 100%; border-radius: 10px; font-size: 13px; font-weight: 550;
  color: #334155; border-color: #DCE3EE; background: #FFFFFF;
}
[data-testid="stSidebar"] .stButton button[data-testid="stBaseButton-secondary"]:hover {
  border-color: #BBD6FC; color: #1D4ED8; background: #F8FBFF;
}

/* ---------- 页面 Hero ---------- */
.hero {
  position: relative; overflow: hidden; display: flex; align-items: flex-start; justify-content: space-between;
  gap: 18px; margin-bottom: 18px; padding: 20px 24px;
  background: #FFFFFF; border: 1px solid var(--line); border-radius: 18px;
  box-shadow: 0 1px 2px rgba(15, 23, 42, .04), 0 16px 36px -26px rgba(37, 99, 235, .35);
}
.hero::after {
  content: ""; position: absolute; right: -50px; top: -80px; width: 240px; height: 240px; border-radius: 50%;
  background: radial-gradient(circle at center, rgba(37, 99, 235, .16), rgba(14, 165, 233, .04) 55%, transparent 70%);
  pointer-events: none;
}
.hero-main { position: relative; z-index: 1; min-width: 0; }
.hero-eyebrow {
  display: inline-flex; align-items: center; gap: 6px; margin-bottom: 9px; padding: 3px 10px;
  border-radius: 999px; background: var(--brand-soft); border: 1px solid #DBEAFE;
  color: #1D4ED8; font-size: 10.5px; font-weight: 700; letter-spacing: .09em;
}
.hero-title { margin: 0 0 7px; font-size: 26px; line-height: 1.25; font-weight: 750; letter-spacing: -.02em; color: var(--ink); }
.hero-sub { margin: 0; max-width: 860px; font-size: 13.5px; line-height: 1.68; color: var(--muted); }
.hero-page {
  position: relative; z-index: 1; flex-shrink: 0; margin-top: 4px; padding: 6px 13px;
  border-radius: 999px; background: #F8FAFC; border: 1px solid var(--line);
  color: #334155; font-size: 12.5px; font-weight: 600; white-space: nowrap;
}

/* ---------- 指标卡 ---------- */
[data-testid="stMetric"] {
  background: #FFFFFF; border: 1px solid var(--line); border-radius: 14px;
  padding: 13px 16px 12px; min-height: 86px;
  box-shadow: 0 1px 2px rgba(15, 23, 42, .03);
}
[data-testid="stMetricLabel"] p { font-size: 12.5px !important; font-weight: 600; color: #64748B; }
[data-testid="stMetricValue"] { color: var(--ink); font-size: 22px; font-weight: 720; letter-spacing: -.02em; }
[data-testid="stMetricDelta"] { font-size: 12px; }

/* ---------- 表单 / 输入 ---------- */
[data-testid="stForm"] {
  background: #FFFFFF; border: 1px solid var(--line); border-radius: 16px;
  padding: 18px 18px 14px; box-shadow: 0 1px 2px rgba(15, 23, 42, .03);
}
.st-key-m2_ctx, .st-key-m3_ctx, .st-key-m4_ctx {
  background: #FFFFFF; border: 1px solid var(--line); border-radius: 16px;
  padding: 15px 18px 11px; box-shadow: 0 1px 2px rgba(15, 23, 42, .03);
  gap: 0.55rem !important;
}
.st-key-m2_ctx [data-testid="stForm"], .st-key-m3_ctx [data-testid="stForm"], .st-key-m4_ctx [data-testid="stForm"] {
  box-shadow: none; border-color: #EEF2F8;
}
[data-testid="stTextInput"] input, [data-testid="stNumberInput"] input, [data-testid="stTextArea"] textarea { border-radius: 10px !important; }
[data-baseweb="input"], [data-baseweb="base-input"] { border-radius: 10px !important; }
[data-baseweb="select"] > div { border-radius: 10px !important; }

/* ---------- 按钮 ---------- */
[data-testid="stBaseButton-primary"], [data-testid="stBaseButton-primaryFormSubmit"] {
  border-radius: 10px; font-weight: 600;
  box-shadow: 0 10px 20px -12px rgba(37, 99, 235, .65);
}
[data-testid="stBaseButton-secondary"], [data-testid="stBaseButton-secondaryFormSubmit"],
[data-testid="stDownloadButton"] button { border-radius: 10px; font-weight: 550; }

/* ---------- 页内页签（模块一结果视图） ---------- */
[data-testid="stTabs"] [role="tablist"] {
  gap: 4px; padding: 4px; width: fit-content; max-width: 100%; overflow-x: auto;
  background: #E9EEF7; border-radius: 12px; border-bottom: none !important;
  display: flex; align-items: center;
}
[data-testid="stTabs"] [data-testid="stTab"] {
  height: 34px; padding: 0 14px; border-radius: 9px; background: transparent;
  color: #64748B; font-size: 13.5px; cursor: pointer; display: flex; align-items: center;
  border: none; position: relative; transition: background .15s ease, color .15s ease;
}
[data-testid="stTabs"] [data-testid="stTab"] p { font-size: 13.5px !important; font-weight: 550; color: inherit; }
[data-testid="stTabs"] [data-testid="stTab"]:hover { background: rgba(255, 255, 255, .6); color: #334155; }
[data-testid="stTabs"] [data-testid="stTab"][data-selected="true"] {
  background: #FFFFFF; color: #1D4ED8; box-shadow: 0 1px 3px rgba(15, 23, 42, .10);
}
[data-testid="stTabs"] [data-testid="stTab"][data-selected="true"] p { font-weight: 650; color: #1D4ED8; }
[data-testid="stTabs"] .react-aria-SelectionIndicator { display: none !important; }

/* ---------- 内容块 ---------- */
[data-testid="stExpander"] { background: #FFFFFF; border: 1px solid var(--line) !important; border-radius: 12px; overflow: hidden; }
[data-testid="stExpander"] summary p { font-weight: 600; color: #334155; font-size: 13.5px; }
[data-testid="stAlert"] { border-radius: 12px; padding: 0.75rem 0.95rem; }
[data-testid="stDataFrame"] { background: #FFFFFF; border: 1px solid var(--line); border-radius: 12px; overflow: hidden; }
[data-testid="stPlotlyChart"] {
  background: #FFFFFF; border: 1px solid var(--line); border-radius: 14px; padding: 10px 10px 4px;
  box-shadow: 0 1px 2px rgba(15, 23, 42, .03);
}
[data-testid="stCodeBlock"] pre { border-radius: 12px; }
hr { border-color: var(--line) !important; margin: 1rem 0 !important; }

[data-testid="stHeading"], [data-testid="stHeadingWithActionElements"] { margin: 1.15rem 0 0.35rem !important; padding: 0 !important; }
[data-testid="stHeading"] h3, [data-testid="stHeadingWithActionElements"] h3 {
  margin: 0 !important; padding: 0 !important; font-size: 17px !important; font-weight: 700 !important;
  line-height: 1.4 !important; color: var(--ink) !important; letter-spacing: -.01em;
}
.stMarkdown h5 { margin: 1rem 0 0.45rem !important; font-size: 13.5px !important; font-weight: 650 !important; color: #334155 !important; }
[data-testid="stSelectbox"] { max-width: 560px; }
[data-testid="stCaptionContainer"] p, [data-testid="stCaptionContainer"] { color: #7C8BA1; }
</style>
"""

NAV_SECTIONS: list[tuple[str, list[tuple[str, str, str]]]] = [
    ("选品调研", [
        ("m1_research", "🧭", "调研工作台"),
    ]),
    ("供应链计划", [
        ("m2_replenish", "📦", "补货计算"),
        ("m2_supplier", "🏭", "供应商选择"),
        ("m2_purchase", "🧾", "采购单与审批"),
        ("m2_erp", "🚚", "ERP 与到货"),
        ("m2_e2e", "🧩", "端到端与恢复"),
        ("m2_ledger", "📚", "审计账本"),
    ]),
    ("利润对账", [
        ("m3_caliber", "📊", "口径与利润桥"),
        ("m3_sensitivity", "🎚️", "敏感性与穿透"),
        ("m3_reconcile", "⚖️", "结算对账差异"),
        ("m3_refund", "↩️", "退款成本回转"),
    ]),
    ("广告经营", [
        ("m4_metrics", "📈", "指标与加权合计"),
        ("m4_dimension", "🔎", "维度读取与诊断"),
        ("m4_drill", "🧯", "异常下钻"),
        ("m4_experiment", "🧪", "实验单与审批"),
        ("m4_boundary", "🚫", "拒绝与边界"),
    ]),
]
NAV_LABELS = {key: label for _, items in NAV_SECTIONS for key, _, label in items}
DEFAULT_PAGE = "m1_research"


def _inject_styles() -> None:
    st.markdown(APP_CSS, unsafe_allow_html=True)


def _module_hero(tag: str, title: str, subtitle: str, page_label: str) -> None:
    st.markdown(
        '<div class="hero"><div class="hero-main">'
        f'<div class="hero-eyebrow">{html.escape(tag)}</div>'
        f'<div class="hero-title">{html.escape(title)}</div>'
        f'<div class="hero-sub">{html.escape(subtitle)}</div>'
        '</div>'
        f'<div class="hero-page">{html.escape(page_label)}</div>'
        '</div>',
        unsafe_allow_html=True,
    )


def _clear_local_caches() -> None:
    """清内存缓存 + 磁盘结果缓存 + 品牌缓存 + 失败负缓存，并清掉页面上的旧调研结果与交接数据（不动项目文件）。"""
    old_cache = st.session_state.get("m1_cache")
    memory_cleared = old_cache.clear() if old_cache is not None else 0
    st.session_state["m1_cache"] = TTLCache(get_settings().cache_ttl_hours)
    dropped_view = False
    for key in ("m1_last", "m1_handoff"):
        if key in st.session_state:
            del st.session_state[key]
            dropped_view = True
    cleared = ResearchTools(online=False).clear_caches()
    st.success(
        f"已清空：内存 {memory_cleared} 条 / 结果缓存 {cleared['result_cache']} 条 / "
        f"品牌缓存 {cleared['brand_cache']} 条 / 失败负缓存 {cleared['negative_cache']} 条"
        + ("；页面旧结果与交接数据已清除" if dropped_view else "")
    )


def _render_sidebar() -> None:
    st.session_state.setdefault("nav_page", DEFAULT_PAGE)
    current = st.session_state["nav_page"]
    with st.sidebar:
        st.markdown(
            '<div class="side-brand">'
            '<div class="brand-logo">🛒</div>'
            '<div><div class="brand-name">跨境电商 Agent 平台</div>'
            '<div class="brand-sub">Cross-border E-commerce Copilot</div></div>'
            '</div>',
            unsafe_allow_html=True,
        )
        with st.container(key="nav"):
            for section, items in NAV_SECTIONS:
                st.markdown(f'<div class="nav-section">{section}</div>', unsafe_allow_html=True)
                for page_key, icon, label in items:
                    if st.button(f"{icon}  {label}", key=f"nav_{page_key}",
                                 type="primary" if page_key == current else "tertiary",
                                 width="stretch"):
                        st.session_state["nav_page"] = page_key
                        st.rerun()
        st.markdown('<div class="side-cache-label">本地缓存</div>', unsafe_allow_html=True)
        if st.button("清空本地缓存", key="m1_clear_cache",
                     help="清空内存缓存、磁盘结果缓存（6 小时 TTL）、品牌缓存（30 天 TTL）与失败负缓存（10 分钟），并清除页面上的旧调研结果与交接数据；下次点「开始调研」会重新真实抓取"):
            _clear_local_caches()


# =====================================================================
# 模块一
# =====================================================================

def _init_m1_state() -> None:
    if "m1_cache" not in st.session_state:
        st.session_state["m1_cache"] = TTLCache(get_settings().cache_ttl_hours)
    for key in ("m1_last", "m1_handoff"):
        if key not in st.session_state:
            st.session_state[key] = None
    if "m1_manual_quotes" not in st.session_state:
        # 手动报价保存在本地 manual_quotes.json（MANUAL_QUOTES_PATH 可覆盖，off 关闭持久化）
        st.session_state["m1_manual_quotes"] = load_manual_quotes()


def _source_banner(env: dict[str, Any]) -> None:
    badge = "（缓存命中）" if env.get("cached") else ""
    if env.get("is_demo"):
        st.warning(f"⚠️ **演示数据 / 低置信度**：{env.get('note', '')}\n\n来源：{env.get('source')}｜置信度：{env.get('confidence')}｜更新时间：{env.get('updated_at')}{badge}")
    else:
        st.info(f"来源：{env.get('source')}｜置信度：{env.get('confidence')}｜更新时间：{env.get('updated_at')}{badge}\n\n{env.get('note', '')}")


def _render_stage_cards(result: dict[str, Any]) -> None:
    stages = result["stages"]
    for row_start in range(0, len(stages), 3):
        cols = st.columns(3)
        for col, stage in zip(cols, stages[row_start:row_start + 3]):
            env = stage.get("result") or {}
            demo_badge = " `演示`" if stage["status"] == "completed" and env.get("is_demo") else ""
            cached_badge = " `缓存`" if stage["status"] == "completed" and env.get("cached") else ""
            with col:
                with st.container(border=True):
                    st.markdown(f"**{STATUS_ICONS.get(stage['status'], '•')} {stage['index'] + 1}. {stage['label']}**{demo_badge}{cached_badge}")
                    st.caption(stage.get("summary") or "待执行")
                    if stage.get("duration_ms"):
                        st.caption(f"耗时 {stage['duration_ms']} ms")


def _stage_data(result: dict[str, Any], key: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    for s in result["stages"]:
        if s["key"] == key and s["status"] == "completed" and s.get("result"):
            return s["result"], s["result"].get("data")
    return None, None


def _cr5_scope_text(ov: dict[str, Any]) -> str:
    """市场概览品牌集中度的页面口径文案（有未知品牌时明确标为估计值，不改变计算口径）。"""
    note = str(ov.get("brand_concentration_note") or "").strip()
    total = int(ov.get("total_product_count") or 0)
    unknown = int(ov.get("brand_unknown_count") or 0)
    if unknown and total:
        return (f"品牌集中度 CR5 为估计值（基于有品牌的 {total - unknown}/{total} 个商品计算，"
                f"其余 {unknown} 个未计入）：{note}")
    return f"品牌集中度 CR5 口径：{note}" if note else ""


def _brand_coverage_text(comps: list[dict[str, Any]]) -> str:
    """竞品表品牌覆盖说明（不改变抽样，只标明覆盖数与两套排序口径差异）。"""
    total = len(comps)
    unknown = sum(1 for c in comps if str(c.get("brand") or "").strip() in ("", "未知品牌"))
    return (f"品牌覆盖 {total - unknown}/{total}：未知品牌为搜索结果未提供、且不在品牌补抓样本内，未猜测填充；"
            "竞品按预估销量排序，品牌补抓按搜索排名等间隔抽样，两者排序口径不同。")


def _quote_save_note(saved: str) -> str:
    """手动报价未写入磁盘时的提示：关闭持久化与写盘失败分开说明。"""
    if saved:
        return ""
    if manual_quotes_path() is None:
        return "（持久化已关闭：MANUAL_QUOTES_PATH=off，仅本次会话有效）"
    return "（本地保存失败，刷新后会丢失）"


def _render_manual_supplier_quotes(prefix: str, keyword: str = "") -> None:
    """用户手动录入真实供应商报价（表单 / CSV），标注非爬取；按当前关键词隔离并保存到本地。

    - 只显示 / 使用当前 keyword 的报价（避免 A 产品报价串到 B 产品）；
    - 每条报价带币种（默认 CNY），成本参考 = 各条按当前汇率折 USD 后的最小值；
    - 保存到本地 manual_quotes.json（MANUAL_QUOTES_PATH 可覆盖，off 关闭持久化）。
    """
    kw = (keyword or "").strip()
    quotes_all = st.session_state.setdefault("m1_manual_quotes", [])
    quotes = quotes_for_keyword(quotes_all, kw)
    flash = st.session_state.pop("m1_quote_flash", None)
    if flash:
        st.success(flash)
    st.markdown("**用户录入的真实供应商报价（非爬取）**")
    st.caption("1688 有反爬，本系统不处理、不绕过；询价得到的真实报价可在此用表单或 CSV 录入，"
               f"标注「用户录入（非爬取）」，按当前关键词「{kw or '未指定'}」保存到本地并优先于演示兜底。")
    if quotes:
        st.dataframe(pd.DataFrame(quotes), width="stretch", hide_index=True)
        low_q, low_usd = lowest_quote(quotes)
        low_txt = (f"最低单价 {money(low_q['price'], low_q.get('currency', 'CNY'))} ≈ ${low_usd:.2f}/件（按当前汇率）"
                   if low_q and low_usd is not None else "")
        st.caption(f"已录入 {len(quotes)} 条（当前关键词）；{low_txt}")
        if st.button("清空当前关键词的报价", key=f"{prefix}_manual_clear"):
            # 先重读磁盘再过滤，保留其他关键词与别的会话新增的报价
            rest, removed, saved = clear_manual_quotes_for_keyword(kw, quotes_all)
            st.session_state["m1_manual_quotes"] = rest
            msg = f"已清空关键词「{kw or '未指定'}」的 {removed} 条手动报价（其他关键词的报价不受影响）。"
            if not saved:
                msg += ("（未写入磁盘：持久化已关闭，刷新后恢复）" if manual_quotes_path() is None
                        else "（未写入磁盘：本地保存失败，刷新后可能恢复）")
            st.session_state["m1_quote_flash"] = msg
            st.rerun()
    choices = ["CNY"] + [c for c in sorted(fx_table()) if c != "CNY"]
    with st.expander("➕ 录入手动报价（表单或 CSV）", expanded=not quotes):
        with st.form(f"{prefix}_manual_form"):
            f1, f2, f3, f4 = st.columns(4)
            name = f1.text_input("供应商名称", key=f"{prefix}_mq_name")
            price = f2.number_input("单价", min_value=0.01, value=50.0, step=1.0, key=f"{prefix}_mq_price")
            currency = f3.selectbox("币种", choices, index=0, key=f"{prefix}_mq_currency")
            moq = f4.number_input("MOQ（件）", min_value=1, value=10, step=1, key=f"{prefix}_mq_moq")
            f5, f6, f7 = st.columns(3)
            lead = f5.number_input("交期（天，0=不填）", min_value=0, value=0, step=1, key=f"{prefix}_mq_lead")
            url = f6.text_input("产品链接（可选）", key=f"{prefix}_mq_url")
            platform = f7.text_input("平台", value="1688", key=f"{prefix}_mq_platform")
            added = st.form_submit_button("保存这条真实报价", type="primary")
        if added:
            try:
                q = validate_manual_quote({"name": name, "price": price, "currency": currency,
                                           "min_order_qty": moq, "lead_time_days": lead,
                                           "product_url": url, "platform": platform, "keyword": kw})
                new_all, saved = add_manual_quotes([q], current=quotes_all)
                st.session_state["m1_manual_quotes"] = new_all
                st.session_state["m1_quote_flash"] = (
                    f"已保存：{q['name']}（{money(q['price'], q['currency'])}/件，用户录入）。"
                    + _quote_save_note(saved))
                st.rerun()
            except ValueError as exc:
                st.error(f"保存失败：{exc}")
        up = st.file_uploader(
            "或上传报价 CSV（列：name,price,currency,moq,lead_time_days,url,platform；currency 默认 CNY）",
            type=["csv"], key=f"{prefix}_mq_csv")
        if up is not None:
            sig = f"{up.name}:{up.size}"
            if st.session_state.get(f"{prefix}_mq_sig") != sig:
                try:
                    rows = parse_manual_quotes_csv(up.getvalue().decode("utf-8-sig"))
                    for r in rows:
                        r["keyword"] = kw
                    new_all, saved = add_manual_quotes(rows, current=quotes_all)
                    st.session_state["m1_manual_quotes"] = new_all
                    st.session_state[f"{prefix}_mq_sig"] = sig
                    st.session_state["m1_quote_flash"] = (
                        f"已从 CSV 导入 {len(rows)} 条手动报价（用户录入，非爬取）。"
                        + _quote_save_note(saved))
                    st.rerun()
                except ValueError as exc:
                    st.error(f"CSV 导入失败：{exc}")


def _render_pipeline(result: dict[str, Any]) -> None:
    if result.get("terminated"):
        st.warning(f"⛔ 流程提前终止：{result.get('terminate_message')}")
    demo_stages = [s["label"] for s in result["stages"] if s["status"] == "completed" and (s.get("result") or {}).get("is_demo")]
    if demo_stages:
        st.warning("⚠️ 以下阶段使用了演示兜底数据（非真实抓取），置信度 Low，仅用于演示链路：" + "、".join(demo_stages))
    elif any(s["status"] == "completed" for s in result["stages"]):
        st.success("全部阶段均使用真实抓取数据。")

    st.markdown("#### 执行步骤")
    _render_stage_cards(result)
    cached_count = sum(1 for s in result["stages"] if (s.get("result") or {}).get("cached"))
    if cached_count:
        st.caption(f"♻️ {cached_count}/{len(result['stages'])} 个阶段来自缓存（结果缓存 6 小时内；勾选「忽略缓存重新抓取」可强制重抓）")

    score, score_data = _stage_data(result, "overall_score")
    ov_env, ov = _stage_data(result, "market_overview")
    tr_env, tr = _stage_data(result, "trend_analysis")
    pf_env, pf = _stage_data(result, "profit_calculation")
    sp_env, sp = _stage_data(result, "supplier_sourcing")

    st.markdown("#### 关键结果")
    m = st.columns(5)
    if score_data:
        m[0].metric("综合评分", f"{score_data['overall_score']} 分（{score_data['grade']}）")
        m[1].metric("推荐动作", score_data["recommendation"], score_data["grade_label"])
    else:
        m[0].metric("综合评分", "未评分")
        m[1].metric("推荐动作", "—")
    _ps = (ov or {}).get("price_stats") or {}
    m[2].metric("均价", money(_ps.get("avg"), _ps.get("currency", "USD")))
    m[3].metric("趋势方向", DIRECTION_CN.get(tr["direction"], tr["direction"]) if tr else "—",
                (f"{tr['growth']}%" + ("（低样本，仅参考）" if tr.get("low_sample") else "")) if tr else None)
    m[4].metric("利润率", f"{pf['profit_margin']}%" if pf else "—", f"净利润 ${pf['net_profit']}" if pf else None)

    tabs = st.tabs(["📈 图表", "🏪 市场与竞品", "💬 评论与关键词", "💰 利润与供应商", "📄 调研报告"])

    with tabs[0]:
        c1, c2 = st.columns(2)
        with c1:
            if tr and tr.get("trend_data"):
                df = pd.DataFrame(tr["trend_data"])
                fig = px.line(df, x="date", y="value", markers=True,
                              title=f"月度热度趋势（{tr['direction_label']} {tr['growth']}%"
                                    + ("，低样本仅参考" if tr.get("low_sample") else "") + "）")
                fig.update_layout(yaxis_range=[0, 100], xaxis_title="月份", yaxis_title="热度指数")
                st.plotly_chart(fig, width="stretch")
            else:
                st.caption("趋势数据缺失")
        with c2:
            _, comp = _stage_data(result, "competitor_analysis")
            prices = [c["price"] for c in (comp or {}).get("competitors", []) if c.get("price") is not None]
            if prices:
                comp_ccy = (comp or {}).get("currency", "USD")
                fig = px.histogram(x=prices, nbins=10, title=f"Top 10 竞品价格分布（{comp_ccy}）",
                                   labels={"x": f"价格（{comp_ccy}）"})
                st.plotly_chart(fig, width="stretch")
            else:
                st.caption("竞品价格数据缺失")
        c3, c4 = st.columns(2)
        with c3:
            _, rv = _stage_data(result, "review_analysis")
            if rv and rv.get("analyzed_review_count"):
                s = rv["sentiment_scores"]
                fig = px.bar(x=["正面", "中性", "负面"], y=[s["positive"], s["neutral"], s["negative"]],
                             title="评论情感占比（%）", labels={"x": "情感", "y": "占比 %"}, color=["正面", "中性", "负面"])
                fig.update_layout(showlegend=False)
                st.plotly_chart(fig, width="stretch")
            else:
                st.caption("评论数据缺失")
        with c4:
            if score_data:
                bd = score_data["score_breakdown"]
                df = pd.DataFrame([
                    {"维度": v["label"], "得分": v["score"], "权重": f"{v['weight'] * 100:g}%"} for v in bd.values()
                ])
                fig = px.bar(df, x="得分", y="维度", orientation="h", text="得分",
                             title=f"五维得分（综合 {score_data['overall_score']} 分 · {score_data['grade']} 级）")
                fig.update_layout(xaxis_range=[0, 100])
                st.plotly_chart(fig, width="stretch")
            else:
                st.caption("综合评分未生成")

    with tabs[1]:
        if ov_env and ov:
            _source_banner(ov_env)
            ps = ov["price_stats"]
            ccy = ps.get("currency", "USD")
            cr = ov.get("brand_concentration")
            cols = st.columns(6)
            cols[0].metric("商品总数", ov["total_product_count"])
            cols[1].metric("均价", money(ps.get("avg"), ccy))
            cols[2].metric("中位数", money(ps.get("median"), ccy))
            cols[3].metric("品牌数", ov["brand_count"])
            cols[4].metric("品牌集中度 CR5", f"{cr * 100:.1f}%" if cr is not None else "不可用")
            cols[5].metric("新品占比", f"{ov['new_product_ratio'] * 100:.1f}%")
            st.caption(f"价格区间 {money(ps.get('min'), ccy)}–{money(ps.get('max'), ccy)}（标准差 {money(ps.get('std'), ccy)}，币种 {ccy}）｜平均评分 {ov['rating_stats'].get('avg')}｜平均评论数 {ov['reviews_stats'].get('avg')}")
            if ov.get("top_brands"):
                st.dataframe(pd.DataFrame(ov["top_brands"]), width="stretch", hide_index=True)
            scope = _cr5_scope_text(ov) or ov.get("brand_concentration_note", "品牌字段不可用，未生成 Top 品牌")
            if ov.get("brand_unknown_count"):
                st.info(scope)
            else:
                st.caption(scope)
        else:
            st.info("市场概览阶段未完成。")
        comp_env, comp = _stage_data(result, "competitor_analysis")
        if comp_env and comp:
            st.markdown("##### 竞品明细（按预估销量降序）")
            _source_banner(comp_env)
            comp_rows = comp["competitors"]
            if comp_rows and "flags" not in comp_rows[0]:
                annotate_competitor_flags(comp_rows)
            df = pd.DataFrame(comp_rows)
            show_cols = [c for c in ["asin", "title", "price", "rating", "review_count", "bsr", "estimated_sales", "brand", "listing_quality_score"] if c in df.columns]
            disp = df[show_cols].copy()
            disp["标注"] = ["；".join(c.get("flags") or []) for c in comp_rows]
            st.dataframe(disp, width="stretch", hide_index=True)
            st.caption(_brand_coverage_text(comp_rows))
            flag_note = comp.get("flag_note") or competitor_flag_note({
                "accessory_count": sum(1 for c in comp_rows if "疑似配件" in (c.get("flags") or [])),
                "duplicate_variant_count": sum(1 for c in comp_rows if "同款变体" in (c.get("flags") or [])),
            })
            st.caption(flag_note)
        else:
            st.info("竞品分析阶段未完成。")

    with tabs[2]:
        rv_env, rv = _stage_data(result, "review_analysis")
        if rv_env and rv:
            _source_banner(rv_env)
            if rv.get("analyzed_review_count"):
                s = rv["sentiment_scores"]
                c = st.columns(4)
                c[0].metric("分析评论数", rv["analyzed_review_count"])
                c[1].metric("平均评分", rv.get("avg_rating"))
                c[2].metric("正面占比", f"{s['positive']}%")
                c[3].metric("负面占比", f"{s['negative']}%")
                cc1, cc2 = st.columns(2)
                with cc1:
                    st.markdown("**评分分布**")
                    st.dataframe(pd.DataFrame([{"星级": k, "数量": v} for k, v in rv["rating_distribution"].items()]), hide_index=True, width="stretch")
                    st.markdown("**用户称赞点**")
                    st.dataframe(pd.DataFrame(rv["top_praise_points"]), hide_index=True, width="stretch")
                with cc2:
                    st.markdown("**用户抱怨点**")
                    st.dataframe(pd.DataFrame(rv["top_pain_points"]), hide_index=True, width="stretch")
                    st.markdown("**改进建议**")
                    for sug in rv["improvement_suggestions"]:
                        st.markdown(f"- {sug}")
        else:
            st.info("评论分析阶段未完成。")
        kw_env, kw = _stage_data(result, "keyword_research")
        if kw_env and kw:
            st.markdown("##### 关键词研究")
            _source_banner(kw_env)
            st.dataframe(pd.DataFrame(kw["keywords"]), width="stretch", hide_index=True)
            g = kw["groups"]
            st.caption(f"核心词 {len(g['core_words'])} 个｜长尾词 {len(g['long_tail_words'])} 个｜低竞争词 {len(g['low_competition_words'])} 个 · {kw['competition_rule']}")
        else:
            st.info("关键词研究阶段未完成。")

    with tabs[3]:
        if pf_env and pf:
            _source_banner(pf_env)
            cost_source = pf.get("cost_source") or "demo_supplier"
            if cost_source == "user_input":
                st.success(f"成本来源：用户输入（USD {pf['cost_price']:.2f}，非演示估算）；利润与综合分已按该成本重算。")
            else:
                st.warning(f"成本来源：演示货源估值（USD {pf['cost_price']:.2f}，非真实采购报价）。"
                           "可在下方输入真实成本，重算利润与综合分。")
            cost_desc = ("用户输入的采购成本（USD，非演示估算）" if cost_source == "user_input"
                         else "演示货源最低报价 ÷ 7.2（默认估算，非真实报价）")
            items = [
                {"项目": "售价", "金额(USD)": f"{pf['selling_price']:.2f}", "说明": "取 Top 竞品价格中位数"},
                {"项目": "成本价", "金额(USD)": f"{pf['cost_price']:.2f}", "说明": cost_desc},
                {"项目": "佣金", "金额(USD)": f"{pf['referral_fee']:.2f}", "说明": "max(0.30, 售价×15%)"},
                {"项目": "FBA 配送费", "金额(USD)": f"{pf['fba_fulfillment']:.2f}", "说明": pf["fba_tier_label"]},
                {"项目": "仓储费", "金额(USD)": f"{pf['storage_fee']:.2f}", "说明": "体积×0.87/立方英尺·月"},
                {"项目": "头程运费", "金额(USD)": f"{pf['freight']:.2f}", "说明": pf["inputs"]["freight_mode"]},
                {"项目": "关税", "金额(USD)": f"{pf['import_duty']:.2f}", "说明": f"(成本+头程)×{pf['inputs']['tax_rate'] * 100:g}%"},
                {"项目": "总费用", "金额(USD)": f"{pf['total_fees']:.2f}", "说明": "佣金+FBA+仓储+头程+关税"},
                {"项目": "净利润", "金额(USD)": f"{pf['net_profit']:.2f}", "说明": "售价−成本−总费用"},
                {"项目": "利润率", "金额(USD)": f"{pf['profit_margin']}%", "说明": "净利润÷售价×100%"},
            ]
            st.dataframe(pd.DataFrame(items), width="stretch", hide_index=True)
            st.code(pf["formula"])
            # 成本输入框按「关键词+站点+当前成本+来源」换 key：切换产品 / 重算后都会重置为新成本，
            # 不再残留上一个产品填过的旧值（旧 key 一并清掉，避免同产品重跑回来又顶出旧输入）。
            _cost_sig = "|".join([
                str(result.get("keyword", "")), str(result.get("marketplace", "")),
                str(pf.get("cost_price")), str(pf.get("cost_source", "")),
            ])
            _cost_key = "m1_cost_override_val::" + hashlib.md5(_cost_sig.encode("utf-8")).hexdigest()[:10]
            for _old_key in [k for k in st.session_state.keys()
                             if isinstance(k, str) and k.startswith("m1_cost_override_val::")
                             and k != _cost_key]:
                del st.session_state[_old_key]
            with st.form("m1_cost_form"):
                fc1, fc2 = st.columns([1.2, 1.1])
                new_cost = fc1.number_input(
                    "成本价（USD，输入真实采购成本）", min_value=0.01,
                    value=round(float(pf["cost_price"]), 2), step=0.5, format="%.2f",
                    key=_cost_key,
                )
                cost_submitted = fc2.form_submit_button("按此成本重算利润与综合分", type="primary")
            if cost_submitted:
                try:
                    _tools = ResearchTools(settings=get_settings(), online=False,
                                           cache=st.session_state.get("m1_cache"))
                    new_result = apply_cost_override(result, float(new_cost), tools=_tools)
                    _out = st.session_state.get("m1_last")
                    if isinstance(_out, dict) and _out.get("path") == "pipeline":
                        _out["result"] = new_result
                        st.session_state["m1_last"] = _out
                    st.rerun()
                except ValueError as exc:
                    st.error(f"重算失败：{exc}")
            _manual_here = quotes_for_keyword(
                st.session_state.get("m1_manual_quotes") or [], str(result.get("keyword") or ""))
            if _manual_here:
                _mc = manual_quote_cost_usd(_manual_here)
                if _mc:
                    st.caption(f"提示：当前关键词已录入手动报价，最低约 ${_mc:.2f}/件（按当前汇率）；"
                               "可填入上方成本价后点「按此成本重算利润与综合分」。")
        else:
            st.info("利润测算阶段未完成（可能已提前终止）。")
        if sp_env and sp:
            st.markdown("##### 供应商寻源（价格升序）")
            _source_banner(sp_env)
            if sp.get("suppliers"):
                df = pd.DataFrame(sp["suppliers"])
                st.dataframe(df, width="stretch", hide_index=True,
                             column_config={"product_url": st.column_config.LinkColumn("链接")})
            else:
                st.info("筛选后无匹配供应商。")
        else:
            st.info("供应商寻源阶段未完成。")
        _render_manual_supplier_quotes("m1pipe", str(result.get("keyword") or ""))

    with tabs[4]:
        meta = result.get("report_meta", {})
        by = meta.get("generated_by")
        st.caption(f"报告生成方式：{'LLM' if by == 'llm' else '确定性模板'}（{by}）" + (f"｜回退原因：{meta.get('fallback_reason')}" if meta.get("fallback_reason") else ""))
        st.download_button("⬇️ 下载 Markdown 报告", data=(result.get("report") or "").encode("utf-8"),
                           file_name=f"选品调研报告_{result['keyword']}.md", mime="text/markdown")
        st.markdown(result.get("report", ""))
        with st.expander("查看原始结构化结果（JSON）"):
            st.json({s["key"]: (s.get("result") or {}).get("data") for s in result["stages"] if s.get("result")})

    st.divider()
    _manual_quotes_now = quotes_for_keyword(
        st.session_state.get("m1_manual_quotes") or [], str(result.get("keyword") or ""))
    if (sp_env and sp and sp.get("suppliers")) or _manual_quotes_now:
        if st.button("📦 送入供应链计划（只带能对应上的字段）", type="primary"):
            st.session_state["m1_handoff"] = build_handoff_from_result(
                result, manual_quotes=_manual_quotes_now or None)
            if _manual_quotes_now:
                st.success(f"已把用户录入的 {len(_manual_quotes_now)} 条真实报价（优先于演示兜底）与成本参考"
                           "送到「供应链计划」模块。请从左侧菜单进入「供应链计划」并补齐交期、合规、箱规、"
                           "安全天数、库存、销量、预算、观察日、SKU 等字段（模块一没有这些字段，缺任一必填项会遇阻即停）。")
            else:
                st.success("已把供应商（名称 / 报价 / MOQ / 质量参考）与成本参考送到「供应链计划」模块。"
                           "请从左侧菜单进入「供应链计划」并补齐交期、合规、箱规、安全天数、库存、销量、预算、观察日、SKU 等字段"
                           "（模块一没有这些字段，缺任一必填项会遇阻即停）。")


# ---------- 单工具结果渲染 ----------

def _render_tool(intent: str, env: dict[str, Any]) -> None:
    _source_banner(env)
    d = env.get("data") or {}
    if intent == "market_overview":
        ps = d["price_stats"]
        ccy = ps.get("currency", "USD")
        cr = d.get("brand_concentration")
        c = st.columns(4)
        c[0].metric("商品总数", d["total_product_count"])
        c[1].metric("均价", money(ps.get('avg'), ccy), f"中位 {money(ps.get('median'), ccy)}")
        c[2].metric("品牌数", d["brand_count"], f"CR5 {cr * 100:.1f}%" if cr is not None else "CR5 不可用")
        c[3].metric("新品占比", f"{d['new_product_ratio'] * 100:.1f}%")
        if d.get("top_brands"):
            st.dataframe(pd.DataFrame(d["top_brands"]), width="stretch", hide_index=True)
        scope = _cr5_scope_text(d) or d.get("brand_concentration_note", "品牌字段不可用，未生成 Top 品牌")
        if d.get("brand_unknown_count"):
            st.info(scope)
        else:
            st.caption(scope)
    elif intent == "trend_analysis":
        c = st.columns(3)
        c[0].metric("趋势方向", d["direction_label"],
                    "低样本，仅参考" if d.get("low_sample") else d["direction"])
        c[1].metric("变化率", f"{d['growth']}%")
        c[2].metric("峰值月份", d["peak_months"][0]["label"] if d.get("peak_months") else "—")
        if d.get("trend_data"):
            df = pd.DataFrame(d["trend_data"])
            fig = px.line(df, x="date", y="value", markers=True,
                          title="月度热度指数" + ("（低样本，方向仅参考）" if d.get("low_sample") else ""))
            fig.update_layout(yaxis_range=[0, 100])
            st.plotly_chart(fig, width="stretch")
        if d.get("peak_months"):
            st.dataframe(pd.DataFrame(d["peak_months"]), width="stretch", hide_index=True)
    elif intent == "category_penetration":
        def _show(nodes: list[dict], depth: int = 0) -> None:
            for n in nodes:
                st.markdown("　" * depth + f"- **{n['name']}**（{n['node_id']}）｜BSR 基准 {n.get('bsr_benchmark')}｜规模估计 {n.get('estimated_category_size'):,}")
                _show(n.get("children", []), depth + 1)
        if d.get("tree"):
            _show(d["tree"])
        else:
            st.info("未匹配到类目节点。")
    elif intent == "competitor_analysis":
        comps = d.get("competitors", [])
        if comps:
            _ccy = d.get("currency", "USD")
            c = st.columns(3)
            c[0].metric("竞品数量", d["competitor_count"])
            c[1].metric("价格区间", f"{money(d['price_range'][0], _ccy)}–{money(d['price_range'][1], _ccy)}" if d.get("price_range") else "—")
            c[2].metric("平均评分", d.get("avg_rating"))
            if comps and "flags" not in comps[0]:
                annotate_competitor_flags(comps)
            df = pd.DataFrame(comps)
            disp = df.drop(columns=["flags"], errors="ignore").copy()
            disp["标注"] = ["；".join(c.get("flags") or []) for c in comps]
            st.dataframe(disp, width="stretch", hide_index=True,
                         column_config={"product_url": st.column_config.LinkColumn("链接")})
            st.caption(_brand_coverage_text(comps))
            flag_summary = {
                "accessory_count": sum(1 for c in comps if "疑似配件" in (c.get("flags") or [])),
                "duplicate_variant_count": sum(1 for c in comps if "同款变体" in (c.get("flags") or [])),
            }
            st.caption(d.get("flag_note") or competitor_flag_note(flag_summary))
            prices = [x["price"] for x in comps if x.get("price") is not None]
            if prices:
                st.plotly_chart(px.histogram(x=prices, nbins=8, labels={"x": f"价格({_ccy})"}, title="竞品价格分布"), width="stretch")
        else:
            st.info("未找到竞品。")
    elif intent == "review_analysis":
        if d.get("analyzed_review_count"):
            s = d["sentiment_scores"]
            c = st.columns(4)
            c[0].metric("分析评论数", d["analyzed_review_count"])
            c[1].metric("平均评分", d.get("avg_rating"))
            c[2].metric("正面占比", f"{s['positive']}%")
            c[3].metric("负面占比", f"{s['negative']}%")
            df = pd.DataFrame([{"星级": k, "数量": v} for k, v in d["rating_distribution"].items()])
            st.plotly_chart(px.bar(df, x="星级", y="数量", title="评分分布"), width="stretch")
            cc1, cc2 = st.columns(2)
            cc1.markdown("**称赞点**")
            cc1.dataframe(pd.DataFrame(d["top_praise_points"]), hide_index=True, width="stretch")
            cc2.markdown("**抱怨点**")
            cc2.dataframe(pd.DataFrame(d["top_pain_points"]), hide_index=True, width="stretch")
            st.markdown("**改进建议**：" + "；".join(d["improvement_suggestions"]))
        else:
            st.info("无评论数据（空结构，Low 置信度）。")
    elif intent == "keyword_research":
        st.dataframe(pd.DataFrame(d["keywords"]), width="stretch", hide_index=True)
        g = d["groups"]
        st.caption(f"核心词：{', '.join(g['core_words'][:8]) or '无'}｜长尾词：{len(g['long_tail_words'])} 个｜低竞争词：{len(g['low_competition_words'])} 个")
    elif intent == "profit_calculation":
        c = st.columns(4)
        c[0].metric("售价", f"${d['selling_price']}")
        c[1].metric("净利润", f"${d['net_profit']}")
        c[2].metric("利润率", f"{d['profit_margin']}%")
        c[3].metric("总费用", f"${d['total_fees']}")
        rows = [("成本价", d["cost_price"]), ("佣金", d["referral_fee"]), ("FBA 配送费", d["fba_fulfillment"]),
                ("仓储费", d["storage_fee"]), ("头程运费", d["freight"]), ("关税", d["import_duty"])]
        st.dataframe(pd.DataFrame(rows, columns=["费用项", "金额(USD)"]), hide_index=True, width="stretch")
        st.code(d["formula"])
        if d.get("cost_source") or d.get("cost_basis"):
            st.caption(f"成本来源：{d.get('cost_basis') or d.get('cost_source')}")
    elif intent == "supplier_sourcing":
        if d.get("suppliers"):
            df = pd.DataFrame(d["suppliers"])
            st.dataframe(df, width="stretch", hide_index=True,
                         column_config={"product_url": st.column_config.LinkColumn("链接")})
            st.caption(f"报价区间 {d.get('price_range')}（{d.get('currency')}）｜共 {d.get('count')} 家｜价格升序")
        else:
            st.info("筛选后无匹配供应商。")
        _render_manual_supplier_quotes("m1tool", str(d.get("product_name") or ""))
    elif intent == "overall_score":
        c = st.columns(3)
        c[0].metric("综合得分", d["overall_score"])
        c[1].metric("等级", f"{d['grade']}（{d['grade_label']}）")
        c[2].metric("推荐动作", d["recommendation"])
        st.success(d["decision_advice"])
        ev = d.get("dimension_evidence") or {}
        rows = []
        for k, v in d["score_breakdown"].items():
            rows.append({
                "维度": v["label"], "得分": v["score"], "权重": f"{v['weight'] * 100:g}%", "加权得分": v["weighted"],
                "证据": (ev.get(k) or {}).get("evidence", ""),
            })
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
    else:
        st.json(d)


def render_module1() -> None:
    _init_m1_state()
    _module_hero(
        "MODULE 01 · RESEARCH",
        "选品调研 Agent",
        "固定 9 步：市场概览 → 趋势分析 → 类目穿透 → 竞品分析 → 评论分析 → 关键词研究 → 利润测算 → 供应商寻源 → 综合评分。"
        "先尝试真实抓取（Amazon / Google Trends / 1688 / 搜索建议），失败自动用演示数据兜底并标记「演示数据 / 低置信度」。",
        NAV_LABELS.get("m1_research", "调研工作台"),
    )

    with st.form("m1_form"):
        c1, c2, c3, c4 = st.columns([3.4, 1.1, 1.0, 1.0])
        query = c1.text_input("输入需求或关键词", value="帮我完整调研宠物饮水机 US 站",
                              placeholder="例如：帮我完整调研宠物饮水机 US 站 / 宠物饮水机 趋势 / 宠物饮水机 利润 售价39.99 成本6.5")
        market_choice = c2.selectbox("站点（可覆盖识别结果）", ["自动识别", "US", "UK", "DE", "JP", "CA"], index=0)
        online = c3.checkbox("优先真实抓取", value=True, help="勾选：先请求 Amazon/Trends/1688，失败才用演示数据；取消：直接用演示数据（离线演示模式）")
        use_llm = c4.checkbox("启用 LLM", value=True, help="用于意图识别、报告生成、通用问答；取消则全部走规则 / 模板兜底")
        force_refresh = st.checkbox(
            "忽略缓存重新抓取", value=False,
            help="勾选后跳过 6 小时结果缓存、10 分钟演示兜底缓存与失败负缓存，强制重新请求（会慢一些）；"
                 "看到演示数据兜底想立刻重试时用",
        )
        submitted = st.form_submit_button("开始调研", type="primary", width="stretch")

    if submitted:
        if not query.strip():
            st.warning("请先输入关键词或需求。")
        else:
            settings = get_settings()
            tools = ResearchTools(settings=settings, online=online, cache=st.session_state["m1_cache"])
            llm = LLMClient(settings) if use_llm else None
            market_override = None if market_choice == "自动识别" else market_choice

            status_box = st.status("正在识别意图并执行…", expanded=True)

            def on_progress(ev: dict[str, Any]) -> None:
                if ev["type"] == "stage":
                    icon = STATUS_ICONS.get(ev["status"], "•")
                    if ev["status"] == "running":
                        status_box.write(f"⏳ {ev['label']} 执行中…")
                    else:
                        status_box.write(f"{icon} {ev['label']}：{ev.get('summary', '')}")
                elif ev["type"] == "report":
                    if ev["status"] == "running":
                        status_box.write("📝 正在生成调研报告…")
                    else:
                        status_box.write(f"📝 报告已生成（{ev.get('generated_by')}）")

            try:
                with st.spinner("执行中，真实抓取可能需要几秒钟…"):
                    out = route(query.strip(), tools=tools, llm=llm, use_llm=use_llm,
                                marketplace_override=market_override, refresh=force_refresh, progress=on_progress)
                st.session_state["m1_last"] = out
                status_box.update(label="执行完成", state="complete", expanded=False)
            except Exception as exc:  # noqa: BLE001
                status_box.update(label="执行失败", state="error", expanded=True)
                st.error(f"执行失败：{type(exc).__name__}: {exc}")

    out = st.session_state.get("m1_last")
    if not out:
        st.info("输入需求后点击「开始调研」。也可以直接在输入框输入具体维度，如「宠物饮水机 供应商」。")
        return

    rec = out["recognition"]
    c = st.columns(4)
    c[0].metric("识别意图", f"{out['intent_label']}（{out['intent']}）")
    c[1].metric("识别方式", "LLM" if rec.get("method") == "llm" else "关键词规则")
    c[2].metric("关键词", out["keyword"])
    c[3].metric("站点", out["marketplace"])
    if rec.get("llm_error"):
        st.caption(f"LLM 意图识别失败，已降级为关键词规则：{rec['llm_error']}")

    path = out["path"]
    if path == "pipeline":
        _render_pipeline(out["result"])
    elif path == "tool":
        st.subheader(f"{out['intent_label']}：{out['keyword']}（{out['marketplace']}）")
        _render_tool(out["intent"], out["result"])
    else:
        if path == "qna_fallback":
            st.warning(f"单工具「{INTENT_LABELS.get(out.get('degraded_from'), out.get('degraded_from'))}」执行失败，已降级为通用问答：{out.get('degrade_reason')}")
        ans = out["result"]
        st.markdown(ans["answer"])
        st.caption(f"回答方式：{ans.get('method')}｜来源：{ans.get('source')}" + (f"｜回退原因：{ans.get('fallback_reason')}" if ans.get("fallback_reason") else ""))


# =====================================================================
# 模块二
# =====================================================================

DEMO_SOURCE = "金样演示（内置种子）"
ERP_SOURCE = "ERP 只读快照（仅读取，不写回）"


def _init_m2_state() -> None:
    defaults = {
        "m2_store": None, "m2_sku": SKU, "m2_scenario": "main", "m2_role": "planner",
        "m2_autonomy": AutonomyLevel.SEMI_AUTO.value, "m2_last_rep": None,
        "m2_po_id": None, "m2_run_id": None, "m2_as_of": AS_OF, "m2_idem": DEMO_KEY,
        "m2_data_source": DEMO_SOURCE, "m2_erp_snapshot": None, "m2_erp_result": None,
        "m2_erp_sku": None, "m2_erp_verified": [], "m2_erp_built_key": None,
        "m2_handoff_active": False,
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v
    if st.session_state["m2_store"] is None and st.session_state.get("m2_data_source") == DEMO_SOURCE:
        st.session_state["m2_store"] = build_demo_store("main")


def _reset_m2_store(scenario: str) -> None:
    st.session_state["m2_store"] = build_demo_store(scenario)
    st.session_state["m2_sku"] = SKU
    st.session_state["m2_last_rep"] = None
    st.session_state["m2_po_id"] = None
    st.session_state["m2_run_id"] = None
    st.session_state["m2_as_of"] = AS_OF
    st.session_state["m2_idem"] = DEMO_KEY
    st.session_state["m2_as_of_input"] = AS_OF
    st.session_state["m2_e2e_as_of"] = AS_OF
    st.session_state["m2_handoff_active"] = False
    st.session_state["m2_erp_result"] = None


def _erp_fetch_snapshot() -> None:
    """只读拉取一次快照并放到会话里（只发登录换令牌 + GET，不写业务数据）。"""
    settings = get_settings()
    with ErpReadClient.from_settings(settings) as client:
        snap = client.snapshot(force=True)
    st.session_state["m2_erp_snapshot"] = snap
    st.session_state["m2_erp_result"] = None
    st.session_state["m2_erp_sku"] = None
    st.session_state["m2_erp_verified"] = []
    st.session_state["m2_erp_built_key"] = None
    st.session_state["m2_store"] = None
    st.session_state.pop("m2_erp_sku_sel", None)


def _render_erp_panel() -> bool:
    """ERP 只读快照面板：拉快照 → 选 SKU → 勾选已核实合规 → 构建本地 store。返回是否就绪。"""
    settings = get_settings()
    if not settings.erp_configured:
        st.error("ERP 未配置：请在 .env 填写 ERP_BASE_URL / ERP_APP_ID / ERP_APP_SECRET")
        return False

    snap = st.session_state.get("m2_erp_snapshot")
    if st.button("🔄 重新拉取 ERP 只读快照（仅 GET）", key="m2_erp_refresh"):
        try:
            with st.spinner("正在通过只读接口拉取快照（products / replenishment / stock / supplier-quotes / warehouses）…"):
                _erp_fetch_snapshot()
            st.rerun()
        except ErpReadError as exc:
            st.error(f"读取 ERP 失败：{exc}")
            snap = st.session_state.get("m2_erp_snapshot")
    if snap is None:
        try:
            with st.spinner("首次进入：正在拉取 ERP 只读快照…"):
                _erp_fetch_snapshot()
            st.rerun()
        except ErpReadError as exc:
            st.error(f"读取 ERP 失败：{exc}")
            st.info("请检查 .env 中的 ERP_BASE_URL / ERP_APP_ID / ERP_APP_SECRET 或网络连通性，然后点上方按钮重试。")
            return False
        return False

    counts = "、".join(f"{k} {v} 条" for k, v in snap.raw_counts.items())
    st.success(f"ERP 只读快照：拉取于 {snap.fetched_at}｜{snap.base_url}｜{counts}")
    st.caption("只读约束：除登录换令牌（POST /api/auth-server/oauth/access-token）外只发 GET；本地计算、采购单、审批、账本都在本机内存，绝不写回该 ERP。")

    with ErpReadClient.from_settings(settings) as client:
        rows = client.candidates(snap, limit=40)
    if not rows:
        st.warning("快照里没有『有补货建议行且有生效报价』的 SKU，无法复算。")
        return False
    cand_skus = [str(r.get("sku")) for r in rows]
    by_sku = {str(r.get("sku")): r for r in rows}
    cur_sku = st.session_state.get("m2_erp_sku")
    if cur_sku not in cand_skus:
        cur_sku = "Sony-WH-1000" if "Sony-WH-1000" in cand_skus else cand_skus[0]
        st.session_state["m2_erp_sku"] = cur_sku
    if st.session_state.get("m2_erp_sku_sel") not in cand_skus:
        st.session_state["m2_erp_sku_sel"] = cur_sku

    def _fmt_sku(sku: str) -> str:
        r = by_sku.get(sku, {})
        return f"{sku}｜ERP 建议 {r.get('suggested_qty')} 件｜生效报价 {r.get('effective_quotes')} 家｜{r.get('store_name') or ''}"

    sku = st.selectbox("选择 ERP SKU（候选：有补货建议且有生效报价）", cand_skus, format_func=_fmt_sku, key="m2_erp_sku_sel")
    if sku != st.session_state.get("m2_erp_sku"):
        st.session_state["m2_erp_sku"] = sku
        st.session_state["m2_erp_verified"] = []
        st.session_state["m2_erp_built_key"] = None
        st.rerun()

    st.session_state.setdefault("m2_erp_as_of", date.today().isoformat())
    st.session_state.setdefault("m2_erp_budget", float(DEFAULT_BUDGET_CNY))
    a1, a2 = st.columns([1, 1])
    as_of = a1.text_input("观察日（YYYY-MM-DD）", key="m2_erp_as_of")
    budget = a2.number_input("采购预算（元，本地参数）", key="m2_erp_budget", min_value=0.0, step=100_000.0, format="%.0f")
    try:
        date.fromisoformat(as_of.strip())
    except ValueError:
        st.error("观察日格式应为 YYYY-MM-DD")
        return False
    as_of = as_of.strip()

    with ErpReadClient.from_settings(settings) as client:
        bundle = client.bundle(snap, sku)
    if bundle.product is None:
        st.error(f"ERP 中没有 SKU {sku} 的 products 主数据。")
        return False

    verified = list(st.session_state.get("m2_erp_verified", []))
    preview = build_store_from_erp(bundle, as_of=as_of, verified_suppliers=verified, budget=float(budget))
    st.markdown("**供应商合规核实（方案 A：逐家人工勾选；未勾选的按 compliance=pending 被硬过滤剔除）**")
    picked = list(verified)
    if not preview.supplier_options:
        st.warning("该 SKU 没有 status=effective 且 enabled 的报价 → 将无合规供应商可推荐。")
    else:
        picked = []
        for o in preview.supplier_options:
            if not o["included"]:
                st.caption(f"○ {o['supplier_id']} {o['name']}：报价 {o['price']} {o['currency']}，已排除（不支持币种或报价无效）")
                continue
            label = (f"{o['supplier_id']} {o['name']}｜单价 ¥{o['price']}｜交期 {o['lead_time_days']} 天｜"
                     f"MOQ {o['moq']}｜报价单 {o['quote_no']}｜我已核实该供应商合规")
            if st.checkbox(label, value=(o["supplier_id"] in verified), key=f"m2_erp_verify_{sku}_{o['supplier_id']}"):
                picked.append(o["supplier_id"])
        if picked != verified:
            st.session_state["m2_erp_verified"] = picked
            st.rerun()

    result = build_store_from_erp(bundle, as_of=as_of, verified_suppliers=picked, budget=float(budget))
    built_key = (snap.fetched_at, sku, as_of, tuple(sorted(picked)), round(float(budget), 2))
    if st.session_state.get("m2_erp_built_key") != built_key or st.session_state.get("m2_store") is None:
        st.session_state["m2_store"] = result.store
        st.session_state["m2_erp_result"] = result
        st.session_state["m2_erp_built_key"] = built_key
        st.session_state["m2_sku"] = sku
        st.session_state["m2_as_of"] = as_of
        st.session_state["m2_as_of_input"] = as_of
        st.session_state["m2_e2e_as_of"] = as_of
        st.session_state["m2_last_rep"] = None
        st.session_state["m2_po_id"] = None
        st.session_state["m2_run_id"] = None
        st.session_state["m2_handoff_active"] = False

    if not picked:
        st.warning("尚未勾选任何『已核实合规』的供应商：按 FR-024 会被硬过滤全部剔除，补货流程将以 no_compliant_supplier 遇阻停止。")
    for w in result.warnings:
        st.warning(w)
    if result.missing:
        st.warning("缺失字段（会触发对应停止条件或需补值）：" + "、".join(result.missing))

    with st.expander("数据来源与口径假设（ERP 只读快照 → 本地复算）"):
        prov = pd.DataFrame(result.provenance).rename(columns={"field": "字段", "value": "取值", "source": "来源", "note": "口径/假设"})
        st.dataframe(prov, width="stretch", hide_index=True)
        st.caption("本地复算按 9.2.1：销量窗口由 daily_sales×30 折算；合规需人工核实；预算为本地参数；ERP 的 suggested_qty 只对照、不进公式。")
    with st.expander("ERP 自己的补货建议（仅对照，不进入本地公式）"):
        ref = result.erp_reference
        st.dataframe(pd.DataFrame([{
            "建议单号": ref.get("recommendation_no"), "店铺": ref.get("store_name"), "状态": ref.get("status_text"),
            "生成时间": ref.get("generated_at"), "日均销量": ref.get("daily_sales"), "FBA": ref.get("fba_available"),
            "本地可用": ref.get("local_available"), "在途": ref.get("inbound"), "交期": ref.get("lead_days"),
            "安全天数": ref.get("safety_days"), "MOQ": ref.get("moq"), "ERP 建议补货量": ref.get("suggested_qty"),
            "ERP 建议下单日": ref.get("suggested_purchase_date"), "ERP 断货日": ref.get("stockout_date"),
        }]), width="stretch", hide_index=True)
        st.caption(ref.get("note", ""))
    return True


def _render_handoff() -> None:
    handoff = st.session_state.get("m1_handoff")
    if not handoff:
        return
    st.markdown("### 🔗 模块一 → 供应链计划 衔接：补齐缺失字段")
    st.info("模块一只带入能对应上的字段（供应商名称、报价与币种、MOQ、交期〔手报价录入过则预填〕、质量参考）；"
            "外币报价按当前汇率折成人民币带入，原始币种与金额写入供应商的质量备注。"
            "模块一没有的字段标 * 必填，需手动填写；缺任一必填项按 9.2.3 遇阻即停，不自动补默认值。")
    suppliers = handoff.get("suppliers", [])
    kw = handoff.get("keyword", "")
    with st.form("m2_handoff_form"):
        st.markdown("**① 基本信息与补货规则**")
        c1, c2, c3, c4 = st.columns(4)
        sku_key = c1.text_input("SKU 标识 *", value=f"M1_{kw}")
        as_of = c2.text_input("观察日（YYYY-MM-DD）*", value="", placeholder="例如 2026-09-16")
        lead = c3.text_input("计划交期（天）*", value="", placeholder="例如 20")
        safety = c4.text_input("安全天数 *", value="", placeholder="例如 5")
        c1, c2, c3, c4 = st.columns(4)
        carton = c1.text_input("箱规（件/箱）*", value="", placeholder="例如 20")
        unit_cost = c2.text_input("单位成本（元）*", value=str(suppliers[0]["price"]) if suppliers else "")
        budget = c3.text_input("采购预算（元）*", value="", placeholder="例如 50000")
        on_hand = c4.text_input("现存库存（件）*", value="")
        c1, c2, c3, c4 = st.columns(4)
        fba = c1.text_input("FBA 可售库存（件）*", value="")
        w_days = c2.text_input("销售窗口天数 *", value="30")
        sold = c3.text_input("窗口销量 *", value="")
        cancelled = c4.text_input("窗口取消数", value="0")
        is_promo = st.checkbox("该窗口是活动窗口（活动窗口不算自然销量窗口）", value=False)

        st.markdown("**② 供应商（来自模块一；交期已录入则预填，合规须手填）**")
        supplier_rows: list[dict[str, Any]] = []
        for i, s in enumerate(suppliers):
            with st.container(border=True):
                a, b, c, d, e, f = st.columns([2.3, 1, 1, 1, 1.2, 1.6])
                a.markdown(f"**{s['name']}**  \n{s.get('quality_note', '')}  \n平台 {s.get('platform')}｜[来源链接]({s.get('product_url', '')})")
                price = b.text_input("报价(¥)*", value=str(s.get("price", "")), key=f"hs_price_{i}_{kw}")
                moq = c.text_input("MOQ*", value=str(s.get("moq", "")), key=f"hs_moq_{i}_{kw}")
                _lead_prefill = "" if s.get("lead_time_days") in (None, "") else str(s.get("lead_time_days"))
                st_lead = d.text_input("交期(天)*", value=_lead_prefill, key=f"hs_lead_{i}_{kw}")
                compliance = e.selectbox("合规*", ["待填", "ok", "pending", "rejected"], key=f"hs_comp_{i}_{kw}")
                qnote = f.text_input("质量备注", value=s.get("quality_note", ""), key=f"hs_note_{i}_{kw}")
                supplier_rows.append({"name": s["name"], "price": price, "moq": moq, "lead_time_days": st_lead,
                                      "compliance": "" if compliance == "待填" else compliance, "quality_note": qnote})
        submitted = st.form_submit_button("按手填字段构建模块二数据", type="primary")

    if submitted:
        form = {
            "sku_key": sku_key, "as_of": as_of, "lead_time_days": lead, "safety_days": safety,
            "carton": carton, "unit_cost": unit_cost, "budget": budget, "on_hand": on_hand, "fba": fba,
            "window_days": w_days, "qty_sold": sold, "qty_cancelled": cancelled, "is_promo": is_promo,
            "suppliers": supplier_rows,
        }
        out = build_store_from_handoff(handoff, form)
        if out["ok"]:
            st.session_state["m2_store"] = out["store"]
            st.session_state["m2_sku"] = out["sku_key"]
            st.session_state["m2_last_rep"] = None
            st.session_state["m2_po_id"] = None
            st.session_state["m2_run_id"] = None
            st.session_state["m2_as_of"] = as_of
            st.session_state["m2_as_of_input"] = as_of
            st.session_state["m2_handoff_active"] = True
            st.session_state["m2_erp_result"] = None
            st.session_state["m2_handoff_built_msg"] = out["message"]
            st.rerun()
        else:
            st.error(out["message"])
            if out.get("missing_fields"):
                st.warning("缺少/无效字段：" + "；".join(out["missing_fields"]))
    if st.session_state.get("m2_handoff_built_msg"):
        st.success(st.session_state.pop("m2_handoff_built_msg"))


def _render_m2_tab1(store, sku_key: str, role: str) -> None:
    st.markdown("##### FR-019 ~ FR-023 补货数量计算（确定性公式，不调用模型）")
    c1, c2, c3 = st.columns([1, 1, 1.4])
    as_of = c1.text_input("观察日（YYYY-MM-DD）", value=st.session_state.get("m2_as_of", AS_OF), key="m2_as_of_input")
    idem = c2.text_input("幂等键（idempotency_key）", value=st.session_state.get("m2_idem", DEMO_KEY), key="m2_idem_input")
    c3.markdown("<br>", unsafe_allow_html=True)
    if c3.button("计算补货量", type="primary", width="stretch"):
        try:
            rbac.require(role, "run")
            rep = run_replenishment(store, sku_key=sku_key, as_of=as_of.strip(), idempotency_key=idem.strip())
            st.session_state["m2_last_rep"] = rep
            st.session_state["m2_as_of"] = as_of.strip()
            st.session_state["m2_idem"] = idem.strip()
        except PermissionDenied as exc:
            st.error(f"权限不足：{exc}")
        except Exception as exc:  # noqa: BLE001
            st.error(f"计算失败：{type(exc).__name__}: {exc}")

    rep = st.session_state.get("m2_last_rep")
    if not rep:
        st.caption("点击「计算补货量」。主场景金样：净缺口 230 → 建议 240 件，货值 ¥4,800，审批路由 approval。")
        return
    outcome = rep["outcome"]
    if outcome.get("status") == "stopped":
        st.error(f"⛔ 遇阻即停：{outcome.get('stop_reason')} —— {outcome.get('message')}")
        st.caption("停止原因代码说明：" + "；".join(f"`{k}` {v}" for k, v in STOP_REASONS.items()))
    calc = rep.get("calculation")
    if not calc:
        return
    if outcome.get("status") == "ok" and outcome.get("approval_route") is None and calc.get("suggested_qty", 0) <= 0:
        st.info("净缺口为 0：暂不补货。")
    elif outcome.get("status") == "ok":
        st.success(f"补货建议：{calc['suggested_qty']} 件，货值 ¥{calc['cargo_value_cny']:,.2f}｜审批路由：{outcome.get('approval_route')}"
                   + ("（幂等命中：同一幂等键重复提交，返回原草稿）" if outcome.get("duplicated") else ""))
    m = st.columns(6)
    m[0].metric("日均销量", calc["daily_avg_sales"])
    m[1].metric("目标库存", calc["target_stock"])
    m[2].metric("有效在途", calc["effective_in_transit"])
    m[3].metric("净缺口", calc["net_gap"])
    m[4].metric("建议补货量", calc["suggested_qty"])
    m[5].metric("货值(¥)", f"{calc['cargo_value_cny']:,.2f}")

    st.markdown("**何时补 / 何时到 / 是否会断货**")
    w = st.columns(4)
    w[0].metric("建议下单日", calc.get("suggested_order_date") or "暂不补")
    w[1].metric("预计到仓 ETA", calc["target_arrival_date"])
    w[2].metric("当前可售天数", calc.get("available_days") if calc.get("available_days") is not None else "—")
    w[3].metric("预计断货日", calc.get("stockout_date") or "—")
    if calc.get("stockout_risk"):
        st.warning("⚠️ 断货风险：新货预计到仓日晚于预计断货日。可接受断货期，或寻找交期更短的供应商。")
    elif calc.get("suggested_qty", 0) > 0:
        st.success("按当前交期，新货到仓早于预计断货日，不断货。")
    st.info(explain_replenishment(rep))

    erp_res = st.session_state.get("m2_erp_result")
    if erp_res:
        ref = erp_res.erp_reference
        erp_qty = ref.get("suggested_qty")
        st.markdown("**与 ERP 建议值对照（ERP 数值只对照，不进入本地公式）**")
        cmp_cols = st.columns(4)
        cmp_cols[0].metric("本地复算建议补货量", calc["suggested_qty"])
        cmp_cols[1].metric("ERP 建议补货量", erp_qty if erp_qty is not None else "—")
        if erp_qty is not None:
            cmp_cols[2].metric("差异（本地 − ERP）", f"{calc['suggested_qty'] - int(erp_qty):+d} 件")
        cmp_cols[3].metric("ERP 建议下单日 / 断货日", f"{ref.get('suggested_purchase_date') or '—'} / {ref.get('stockout_date') or '—'}")
        st.caption("两侧口径可能不同：本地按 9.2.1 扣减现存/FBA/有效在途后按箱规上取整；差异如实并排显示，不做对齐、不覆盖本地结果。")

    with st.expander("查看公式与在途抵扣明细"):
        st.markdown(
            f"- 自然销售窗口：{calc['window_used']['window_days']} 天，售出 {calc['window_used']['qty_sold']} − 取消 "
            f"{calc['window_used']['qty_cancelled']} = 净销 {calc['window_used']['net_qty']} → 日均 {calc['daily_avg_sales']}\n"
            f"- 目标库存 = 日均 {calc['daily_avg_sales']} ×（交期 {calc['lead_time_days']} + 安全 {calc['safety_days']}） = {calc['target_stock']}\n"
            f"- 净缺口 = max(0, 目标库存 − 现存 {calc['on_hand']} − FBA {calc['fba']} − 有效在途 {calc['effective_in_transit']}) = {calc['net_gap']}\n"
            f"- 建议补货量 = ceil(max(净缺口, MOQ {calc['moq']}) ÷ 箱规 {calc['carton']}) × 箱规 = {calc['suggested_qty']}\n"
            f"- 货值 = {calc['suggested_qty']} × 单位成本 ¥{calc['unit_cost']} = ¥{calc['cargo_value_cny']:,.2f}（预算 ¥{calc['budget']:,.2f}）"
        )
        st.dataframe(pd.DataFrame(calc["in_transit_detail"]), width="stretch", hide_index=True)


def _m2_recommendation(store, sku_key: str) -> dict[str, Any]:
    """只做供应商合规过滤 + 加权评分 + 推荐，不渲染界面（供「采购单与审批」页面复用）。"""
    ranking = rank_suppliers(store.suppliers.get(sku_key, []))
    rec = build_recommendation(ranking["ranked"], ranking["excluded"])
    return {"ranking": ranking, "recommendation": rec}


def _render_m2_tab2(store, sku_key: str) -> dict[str, Any]:
    st.markdown("##### FR-024 ~ FR-026 供应商合规过滤 + 加权评分 + 推荐理由")
    st.caption("合规硬过滤：compliance ≠ ok 直接剔除；权重：价格 40% / 交期 30% / 质量 20% / MOQ 10%。")
    bundle = _m2_recommendation(store, sku_key)
    ranking = bundle["ranking"]
    rec = bundle["recommendation"]
    if rec["supplier"]:
        st.success("推荐：" + rec["reason"])
    else:
        st.warning(rec["reason"])
    if ranking["ranked"]:
        rows = []
        for r in ranking["ranked"]:
            dims = r["dimension_scores"]
            rows.append({
                "排名": len(rows) + 1, "ID": r["supplier_id"], "名称": r["name"], "单价(¥)": r["price"],
                "交期(天)": r["lead_time_days"], "MOQ": r["moq"], "质量备注": r["quality_note"] or "—",
                "价格分": dims["price"], "交期分": dims["lead_time"], "质量分": dims["quality"], "MOQ分": dims["moq"],
                "综合得分": r["score"],
            })
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
    if ranking["excluded"]:
        st.warning("被合规硬过滤剔除：" + "、".join(f"{e['supplier_id']}（compliance={e['compliance']}）" for e in ranking["excluded"]))
    return {"ranking": ranking, "recommendation": rec}


def _render_m2_tab3(store, sku_key: str, role: str, rec: dict[str, Any]) -> None:
    st.markdown("##### FR-027 / FR-029 采购订单创建与审批流转")
    st.caption("规则（已确认）：采购单一律走审批（写操作更严）；货值 ≤ 50 万 → 采购经理一级审批，> 50 万 → 采购经理 + 财务 + 负责人会签。")
    _approval_flash = st.session_state.pop("m2_approval_flash", None)
    if _approval_flash:
        _flash_kind, _flash_msg = _approval_flash
        (st.success if _flash_kind == "success" else st.warning)(_flash_msg)
    rep = st.session_state.get("m2_last_rep")
    calc = (rep or {}).get("calculation") or {}
    best = rec.get("recommendation", {}).get("supplier")
    if not rep or not calc or calc.get("suggested_qty", 0) <= 0:
        st.info("请先在左侧「补货计算」得到有效的建议补货量。")
    elif not best:
        st.info("当前无合规供应商可推荐，无法创建采购单。")
    else:
        c = st.columns(4)
        c[0].metric("建议补货量", calc["suggested_qty"])
        c[1].metric("推荐供应商", f"{best['supplier_id']} {best['name']}")
        c[2].metric("单价(¥)", best["price"])
        c[3].metric("预计总价(¥)", f"{round(calc['suggested_qty'] * best['price'], 2):,.2f}")
        if st.button("创建采购单并提交审批", type="primary"):
            try:
                rbac.require(role, "run")
                po = create_purchase_order(
                    store, sku_key=sku_key, supplier_id=best["supplier_id"], qty=calc["suggested_qty"],
                    unit_price=best["price"], idempotency_key=st.session_state.get("m2_idem", DEMO_KEY),
                )
                st.session_state["m2_po_id"] = po.po_id
                st.success(f"已创建采购单 {po.po_id}（状态 {po.status}），并生成审批单 {po.approval_id}。")
            except (PermissionDenied, PolicyDenied, ValueError) as exc:
                st.error(f"创建失败：{type(exc).__name__}: {exc}")

    if not store.orders:
        return
    po_ids = list(store.orders.keys())
    current = st.session_state.get("m2_po_id")
    idx = po_ids.index(current) if current in po_ids else len(po_ids) - 1
    po_id = st.selectbox("选择采购单", po_ids, index=idx)
    st.session_state["m2_po_id"] = po_id
    po = store.orders[po_id]
    info = po_to_dict(po)
    c = st.columns(4)
    c[0].metric("采购单", po.po_id, po.status)
    c[1].metric("数量 × 单价", f"{po.qty} × ¥{po.unit_price}")
    c[2].metric("总价(¥)", f"{po.total:,.2f}")
    c[3].metric("幂等键", po.idempotency_key)
    st.caption(f"供应商 {po.supplier_id}｜SKU {po.sku_key}｜创建时间 {po.created_at}" + (f"｜ERP 回执 {info['erp_receipt']['po_no']}" if info.get("erp_receipt") else ""))

    req = store.approvals.get(po.approval_id) if po.approval_id else None
    if req is None:
        return
    st.markdown("**审批单**")
    a = st.columns(4)
    a[0].metric("审批单", req.approval_id)
    a[1].metric("状态", req.state)
    a[2].metric("需要审批", "、".join(req.required_approvers) or "—")
    a[3].metric("已批准", "、".join(req.approved_by) or "—")
    if req.state == "PENDING":
        pending = [x for x in req.required_approvers if x not in req.approved_by]
        c1, c2, c3 = st.columns([1.2, 1.4, 1])
        approver = c1.selectbox("审批人", pending, key=f"m2_approver_{req.approval_id}")
        if c2.button("✅ 批准", key=f"m2_approve_{req.approval_id}", width="stretch"):
            try:
                approve(req, approver)
                st.session_state["m2_approval_flash"] = ("success", f"{approver} 已批准，当前状态 {req.state}")
                st.rerun()
            except IllegalTransition as exc:
                st.error(f"审批失败：{exc}")
        if c3.button("❌ 驳回", key=f"m2_reject_{req.approval_id}", width="stretch"):
            try:
                reject(req, approver)
                st.session_state["m2_approval_flash"] = ("warning", f"{approver} 已驳回，当前状态 {req.state}")
                st.rerun()
            except IllegalTransition as exc:
                st.error(f"驳回失败：{exc}")
    elif req.state == "APPROVED":
        st.success("审批已通过 → 可到左侧「ERP 与到货」写入 ERP。")
    elif req.state == "REJECTED":
        st.error(f"审批已被 {req.rejected_by} 驳回 → 该采购单不会写入 ERP。")
    elif req.state == "EXECUTED":
        st.success("审批已执行（ERP 已写入）。")
    with st.expander("查看采购单 / 审批单 JSON"):
        st.json({"purchase_order": info, "approval": approval_to_dict(req)})


def _render_m2_tab4(store, role: str) -> None:
    st.markdown("##### FR-028 客户 ERP 写入（打桩）与 FR-037 到货跟踪")
    st.caption("ERP 写入前置：审批单必须为 APPROVED（状态机拦截未审批写入）；同一幂等键重复写入只返回同一个 PO 号。")
    if st.session_state.get("m2_erp_result"):
        st.info("当前数据源是 ERP 只读快照：这里的『写入 ERP』只写本地 ERP 打桩（内存），不会写回那个只读 ERP，也不会在其库里留下任何单据。")
    if not store.orders:
        st.info("暂无采购单，请先在左侧「采购单与审批」创建。")
        return
    po_ids = list(store.orders.keys())
    current = st.session_state.get("m2_po_id")
    idx = po_ids.index(current) if current in po_ids else len(po_ids) - 1
    po_id = st.selectbox("选择采购单（ERP）", po_ids, index=idx, key="m2_erp_po_sel")
    po = store.orders[po_id]
    req = store.approvals.get(po.approval_id) if po.approval_id else None
    c = st.columns(4)
    c[0].metric("采购单", po.po_id, po.status)
    c[1].metric("审批状态", req.state if req else "—")
    c[2].metric("凭证", f"{po.qty} × ¥{po.unit_price}")
    c[3].metric("总价(¥)", f"{po.total:,.2f}")
    if st.button("写入 ERP（仅审批通过后允许）", type="primary", key=f"m2_erp_write_{po.po_id}"):
        try:
            rbac.require(role, "resume")
            receipt = execute_purchase_order(store, po, st.session_state.get("m2_as_of", AS_OF))
            if receipt.confirmed:
                msg = f"ERP 已受理：PO 号 **{receipt.po_no}**（{receipt.message}）"
                st.session_state[f"m2_erp_write_msg_{po.po_id}"] = ("success", msg)
            else:
                st.session_state[f"m2_erp_write_msg_{po.po_id}"] = ("error", f"ERP 拒绝：{receipt.message}")
            st.rerun()
        except PermissionDenied as exc:
            st.error(f"权限不足：{exc}")
        except IllegalTransition as exc:
            st.error(f"状态机拦截：{exc}")

    write_msg = st.session_state.pop(f"m2_erp_write_msg_{po.po_id}", None)
    if write_msg:
        kind, text = write_msg
        (st.success if kind == "success" else st.error)(text)

    if po.erp_receipt:
        r = po.erp_receipt
        m = st.columns(3)
        m[0].metric("ERP 回执 PO 号", r.po_no or "—")
        m[1].metric("是否受理", "是" if r.confirmed else "否")
        m[2].metric("信息", r.message)
        if r.confirmed:
            supplier = next((s for s in store.suppliers.get(po.sku_key, []) if s.supplier_id == po.supplier_id), None)
            if supplier:
                arrival = track_arrival(po, supplier, st.session_state.get("m2_as_of", AS_OF))
                a = st.columns(3)
                a[0].metric("预计到货 ETA", arrival.eta)
                a[1].metric("到货状态", arrival.status)
                a[2].metric("供应商交期", f"{supplier.lead_time_days} 天")
                st.caption(f"观察日 {st.session_state.get('m2_as_of', AS_OF)}：观察日 ≥ ETA 则 arrived，否则 scheduled。")
    st.markdown("**全部采购单**")
    st.dataframe(pd.DataFrame([po_to_dict(p) for p in store.orders.values()]), width="stretch", hide_index=True)


def _render_m2_tab5(store, sku_key: str, role: str) -> None:
    st.markdown("##### FR-034 / FR-035 / FR-041 端到端编排、检查点恢复、自然语言解释")
    _e2e_flash = st.session_state.pop("m2_e2e_flash", None)
    if _e2e_flash:
        st.success(_e2e_flash)
    c1, c2, c3 = st.columns([1, 1, 1.6])
    as_of = c1.text_input("端到端观察日", value=st.session_state.get("m2_as_of", AS_OF), key="m2_e2e_as_of")
    idem = c2.text_input("端到端幂等键", value="e2e-1", key="m2_e2e_idem")
    c3.markdown("<br>", unsafe_allow_html=True)
    if c3.button("🚀 一键运行端到端主链路", type="primary", width="stretch", key="m2_run_btn"):
        try:
            rbac.require(role, "run")
            run = run_supply_chain(store, sku_key=sku_key, as_of=as_of.strip(), idempotency_key=idem.strip(), role=role)
            st.session_state["m2_run_id"] = run.run_id
            st.session_state["m2_as_of"] = as_of.strip()
            st.session_state["m2_po_id"] = (run.purchase_order or {}).get("po_id") or st.session_state.get("m2_po_id")
            st.session_state["m2_e2e_flash"] = f"运行 {run.run_id} 完成，状态：{run.status}"
            st.rerun()
        except (PermissionDenied, PolicyDenied, ValueError, IllegalTransition) as exc:
            st.error(f"运行失败：{type(exc).__name__}: {exc}")

    if not store.runs:
        st.caption("还没有端到端运行记录。")
        return
    run_ids = list(store.runs.keys())
    current = st.session_state.get("m2_run_id")
    idx = run_ids.index(current) if current in run_ids else len(run_ids) - 1
    run_id = st.selectbox("选择运行记录", run_ids, index=idx, key="m2_run_sel")
    st.session_state["m2_run_id"] = run_id
    run = store.runs[run_id]
    data = run_to_dict(run)
    c = st.columns(4)
    c[0].metric("运行", run.run_id, run.status)
    c[1].metric("SKU / 观察日", f"{run.sku_key}", run.as_of)
    c[2].metric("停止原因", run.stop_reason or "—")
    c[3].metric("检查点阶段", (run.checkpoint or {}).get("stage", "—"))

    if run.status == "PENDING_APPROVAL":
        po = store.orders[run.purchase_order["po_id"]]
        req = store.approvals[po.approval_id]
        if req.state == "APPROVED":
            st.info(f"⏸ 检查点：审批已通过，等待从检查点恢复（审批单 {req.approval_id}，状态 {req.state}）。"
                    "点击下方「从检查点恢复」后会写入 ERP 并继续到货跟踪。")
        elif req.state == "PENDING":
            st.warning(f"⏸ 检查点：等待审批（审批单 {req.approval_id}，状态 {req.state}，需要 {'、'.join(req.required_approvers)}）。"
                       "审批未完成时恢复运行会保持 PENDING_APPROVAL，不会写 ERP。")
        else:
            st.error(f"⏸ 检查点：审批状态 {req.state}（审批单 {req.approval_id}），恢复运行不会写入 ERP。")
        pending = [x for x in req.required_approvers if x not in req.approved_by]
        if req.state == "PENDING" and pending:
            cols = st.columns(len(pending) + 1)
            for i, approver in enumerate(pending):
                if cols[i].button(f"批准（{approver}）", key=f"m2_r_approve_{req.approval_id}_{approver}"):
                    try:
                        approve(req, approver)
                        st.rerun()
                    except IllegalTransition as exc:
                        st.error(str(exc))
        b1, b2 = st.columns(2)
        if b1.button("▶️ 从检查点恢复（resume）", type="primary", key=f"m2_resume_{run_id}"):
            try:
                resume_run(store, run_id=run_id, as_of=st.session_state.get("m2_as_of", AS_OF), role=role)
                st.rerun()
            except PermissionDenied as exc:
                st.error(f"权限不足：{exc}")
    elif run.status == "COMPLETED" and run.arrival:
        st.success(f"闭环完成：ERP 回执 {(run.purchase_order or {}).get('erp_receipt', {}).get('po_no', '—')}，"
                   f"预计到货 {run.arrival['eta']}（{run.arrival['status']}）。")
    elif run.status == "STOPPED":
        st.error(f"已停止：{run.stop_reason} —— {STOP_REASONS.get(run.stop_reason, '')}")

    st.markdown("**运行解释（确定性拼装，只解释不演算）**")
    st.info(explain_run(run))
    with st.expander("查看运行记录 JSON"):
        st.json(data)
    st.markdown("**全部运行记录**")
    st.dataframe(pd.DataFrame([
        {"run_id": r.run_id, "sku_key": r.sku_key, "as_of": r.as_of, "status": r.status,
         "stop_reason": r.stop_reason or "—", "checkpoint": (r.checkpoint or {}).get("stage", "—")}
        for r in store.runs.values()
    ]), width="stretch", hide_index=True)


def _render_m2_tab6(store) -> None:
    st.markdown("##### FR-033 / FR-040 动作账本审计")
    if not store.ledger:
        st.info("账本为空：先执行补货 / 建单 / 审批 / ERP 等动作。")
        return
    df = pd.DataFrame([{
        "record_id": r.record_id, "action_type": r.action_type, "object_ref": r.object_ref,
        "risk_level": r.risk_level, "outcome": r.outcome, "approval_id": r.approval_id or "—",
        "idempotency_key": r.idempotency_key or "—", "policy_version": r.policy_version, "created_at": r.created_at,
    } for r in store.ledger])
    c = st.columns(5)
    c[0].metric("总记录", len(df))
    for i, lvl in enumerate(["LOW", "MEDIUM", "HIGH"], start=1):
        c[i].metric(f"{lvl} 风险", int((df["risk_level"] == lvl).sum()))
    f1, f2, f3 = st.columns(3)
    action_options = ["全部"] + sorted(df["action_type"].unique().tolist())
    risk_options = ["全部", "LOW", "MEDIUM", "HIGH"]
    a_sel = f1.selectbox("动作类型", action_options, key="m2_ledger_action")
    r_sel = f2.selectbox("风险等级", risk_options, key="m2_ledger_risk")
    kw = f3.text_input("object_ref / outcome 包含", value="", key="m2_ledger_kw")
    view = df
    if a_sel != "全部":
        view = view[view["action_type"] == a_sel]
    if r_sel != "全部":
        view = view[view["risk_level"] == r_sel]
    if kw.strip():
        mask = view["object_ref"].str.contains(kw.strip(), case=False, na=False) | view["outcome"].str.contains(kw.strip(), case=False, na=False)
        view = view[mask]
    st.dataframe(view, width="stretch", hide_index=True)
    st.caption(f"筛选后 {len(view)} / {len(df)} 条｜当前策略版本 {store.policy_version}｜自治档 {store.autonomy}")


def render_module2(sub: str = "m2_replenish") -> None:
    _init_m2_state()
    _module_hero(
        "MODULE 02 · SUPPLY CHAIN",
        "供应链计划 Agent",
        "亚马逊 FBA 自动补货：补货数量计算 → 供应商选择 → 采购订单 → 审批 → ERP 写入（本地打桩）→ 到货跟踪；"
        "全程可复算、可审计、可人工把关（权限 + 审批 + 账本）。",
        NAV_LABELS.get(sub, sub),
    )

    with st.container(key="m2_ctx"):
        cur_source = st.session_state.get("m2_data_source", DEMO_SOURCE)
        source_options = [DEMO_SOURCE, ERP_SOURCE]
        src = st.selectbox(
            "数据源", source_options,
            index=source_options.index(cur_source) if cur_source in source_options else 0,
            key="m2_source_sel",
            help="金样演示 = 内置种子数据；ERP 只读快照 = 从 ERP 只读拉取后在本机复算，绝不写回 ERP。",
        )
        if src != cur_source:
            st.session_state["m2_data_source"] = src
            st.session_state["m2_handoff_active"] = False
            if src == DEMO_SOURCE:
                _reset_m2_store(st.session_state.get("m2_scenario_sel") or "main")
            else:
                st.session_state["m2_store"] = None
                st.session_state["m2_erp_result"] = None
                st.session_state["m2_erp_sku"] = None
                st.session_state["m2_erp_verified"] = []
                st.session_state["m2_erp_built_key"] = None
                st.session_state["m2_last_rep"] = None
                st.session_state["m2_po_id"] = None
                st.session_state["m2_run_id"] = None
            st.rerun()

        if src == DEMO_SOURCE:
            c1, c2, c3, c4 = st.columns([1.6, 1.1, 1.0, 1.0])
            scenario = c1.selectbox("金样场景", list(SCENARIOS.keys()), format_func=lambda k: SCENARIOS[k], key="m2_scenario_sel")
            role = c2.selectbox("当前角色（RBAC）", ["planner", "buyer", "viewer"], format_func=lambda r: ROLE_LABELS[r], key="m2_role")
            autonomy = c3.selectbox("自治档位", [x.value for x in AutonomyLevel], key="m2_autonomy")
            c4.markdown("<br>", unsafe_allow_html=True)
            if c4.button("重置演示数据", width="stretch"):
                _reset_m2_store(scenario)
                st.rerun()
        else:
            c1, c2, c3 = st.columns([1.6, 1.1, 1.0])
            c1.markdown("<br>", unsafe_allow_html=True)
            c1.caption("ERP 只读模式：SKU、观察日、预算、合规核实都在下方 ERP 面板里设。")
            role = c2.selectbox("当前角色（RBAC）", ["planner", "buyer", "viewer"], format_func=lambda r: ROLE_LABELS[r], key="m2_role")
            autonomy = c3.selectbox("自治档位", [x.value for x in AutonomyLevel], key="m2_autonomy")

        if src == ERP_SOURCE:
            if not _render_erp_panel():
                return
            store = st.session_state["m2_store"]
            store.autonomy = st.session_state.get("m2_autonomy", AutonomyLevel.SEMI_AUTO.value)
            sku_key = st.session_state.get("m2_sku", "")
            role = st.session_state.get("m2_role", "planner")
            erp_res = st.session_state.get("m2_erp_result")
            ref = erp_res.erp_reference if erp_res else {}
            st.caption(f"数据源：ERP 只读快照（拉取于 {erp_res.fetched_at if erp_res else '—'}，只读不写回）｜角色：{ROLE_LABELS.get(role, role)}｜"
                       f"自治档：{store.autonomy}｜策略版本：{store.policy_version}"
                       + (f"｜ERP 建议补货量（对照）：{ref.get('suggested_qty')}" if ref else ""))
        else:
            store = st.session_state["m2_store"]
            if store is None:
                store = build_demo_store(st.session_state.get("m2_scenario_sel") or "main")
                st.session_state["m2_store"] = store
            store.autonomy = st.session_state.get("m2_autonomy", autonomy)
            if store.skus:
                sku_options = list(store.skus.keys())
                cur = st.session_state.get("m2_sku")
                sku_idx = sku_options.index(cur) if cur in sku_options else 0
                sku_key = st.selectbox("当前 SKU", sku_options, index=sku_idx, key="m2_sku_choice")
                st.session_state["m2_sku"] = sku_key
            else:
                st.warning("当前 store 没有 SKU 数据，请重置演示数据或通过衔接表单构建。")
                return
            if st.session_state.get("m2_handoff_active"):
                st.caption("当前数据：模块一衔接手填构建（非金样演示）。")
            _render_handoff()
            store = st.session_state["m2_store"]
            sku_key = st.session_state.get("m2_sku", sku_key)
            role = st.session_state.get("m2_role", "planner")
            st.caption(f"当前场景：{SCENARIOS.get(scenario, scenario)}｜角色：{ROLE_LABELS.get(role, role)}｜自治档：{store.autonomy}｜策略版本：{store.policy_version}")

    if sub == "m2_replenish":
        _render_m2_tab1(store, sku_key, role)
    elif sub == "m2_supplier":
        _render_m2_tab2(store, sku_key)
    elif sub == "m2_purchase":
        rec = _m2_recommendation(store, sku_key)
        _render_m2_tab3(store, sku_key, role, rec)
    elif sub == "m2_erp":
        _render_m2_tab4(store, role)
    elif sub == "m2_e2e":
        _render_m2_tab5(store, sku_key, role)
    elif sub == "m2_ledger":
        _render_m2_tab6(store)


# =====================================================================
# 模块三 利润与对账
# =====================================================================

def _init_m3_state() -> None:
    if st.session_state.get("m3_dataset") is None:
        st.session_state["m3_dataset"] = m3_data.load_golden()
    st.session_state.setdefault("m3_upload_sig", "")


def _pct(value: Any, suffix: str = "%") -> str:
    return "—" if value is None else f"{value}{suffix}"


def _m3_source_panel():
    mode = st.radio("数据源", ["内置金样数据", "上传本地 CSV / JSON"], horizontal=True, key="m3_source_mode")
    if mode == "上传本地 CSV / JSON":
        up = st.file_uploader("上传利润/结算 CSV 或 JSON（订单 CSV、结算明细 CSV、完整 JSON）", type=["csv", "json"], key="m3_upload")
        if up is not None:
            sig = f"{up.name}:{up.size}"
            if st.session_state.get("m3_upload_sig") != sig:
                try:
                    st.session_state["m3_dataset"] = m3_data.load_uploaded(up.name, up.getvalue())
                    st.session_state["m3_upload_sig"] = sig
                    st.success(f"已导入：{up.name}")
                except Exception as exc:  # noqa: BLE001 - 导入失败要明确展示给用户
                    st.error(f"导入失败：{exc}")
        with st.expander("CSV 模板（订单经济 / 结算明细）"):
            st.caption("订单经济 CSV 模板：")
            st.code(m3_data.ORDERS_CSV_TEMPLATE, language="csv")
            st.caption("结算明细 CSV 模板：")
            st.code(m3_data.SETTLEMENTS_CSV_TEMPLATE, language="csv")
    elif st.session_state.get("m3_upload_sig"):
        st.session_state["m3_dataset"] = m3_data.load_golden()
        st.session_state["m3_upload_sig"] = ""
    return st.session_state["m3_dataset"]


def render_module3(sub: str = "m3_caliber") -> None:
    _init_m3_state()
    _module_hero(
        "MODULE 03 · PROFIT & RECONCILIATION",
        "利润与对账 Agent",
        "四类口径与扣费范围 → 利润桥（历史汇率折算、缺汇率/缺成本即停）→ 敏感性 → 结算对账差异表与排序 → 退款成本回转；"
        "金额用分币整数 + Decimal 定点，未知项不按 0。",
        NAV_LABELS.get(sub, sub),
    )
    with st.container(key="m3_ctx"):
        ds = _m3_source_panel()
        st.caption(f"当前数据源：{ds.source}｜订单 {len(ds.orders)} 条｜结算明细 {len(ds.settlements)} 条｜"
                   f"退款记录 {len(ds.refunds)} 条｜费率版本 {len(ds.fee_rate_versions)} 个")

    if sub == "m3_caliber":
        four = m3_service.four_calibers()
        st.subheader("四类口径定义（任何「利润」都要说明是哪一类）")
        st.dataframe(pd.DataFrame([
            {"口径": c["name"], "定义": c["definition"], "证据来源": c["evidence"],
             "未知项（不按 0）": "、".join(c["unknown_items"]) or "无"}
            for c in four["calibers"]
        ]), hide_index=True, width="stretch")
        st.caption(four["note"])
        st.subheader("每类口径的扣费范围表")
        for c in four["calibers"]:
            with st.expander(f"{c['name']}：{c['definition']}", expanded=False):
                st.caption(f"证据来源：{c['evidence']}" + (f"｜未知项：{'、'.join(c['unknown_items'])}" if c["unknown_items"] else ""))
                st.dataframe(pd.DataFrame(c["charge_scope"]).rename(
                    columns={"item": "项目", "status": "状态（已扣/未扣/未知）", "note": "说明"}),
                    hide_index=True, width="stretch")

        st.subheader("利润桥（FR-043~047）")
        skus = ds.skus()
        if not skus:
            st.warning("当前数据集没有订单，无法计算利润桥。")
            return
        c1, c2, c3, c4 = st.columns([1.2, 1, 1, 1])
        sku = c1.selectbox("SKU", skus, key="m3_sku")
        date_from = c2.text_input("开始日期（YYYY-MM-DD）", value="2026-08-01", key="m3_from")
        date_to = c3.text_input("结束日期（YYYY-MM-DD）", value="2026-12-31", key="m3_to")
        view = m3_service.bridge_view(ds, sku, date_from.strip() or None, date_to.strip() or None)
        agg = view["aggregate"]
        c4.markdown("<br>", unsafe_allow_html=True)
        c4.caption(f"订单 {len(view['bridges'])} 条 / 计入合计 {agg['included_count']} 条")
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("净销售合计（USD）", fmt_cents(agg["net_sales_cents"], "$"))
        m2.metric("贡献利润合计（USD）", fmt_cents(agg["contribution_cents"], "$"))
        m3.metric("贡献率（先汇总再算）", _pct(agg["contribution_rate"]))
        m4.metric("行均值（错误示例）", _pct(agg["naive_avg_rate"]))
        if agg["note"]:
            st.warning(agg["note"])
        st.caption("多行合计先汇总金额再算比率；「行均值」只是反面示例，不能用来代表合计。缺汇率 / 缺成本 / 净销售 ≤ 0 的单被排除在合计之外。")
        stopped = [b for b in view["bridges"] if b.status != "ok"]
        if stopped:
            st.warning("异常单（不输出正常贡献率）：" + "；".join(f"{b.order_no}（{b.status}）{b.stop_reason}" for b in stopped))
        ok_bridges = [b for b in view["bridges"] if b.status == "ok"]
        if ok_bridges:
            order_no = st.selectbox("查看单订单利润桥", [b.order_no for b in ok_bridges], key="m3_order")
            bridge = next(b for b in ok_bridges if b.order_no == order_no)
            if bridge.fx_used:
                st.caption(f"该单历史汇率：{bridge.fx_used}")
            st.dataframe(pd.DataFrame(bridge_lines(bridge)), hide_index=True, width="stretch")
            with st.expander("该单扣费范围（贡献利润口径）"):
                st.dataframe(pd.DataFrame(bridge.charge_scope).rename(columns={"item": "项目", "status": "状态", "note": "说明"}),
                             hide_index=True, width="stretch")

    elif sub == "m3_sensitivity":
        st.subheader("单因素敏感性（每次只动一个因素，其余不变）")
        skus = ds.skus()
        if not skus:
            st.warning("当前数据集没有订单。")
            return
        c1, c2, c3 = st.columns([1.2, 1, 1])
        sku2 = c1.selectbox("SKU（敏感性）", skus, key="m3_sens_sku")
        delta_yuan = c2.number_input("单因素增加金额（USD 元）", min_value=1.0, value=50.0, step=10.0, key="m3_delta_yuan")
        view2 = m3_service.bridge_view(ds, sku2, "2026-08-01", "2026-12-31")
        base = next((b for b in view2["bridges"] if b.status == "ok"), None)
        if base is None:
            st.warning("该 SKU 没有可用的正常利润桥（缺汇率/缺成本），无法做敏感性分析。")
        else:
            sens = m3_service.sensitivity_view(base, delta_cents=to_cents(delta_yuan))
            st.caption(f"基准单：{base.order_no}｜贡献利润 {fmt_cents(base.contribution_cents, '$')}｜贡献率 {_pct(base.contribution_rate)}｜"
                       f"单因素 +{fmt_cents(to_cents(delta_yuan), '$')}")
            st.dataframe(pd.DataFrame([{
                "因素": r["factor_label"],
                "结果利润": fmt_cents(r["resulting_profit_cents"], "$"),
                "结果净销售": fmt_cents(r["resulting_net_sales_cents"], "$"),
                "结果贡献率": _pct(r["resulting_contribution_rate"]),
                "责任动作": r["responsible_action"],
                "需补证据": r["evidence_required"],
                "备注": r["note"],
            } for r in sens["rows"]]), hide_index=True, width="stretch")
            st.caption(sens["note"])

        st.subheader("口径穿透：线上报表口径 vs 管理口径（FR-047）")
        pen = m3_service.penetration_example()
        p1, p2 = st.columns(2)
        p1.metric("线上口径利润示例（净结算 − 折算售出成本）", fmt_cents(pen["online_profit_cents"], "$"))
        p2.metric("与课堂口径可比？", "否（口径不同）" if not pen["comparable"] else "是")
        st.caption(f"线上定义：{pen['online_definition']}；管理口径：{pen['classroom_definition']}")
        st.warning(f"未覆盖项：{'、'.join(pen['not_covered_items'])}。{pen['not_covered_note']}")
        if pen["missing_detail_count"]:
            st.info(f"缺明细 {pen['missing_detail_count']} 单（{('、'.join(pen['missing_order_nos']))}）：{pen['warning']}；"
                    f"需补齐订单范围：{('、'.join(pen['orders_to_complete']))}")

    elif sub == "m3_reconcile":
        st.subheader("结算对账（匹配键 = 订单号 + 交易类型 + 币种 + 周期）")
        periods = ["全部"] + ds.periods()
        c1, c2 = st.columns([1, 3])
        period_sel = c1.selectbox("对账周期", periods, key="m3_period")
        rec = m3_service.reconcile_view(ds, None if period_sel == "全部" else period_sel)
        counts = rec["counts"]
        cols = st.columns(6)
        cols[0].metric("预期键", counts["orders_expected_keys"])
        cols[1].metric("完全匹配", counts["matched"])
        cols[2].metric("行膨胀（先聚合）", counts["row_expansion"])
        cols[3].metric("差异项", counts["differences"])
        cols[4].metric("应结未结", counts["unmatched_expected"])
        cols[5].metric("被阻断", counts["blocked"])
        c2.caption("一单多结算/多退款先聚合再比（行膨胀）；符号语义未确认、币种不一致 → 阻断不生成差异；"
                   "差异排序先按金额影响，再看可行动性（证据完整度 / 期限），不按模型置信度。")

        def _money(cents: int, ccy: str) -> str:
            return fmt_cents(cents, "$" if ccy == "USD" else ("¥" if ccy == "CNY" else ""))

        diffs = rec["differences"]
        if diffs:
            st.markdown("**差异表（按金额影响降序）**")
            st.dataframe(pd.DataFrame([{
                "金额影响(分)": abs(d["difference_cents"]),
                "原单号": d["source_order_no"],
                "原记录ID": d["source_record_id"],
                "交易类型": d["transaction_type"],
                "币种": d["currency"],
                "周期": d["period"],
                "预期": _money(d["expected_cents"], d["currency"]),
                "实际": _money(d["actual_cents"], d["currency"]),
                "差额": _money(d["difference_cents"], d["currency"]),
                "费率版本": d["fee_rate_version"] or "缺失",
                "证据完整度": d["evidence_completeness"],
                "期限": d["deadline"],
                "可行动性": d["actionability"],
                "已证实原因": d["confirmed_cause"] or "待核对",
                "待验证假设": d["hypothesis"],
                "下一步取证": d["next_evidence"],
                "证据来源": d["evidence_source"],
                "行膨胀": "是" if d["row_expansion_flag"] else "否",
            } for d in diffs]), hide_index=True, width="stretch")
            fee_diffs = [d for d in diffs if d.get("transaction_type") in ("platform_fee", "fulfillment_fee", "ad_fee")]
            for d in fee_diffs:
                ev = d.get("dispute") or {}
                with st.expander(f"费用争议证据清单：{d['source_order_no']} · {d['transaction_type']} · {ev.get('status', '')}"):
                    st.caption(ev.get("note", ""))
                    st.dataframe(pd.DataFrame(
                        [{"检查项": k, "内容": v} for k, v in ev.get("checklist", {}).items()]),
                        hide_index=True, width="stretch")
                    if ev.get("missing_items"):
                        st.warning(f"缺失项：{'、'.join(ev['missing_items'])}")
        else:
            st.success("本期没有差异项。")

        blocked = rec["match"]["blocked"]
        if blocked:
            with st.expander(f"被阻断记录 {len(blocked)} 条（不生成差异项）", expanded=False):
                st.dataframe(pd.DataFrame([{
                    "记录ID": b["record_id"], "订单号": b["order_no"], "类型": b["transaction_type"],
                    "币种": b["currency"], "周期": b["period"],
                    "金额(分)": b["amount_cents"], "原因": b["reason"],
                } for b in blocked]), hide_index=True, width="stretch")

    elif sub == "m3_refund":
        st.subheader("退款成本回转（FR-052）")
        st.caption("退款不自动冲回已核定净成本（auto_reverse_cost=False）；退回可售需检验记录、残次需检验 + 处置记录，缺依据 → 待补证据。")
        rv = m3_service.refund_view(ds)
        if rv:
            st.dataframe(pd.DataFrame([{
                "退款单": r["refund_id"], "原单号": r["order_no"], "退款类型": r["refund_type"],
                "退款金额": fmt_cents(r["refund_cents"], "$"),
                "状态": r["status"], "成本动作": r["cost_action"], "库存动作": r["restock_action"],
                "需补证据": "、".join(r["evidence_required"]),
                "说明": r["note"],
            } for r in rv]), hide_index=True, width="stretch")
        else:
            st.info("当前数据集没有退款记录。")


# =====================================================================
# 模块四 广告与经营
# =====================================================================

def _init_m4_state() -> None:
    if st.session_state.get("m4_dataset") is None:
        st.session_state["m4_dataset"] = m4_data.load_golden()
    st.session_state.setdefault("m4_upload_sig", "")
    if st.session_state.get("m4_store") is None:
        store, center = m4_service.new_action_center()
        st.session_state["m4_store"] = store
        st.session_state["m4_center"] = center
    st.session_state.setdefault("m4_role", "planner")
    st.session_state.setdefault("m4_autonomy", AutonomyLevel.SEMI_AUTO.value)
    st.session_state.setdefault("m4_draft", None)
    st.session_state.setdefault("m4_submit_result", None)


def _m4_source_panel():
    mode = st.radio("数据源", ["内置金样数据", "上传本地 CSV / JSON"], horizontal=True, key="m4_source_mode")
    if mode == "上传本地 CSV / JSON":
        up = st.file_uploader("上传广告事实 CSV 或 JSON（含 facts 数组）", type=["csv", "json"], key="m4_upload")
        if up is not None:
            sig = f"{up.name}:{up.size}"
            if st.session_state.get("m4_upload_sig") != sig:
                try:
                    st.session_state["m4_dataset"] = m4_data.load_uploaded(up.name, up.getvalue())
                    st.session_state["m4_upload_sig"] = sig
                    st.success(f"已导入：{up.name}")
                except Exception as exc:  # noqa: BLE001
                    st.error(f"导入失败：{exc}")
        with st.expander("广告事实 CSV 模板（分币整数；keyword/search_term 留空 = null，不拿活动名填充）"):
            st.code(m4_data.ADS_CSV_TEMPLATE, language="csv")
    elif st.session_state.get("m4_upload_sig"):
        st.session_state["m4_dataset"] = m4_data.load_golden()
        st.session_state["m4_upload_sig"] = ""
    return st.session_state["m4_dataset"]


def _m4_metric_cells(row: dict[str, Any]) -> dict[str, Any]:
    f = row["funnel"]
    return {
        "曝光": f["impressions"], "点击": f["clicks"], "订单": f["attributed_orders"],
        "花费": fmt_cents(f["spend_cents"], "$" if row.get("currency") == "USD" else ""),
        "归因销售": fmt_cents(f["attributed_sales_cents"], "$" if row.get("currency") == "USD" else ""),
        "CTR": _pct(f["ctr"]), "CPC": _pct(f["cpc"], ""), "CVR": _pct(f["cvr"]),
        "ACOS": _pct(f["acos"]), "ROAS": _pct(f["roas"], ""),
        "null 指标": "、".join(k.upper() for k in f["null_flags"]) or "无",
    }


def render_module4(sub: str = "m4_metrics") -> None:
    _init_m4_state()
    _module_hero(
        "MODULE 04 · ADS & GROWTH",
        "广告与经营 Agent",
        "别被平均数骗了：同币种 + 同归因窗口分组 → 先加金额再相除 → 漏斗诊断给方向不下因果结论 → 单变量实验单只出建议，"
        "预算/竞价/否定词调整一律走审批（ADS-003），本系统不执行外部广告修改。",
        NAV_LABELS.get(sub, sub),
    )
    with st.container(key="m4_ctx"):
        ds = _m4_source_panel()
        st.caption(f"当前数据源：{ds.source}｜事实 {len(ds.facts)} 条｜活动 {len(ds.campaigns())} 个｜"
                   f"币种 {('、'.join(ds.currencies()) or '—')}｜归因窗口 {('、'.join(str(w) + '天' for w in ds.windows()) or '—')}")

    if sub == "m4_metrics":
        cls = m4_service.classroom_view()
        st.subheader("课堂漏斗（10000 曝光 / 200 点击 / 20 单 / 花费 $100 / 归因销售 $800）")
        f = cls["funnel"]
        cols = st.columns(5)
        cols[0].metric("CTR", _pct(f["ctr"]))
        cols[1].metric("CPC", _pct(f["cpc"], ""))
        cols[2].metric("CVR", _pct(f["cvr"]))
        cols[3].metric("ACOS", _pct(f["acos"]))
        cols[4].metric("ROAS", _pct(f["roas"], ""))
        st.caption("CTR=Σ点击÷Σ曝光；CVR=Σ订单÷Σ点击；CPC=Σ花费÷Σ点击；ACOS=Σ花费÷Σ归因销售；ROAS=Σ归因销售÷Σ花费；分母为 0 返回 null。")

        w = cls["weighted"]
        st.subheader("加权合计 vs 行均值（两行同窗 USD：花费 100+25，销售 800+50）")
        w1, w2 = st.columns(2)
        w1.metric("正确加权合计 ACOS", _pct(w["aggregate"]["acos"]))
        w2.metric("各行 ACOS 算术平均（错误示例）", _pct(w["naive_row_avg_acos"]))
        st.caption(w["note"] + f"｜各行 ACOS：{w['row_acoses']}")

        st.subheader("按 币种 + 归因窗口 分组（FR-059；7 天与 14 天分开、USD 与 CNY 不相加）")
        c1, c2, c3, c4 = st.columns(4)
        date_from = c1.text_input("开始日期", value=str(ds.date_range()[0]), key="m4_sum_from")
        date_to = c2.text_input("结束日期", value=str(ds.date_range()[1]), key="m4_sum_to")
        store_opts = ["全部"] + ds.stores()
        camp_opts = ["全部"] + ds.campaigns()
        store_sel = c3.selectbox("店铺", store_opts, key="m4_sum_store")
        camp_sel = c4.selectbox("活动", camp_opts, key="m4_sum_camp")
        summary = m4_service.summary_view(
            ds, date_from=date_from.strip() or None, date_to=date_to.strip() or None,
            store_id=None if store_sel == "全部" else store_sel,
            campaign_id=None if camp_sel == "全部" else camp_sel,
        )
        if summary["groups"]:
            rows = []
            for g in summary["groups"]:
                rows.append({
                    "币种": g["currency"], "归因窗口(天)": g["attribution_window_days"], "行数": g["fact_count"],
                    **_m4_metric_cells({"funnel": g["metrics"], "currency": g["currency"]}),
                    "加权ACOS": _pct(g["weighted_acos"]), "行均值(错误)": _pct(g["naive_row_avg_acos"]),
                    "窗口成熟度": g["maturity"], "观察截点": g["observation_cutoff"], "成熟度说明": g["maturity_note"],
                })
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        else:
            st.info("当前筛选范围内没有可分组的事实。")
        if summary["blocked"]:
            st.warning(f"被阻断 {summary['blocked_count']} 条（缺币种/缺归因窗口：阻断金额分析并记录观察截点）")
            st.dataframe(pd.DataFrame([{
                "事实ID": b["fact_id"], "阻断原因": b["reason"], "观察截点": b["observation_cutoff"],
            } for b in summary["blocked"]]), hide_index=True, width="stretch")
        st.caption(summary["note"])

    elif sub == "m4_dimension":
        st.subheader("维度读取（keywords / search-terms / placement）")
        c1, c2, c3, c4, c5, c6 = st.columns(6)
        dim = c1.selectbox("维度", ["keywords", "search-terms", "placement"], key="m4_dim")
        camp2 = c2.selectbox("活动", ["全部"] + ds.campaigns(), key="m4_dim_camp")
        store2 = c3.selectbox("店铺", ["全部"] + ds.stores(), key="m4_dim_store")
        win_sel = c4.selectbox("归因窗口", ["全部"] + [str(w) for w in ds.windows()], key="m4_dim_win")
        ccy_sel = c5.selectbox("币种", ["全部"] + (ds.currencies() or ["USD"]), key="m4_dim_ccy")
        sku_sel = c6.selectbox("SKU", ["全部"] + ds.skus(), key="m4_dim_sku")
        dv = m4_service.dimension_view(
            ds, dim,
            campaign_id=None if camp2 == "全部" else camp2,
            store_id=None if store2 == "全部" else store2,
            window_days=None if win_sel == "全部" else int(win_sel),
            currency=None if ccy_sel == "全部" else ccy_sel,
            sku=None if sku_sel == "全部" else sku_sel,
        )
        st.caption(dv["note"])
        if dv["rows"]:
            out = []
            for r in dv["rows"]:
                out.append({
                    "维度值": r["group_label"], "币种": r["currency"], "窗口(天)": r["attribution_window_days"],
                    **_m4_metric_cells(r),
                    "诊断阶段": r["diagnosis"]["stage"],
                    "调查方向": "；".join(r["diagnosis"]["directions"]),
                })
            st.dataframe(pd.DataFrame(out), hide_index=True, width="stretch")
            for r in dv["rows"]:
                with st.expander(f"诊断与下一步取数：{r['group_label']}（{r['diagnosis']['stage']}）"):
                    st.write("调查方向：")
                    for x in r["diagnosis"]["directions"]:
                        st.write(f"- {x}")
                    st.write("下一步取数清单：")
                    for x in r["diagnosis"]["next_data"]:
                        st.write(f"- {x}")
                    for n in r["diagnosis"]["notes"]:
                        st.caption(n)
                    if r["funnel"]["null_note"]:
                        st.info(r["funnel"]["null_note"])
        else:
            st.info("当前筛选条件下没有维度数据。")
        if dv["blocked"]:
            st.warning(f"被阻断 {dv['blocked_count']} 条：")
            st.dataframe(pd.DataFrame(dv["blocked"]), hide_index=True, width="stretch")

    elif sub == "m4_drill":
        st.subheader("异常下钻（保持原筛选条件 → 逐级 keywords / search-terms / placement）")
        c1, c2, c3, c4 = st.columns(4)
        camp3 = c1.selectbox("异常活动", ds.campaigns(), key="m4_drill_camp")
        win3 = c2.selectbox("归因窗口", ["全部"] + [str(w) for w in ds.windows()], key="m4_drill_win")
        ccy3 = c3.selectbox("币种", ["全部"] + (ds.currencies() or ["USD"]), key="m4_drill_ccy")
        store3 = c4.selectbox("店铺", ["全部"] + ds.stores(), key="m4_drill_store")
        c5, c6, c7 = st.columns(3)
        drill_from = c5.text_input("开始日期", value=str(ds.date_range()[0]), key="m4_drill_from")
        drill_to = c6.text_input("结束日期", value=str(ds.date_range()[1]), key="m4_drill_to")
        sku3 = c7.selectbox("SKU", ["全部"] + ds.skus(), key="m4_drill_sku")
        dr = m4_service.drill_view(
            ds, camp3,
            date_from=drill_from.strip() or None, date_to=drill_to.strip() or None,
            store_id=None if store3 == "全部" else store3,
            sku=None if sku3 == "全部" else sku3,
            window_days=None if win3 == "全部" else int(win3),
            currency=None if ccy3 == "全部" else ccy3,
        )
        st.info(dr["preserved_note"])
        sc = dr["scope_summary"]
        cols = st.columns(5)
        f0 = sc["metrics"]
        cols[0].metric("范围内事实", sc["fact_count"])
        cols[1].metric("曝光", f0["impressions"])
        cols[2].metric("点击", f0["clicks"])
        cols[3].metric("ACOS", _pct(f0["acos"]))
        cols[4].metric("诊断阶段", sc["diagnosis"]["stage"])
        st.caption(f"诊断方向：{'；'.join(sc['diagnosis']['directions'])}｜{dr['scope_summary']['diagnosis']['caveat']}")
        st.caption(dr["excluded_note"])
        for lv, lv_view in dr["levels"].items():
            st.markdown(f"**{lv_view['dimension_label']}（{lv}）**：{lv_view['note']}")
            if lv_view["rows"]:
                st.dataframe(pd.DataFrame([{
                    "维度值": r["group_label"], "币种": r["currency"], "窗口(天)": r["attribution_window_days"],
                    **_m4_metric_cells(r), "诊断阶段": r["diagnosis"]["stage"],
                } for r in lv_view["rows"]]), hide_index=True, width="stretch")
            else:
                st.caption("该层没有数据。")

    elif sub == "m4_experiment":
        st.subheader("经营模式差异化决策（FR-065：框架，不是统一阈值）")
        mode = st.selectbox("经营模式", ["铺货", "精品", "品牌"], key="m4_mode")
        md = m4_service.mode_view(mode)
        with st.expander(f"{mode}：{md['goal']}", expanded=True):
            st.write("决策依据：" + "；".join(md["decision_basis"]))
            st.write("动作建议：")
            for a in md["actions"]:
                st.write(f"- {a}")
            st.write("注意：" + "；".join(md["cautions"]))
            st.caption(md["diff_from_others"] + "｜" + md["note"])

        st.subheader("单变量实验建议单（FR-066 / ADS-003：只出建议，不执行外部修改）")
        role = st.selectbox("当前角色（RBAC，复用模块二）", ["planner", "buyer", "viewer"],
                            format_func=lambda r: ROLE_LABELS[r], key="m4_role")
        autonomy = st.selectbox("自治档位（复用模块二策略；广告写动作一律审批）",
                                [x.value for x in AutonomyLevel], key="m4_autonomy")
        if st.session_state.get("m4_draft") is None:
            st.session_state["m4_draft"] = demo_experiment(mode)
        d = st.session_state["m4_draft"]
        with st.form("m4_exp_form"):
            e1, e2 = st.columns(2)
            object_ref = e1.text_input("实验对象", value=d.get("object_ref", "kw-tee-mens-cotton"))
            object_type = e2.selectbox("对象类型", ["keyword", "search_term", "campaign", "budget", "placement"],
                                       index=["keyword", "search_term", "campaign", "budget", "placement"].index(d.get("object_type", "keyword")),
                                       key="m4_exp_type")
            sole_change = st.text_input("唯一主改动（只改一个因素）", value=d.get("sole_change", ""))
            current_state = st.text_input("现状", value=d.get("current_state", ""))
            f1, f2 = st.columns(2)
            date_window = f1.text_input("实验日期窗口", value=d.get("date_window", "2026-12-01 ~ 2026-12-07"))
            population = f2.text_input("人群 / 流量条件", value=d.get("population", ""))
            g1, g2 = st.columns(2)
            primary_metric = g1.text_input("主指标（固定）", value=d.get("primary_metric", "ACOS（同 7 天归因窗口、USD）"))
            guardrail_metric = g2.text_input("守护指标（固定）", value=d.get("guardrail_metric", "CTR 不低于 1.5%"))
            h1, h2, h3 = st.columns(3)
            budget_yuan = h1.number_input("预算上限（元）", min_value=1.0, value=float(d.get("budget_cap_cents", 15000)) / 100.0, step=10.0)
            observe_days = h2.number_input("观察天数", min_value=1, value=int(d.get("observe_days", 7)), step=1)
            owner = h3.text_input("负责人", value=d.get("owner", "广告运营"))
            stop_line = st.text_input("停止线（什么证据说明该停止）", value=d.get("stop_line", ""))
            rollback_action = st.text_input("回退动作", value=d.get("rollback_action", ""))
            why = st.text_input("为什么改", value=d.get("why", ""))
            generated = st.form_submit_button("生成 / 校验实验建议单")
        if generated:
            payload = {
                "experiment_id": d.get("experiment_id", "EXP-ADS-2026-001"),
                "object_type": object_type, "object_ref": object_ref, "current_state": current_state,
                "sole_change": sole_change, "date_window": date_window, "population": population,
                "primary_metric": primary_metric, "guardrail_metric": guardrail_metric,
                "budget_cap_cents": to_cents(budget_yuan), "stop_line": stop_line,
                "owner": owner, "rollback_action": rollback_action, "observe_days": int(observe_days),
                "why": why, "mode": mode,
            }
            res = m4_service.experiment_view(payload=payload)
            st.session_state["m4_draft"] = res
            st.session_state["m4_submit_result"] = None
            st.rerun()

        draft = st.session_state.get("m4_draft") or {}
        if draft.get("status") == "rejected":
            st.error("实验建议单被拒绝：" + "；".join(draft.get("reasons", [])))
        else:
            st.dataframe(pd.DataFrame([{
                "实验单": draft.get("experiment_id"), "对象": f"{draft.get('object_type')} / {draft.get('object_ref')}",
                "唯一主改动": draft.get("sole_change"), "主指标": draft.get("primary_metric"),
                "守护指标": draft.get("guardrail_metric"),
                "预算上限": fmt_cents(draft.get("budget_cap_cents"), "¥"),
                "停止线": draft.get("stop_line"), "回退动作": draft.get("rollback_action"),
                "负责人": draft.get("owner"), "观察天数": draft.get("observe_days"),
                "可执行": "否（只出建议单，需审批 + 人工在广告后台执行）",
            }]), hide_index=True, width="stretch")
            st.caption(draft.get("boundary_note", ""))
            st.caption("干扰与观察限制标注：" + "；".join(draft.get("interference_notes", [])))

            cols = st.columns([1.2, 1.2, 3])
            if cols[0].button("提交审批（进入模块二控制面）", key="m4_submit_btn"):
                try:
                    st.session_state["m4_submit_result"] = st.session_state["m4_center"].submit(
                        draft, role=role, autonomy=autonomy)
                except (PermissionDenied, PolicyDenied, ValueError) as exc:
                    st.session_state["m4_submit_result"] = {"error": str(exc)}
                st.rerun()
            sub_res = st.session_state.get("m4_submit_result")
            if sub_res:
                if sub_res.get("error"):
                    st.error(f"提交被拒：{sub_res['error']}")
                else:
                    st.success(f"已提交：{sub_res['approval_id']}｜提交回执（提交时状态 {sub_res['state']}）｜路由 {sub_res.get('route')}｜"
                               f"风险 {sub_res.get('risk_level')}｜审批人 {'、'.join(sub_res.get('required_approvers', []))}"
                               + ("（幂等重放，未重复建单）" if sub_res.get("idempotent_replay") else ""))
                    st.caption(sub_res.get("reason") or sub_res.get("boundary_note", ""))

        store = st.session_state["m4_store"]
        center = st.session_state["m4_center"]
        ap = ads_approval_view(store, center)
        st.markdown("**广告审批单（同一套审批状态机 + 动作账本 + RBAC）**")
        if ap["approvals"]:
            st.dataframe(pd.DataFrame([{
                "审批单": a["approval_id"], "对象": a["object_ref"], "状态": a["state"],
                "风险": a.get("risk"), "路由": a.get("route"),
                "需审批人": "、".join(a["required_approvers"]),
                "已批准": "、".join(a["approved_by"]) or "—",
                "拒绝人": a.get("rejected_by") or "—",
                "执行人": (a.get("execution") or {}).get("operator", "—"),
                "执行时间": (a.get("execution") or {}).get("confirmed_at", "—"),
            } for a in ap["approvals"]]), hide_index=True, width="stretch")
            for a in ap["approvals"]:
                if a["state"] == "PENDING":
                    with st.expander(f"处理待审批：{a['approval_id']}（{a['object_ref']}）"):
                        approver = st.selectbox("审批人", a["required_approvers"], key=f"m4_approver_{a['approval_id']}")
                        b1, b2 = st.columns(2)
                        if b1.button("批准", key=f"m4_approve_{a['approval_id']}"):
                            try:
                                center.approve(a["approval_id"], approver, role=role)
                            except (PermissionDenied, IllegalTransition) as exc:
                                st.error(str(exc))
                            else:
                                st.rerun()
                        if b2.button("拒绝", key=f"m4_reject_{a['approval_id']}"):
                            try:
                                center.reject(a["approval_id"], approver, role=role)
                            except (PermissionDenied, IllegalTransition) as exc:
                                st.error(str(exc))
                            else:
                                st.rerun()
                elif a["state"] == "APPROVED":
                    with st.expander(f"已批准待人工执行：{a['approval_id']}（本系统不执行外部广告修改）"):
                        ec1, ec2 = st.columns(2)
                        exec_operator = ec1.text_input(
                            "执行人", value="广告运营", key=f"m4_exec_operator_{a['approval_id']}")
                        exec_note = ec2.text_input(
                            "执行备注（广告后台操作说明）", value="", key=f"m4_exec_note_{a['approval_id']}")
                        if st.button("确认已在广告后台人工执行", key=f"m4_confirm_{a['approval_id']}"):
                            try:
                                center.confirm_manual_executed(
                                    a["approval_id"], role=role, note=exec_note, operator=exec_operator)
                            except (PermissionDenied, IllegalTransition) as exc:
                                st.error(str(exc))
                            else:
                                st.rerun()
        else:
            st.caption("还没有广告审批单：生成实验建议单后点「提交审批」。")
        _sheet_rows = execution_sheet_rows(store, center)
        if _sheet_rows:
            _sheet_df = pd.DataFrame(_sheet_rows)
            st.markdown("**人工执行单导出（只导出文件，不调用外部广告接口）**")
            st.caption(f"共 {len(_sheet_df)} 条审批单（含状态/执行人/执行时间列）；运营照单在广告后台执行后，"
                       "回来点「确认已在广告后台人工执行」回填。导出动作记入动作账本。")
            ec1, ec2 = st.columns(2)
            if ec1.download_button(
                "⬇️ 导出执行单 CSV", data=_sheet_df.to_csv(index=False).encode("utf-8-sig"),
                file_name="广告人工执行单.csv", mime="text/csv", key="m4_export_csv",
            ):
                center.log_execution_sheet_export([r["审批单"] for r in _sheet_rows], format="csv")
            if ec2.download_button(
                "⬇️ 导出执行单 JSON",
                data=_sheet_df.to_json(orient="records", force_ascii=False, indent=2).encode("utf-8"),
                file_name="广告人工执行单.json", mime="application/json", key="m4_export_json",
            ):
                center.log_execution_sheet_export([r["审批单"] for r in _sheet_rows], format="json")
        if ap["ledger"]:
            with st.expander(f"广告动作账本（{len(ap['ledger'])} 条）"):
                st.dataframe(pd.DataFrame(ap["ledger"]).rename(columns={
                    "record_id": "记录ID", "action_type": "动作类型", "object_ref": "对象",
                    "risk_level": "风险", "outcome": "结果", "approval_id": "审批单",
                    "policy_version": "策略版本", "created_at": "时间",
                }), hide_index=True, width="stretch")

    elif sub == "m4_boundary":
        st.subheader("拒绝与阻断（FR-071 / FR-072）")
        for rule in m4_service.boundary_view()["boundary_rules"]:
            st.write(f"- {rule}")
        cases = m4_service.boundary_view()["cases"]
        st.dataframe(pd.DataFrame([{
            "场景": c["case"], "判定": c.get("decision", ""),
            "原因": c.get("reason", ""),
            "替代建议": (c.get("alternative") if isinstance(c.get("alternative"), str)
                       else (c.get("alternative") or {}).get("action", "")),
        } for c in cases]), hide_index=True, width="stretch")
        st.caption("拒绝未批准的竞价 / 预算 / 否定词修改；即使批准，本系统也只记录审批、由人工在广告后台执行。"
                   "归因/币种缺失必须阻断；样本不足只给继续观察 + 预算上限（风险约束，不是统计结论）。")


# =====================================================================
# 主入口
# =====================================================================

def main() -> None:
    _inject_styles()
    _render_sidebar()
    page = st.session_state.get("nav_page", DEFAULT_PAGE)
    if page not in NAV_LABELS:
        page = DEFAULT_PAGE
        st.session_state["nav_page"] = page
    if page.startswith("m2_"):
        render_module2(page)
    elif page.startswith("m3_"):
        render_module3(page)
    elif page.startswith("m4_"):
        render_module4(page)
    else:
        render_module1()


if __name__ == "__main__":
    main()
