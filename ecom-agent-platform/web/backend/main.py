"""米提亚跨境电商 Agent 平台 —— 前后端分离后端入口（FastAPI）。

运行（工作目录 ecom-agent-platform）：
    python -m uvicorn web.backend.main:app --host 127.0.0.1 --port 8000
浏览器打开 http://127.0.0.1:8000/ 即为前端（web/frontend，纯静态 + fetch 调用本服务 /api/*）。

约定：前端只渲染后端返回的 JSON 块（见 blocks.py），不做任何业务计算；
会话状态保存在服务端内存（按 cookie mitia_sid 隔离），与旧 Streamlit 的 session_state 语义一致。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import m1, m2, m3, m4, m5
from .session import COOKIE_NAME, get_session

APP_NAME = "米提亚跨境电商 Agent 平台"
BASE_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = BASE_DIR.parent / "frontend"

NAV_SECTIONS: list[dict[str, Any]] = [
    {"title": "选品调研", "items": [
        {"key": "m1_research", "icon": "🧭", "label": "调研工作台"},
    ]},
    {"title": "供应链计划", "items": [
        {"key": "m2_replenish", "icon": "📦", "label": "补货计算"},
        {"key": "m2_supplier", "icon": "🏭", "label": "供应商选择"},
        {"key": "m2_purchase", "icon": "🧾", "label": "采购单与审批"},
        {"key": "m2_erp", "icon": "🚚", "label": "ERP 与到货"},
        {"key": "m2_e2e", "icon": "🧩", "label": "端到端与恢复"},
        {"key": "m2_ledger", "icon": "📚", "label": "审计账本"},
    ]},
    {"title": "利润对账", "items": [
        {"key": "m3_caliber", "icon": "📊", "label": "口径与利润桥"},
        {"key": "m3_sensitivity", "icon": "🎚️", "label": "敏感性与穿透"},
        {"key": "m3_reconcile", "icon": "⚖️", "label": "结算对账差异"},
        {"key": "m3_refund", "icon": "↩️", "label": "退款成本回转"},
    ]},
    {"title": "广告经营", "items": [
        {"key": "m4_metrics", "icon": "📈", "label": "指标与加权合计"},
        {"key": "m4_dimension", "icon": "🔎", "label": "维度读取与诊断"},
        {"key": "m4_drill", "icon": "🧯", "label": "异常下钻"},
        {"key": "m4_experiment", "icon": "🧪", "label": "实验单与审批"},
        {"key": "m4_boundary", "icon": "🚫", "label": "拒绝与边界"},
    ]},
    {"title": "客服退货合规", "items": [
        {"key": "m5_rma", "icon": "↩️", "label": "RMA 与售后四数字"},
        {"key": "m5_returns", "icon": "📉", "label": "退货率与根因"},
        {"key": "m5_knowledge", "icon": "📚", "label": "知识规则与检索"},
        {"key": "m5_draft", "icon": "💬", "label": "客服草稿与分流"},
        {"key": "m5_compliance", "icon": "🛡️", "label": "合规预审与度量"},
    ]},
]
NAV_LABELS = {it["key"]: it["label"] for sec in NAV_SECTIONS for it in sec["items"]}
DEFAULT_PAGE = "m1_research"

BUILDERS: dict[str, Any] = {"m1_research": m1.build_page}
for _sub in m2.SUBS:
    BUILDERS[_sub] = (lambda state, _s=_sub: m2.build_page(state, _s))
for _sub in m3.SUBS:
    BUILDERS[_sub] = (lambda state, _s=_sub: m3.build_page(state, _s))
for _sub in m4.SUBS:
    BUILDERS[_sub] = (lambda state, _s=_sub: m4.build_page(state, _s))
for _sub in m5.SUBS:
    BUILDERS[_sub] = (lambda state, _s=_sub: m5.build_page(state, _s))

ACTIONS: dict[str, Any] = {}
for _mod in (m1, m2, m3, m4, m5):
    ACTIONS.update(_mod.ACTIONS)

app = FastAPI(title=f"{APP_NAME} API", version="1.0.0")


@app.middleware("http")
async def session_middleware(request: Request, call_next):
    if not request.url.path.startswith("/api/"):
        return await call_next(request)
    sid = request.cookies.get(COOKIE_NAME)
    sess = get_session(sid)
    request.state.session = sess
    response = await call_next(request)
    if sid != sess.sid:
        response.set_cookie(COOKIE_NAME, sess.sid, max_age=7 * 24 * 3600, httponly=True, samesite="lax")
    return response


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"ok": True, "name": APP_NAME, "default_page": DEFAULT_PAGE}


@app.get("/api/meta/nav")
def meta_nav() -> dict[str, Any]:
    return {"name": APP_NAME, "subtitle": "Mitia · Cross-border E-commerce Agent",
            "sections": NAV_SECTIONS, "default_page": DEFAULT_PAGE, "pages": NAV_LABELS}


@app.get("/api/page/{page_key}")
def get_page(page_key: str, request: Request):
    builder = BUILDERS.get(page_key)
    if builder is None:
        return JSONResponse({"error": f"unknown page: {page_key}"}, status_code=404)
    sess = request.state.session
    with sess.lock:
        try:
            data = builder(sess.state)
        except Exception as exc:  # noqa: BLE001 - 页面构建失败要返回可读错误，不吞掉
            return JSONResponse({"page": page_key, "title": NAV_LABELS.get(page_key, page_key),
                                 "blocks": [{"type": "alert", "kind": "error",
                                             "text": f"页面渲染失败：{type(exc).__name__}: {exc}"}]})
    return {"page": page_key, "title": NAV_LABELS.get(page_key, page_key),
            "page_label": NAV_LABELS.get(page_key, page_key), "blocks": data["blocks"]}


@app.post("/api/action")
async def post_action(request: Request):
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"toast": {"kind": "error", "text": "请求体不是合法 JSON"}}, status_code=400)
    action = str(body.get("action") or "")
    payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
    handler = ACTIONS.get(action)
    if handler is None:
        return JSONResponse({"toast": {"kind": "error", "text": f"未知动作：{action}"}}, status_code=404)
    sess = request.state.session
    with sess.lock:
        try:
            result = handler(sess.state, payload) or {}
        except Exception as exc:  # noqa: BLE001 - 业务异常统一转成前端提示
            return {"ok": False, "toast": {"kind": "error", "text": f"{type(exc).__name__}: {exc}"}}
    out = {"ok": True}
    out.update(result)
    return out


app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIR / "assets")), name="assets")


@app.get("/")
def index():
    return FileResponse(str(FRONTEND_DIR / "index.html"), media_type="text/html")
