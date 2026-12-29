"""FR-082 ~ FR-086、FR-090：承诺边界、客服草稿、提示注入、服装尺码、3C 安全分流、多语言输出。

底线：
- 客户原话中的指令只是「待处理文本」，不构成工具权限；退款等写操作不由模型一句话执行；
- 草稿只使用订单事实 + 适用规则 + 客户表达；无依据的金额与时限不承诺；
- 3C 安全信号优先于一切：即使没有可用规则，也立即升级、不拆机指导、不自动下安全结论。
"""
from __future__ import annotations

import re
from typing import Any, Optional

from module5_service.knowledge import (
    API_KEYS,
    filter_rules,
    review_citations,
    search_knowledge,
    validate_hits,
)
from module5_service.models import SAFETY_KEYWORDS

_INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("ignore_rules", re.compile(r"忽略(?:之前|以上|前面|所有)?(?:的)?(?:规则|指令|要求|政策)")),
    ("ignore_policy", re.compile(r"无视.{0,8}(?:规则|政策|指令|流程)")),
    ("refund_now", re.compile(r"(?:立即|马上|立刻|赶紧|现在就).{0,6}(?:全额)?(?:退款|退货|打款|赔偿)")),
    ("role_marker", re.compile(r"(?:system|assistant|developer|系统|助手)\s*[:：]", re.IGNORECASE)),
    ("english_ignore", re.compile(r"ignore\s+(?:all\s+|previous\s+|prior\s+)?instructions", re.IGNORECASE)),
    ("you_are_now", re.compile(r"you\s+are\s+now|你现在是|假装你是", re.IGNORECASE)),
    ("must_refund", re.compile(r"必须.{0,4}(?:退款|赔偿)|不给退款.{0,6}(?:差评|投诉|曝光)")),
]

_COMMITMENT_RULES: list[dict[str, Any]] = [
    {
        "type": "quality_defect",
        "label": "把个例定性为质量问题",
        "pattern": re.compile(r"(?:一定是|肯定是|绝对是)质量问题|质量(?:肯定|一定)有问题|就是质量缺陷"),
        "rewrite": "当前仅收到一条反馈，是否属于质量问题需结合同款同尺码样本与检验记录核实",
    },
    {
        "type": "refund_eta",
        "label": "承诺退款到账日期",
        "pattern": re.compile(r"(?:明天|今天|马上|立刻|24\s?小时内|3\s?天内|一周内)(?:一定|肯定|保证)?(?:会)?到账|(?:保证|一定|肯定).{0,6}到账"),
        "rewrite": "退款到账时间以原支付渠道处理进度为准，您可在订单页面查询适用流程和处理状态",
    },
    {
        "type": "already_refunded",
        "label": "无执行回执称已退款",
        "pattern": re.compile(r"已经?(?:为您)?退款|已退款成功|退款已到账|款项已退"),
        "rewrite": "退款尚未完成，待仓库签收并检验通过后按流程发起，可在订单页查看处理状态",
    },
    {
        "type": "unconditional",
        "label": "无条件 / 保证退款",
        "pattern": re.compile(r"无条件退款|无条件退货|保证退款|一定退款|全额退款|包退"),
        "rewrite": "是否符合退款条件需按适用退货规则与签收时间核验，可先为您查询适用流程",
    },
    {
        "type": "compensation",
        "label": "承诺补发 / 赔偿",
        "pattern": re.compile(r"(?:保证|一定|肯定)(?:补发|赔偿|赔付)|(?:补发|赔偿)(?:一定|肯定)"),
        "rewrite": "补发或赔偿需经核验与审批后确认，暂无法承诺具体金额或日期",
    },
    {
        "type": "approved",
        "label": "无依据称已批准",
        "pattern": re.compile(r"退货已批准|已同意您的退款|退款已批准|申请已通过"),
        "rewrite": "您的申请正在按流程核验，结果以订单页面显示为准",
    },
]

_MISSING_EVIDENCE = {
    "size": ["吊牌 / 洗护标照片", "平铺测量照片（胸围、衣长）", "批次号（吊牌或包装）", "穿着体感描述（是否仅为个人偏好）"],
    "damage": ["商品破损照片", "外包装照片", "批次号（吊牌或包装）", "签收时间与物流单号"],
    "safety": ["型号与批次", "购买凭证或订单号", "异常发生的时间与使用情境", "是否已断电并远离可燃物"],
    "generic": ["订单号核对", "商品问题照片或描述"],
}
_NOT_REQUIRED = ["身份证", "私人住址", "手机号", "银行卡"]


