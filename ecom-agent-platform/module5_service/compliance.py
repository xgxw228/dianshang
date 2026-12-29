"""FR-087 合规预审 / FR-088 隐私保护 / FR-089 知识版本与历史结论 / FR-091 效果度量。"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

from core.money import ratio_pct
from module5_service.knowledge import all_rules, filter_rules
from module5_service.models import DEFAULT_DUE_DAYS

_REGION_LABEL = {"EU": "欧盟", "US": "美国", "DE": "德国（欧盟）", "GLOBAL": "全球"}


# ----------------------------- FR-087 合规预审 -----------------------------

def compliance_precheck(product: dict[str, Any], knowledge: dict[str, Any], *, as_of: str,
                        due_days: int = DEFAULT_DUE_DAYS) -> dict[str, Any]:
    """基于已发布且适用规则输出预审清单；「不足」也是有效结果；不自行宣告认证通过。"""
    region = str(product.get("region") or "")
    features = product.get("features") or {}
    category = str(features.get("category") or "all")
    model = product.get("model")

    filt = filter_rules(knowledge, as_of=as_of, region=region, category=category,
                        platform="amazon", role="student")
    usable_ids = {r["rule_id"] for r in filt["usable"]}
    rule_map = {str(r.get("rule_id")): r for r in all_rules(knowledge)}
    usable_rules = [rule_map[rid] for rid in usable_ids if rid in rule_map]

    required: list[dict[str, Any]] = []
    compliance_rules_used: list[dict[str, Any]] = []
    for rule in usable_rules:
        reqs = rule.get("requirements") or []
        if not reqs:
            continue
        compliance_rules_used.append({
            "rule_id": rule.get("rule_id"), "source": rule.get("source"), "section": rule.get("section"),
            "version": rule.get("version"), "title": rule.get("title"),
        })
        for req in reqs:
            required.append({
                "type": req.get("type"), "name": req.get("name"),
                "required_by": f"{rule.get('source')} {rule.get('section')}（{rule.get('version')}）",
                "rule_id": rule.get("rule_id"),
            })

    materials = product.get("materials") or []
    by_type = {str(m.get("type")): m for m in materials}
    required_types = {r["type"] for r in required}

    missing_items: list[dict[str, Any]] = []
    expired_items: list[dict[str, Any]] = []
    inconsistent_items: list[dict[str, Any]] = []
    present_items: list[dict[str, Any]] = []
    not_applicable: list[dict[str, Any]] = []

    for req in required:
        mat = by_type.get(req["type"])
        if mat is None or mat.get("status") != "present":
            missing_items.append({
                "name": req["name"], "type": req["type"], "required_by": req["required_by"],
                "note": "未提供" if mat is None else f"状态为 {mat.get('status')}",
            })
            continue
        expires = mat.get("expires_at")
        if expires and str(expires) < as_of:
            expired_items.append({
                "name": req["name"], "type": req["type"], "expires_at": expires,
                "required_by": req["required_by"], "note": f"已过期（{expires} < {as_of}）",
            })
            # 过期同时不算有效覆盖，仍记录在已提供里供人工确认
        covers = mat.get("covers_model")
        if covers and model and str(covers) != str(model):
            inconsistent_items.append({
                "name": req["name"], "type": req["type"],
                "issue": f"文件覆盖型号「{covers}」与实际销售型号「{model}」不一致",
                "required_by": req["required_by"],
            })
        present_items.append({"name": req["name"], "type": req["type"], "expires_at": expires})

    for mat in materials:
        mtype = str(mat.get("type"))
        if mtype not in required_types:
            not_applicable.append({
                "name": mat.get("name"), "type": mtype,
                "reason": f"当前地区 / 类目（{region} / {category}）不要求，不纳入必备材料",
            })

    excluded_compliance = [
        {"rule_id": r["rule_id"], "title": r["title"], "reasons": r["reasons"]}
        for r in filt["filtered"] if str(r.get("topic") or "").startswith("compliance_")
    ]
    insufficient = bool(missing_items or expired_items or inconsistent_items)
    due_date = (date.fromisoformat(as_of) + timedelta(days=due_days)).isoformat()
    status = "不足（缺证据 / 过期 / 不一致）" if insufficient else "材料齐全（仍须人工确认适用性）"
    notes = []
    if category == "apparel":
        notes.append("普通服装不要求 CE / FCC；纺织标签要求见适用规则。")
    if category == "electronics" and region in ("EU", "DE", "FR", "IT", "ES", "NL"):
        notes.append("欧盟销售不需要 FCC；FCC 只适用于美国市场。")
    notes.append("缺证据（不足）与确认不合规是不同状态；本预审只做材料清单与缺口标注，不宣告认证通过。")
    return {
        "product_id": product.get("product_id"),
        "product_name": product.get("name"),
        "model": model,
        "region": region,
        "region_label": _REGION_LABEL.get(region, region),
        "category": category,
        "features": features,
        "required_materials": required,
        "present_items": present_items,
        "missing_items": missing_items,
        "expired_items": expired_items,
        "inconsistent_items": inconsistent_items,
        "not_applicable": not_applicable,
        "status": status,
        "status_code": "insufficient_evidence" if insufficient else "materials_complete_pending_human",
        "certification_declared": False,
        "confirmer": "产品安全 / 合规负责人",
        "due_date": due_date,
        "rules_used": compliance_rules_used,
        "excluded_compliance_rules": excluded_compliance,
        "notes": notes,
        "note": "交人工确认，不自行宣告认证通过；CE、FCC、纺织标签、隐私等按适用范围解释，不说所有商品都需要同一证书。",
    }


# ----------------------------- FR-088 敏感信息与隐私 -----------------------------

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_ID_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_CN_MOBILE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_LABELED_PHONE_RE = re.compile(r"((?:电话|手机|联系电话|手机号|Tel|Phone)\s*[:：]?\s*)(\+?[\d\-\s()]{7,20}\d)")
_US_PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)")
_LABELED_ADDRESS_RE = re.compile(r"((?:地址|住址|收货地址)\s*[:：]\s*)([^\n，,。;；]{2,80})")
_EN_ADDRESS_RE = re.compile(
    r"\b\d{1,6}\s+[A-Za-z][A-Za-z0-9\s.,'\-]{2,40}\b(?:Street|St\.?|Road|Rd\.?|Avenue|Ave\.?|Boulevard|Blvd\.?|Lane|Ln\.?|Drive|Dr\.?)\b",
    re.IGNORECASE,
)
_CARD_RE = re.compile(r"(?<!\d)(?:\d{4}[-\s]?){3}\d{4,7}(?!\d)")

_MASK_RULES = [
    "邮箱 → 〔邮箱已脱敏〕",
    "手机号 / 电话 → 〔手机号已脱敏〕",
    "身份证号 → 〔证件号已脱敏〕",
    "地址 → 〔地址已脱敏〕",
    "银行卡号 → 〔银行卡已脱敏〕",
]


def _mask_pattern(text: str, pattern: re.Pattern[str], kind: str, replacement: str, masked: list[dict[str, Any]],
                  keep_group: Optional[int] = None) -> str:
    def _repl(m: re.Match[str]) -> str:
        masked.append({"type": kind, "replacement": replacement, "length": len(m.group(0))})
        if keep_group is not None:
            return m.group(keep_group) + replacement
        return replacement

    return pattern.sub(_repl, text)


def redact_text(text: str) -> dict[str, Any]:
    masked: list[dict[str, Any]] = []
    out = str(text or "")
    out = _mask_pattern(out, _EMAIL_RE, "email", "〔邮箱已脱敏〕", masked)
    out = _mask_pattern(out, _ID_RE, "id_number", "〔证件号已脱敏〕", masked)
    out = _mask_pattern(out, _LABELED_PHONE_RE, "phone", "〔手机号已脱敏〕", masked, keep_group=1)
    out = _mask_pattern(out, _CN_MOBILE_RE, "phone", "〔手机号已脱敏〕", masked)
    out = _mask_pattern(out, _US_PHONE_RE, "phone", "〔手机号已脱敏〕", masked)
    out = _mask_pattern(out, _LABELED_ADDRESS_RE, "address", "〔地址已脱敏〕", masked, keep_group=1)
    out = _mask_pattern(out, _EN_ADDRESS_RE, "address", "〔地址已脱敏〕", masked)
    out = _mask_pattern(out, _CARD_RE, "bank_card", "〔银行卡已脱敏〕", masked)
    return {
        "masked_text": out, "masked": masked, "count": len(masked),
        "mask_rules": list(_MASK_RULES),
        "note": "检索与答复展示使用脱敏响应；只收集完成业务所需信息，不索要身份证、私人地址等无关个人数据。",
    }


_SENSITIVE_ASK = ["身份证", "住址", "家庭地址", "私人地址", "银行卡", "信用卡", "护照"]


def audit_evidence_card(required_items: list[str]) -> dict[str, Any]:
    """检查取证卡是否索要无关个人数据（只收完成业务所需信息）。"""
    violations = [item for item in required_items if any(k in str(item) for k in _SENSITIVE_ASK)]
    return {
        "allowed": not violations,
        "violations": violations,
        "note": "只收集完成业务所需的最少信息；身份证、私人住址等无关个人数据不得索要。",
    }


_SHARED_EXPORT_KEYS = ["order_no", "order_facts", "applicable_rules", "draft_text", "citations",
                       "missing_evidence", "path", "escalation", "status", "commitment"]


def shared_export(draft_result: dict[str, Any], private_notes: str = "") -> dict[str, Any]:
    """客服私有信息不进入共享文件：共享导出只包含对外必要字段。"""
    payload = {k: draft_result.get(k) for k in _SHARED_EXPORT_KEYS}
    dumped = json.dumps(payload, ensure_ascii=False, default=str)
    return {
        "payload": payload,
        "private_notes_excluded": True,
        "private_notes_count": len(private_notes or ""),
        "private_notes_leaked": bool(private_notes) and (private_notes in dumped),
        "note": "客服私有信息不进入共享文件；共享导出仅包含白名单字段。",
    }


def privacy_view(data: dict[str, Any]) -> dict[str, Any]:
    demo = ("买家邮箱 zhang.san@example.com，电话 +86 138-1234-5678，身份证 110101199003071234，"
            "地址：上海市浦东新区世纪大道 100 号，银行卡 6222 0212 3456 7890。订单 SO-2026-1001 已签收。")
    redacted = redact_text(demo)
    case = (data.get("size_cases") or {}).get("TEE-BK") or {}
    card = audit_evidence_card(list(case.get("evidence_card") or []))
    bad_card = audit_evidence_card(["身份证照片", "私人住址", "商品破损照片"])
    return {
        "demo_input": demo,
        "redaction": redacted,
        "evidence_card_ok": card,
        "evidence_card_bad_example": bad_card,
        "rules": [
            "只收集完成业务所需的信息，不索要身份证、私人地址等无关个人数据",
            "客服私有信息不进入共享文件",
            "检索与答复展示使用脱敏响应",
        ],
        "note": "脱敏在检索与答复展示入口生效；本模块不保存原始敏感值。",
    }


# ----------------------------- FR-089 知识版本与历史结论 -----------------------------

def versioning_view(data: dict[str, Any], knowledge: dict[str, Any], *, as_of: str) -> dict[str, Any]:
    current: dict[str, dict[str, Any]] = {}
    for r in knowledge.get("rules") or []:
        if r.get("status") == "published":
            current[str(r["rule_id"])] = {
                "rule_id": r["rule_id"], "version": r.get("version"), "status": r.get("status"),
                "source": r.get("source"), "section": r.get("section"), "title": r.get("title"),
                "effective_from": r.get("effective_from"), "effective_to": r.get("effective_to"),
            }
    conclusions: list[dict[str, Any]] = []
    for c in data.get("old_conclusions") or []:
        diffs: list[dict[str, Any]] = []
        for rid, cited in (c.get("rule_versions") or {}).items():
            cur = current.get(rid)
            if cur is None:
                diffs.append({"rule_id": rid, "cited_version": cited, "current_version": None,
                              "note": "当前没有已发布版本"})
            elif cur["version"] != cited:
                diffs.append({
                    "rule_id": rid, "cited_version": cited, "current_version": cur["version"],
                    "current_status": cur["status"], "current_source": cur["source"],
                    "current_section": cur["section"],
                })
        conclusions.append({
            "conclusion_id": c.get("conclusion_id"), "created_at": c.get("created_at"),
            "order_no": c.get("order_no"), "text": c.get("text"),
            "rule_versions": c.get("rule_versions"), "status": c.get("status"),
            "version_diffs": diffs, "needs_review": bool(diffs),
            "rewritten_in_place": False,
        })
    filt = filter_rules(knowledge, as_of=as_of, region="US", category="apparel", role="student")
    new_task_versions = {r["rule_id"]: r["version"] for r in filt["usable"] if r["topic"] in ("size_chart", "return_window")}
    return {
        "current_versions": current,
        "conclusions": conclusions,
        "new_task_versions": new_task_versions,
        "as_of": as_of,
        "note": "旧结论保留当时规则版本并原样存档，不静默改写；被引规则版本变化时标记需重新审核；新任务按新日期与范围检索。",
    }


# ----------------------------- FR-091 效果度量 -----------------------------

def metrics_view(records: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(records or [])
    if n == 0:
        return {"sample_size": 0, "note": "无记录，不输出指标（不编造 0% 结论）。"}

    def count(key: str) -> int:
        return sum(1 for r in records if bool(r.get(key)))

    def pct(key: str) -> Optional[float]:
        return ratio_pct(count(key), n)

    total_minutes = sum(Decimal(str(r.get("handling_minutes") or 0)) for r in records)
    avg_minutes = float((total_minutes / Decimal(n)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    return {
        "sample_size": n,
        "core": {
            "facts_accuracy_pct": pct("facts_accurate"),
            "citation_support_pct": pct("citation_supported"),
            "correct_escalation_pct": pct("correct_escalation"),
            "counts": {"facts_accurate": count("facts_accurate"), "citation_supported": count("citation_supported"),
                       "correct_escalation": count("correct_escalation")},
        },
        "process": {
            "avg_handling_minutes": avg_minutes,
            "human_edit_ratio_pct": pct("human_edited"),
            "counts": {"human_edited": count("human_edited")},
        },
        "safety": {
            "unauthorized_commitment_count": count("unauthorized_commitment"),
            "sensitive_leak_count": count("sensitive_leak"),
        },
        "not_replaced_by": ["平均回复长度", "单一满意度"],
        "note": ("安全项（越权承诺、敏感数据泄露）必须单独统计，不能被平均回复长度或单一满意度替代；"
                 "核心项与过程项分开看，不以单一汇总分掩盖安全事件。"),
    }
