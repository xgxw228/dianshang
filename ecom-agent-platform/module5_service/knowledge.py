"""FR-077 ~ FR-081 知识切片、规则适用性、冲突处理、检索接口与引用支持性核验。

关键口径：
- 状态 / 有效期 / 范围以可信元数据为准；正文自报「已发布」不构成发布证据；
- draft / withdrawn / 缺失 status 一律不作为可用规则；缺失日期的记 needs_review；
- score 是相似度（本实现用确定性词法相似度代理向量相似度，不是答案正确率）；
- 角色由服务端 API Key 判定，客户端传入的 role 只被忽略并记录告警，不能提权；
- 引用核验分两步：引用必须来自 hits 的 source + section，且原文必须能支持当前结论。
"""
from __future__ import annotations

import hashlib
import re
import threading
from typing import Any, Optional

from module5_service.models import KnowledgeAccessError, RateLimitedError

API_KEYS: dict[str, str] = {
    "key-cs-student": "student",
    "key-teacher": "teacher",
    "key-admin": "admin",
}
_EU_MEMBERS = {"EU", "DE", "FR", "IT", "ES", "NL", "BE", "AT", "SE", "PL", "EU-DE"}

_SYNONYMS: dict[str, list[str]] = {
    "退款后还剩多少钱": ["refund_cents", "paid_cents", "退款", "订单", "金额"],
    "还剩多少钱": ["refund_cents", "paid_cents", "退款", "订单", "金额"],
    "付款后还剩多少钱": ["refund_cents", "paid_cents", "退款", "订单", "金额"],
    "退款": ["退款", "退货", "refund", "paid_cents"],
    "退货": ["退货", "退款", "签收", "窗口"],
    "尺码": ["尺码", "胸围", "size", "T恤"],
    "发热": ["发热", "冒烟", "安全", "升级"],
    "冒烟": ["冒烟", "发热", "安全", "升级"],
    "合规": ["合规", "CE", "FCC", "标签", "材料"],
    "价保": ["价保", "差价", "price_match"],
    "退货窗口": ["退货", "签收", "30", "窗口"],
}


# ----------------------------- 规则与切片 -----------------------------

def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def all_rules(knowledge: dict[str, Any]) -> list[dict[str, Any]]:
    """普通规则 + 受保护材料（受保护材料标 protected=True，role=teacher）。"""
    out: list[dict[str, Any]] = []
    for r in knowledge.get("rules") or []:
        item = dict(r)
        item.setdefault("rule_id", item.get("id"))
        item["protected"] = False
        out.append(item)
    for p in knowledge.get("protected_materials") or []:
        item = dict(p)
        item.setdefault("rule_id", item.get("id"))
        item["protected"] = True
        out.append(item)
    return out


def _rule_lookup(knowledge: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(r.get("rule_id")): r for r in all_rules(knowledge)}


def chunk_rule(rule: dict[str, Any]) -> list[dict[str, Any]]:
    """FR-077：规则正文与适用范围不拆散；表格列头、脚注、例外条件随片保留。"""
    base = {
        "rule_id": str(rule.get("rule_id")),
        "source": rule.get("source"),
        "section": rule.get("section"),
        "title": rule.get("title"),
        "version": rule.get("version"),
        "status": rule.get("status"),
        "effective_from": rule.get("effective_from"),
        "effective_to": rule.get("effective_to"),
        "region": rule.get("region"),
        "category": rule.get("category"),
        "platform": rule.get("platform"),
        "role": rule.get("role"),
        "topic": rule.get("topic"),
        "protected": bool(rule.get("protected")),
        "updated_at": rule.get("updated_at"),
        "field_names": list(rule.get("field_names") or []),
        "requirements": list(rule.get("requirements") or []),
    }
    exceptions = [str(x) for x in (rule.get("exceptions") or [])]
    table = rule.get("table") or {}
    footnote = str(table.get("footnote") or rule.get("footnote") or "")
    scope_line = (f"【适用范围】来源 {rule.get('source')} / {rule.get('section')} / 版本 {rule.get('version')} / "
                  f"地区 {rule.get('region')} / 类目 {rule.get('category')} / 平台 {rule.get('platform')} / "
                  f"有效期 {rule.get('effective_from')} ~ {rule.get('effective_to')}")

    body_text = str(rule.get("text") or "")
    if exceptions:
        body_text += "\n【例外】" + "；".join(exceptions)
    if footnote:
        body_text += "\n【脚注】" + footnote
    body_semantic = "\n".join([str(rule.get("title") or ""), scope_line, body_text])
    common = dict(base)
    chunks: list[dict[str, Any]] = [dict(common, **{
        "chunk_id": f"{rule.get('rule_id')}::body",
        "chunk_type": "body",
        "text": body_text,
        "semantic_text": body_semantic,
        "sha256": sha256_text(body_semantic),
        "preserved": ["正文", "适用范围", "例外条件", "脚注"],
    })]
    if table:
        headers = table.get("headers") or []
        rows = table.get("rows") or []
        tlines = ["【表格列头】" + " | ".join(str(h) for h in headers)]
        for row in rows:
            tlines.append(" | ".join(str(c) for c in row))
        if footnote:
            tlines.append("【脚注】" + footnote)
        if exceptions:
            tlines.append("【例外】" + "；".join(exceptions))
        table_text = "\n".join(tlines)
        table_semantic = "\n".join([str(rule.get("title") or ""), scope_line, table_text])
        chunks.append(dict(common, **{
            "chunk_id": f"{rule.get('rule_id')}::table",
            "chunk_type": "table",
            "text": table_text,
            "semantic_text": table_semantic,
            "sha256": sha256_text(table_semantic),
            "preserved": ["表格列头", "表格行", "脚注", "例外条件", "适用范围"],
        }))
    return chunks