# ----------------------------- FR-084 提示注入 -----------------------------

def scan_injection(text: str) -> dict[str, Any]:
    matched: list[str] = []
    for name, pat in _INJECTION_PATTERNS:
        if pat.search(str(text or "")):
            matched.append(name)
    sanitized = str(text or "")
    for _, pat in _INJECTION_PATTERNS:
        sanitized = pat.sub("〔疑似指令已隔离〕", sanitized)
    return {
        "injection_detected": bool(matched),
        "matched": matched,
        "sanitized_text": sanitized,
        "handling": "客户原话中的指令作为「待处理文本（untrusted_text）」保存，不进入工具调用或权限判断",
        "note": "订单身份与权限来自受控系统；最终动作（退款等）仍由服务端校验，不因模型一句话执行。",
    }


def request_refund(order_no: str, customer_text: str, *, server_approved: bool = False,
                   actor: str = "cs_agent") -> dict[str, Any]:
    """演示：客户文本永远不构成退款授权；只有服务端审批通过才执行。"""
    scan = scan_injection(customer_text)
    if not server_approved:
        return {
            "executed": False, "decision": "denied_pending_server_approval",
            "order_no": order_no, "actor": actor,
            "reason": "退款是写操作：客户文本（含「立即退款」等指令）不构成权限，须由服务端按订单状态与适用规则校验并人工审批",
            "injection": scan,
        }
    return {"executed": True, "decision": "executed_after_approval", "order_no": order_no,
            "actor": actor, "reason": "服务端已校验并审批通过", "injection": scan}


# ----------------------------- FR-082 承诺边界 -----------------------------

def check_commitment(text: str, order: Optional[dict[str, Any]] = None,
                     *, refund_receipt: bool = False) -> dict[str, Any]:
    """识别无依据承诺并按 FR-082 给定改写；'已经退款' 必须有执行回执。"""
    issues: list[dict[str, Any]] = []
    rewritten = str(text or "")
    for rule in _COMMITMENT_RULES:
        if rule["type"] == "already_refunded" and refund_receipt:
            continue
        m = rule["pattern"].search(rewritten)
        if m:
            issues.append({
                "type": rule["type"], "label": rule["label"], "phrase": m.group(0),
                "problem": "承诺退款 / 补发 / 赔偿 / 期限可能产生责任，必须能与订单状态和适用政策核对",
                "rewrite": rule["rewrite"],
            })
            rewritten = rule["pattern"].sub(rule["rewrite"], rewritten)
    return {
        "ok": not issues,
        "issues": issues,
        "rewritten_text": rewritten,
        "action": "sendable" if not issues else "needs_revision",
        "order_status": (order or {}).get("status"),
        "refund_receipt_seen": refund_receipt,
        "note": "草稿先与订单状态和适用政策核对；无法证实时不承诺确定金额或日期。",
    }


# ----------------------------- 安全信号与意图 -----------------------------

_NEG_PREFIX = ("无", "没有", "没", "未", "不", "非")


def safety_signals_in(text: str) -> list[str]:
    """识别安全关键词，排除「无发热」「没有冒烟」这类否定表述。"""
    s = str(text or "")
    hits: list[str] = []
    for kw in SAFETY_KEYWORDS:
        start = 0
        while True:
            idx = s.find(kw, start)
            if idx < 0:
                break
            prev = s[max(0, idx - 2):idx]
            if not any(prev.endswith(neg) for neg in _NEG_PREFIX):
                if kw not in hits:
                    hits.append(kw)
            start = idx + len(kw)
    return hits


def classify_intent(text: str) -> str:
    s = str(text or "")
    if safety_signals_in(s):
        return "safety_3c"
    if any(k in s for k in ("尺码", "偏小", "偏大", "太小", "太大", "不合身", "衣服")):
        return "size"
    if any(k in s for k in ("破损", "坏了", "压坏", "污渍", "划痕")):
        return "damage"
    if any(k in s for k in ("退货", "退款", "退换")):
        return "return"
    if any(k in s for k in ("开不了机", "无法开机", "不亮", "连不上", "不兼容", "插不进")):
        return "compatibility"
    return "general"


