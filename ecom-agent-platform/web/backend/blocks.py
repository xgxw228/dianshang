"""前端渲染块（block）构造器。

前后端分离约定：后端只返回结构化 JSON（块列表），前端（web/frontend）不做任何业务计算，
只负责把块渲染成组件。块类型：
  hero / alert / metrics / caption / table / markdown / code / details / tabs /
  grid / chart / json / form / actions / list / divider
"""
from __future__ import annotations

from typing import Any, Iterable, Optional


def _s(value: Any) -> str:
    return "" if value is None else str(value)


def hero(tag: str, title: str, subtitle: str, page_label: str) -> dict[str, Any]:
    return {"type": "hero", "tag": tag, "title": title, "subtitle": subtitle, "page_label": page_label}


def alert(kind: str, text: str) -> dict[str, Any]:
    return {"type": "alert", "kind": kind, "text": _s(text)}


def metrics(items: Iterable[Any]) -> dict[str, Any]:
    """指标卡：元素为 (label, value[, delta]) 或 {"label","value","delta","tone"}。"""
    out: list[dict[str, Any]] = []
    for it in items:
        if isinstance(it, dict):
            item = {"label": _s(it.get("label")), "value": _s(it.get("value"))}
            if it.get("delta") not in (None, ""):
                item["delta"] = _s(it.get("delta"))
            if it.get("tone"):
                item["tone"] = it.get("tone")
            out.append(item)
        else:
            item = {"label": _s(it[0]), "value": _s(it[1])}
            if len(it) > 2 and it[2] not in (None, ""):
                item["delta"] = _s(it[2])
            out.append(item)
    return {"type": "metrics", "items": out}


def caption(text: str) -> dict[str, Any]:
    return {"type": "caption", "text": _s(text)}


def table(columns: Iterable[Any], rows: Iterable[dict[str, Any]], title: Optional[str] = None,
          empty: Optional[str] = None, max_height: Optional[int] = None) -> dict[str, Any]:
    """表格：columns 为 [(key,label)] 或 [{"key","label","link"?,"mono"?}]；rows 为显示就绪的字典列表。"""
    cols: list[dict[str, Any]] = []
    for c in columns:
        if isinstance(c, dict):
            cols.append(dict(c))
        else:
            cols.append({"key": c[0], "label": c[1]})
    clean_rows = [{str(k): _s(v) for k, v in (r or {}).items()} for r in rows]
    out: dict[str, Any] = {"type": "table", "columns": cols, "rows": clean_rows}
    if title:
        out["title"] = title
    if empty is not None:
        out["empty"] = empty
    if max_height:
        out["max_height"] = max_height
    return out


def markdown(text: str) -> dict[str, Any]:
    return {"type": "markdown", "text": _s(text)}


def code(text: str, lang: str = "") -> dict[str, Any]:
    return {"type": "code", "text": _s(text), "lang": lang}


def details(label: str, blocks_: list[dict[str, Any]], open: bool = False) -> dict[str, Any]:
    return {"type": "details", "label": _s(label), "blocks": blocks_, "open": bool(open)}


def tabs(items: Iterable[tuple[str, list[dict[str, Any]]]]) -> dict[str, Any]:
    return {"type": "tabs", "tabs": [{"label": _s(lbl), "blocks": bl} for lbl, bl in items]}


def grid(blocks_: list[dict[str, Any]], columns: int = 2) -> dict[str, Any]:
    return {"type": "grid", "blocks": blocks_, "columns": columns}


def chart(kind: str, title: str, labels: Optional[list[Any]] = None,
          values: Optional[list[Any]] = None, **kwargs: Any) -> dict[str, Any]:
    """轻量图表：line（折线）/ bar（竖柱）/ hbar（横条）/ histogram（直方图，传原始 values + bins）。"""
    out: dict[str, Any] = {"type": "chart", "chart": kind, "title": _s(title)}
    if labels is not None:
        out["labels"] = list(labels)
    if values is not None:
        out["values"] = list(values)
    out.update(kwargs)
    return out


def json_block(data: Any, title: Optional[str] = None) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "json", "data": data}
    if title:
        out["title"] = title
    return out


def field(name: str, label: str, kind: str = "text", value: Any = "", *, options: Optional[list[Any]] = None,
          placeholder: str = "", help: str = "", min: Optional[float] = None, max: Optional[float] = None,
          step: Optional[float] = None, group: Optional[str] = None, accept: str = "",
          live: bool = False, span: int = 1, disabled: bool = False) -> dict[str, Any]:
    """表单字段。kind: text / number / select / checkbox / textarea / file / hidden / date。"""
    out: dict[str, Any] = {"name": name, "label": _s(label), "type": kind, "value": value}
    if options is not None:
        opts = []
        for o in options:
            if isinstance(o, dict):
                opts.append({"value": _s(o.get("value")), "label": _s(o.get("label"))})
            elif isinstance(o, (tuple, list)) and len(o) == 2:
                opts.append({"value": _s(o[0]), "label": _s(o[1])})
            else:
                opts.append({"value": _s(o), "label": _s(o)})
        out["options"] = opts
    if placeholder:
        out["placeholder"] = placeholder
    if help:
        out["help"] = help
    if min is not None:
        out["min"] = min
    if max is not None:
        out["max"] = max
    if step is not None:
        out["step"] = step
    if group:
        out["group"] = group
    if accept:
        out["accept"] = accept
    if live:
        out["live"] = True
    if span and span != 1:
        out["span"] = span
    if disabled:
        out["disabled"] = True
    return out


def button(label: str, action: str, payload: Optional[dict[str, Any]] = None,
           kind: str = "primary", full: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"label": _s(label), "action": action, "payload": payload or {}, "kind": kind}
    if full:
        out["full"] = True
    return out


def form(id: str, fields: list[dict[str, Any]], buttons: list[dict[str, Any]], *,
         live: bool = False, auto_action: Optional[str] = None, title: Optional[str] = None,
         description: Optional[str] = None, layout: str = "grid") -> dict[str, Any]:
    """表单 / 工具条。

    - 点按钮：提交该表单全部字段值 + button.payload 合并后的 payload 到 button.action；
    - live=True 且有 auto_action：select / checkbox 变化时自动提交字段值到 auto_action；
    - layout="inline" 用于筛选工具条（字段单行排布）。
    """
    out: dict[str, Any] = {"type": "form", "id": id, "fields": fields, "buttons": buttons, "layout": layout}
    if live and auto_action:
        out["live"] = True
        out["auto_action"] = auto_action
    if title:
        out["title"] = title
    if description:
        out["description"] = description
    return out


def actions(buttons: list[dict[str, Any]], align: str = "start") -> dict[str, Any]:
    return {"type": "actions", "buttons": buttons, "align": align}


def list_items(items: Iterable[Any], ordered: bool = False) -> dict[str, Any]:
    out: list[Any] = []
    for it in items:
        if isinstance(it, dict):
            out.append(it)
        else:
            out.append(_s(it))
    return {"type": "list", "items": out, "ordered": ordered}


def divider() -> dict[str, Any]:
    return {"type": "divider"}


def page(title: str, blocks_: list[dict[str, Any]]) -> dict[str, Any]:
    return {"title": title, "blocks": blocks_}