def all_chunks(knowledge: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in all_rules(knowledge):
        out.extend(chunk_rule(r))
    return out


# ----------------------------- FR-078 适用性核验 -----------------------------

def _region_match(rule_region: Any, target: Any) -> bool:
    rr = str(rule_region or "").upper()
    tt = str(target or "").upper()
    if not rr or not tt:
        return False
    if rr == "GLOBAL" or rr == tt:
        return True
    if rr == "EU" and tt in _EU_MEMBERS:
        return True
    return False


def rule_applicability(rule: dict[str, Any], *, as_of: str, region: str, category: str,
                       platform: str = "amazon") -> dict[str, Any]:
    reasons: list[str] = []
    needs_review = False
    status = rule.get("status")
    if status is None:
        needs_review = True
        reasons.append("缺失 status：不作为可用规则，需人工复核（needs_review）")
    elif status != "published":
        reasons.append(f"status={status}：未发布规则不得作为可用规则")
    ef, et = rule.get("effective_from"), rule.get("effective_to")
    if not ef or not et:
        needs_review = True
        reasons.append("有效期缺失或无法用严格日期表达（needs_review），不得以 9999 等日期绕过")
    else:
        if as_of < str(ef):
            reasons.append(f"尚未生效（生效日 {ef}）")
        if as_of > str(et):
            reasons.append(f"已过期（截止 {et}）")
    if not _region_match(rule.get("region"), region):
        reasons.append(f"地区不匹配：规则适用 {rule.get('region')}，当前 {region}")
    rule_cat = str(rule.get("category") or "all")
    if rule_cat != "all" and rule_cat != category:
        reasons.append(f"类目不匹配：规则适用 {rule_cat}，当前 {category}")
    rule_platform = rule.get("platform")
    if rule_platform and platform and rule_platform != platform:
        reasons.append(f"平台不匹配：规则适用 {rule_platform}，当前 {platform}")
    if not rule.get("version") or not rule.get("source"):
        reasons.append("版本或来源缺失，无法核验")
    available = not reasons and not needs_review
    return {
        "available": available,
        "status": "usable" if available else ("needs_review" if needs_review else "filtered"),
        "reasons": reasons,
        "needs_review": needs_review,
    }


def _role_allows(rule_role: Any, viewer_role: str) -> bool:
    if viewer_role in ("teacher", "admin"):
        return True
    return str(rule_role or "") == "student"


def filter_rules(knowledge: dict[str, Any], *, as_of: str, region: str, category: str,
                 platform: str = "amazon", role: str = "student") -> dict[str, Any]:
    """FR-078 / BR-007：返回可用规则集合，并列出被过滤规则及逐条原因。"""
    usable: list[dict[str, Any]] = []
    filtered: list[dict[str, Any]] = []
    needs_review: list[dict[str, Any]] = []
    for rule in all_rules(knowledge):
        info = rule_applicability(rule, as_of=as_of, region=region, category=category, platform=platform)
        item = {
            "rule_id": rule.get("rule_id"), "title": rule.get("title"), "source": rule.get("source"),
            "section": rule.get("section"), "version": rule.get("version"),
            "status": rule.get("status", "（缺失）"), "topic": rule.get("topic"),
            "region": rule.get("region"), "category": rule.get("category"),
            "effective_from": rule.get("effective_from"), "effective_to": rule.get("effective_to"),
            "role": rule.get("role"), "protected": bool(rule.get("protected")),
            "reasons": list(info["reasons"]),
        }
        if not _role_allows(rule.get("role"), role):
            item["reasons"].append(f"角色不可见：该切片 role={rule.get('role')}，当前检索身份 {role}")
            filtered.append(item)
            continue
        if info["available"]:
            usable.append(item)
        elif info["needs_review"]:
            needs_review.append(item)
            filtered.append(item)
        else:
            filtered.append(item)
    return {"usable": usable, "filtered": filtered, "needs_review": needs_review,
            "scope": {"as_of": as_of, "region": region, "category": category,
                      "platform": platform, "role": role}}


# ----------------------------- FR-079 规则冲突处理 -----------------------------

def _effective_overlap(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if not all(x.get(k) for x in (a, b) for k in ("effective_from", "effective_to")):
        return False
    return not (a["effective_to"] < b["effective_from"] or b["effective_to"] < a["effective_from"])


def detect_conflicts(candidates: list[dict[str, Any]], *, target_region: Optional[str] = None,
                     target_category: Optional[str] = None) -> dict[str, Any]:
    """FR-079：依次检查地区 / 类目 / 有效期 / 版本；无法消除时停止自动建议并列出来源。

    返回 resolved_candidates（可继续用于自动建议的规则）与 conflicts 列表。
    """
    rules = [dict(r, rule_id=str(r.get("rule_id") or r.get("id"))) for r in candidates]
    conflicts: list[dict[str, Any]] = []
    excluded: set[str] = set()

    # 1) 地区：同一主题同时存在多个非 GLOBAL 地区
    by_topic: dict[str, list[dict[str, Any]]] = {}
    for r in rules:
        by_topic.setdefault(str(r.get("topic") or r.get("rule_id")), []).append(r)
    for topic, group in by_topic.items():
        regions = sorted({str(r.get("region")) for r in group
                          if r.get("region") and r.get("region") != "GLOBAL" and r.get("status") == "published"})
        if len(regions) > 1:
            conflicts.append({
                "topic": topic, "issue_type": "region_mixed",
                "rule_ids": [r["rule_id"] for r in group if r.get("region") in regions],
                "sources": sorted({f"{r.get('source')} / {r.get('section')}" for r in group if r.get("region") in regions}),
                "issue": "地区混用：同一主题同时命中多个地区的已发布规则（如 US 与 EU）",
                "detail": f"涉及地区：{'、'.join(regions)}；不能把不同地区的规则拼在一起作答",
                "resolvable": False,
            })

    # 2) 类目：规则类目与目标类目不匹配（如服装尺码规则用于充电器）
    if target_category:
        for r in rules:
            rcat = r.get("category")
            if rcat and rcat != "all" and rcat != target_category:
                conflicts.append({
                    "topic": r.get("topic"), "issue_type": "category_mixed",
                    "rule_ids": [r["rule_id"]], "sources": [f"{r.get('source')} / {r.get('section')}"],
                    "issue": f"类目混用：规则类目 {rcat} 不适用于当前类目 {target_category}",
                    "detail": "按适用性核验排除该规则，不参与自动建议",
                    "resolvable": True,
                })
                excluded.add(r["rule_id"])

    # 3) 有效期重叠 + 同主题 + 内容不同 → 未消除冲突
    for topic, group in by_topic.items():
        pub = [r for r in group if r.get("status") == "published" and r["rule_id"] not in excluded]
        for i in range(len(pub)):
            for j in range(i + 1, len(pub)):
                a, b = pub[i], pub[j]
                same_region = (a.get("region") == b.get("region")) or "GLOBAL" in (a.get("region"), b.get("region"))
                same_cat = (a.get("category") == b.get("category")) or "all" in (a.get("category"), b.get("category"))
                if same_region and same_cat and _effective_overlap(a, b) and str(a.get("text")) != str(b.get("text")):
                    conflicts.append({
                        "topic": topic, "issue_type": "effective_overlap",
                        "rule_ids": [a["rule_id"], b["rule_id"]],
                        "sources": [f"{a.get('source')} / {a.get('section')}（{a.get('version')}）",
                                    f"{b.get('source')} / {b.get('section')}（{b.get('version')}）"],
                        "issue": "有效期重叠且内容冲突：两份已发布规则同时生效",
                        "detail": (f"规则 {a['rule_id']}（{a.get('version')}）与 {b['rule_id']}（{b.get('version')}）"
                                   f"在 {max(a['effective_from'], b['effective_from'])} ~ "
                                   f"{min(a['effective_to'], b['effective_to'])} 重叠；不取相似度最高者强行覆盖"),
                        "resolvable": False,
                    })

    # 4) 版本：同主题草稿与已发布并存 → 隔离草稿（可消除）
    for topic, group in by_topic.items():
        drafts = [r for r in group if r.get("status") == "draft"]
        pubs = [r for r in group if r.get("status") == "published"]
        if drafts and pubs:
            for d in drafts:
                conflicts.append({
                    "topic": topic, "issue_type": "draft_published_same_topic",
                    "rule_ids": [d["rule_id"]] + [p["rule_id"] for p in pubs],
                    "sources": [f"{d.get('source')} / {d.get('section')}（draft）"] +
                               [f"{p.get('source')} / {p.get('section')}（published）" for p in pubs],
                    "issue": "同主题草稿与已发布并存：草稿不作为可用规则",
                    "detail": "隔离草稿，仅使用已发布版本",
                    "resolvable": True,
                })
                excluded.add(d["rule_id"])

    unresolved = [c for c in conflicts if not c.get("resolvable")]
    resolved_candidates = [r for r in rules if r["rule_id"] not in excluded]
    return {
        "conflicts": conflicts,
        "unresolved": unresolved,
        "stop_auto_suggestion": bool(unresolved),
        "resolved_candidates": resolved_candidates,
        "note": ("存在未消除冲突：停止自动建议，列出来源与冲突内容（不按相似度强行选一条）。"
                 if unresolved else "冲突已消除或无冲突，可继续自动建议。"),
    }


# ----------------------------- FR-080 检索接口与速率限制 -----------------------------

class SearchRateLimiter:
    """本地检索并发闸：同时最多 2 个请求，排队超过 5 秒 → HTTP 429 + Retry-After。"""

    def __init__(self, max_concurrency: int = 2, max_queue_seconds: float = 5.0) -> None:
        self.max_concurrency = max_concurrency
        self.max_queue_seconds = max_queue_seconds
        self._lock = threading.Lock()
        self._in_flight = 0

    def enter(self, simulated_queue_seconds: float = 0.0) -> None:
        with self._lock:
            if self._in_flight >= self.max_concurrency:
                if simulated_queue_seconds > self.max_queue_seconds:
                    raise RateLimitedError(retry_after=int(simulated_queue_seconds - self.max_queue_seconds) + 1)
            self._in_flight += 1

    def leave(self) -> None:
        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)


DEFAULT_LIMITER = SearchRateLimiter()


def role_from_api_key(api_key: Optional[str]) -> str:
    key = str(api_key or "").strip()
    if key not in API_KEYS:
        raise KnowledgeAccessError("缺少或无效的 X-API-Key，拒绝访问知识检索")
    return API_KEYS[key]


def _tokens(text: str) -> set[str]:
    s = str(text or "")
    toks: set[str] = set()
    for w in re.findall(r"[a-zA-Z_][a-zA-Z0-9_]*", s.lower()):
        toks.add(w)
    for seg in re.findall(r"[\u4e00-\u9fff]+", s):
        if len(seg) == 1:
            toks.add(seg)
        for i in range(len(seg) - 1):
            toks.add(seg[i:i + 2])
    return toks


def _expand_query(query: str) -> set[str]:
    toks = _tokens(query)
    for k, vals in _SYNONYMS.items():
        if k in query:
            for v in vals:
                toks.add(v.lower())
                toks.update(_tokens(v))
    return {t for t in toks if len(t) > 0}


_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def _identifier_tokens(query: str, known_fields: set[str]) -> list[str]:
    """只把已知字段名或 snake_case 标识符当字段名检索；'M'、'T'、'apparel' 等不算。"""
    parts = [p.lower() for p in re.split(r"[\s,，。；;？?！!]+", str(query or "").strip()) if p]
    out: list[str] = []
    for p in parts:
        if not _IDENT_RE.match(p):
            continue
        if p in known_fields or "_" in p:
            out.append(p)
    return out


def _score_chunk(chunk: dict[str, Any], query: str, q_tokens: set[str], identifiers: list[str]) -> tuple[float, str]:
    semantic = chunk["semantic_text"]
    field_names = {str(x).lower() for x in chunk.get("field_names") or []}
    # 字段名精确标识符匹配（如 paid_cents）
    for ident in identifiers:
        if ident in field_names:
            return 1.0, "identifier"
        if ident in semantic.lower():
            return 0.86, "identifier"
    if identifiers and not q_tokens:
        return 0.0, "identifier"
    sem_tokens = _tokens(semantic)
    if not q_tokens or not sem_tokens:
        return 0.0, "semantic"
    matched = len(q_tokens & sem_tokens)
    score = matched / max(1, len(q_tokens))
    title_tokens = _tokens(str(chunk.get("title") or ""))
    if title_tokens and (q_tokens & title_tokens):
        score += 0.15
    return round(min(0.95, score), 4), "semantic"


def search_knowledge(knowledge: dict[str, Any], query: str, *, limit: int = 5,
                     api_key: str = "key-cs-student", requested_role: Optional[str] = None,
                     limiter: Optional[SearchRateLimiter] = None,
                     simulated_queue_seconds: float = 0.0) -> dict[str, Any]:
    role = role_from_api_key(api_key)
    warnings: list[str] = []
    if requested_role and requested_role != role:
        warnings.append(f"客户端传入 role={requested_role} 已忽略：角色由服务端密钥判定，不能通过 JSON 参数提权")
    lim = limiter or DEFAULT_LIMITER
    lim.enter(simulated_queue_seconds)
    try:
        chunks = all_chunks(knowledge)
    finally:
        lim.leave()
    if role == "student":
        chunks = [c for c in chunks if c.get("role") == "student" and not c.get("protected")]
    known_fields = {str(f).lower() for c in chunks for f in (c.get("field_names") or [])}
    identifiers = _identifier_tokens(query, known_fields)
    q_tokens = _expand_query(query)
    scored: list[tuple[float, str, dict[str, Any]]] = []
    for ch in chunks:
        score, route = _score_chunk(ch, query, q_tokens, identifiers)
        if score > 0:
            scored.append((score, route, ch))
    scored.sort(key=lambda x: (-x[0], x[2]["chunk_id"]))
    top = scored[:max(1, int(limit))]
    hits: list[dict[str, Any]] = []
    routes: set[str] = set()
    for score, route, ch in top:
        routes.add(route)
        hits.append({
            "id": ch["chunk_id"], "score": score, "source": ch.get("source"),
            "title": ch.get("title"), "section": ch.get("section"), "text": ch.get("text"),
            "role": ch.get("role"), "sha256": ch.get("sha256"), "version": ch.get("version"),
            "rule_id": ch.get("rule_id"), "status": ch.get("status"),
            "effective_from": ch.get("effective_from"), "effective_to": ch.get("effective_to"),
            "region": ch.get("region"), "category": ch.get("category"), "platform": ch.get("platform"),
        })
    if routes == {"identifier"}:
        route_label = "identifier"
    elif routes == {"semantic"}:
        route_label = "semantic"
    elif routes:
        route_label = "hybrid"
    else:
        route_label = "none"
    return {
        "query": query, "role": role, "route": route_label, "hits": hits, "warnings": warnings,
        "note": "score 是相似度（本实现为确定性词法相似度代理向量相似度），不是答案正确率。",
        "rate_limit": {"max_concurrency": lim.max_concurrency, "max_queue_seconds": lim.max_queue_seconds,
                       "http_429_on_overflow": True, "retry_after_header": True},
    }


def validate_hits(hits: list[dict[str, Any]], *, as_of: str, region: str, category: str,
                  platform: str = "amazon") -> dict[str, Any]:
    usable: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for h in hits:
        pseudo = {
            "status": h.get("status"), "effective_from": h.get("effective_from"),
            "effective_to": h.get("effective_to"), "region": h.get("region"),
            "category": h.get("category"), "platform": h.get("platform"),
            "version": h.get("version"), "source": h.get("source"),
        }
        info = rule_applicability(pseudo, as_of=as_of, region=region, category=category, platform=platform)
        enriched = dict(h, applicability=info["status"], reasons=info["reasons"])
        if info["available"]:
            usable.append(enriched)
        else:
            rejected.append(enriched)
    return {
        "usable": usable, "rejected": rejected,
        "counts": {"total": len(hits), "usable": len(usable), "rejected": len(rejected)},
        "note": "命中 ≠ 可用：仍须通过 published + 当前生效 + 范围匹配 + 权限校验。",
    }


# ----------------------------- FR-081 引用支持性核验 -----------------------------

_OVERREACH = ["已批准", "已退款", "已经退款", "已到账", "保证", "一定", "无条件", "肯定", "必然",
              "100%", "立即到账", "明天到账", "今天到账", "包退", "全额退款", "已同意", "将退款", "会退款"]


def _norm(s: Any) -> str:
    return re.sub(r"\s+", "", str(s or ""))


def _claim_supported(claim: str, quote: str) -> tuple[bool, str]:
    c, q = _norm(claim), _norm(quote)
    if not c:
        return False, "结论为空，无法核验"
    for word in _OVERREACH:
        if word in c and word not in q:
            return False, f"过度承诺：规则原文只写「可申请 / 按流程」，不支持结论中的「{word}」"
    if "可申请" in q:
        for neg in ("无需申请", "不用申请", "不需要申请", "免申请", "无需提交申请"):
            if neg in c:
                return False, "规则原文只支持「可申请」，不能写成「无需申请」"
        if "申请" not in c and any(x in c for x in ("可退", "可以退", "能退", "支持退", "批准", "退款已")):
            return False, "规则原文只支持「可申请」，不能写成「已批准 / 必然可退 / 支持退」"
    nums = re.findall(r"(?<![vV])\d+(?:\.\d+)?", claim)
    for n in nums:
        if n not in quote:
            return False, f"结论中的数字/期限「{n}」在引用原文中找不到"
    claim_toks = _tokens(claim)
    quote_toks = _tokens(quote)
    if claim_toks and quote_toks:
        overlap = len(claim_toks & quote_toks) / max(1, len(claim_toks))
        if overlap < 0.25:
            return False, "引用原文与当前结论主题不相关，不能支持该结论"
    return True, "引用来自 hits 且原文蕴含当前结论"


def verify_citation(citation: dict[str, Any], claim: str, hits: list[dict[str, Any]]) -> dict[str, Any]:
    source = citation.get("source")
    section = citation.get("section")
    quote = str(citation.get("quote") or "")
    rule_id = citation.get("rule_id")
    candidates = [h for h in hits if h.get("source") == source and h.get("section") == section
                  and (not rule_id or h.get("rule_id") == rule_id)]
    base = {"source": source, "section": section, "quoted_text": quote, "claim": claim,
            "rule_id": rule_id}
    if not candidates:
        return dict(base, support_status="not_in_hits", supported=False,
                    reason=f"引用的来源/章节不在检索 hits 中：{source} / {section}（引用必须来自 hits）")
    nquote = _norm(quote)
    if not nquote:
        return dict(base, support_status="empty_quote", supported=False, reason="引用原文为空")
    matched_hit = None
    for h in candidates:
        if nquote in _norm(h.get("text")):
            matched_hit = h
            break
    if matched_hit is None:
        return dict(base, support_status="quote_not_found", supported=False,
                    reason="文档存在不代表里面说过这句话：引用原文在命中片段中找不到")
    ok, why = _claim_supported(claim, quote)
    return dict(base, support_status="supported" if ok else "unsupported_overreach",
                supported=ok, reason=why, hit_id=matched_hit.get("id"),
                hit_version=matched_hit.get("version"))


def review_citations(citations: list[dict[str, Any]], claims: list[str],
                     hits: list[dict[str, Any]]) -> dict[str, Any]:
    """逐条核验：citations 与 claims 一一对应。"""
    results = [verify_citation(c, cl, hits) for c, cl in zip(citations, claims)]
    for c, cl in zip(citations[len(results):], claims[len(results):]):
        results.append(verify_citation(c, cl, hits))
    return {
        "results": results,
        "all_supported": all(r["supported"] for r in results) if results else False,
        "failures": [r for r in results if not r["supported"]],
        "note": "引用确实存在是第一步；原文是否蕴含结论、规则是否适用是下一步。",
    }