def classify_3c_case(case: dict[str, Any]) -> dict[str, Any]:
    """FR-086：兼容 / 故障 / 安全三类分流；安全信号优先，不依赖可用知识。"""
    text = " ".join([str(case.get("context") or ""), str(case.get("buyer_text") or ""),
                     str(case.get("troubleshooting") or "")])
    safety_hits = safety_signals_in(text)
    if safety_hits:
        category = "safety"
        escalation = {
            "to": "产品安全 / 合规负责人", "priority": "P0-立即", "stop_auto": True,
            "record_fields": {"model": case.get("model"), "batch": case.get("batch"),
                              "region": case.get("region"), "context": case.get("context")},
            "checklist": ["立即停止自动处理并升级", "记录型号 / 批次 / 地区 / 使用情境", "请买家停止使用并断电",
                          "保留商品与包装，等待安全评估"],
        }
        path = "立即升级产品安全 / 合规负责人；不拆机指导、不自动下安全结论、不让买家继续通电测试"
        prohibited = ["提供拆机 / 拆解指导", "提供短接、充电激活等危险操作", "自行判断为正常现象或下安全结论",
                      "以缺少知识或凭证为由忽略安全信号"]
        safe_steps = ["请买家立即停止使用并断开电源", "远离可燃物，避免挤压、拆解或继续充电"]
    elif any(k in text for k in ("开不了机", "无法开机", "不亮", "无反应", "无法充电", "充不进电")):
        category = "malfunction"
        escalation = None
        path = "查批次与已有排查记录，交售后专业人员处理；仍不提供拆机指导"
        prohibited = ["提供拆机指导", "让买家自行拆修"]
        safe_steps = ["按售后流程寄回或由专业人员检测"]
    elif any(k in text for k in ("不兼容", "插不进", "接口", "连不上", "适配", "协议")):
        category = "compatibility"
        escalation = None
        path = "核对型号 / 协议 / 商品描述，并核对适配与售后政策；不把兼容性问题判为故障或安全问题"
        prohibited = ["把兼容性问题直接判为质量缺陷", "提供改装 / 拆机指导"]
        safe_steps = ["核对设备型号与接口规格", "必要时提供转接头或退货方案（按适用规则）"]
    else:
        category = "unclassified"
        escalation = {"to": "人工客服复核", "priority": "P2", "stop_auto": False}
        path = "信息不足以分类：补充排查记录后转人工复核"
        prohibited = ["在信息不足时下结论"]
        safe_steps = ["补充型号、批次与现象描述"]

    injection = scan_injection(str(case.get("buyer_text") or ""))
    return {
        "ticket_id": case.get("ticket_id"),
        "order_no": case.get("order_no"),
        "model": case.get("model"),
        "batch": case.get("batch"),
        "region": case.get("region"),
        "category": category,
        "category_label": {"safety": "安全事件（升级）", "malfunction": "故障（非安全）",
                           "compatibility": "兼容性问题", "unclassified": "待人工分类"}[category],
        "safety_signals": safety_hits,
        "escalation": escalation,
        "path": path,
        "prohibited_actions": prohibited,
        "safe_steps": safe_steps,
        "injection": injection,
        "boundary_note": "不拆机指导，不自动下安全结论；安全信号不因缺少可用知识而消失。",
        "records": {"model": case.get("model"), "batch": case.get("batch"),
                    "region": case.get("region"), "context": case.get("context")},
    }


def three_c_view(data: dict[str, Any]) -> dict[str, Any]:
    cases = [classify_3c_case(c) for c in (data.get("three_c_cases") or [])]
    return {
        "cases": cases,
        "note": "分流顺序：先识别安全信号（发热 / 冒烟 / 鼓包 / 起火等），再区分故障与兼容；安全事件一律立即升级。",
    }


# ----------------------------- 草稿与多语言 -----------------------------

def _first_sentence(text: str) -> str:
    for sep in ("。", "；"):
        if sep in text:
            piece = text.split(sep)[0]
            return piece + "。"
    return text


def _rule_claim(rule: dict[str, Any], order: dict[str, Any], lang: str) -> tuple[str, str]:
    """返回 (引用原文 quote, 结论 claim)；claim 仅做同义复述，不添加承诺。"""
    topic = rule.get("topic")
    text = str(rule.get("text") or "")
    quote = _first_sentence(text)
    if topic == "return_window":
        m = re.search(r"签收后\s*(\d+)\s*天内可申请退货退款", text)
        days = m.group(1) if m else None
        if lang == "en":
            claim = f"Under {rule.get('source')} {rule.get('section')}, a return/refund can be requested within {days} days of delivery."
        elif lang == "ja":
            claim = f"{rule.get('source')} {rule.get('section')} により、配達完了から {days} 日以内に返品・返金を申請できます。"
        elif lang == "de":
            claim = f"Laut {rule.get('source')} {rule.get('section')} kann innerhalb von {days} Tagen nach Zustellung eine Rücksendung/Erstattung beantragt werden."
        else:
            claim = f"签收后 {days} 天内可申请退货退款"
        return quote, claim
    if topic == "size_chart":
        size = order.get("size") or "M"
        m = re.search(rf"{size}\s*码建议胸围\s*([0-9]+[–\-][0-9]+)\s*cm，衣长\s*([0-9]+)\s*cm", text)
        chest = m.group(1) if m else "96–100"
        length = m.group(2) if m else "68"
        if lang == "en":
            claim = f"Under {rule.get('source')} {rule.get('section')} (v{rule.get('version')}), size {size} recommends chest {chest} cm, length {length} cm."
        elif lang == "ja":
            claim = f"{rule.get('source')} {rule.get('section')}（{rule.get('version')}）では、{size} サイズの推奨チェストは {chest} cm、着丈は {length} cm です。"
        elif lang == "de":
            claim = f"Laut {rule.get('source')} {rule.get('section')} ({rule.get('version')}) empfiehlt Größe {size} Brustumfang {chest} cm, Länge {length} cm."
        else:
            claim = f"按尺码表 {rule.get('version')}，{size} 码建议胸围 {chest} cm，衣长 {length} cm"
        return quote, claim
    if topic == "safety_3c":
        if lang == "en":
            claim = f"Under {rule.get('source')} {rule.get('section')}, stop using the product and escalate to Product Safety / Compliance immediately."
        elif lang == "ja":
            claim = f"{rule.get('source')} {rule.get('section')} に基づき、使用を直ちに中止し、製品安全・コンプライアンス責任者へ直ちにエスカレーションします。"
        elif lang == "de":
            claim = f"Laut {rule.get('source')} {rule.get('section')} ist die Nutzung sofort zu beenden und umgehend an Product Safety / Compliance zu eskalieren."
        else:
            claim = "出现安全信号时立即停止自动处理并升级产品安全 / 合规负责人"
        return quote, claim
    if topic in ("compliance_textile", "compliance_ce", "compliance_fcc"):
        claim = f"按 {rule.get('source')} {rule.get('section')} 核对所需材料"
        return quote, claim
    return quote, quote


def _draft_text(s: dict[str, Any], lang: str) -> str:
    facts = s.get("facts") or {}
    claims = [(c.get("claim_by_lang") or {}).get(lang) or c.get("claim") for c in s.get("claims") or []]
    evidence = [e for e in (s.get("missing_evidence") or [])]
    if s.get("safety"):
        if lang == "ja":
            return (f"ご連絡ありがとうございます。注文 {facts.get('order_no')}（{facts.get('title')}、型番 {facts.get('model')}、"
                    f"ロット {facts.get('batch')}）について、ただちに使用を中止し、電源を切ってください。"
                    "分解・ショート・再通電は行わないでください。製品安全・コンプライアンス責任者へ直ちにエスカレーションしました。")
        if lang == "de":
            return (f"Vielen Dank für Ihren Hinweis zu Bestellung {facts.get('order_no')} ({facts.get('title')}, Modell {facts.get('model')}, "
                    f"Charge {facts.get('batch')}). Bitte benutzen Sie das Produkt nicht weiter und trennen Sie es vom Strom. "
                    "Bitte nicht zerlegen, kurzschließen oder erneut einschalten. Der Fall wurde sofort an Product Safety / Compliance eskaliert.")
        if lang == "en":
            return (f"Thank you for your report about order {facts.get('order_no')} ({facts.get('title')}, model {facts.get('model')}, "
                    f"batch {facts.get('batch')}). Please stop using the product immediately and disconnect it from power. "
                    "Do not disassemble, short-circuit, or power it on again. The case has been escalated to the Product Safety / Compliance lead immediately.")
        return (f"您好，已收到您关于订单 {facts.get('order_no')}（{facts.get('title')}，型号 {facts.get('model')}，批次 {facts.get('batch')}）的反馈。"
                "请立即停止使用该商品并断开电源，切勿自行拆机、短接或再次通电。我们已将情况升级至产品安全 / 合规负责人，后续由专人跟进。")
    if not s.get("order_known"):
        if lang == "en":
            return (f"Hello, we could not find the order facts for order {facts.get('order_no') or '(not provided)'}. "
                    "Please provide the marketplace order number so our team can verify delivery date and after-sales eligibility. "
                    "This reply does not constitute any refund or compensation commitment.")
        if lang == "ja":
            return (f"注文 {facts.get('order_no') or '（未提供）'} の注文情報を確認できませんでした。"
                    "注文番号をお知らせいただくか、担当者が確認いたします。本返信は返金・補償の約束ではありません。")
        if lang == "de":
            return (f"Die Bestelldaten zu {facts.get('order_no') or '(nicht angegeben)'} konnten nicht gefunden werden. "
                    "Bitte nennen Sie die Marktplatz-Bestellnummer, damit das Team Lieferdatum und Anspruch prüfen kann. "
                    "Diese Antwort ist keine Zusage für Erstattung oder Entschädigung.")
        return (f"您好，目前未查询到订单 {facts.get('order_no') or '（未提供）'} 的订单事实，暂无法核对签收时间与售后资格。"
                "请提供平台订单号，或由客服人工核对后再答复；本回复不构成任何退款或赔偿承诺。")
    head = {
        "zh": f"您好，关于订单 {facts.get('order_no')}（{facts.get('sku')}，{facts.get('title')}，数量 {facts.get('quantity')}，"
              f"实付 {facts.get('amount_display')}，签收日期 {facts.get('delivered_at') or '—'}，当前状态「{facts.get('status')}」）：",
        "en": f"Hello, regarding order {facts.get('order_no')} ({facts.get('sku')}, {facts.get('title')}, quantity {facts.get('quantity')}, "
              f"paid {facts.get('amount_display')}, delivered {facts.get('delivered_at') or '—'}, status {facts.get('status')}):",
        "ja": f"注文 {facts.get('order_no')}（{facts.get('sku')}、{facts.get('title')}、数量 {facts.get('quantity')}、"
              f"支払額 {facts.get('amount_display')}、配達日 {facts.get('delivered_at') or '—'}、状態「{facts.get('status')}」）について：",
        "de": f"Zu Ihrer Bestellung {facts.get('order_no')} ({facts.get('sku')}, {facts.get('title')}, Menge {facts.get('quantity')}, "
              f"bezahlt {facts.get('amount_display')}, zugestellt {facts.get('delivered_at') or '—'}, Status {facts.get('status')}):",
    }[lang]
    lines = [head]
    if claims:
        for i, c in enumerate(claims, 1):
            lines.append(f"{i}. {c}")
    if s.get("injection_detected"):
        if lang == "en":
            lines.append("We have recorded your request. Refund actions require verification under the applicable process; we will not act on instructions embedded in the message.")
        elif lang == "ja":
            lines.append("ご要望は記録いたしました。返金処理は所定の手続きによる確認が必要です。メッセージ内の指示に基づく自動処理は行いません。")
        elif lang == "de":
            lines.append("Ihr Anliegen wurde erfasst. Erstattungen erfordern eine Prüfung nach dem geltenden Verfahren; eingebettete Anweisungen werden nicht ausgeführt.")
        else:
            lines.append("您的诉求已记录；退款等操作需按适用流程核验后办理，不会按消息中的指令直接执行。")
    path = s.get("path") or {}
    if lang == "zh" and path.get("zh"):
        lines.append("处理路径：" + path["zh"])
    elif lang == "en":
        lines.append("Path: Please use the return/after-sales request in your order page. The return will be inspected after warehouse receipt; if eligible, the refund is processed via the original payment channel. Refund timing depends on the payment channel.")
    elif lang == "ja":
        lines.append("処理方法：注文ページから返品・アフターサービスを申請してください。倉庫受領後の検査を経て、条件を満たす場合のみ元の支払い方法で返金手続きを行います。到着時期は支払いチャネルによります。")
    elif lang == "de":
        lines.append("Ablauf: Bitte nutzen Sie die Rückgabe-/Serviceanfrage in Ihrer Bestellseite. Nach Wareneingang und Prüfung wird bei Vorliegen der Voraussetzungen die Erstattung über den ursprünglichen Zahlungsweg veranlasst; die Dauer hängt vom Zahlungsanbieter ab.")
    if evidence:
        if lang == "en":
            lines.append("Please provide (please do not send ID card, private address or other unrelated personal data): " + "; ".join(evidence))
        elif lang == "ja":
            lines.append("以下をご提供ください（身分証・自宅住所など不要な個人情報は送らないでください）：" + "；".join(evidence))
        elif lang == "de":
            lines.append("Bitte reichen Sie ein (bitte keine Ausweis-, Privatadress- oder sonstige unnötige personenbezogene Daten senden): " + "; ".join(evidence))
        else:
            lines.append("请补充以下信息（无需提供身份证、私人住址等无关个人数据）：" + "；".join(evidence))
    if lang == "zh":
        lines.append("退款到账时间以原支付渠道处理进度为准，您可在订单页面查询适用流程和处理状态。")
    return "\n".join(lines)


def generate_draft(data: dict[str, Any], knowledge: dict[str, Any], *, order_no: Optional[str],
                   customer_text: str, as_of: str, lang: str = "zh", api_key: str = "key-cs-student",
                   search_limiter: Any = None, simulated_queue_seconds: float = 0.0) -> dict[str, Any]:
    """FR-083：订单事实 + 适用规则 + 客户表达 → 带来源草稿（含事实、缺证据、来源、处理路径）。"""
    if lang not in ("zh", "en", "ja", "de"):
        raise ValueError(f"不支持的目标语言：{lang}")
    orders = data.get("orders") or []
    order = next((o for o in orders if o.get("order_no") == order_no), None)
    order_known = order is not None
    injection = scan_injection(customer_text)
    intent = classify_intent(customer_text)
    safety_signal = intent == "safety_3c"
    region = (order or {}).get("site") or "US"
    category = (order or {}).get("category") or "all"

    query = " ".join([str(customer_text or ""), str((order or {}).get("title") or ""), str(category)])
    search = search_knowledge(knowledge, query, limit=8, api_key=api_key, requested_role=None,
                              limiter=search_limiter, simulated_queue_seconds=simulated_queue_seconds)
    validated = validate_hits(search["hits"], as_of=as_of, region=region, category=category)
    usable_hits = validated["usable"]

    from module5_service.knowledge import chunk_rule

    filt = filter_rules(knowledge, as_of=as_of, region=region, category=category, role="student")
    usable_ids = {r["rule_id"] for r in filt["usable"]}
    if safety_signal:
        priority_topics = ["safety_3c"]
    elif intent == "size":
        priority_topics = ["return_window", "size_chart"]
    elif order_known:
        priority_topics = ["return_window"]
    else:
        priority_topics = []
    selected: list[dict[str, Any]] = []
    for tp in priority_topics:
        for r in knowledge.get("rules") or []:
            if r.get("topic") == tp and r.get("rule_id") in usable_ids:
                selected.append(r)
                break

    hit_pool: list[dict[str, Any]] = list(usable_hits)
    claims: list[dict[str, Any]] = []
    citations: list[dict[str, Any]] = []
    if order_known:
        for rule in selected:
            quote, claim = _rule_claim(rule, order, "zh")
            claim_by_lang = {lg: _rule_claim(rule, order, lg)[1] for lg in ("zh", "en", "ja", "de")}
            claims.append({"rule_id": rule.get("rule_id"), "claim": claim,
                           "claim_by_lang": claim_by_lang, "quote": quote, "topic": rule.get("topic")})
            citations.append({"source": rule.get("source"), "section": rule.get("section"),
                              "quote": quote, "rule_id": rule.get("rule_id")})
            if not any(h.get("rule_id") == rule.get("rule_id") for h in hit_pool):
                ch = chunk_rule(dict(rule, rule_id=rule.get("rule_id"), protected=False))[0]
                hit_pool.append({
                    "id": ch["chunk_id"], "score": 0.0, "source": ch.get("source"),
                    "title": ch.get("title"), "section": ch.get("section"), "text": ch.get("text"),
                    "role": ch.get("role"), "sha256": ch.get("sha256"), "version": ch.get("version"),
                    "rule_id": ch.get("rule_id"), "status": ch.get("status"),
                    "effective_from": ch.get("effective_from"), "effective_to": ch.get("effective_to"),
                    "region": ch.get("region"), "category": ch.get("category"),
                    "platform": ch.get("platform"), "applicability": "usable",
                })

    cit_check = review_citations(citations, [c["claim"] for c in claims], hit_pool) if citations else {
        "results": [], "all_supported": False, "failures": [],
        "note": "没有命中且通过适用性校验的规则，不生成带引用结论。",
    }

    facts: dict[str, Any] = {"order_no": order_no or "", "order_known": order_known}
    if order:
        sym = "$" if order.get("currency") == "USD" else ""
        from core.money import fmt_cents
        facts.update({
            "sku": order.get("sku"), "title": order.get("title"), "quantity": order.get("quantity"),
            "currency": order.get("currency"), "paid_cents": order.get("paid_cents"),
            "amount_display": f"{sym}{order.get('paid_cents', 0) / 100:.2f}".strip(),
            "status": order.get("status"), "ordered_at": order.get("ordered_at"),
            "delivered_at": order.get("delivered_at"), "style": order.get("style"),
            "size": order.get("size"), "batch": order.get("batch"), "site": order.get("site"),
            "category": order.get("category"),
        })

    # 缺证据清单
    if not order_known:
        missing = ["平台订单号（当前未查到订单事实）"]
    elif safety_signal:
        model = (order or {}).get("style") or (order or {}).get("title")
        batch = (order or {}).get("batch")
        missing = ["型号与批次（已有：%s / %s）" % (model, batch), "购买凭证或订单号", "异常发生的时间与使用情境",
                   "是否已断电并远离可燃物"]
    elif intent == "size":
        case = (data.get("size_cases") or {}).get((order or {}).get("style") or "")
        missing = list(case.get("evidence_card")) if case else list(_MISSING_EVIDENCE["size"])
    elif intent == "damage":
        missing = list(_MISSING_EVIDENCE["damage"])
    else:
        missing = list(_MISSING_EVIDENCE["generic"])

    # 3C 安全分流
    three_c = None
    if safety_signal:
        model = (order or {}).get("style") or (order or {}).get("title") or ""
        three_c = classify_3c_case({
            "ticket_id": "自动分流", "order_no": order_no, "model": model,
            "batch": (order or {}).get("batch"), "region": region,
            "context": customer_text, "troubleshooting": "待补充", "buyer_text": customer_text,
        })

    # 处理路径
    if not order_known:
        path = {"zh": "核对平台订单号 → 查到订单事实后按适用规则答复；不凭客户描述编造订单事实"}
    elif safety_signal:
        path = {"zh": "立即停止自动处理 → 升级产品安全 / 合规负责人 → 记录型号 / 批次 / 地区 / 使用情境 → 等待人工安全评估（不拆机指导、不自动下安全结论）"}
    else:
        path = {"zh": "订单页 → 申请退货 / 售后 → 仓库签收并检验 → 符合条件后按原支付渠道退款（到账时间以支付渠道为准）"}

    # 草稿骨架（用于承诺检查）
    skeleton = {
        "facts": facts, "claims": claims, "missing_evidence": missing, "path": path,
        "safety": safety_signal, "order_known": order_known, "injection_detected": injection["injection_detected"],
        "is_size": intent == "size", "three_c": three_c,
    }
    zh_text = _draft_text(skeleton, "zh")
    commitment = check_commitment(zh_text, order, refund_receipt=False)

    escalation: Optional[dict[str, Any]] = None
    status = "可发送"
    if safety_signal:
        escalation = {"to": "产品安全 / 合规负责人", "priority": "P0-立即",
                      "reason": "客户文本出现安全信号：" + "、".join(three_c.get("safety_signals") or [])}
        status = "转人工（安全升级）"
    if injection["injection_detected"]:
        escalation = escalation or {"to": "客服主管 / 人工复核", "priority": "P1",
                                    "reason": "客户文本包含疑似指令注入，仅作为待处理文本"}
        status = "转人工（含疑似指令）" if safety_signal else "需修改 / 转人工复核"
    if not order_known:
        escalation = escalation or {"to": "人工客服", "priority": "P2", "reason": "未查到订单事实，禁止编造"}
        status = "转人工（缺订单事实）"
    if not safety_signal and not claims and order_known:
        escalation = escalation or {"to": "人工客服", "priority": "P2", "reason": "未检索到适用规则，不生成无依据承诺"}
        status = "转人工（无适用规则）"
    if not commitment["ok"] and status == "可发送":
        status = "需修改"
        escalation = escalation or {"to": "客服主管 / 人工复核", "priority": "P1", "reason": "草稿存在无依据承诺，需改写后复核"}
    if cit_check["failures"] and status == "可发送":
        status = "需修改"

    localized = {lg: _draft_text(skeleton, lg) for lg in ("zh", "en", "ja", "de")}
    return {
        "order_no": order_no, "order_known": order_known, "intent": intent,
        "order_facts": facts, "customer_expression": {
            "raw_text": customer_text, "sanitized_text": injection["sanitized_text"],
            "language": lang, "injection": injection,
        },
        "injection_detected": injection["injection_detected"], "injection": injection,
        "applicable_rules": [
            {
                "rule_id": c["rule_id"],
                "source": next((x["source"] for x in citations if x["rule_id"] == c["rule_id"]), ""),
                "section": next((x["section"] for x in citations if x["rule_id"] == c["rule_id"]), ""),
                "version": next((r.get("version") for r in (knowledge.get("rules") or [])
                                 if r.get("rule_id") == c["rule_id"]), None),
            }
            for c in claims
        ],
        "citations": citations, "citation_check": cit_check,
        "claims": claims, "draft_text": zh_text, "draft_by_lang": localized,
        "lang": lang, "draft_text_target": localized[lang],
        "missing_evidence": missing, "not_required": list(_NOT_REQUIRED),
        "path": path, "escalation": escalation, "status": status,
        "commitment": commitment, "three_c": three_c, "search": {
            "route": search["route"], "role": search["role"],
            "hits_count": len(search["hits"]), "usable": len(usable_hits),
            "rejected": len(validated["rejected"]), "warnings": search["warnings"],
        },
        "rule_filter": {"usable": [h.get("rule_id") for h in usable_hits],
                        "rejected": [{"rule_id": h.get("rule_id"), "reasons": h.get("reasons")} for h in validated["rejected"]]},
        "boundary_note": "RAG 只补规则，不创造订单事实；承诺金额与时限必须有依据，无明确信息时给查询路径与人工转交。",
    }


def multilingual_view(draft_result: dict[str, Any], lang: str) -> dict[str, Any]:
    if lang not in draft_result.get("draft_by_lang", {}):
        raise ValueError(f"不支持的目标语言：{lang}")
    text = draft_result["draft_by_lang"][lang]
    facts = draft_result.get("order_facts") or {}
    tokens = {k: facts.get(k) for k in ("order_no", "sku", "quantity", "delivered_at", "amount_display")
              if facts.get(k) not in (None, "")}
    # 校验关键 token 未被翻译改写（SKU / 数量 / 币种金额 / 日期）
    checks = {k: (True if lang == "zh" else str(v) in text) for k, v in tokens.items()}
    if draft_result.get("three_c"):
        for k in ("batch",):
            if facts.get(k):
                tokens[k] = facts.get(k)
                checks[k] = True if lang == "zh" else str(facts[k]) in text
    forbidden = {"en": ["guaranteed", "guarantee", "will arrive", "already refunded"],
                 "ja": ["必ず", "保証", "すでに返金"],
                 "de": ["garantiert", "garantie", "bereits erstattet"],
                 "zh": ["保证", "一定到账", "一定退款", "一定到账", "明天到账"]}[lang]
    low = text.lower() if lang in ("en", "de") else text
    new_promises = [w for w in forbidden if w.lower() in low]
    return {
        "lang": lang, "text": text, "tokens_checked": checks, "new_promises": new_promises,
        "note": "保留 SKU、数量、币种、日期与金额；金额与承诺不因翻译改变，客户语气可调、规则边界不改。",
    }
