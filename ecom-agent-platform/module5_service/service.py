"""模块五 服务聚合（供 CLI / Web / 测试共用）。"""
from __future__ import annotations

from typing import Any, Optional

from module5_service import compliance, knowledge as kn, responses, returns, rma
from module5_service.data import as_of_default, load_golden, load_knowledge


def golden() -> dict[str, Any]:
    return load_golden()


def knowledge() -> dict[str, Any]:
    return load_knowledge()


def new_workflow(data: Optional[dict[str, Any]] = None) -> rma.RMAWorkflow:
    data = data if data is not None else golden()
    return rma.RMAWorkflow(data.get("rmas") or [])


def rma_overview(workflow: rma.RMAWorkflow, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "records": rma.rma_records_view(workflow, data.get("orders") or []),
        "four_numbers": rma.four_numbers_view(data),
        "stages": list(rma.RMA_STAGES),
        "note": "RMA 阶段不可跳步或回退；退款动作与库存回补动作分别记录、分别统计。",
    }


def returns_overview(data: dict[str, Any]) -> dict[str, Any]:
    return returns.return_rate_view(data)


def root_cause(data: dict[str, Any], style: str = "TEE-BK") -> dict[str, Any]:
    return returns.root_cause_view(data, style)


def apparel_case(data: dict[str, Any], style: str = "TEE-BK") -> dict[str, Any]:
    return returns.apparel_case_view(data, style)


def knowledge_rules(knowledge_doc: dict[str, Any], *, as_of: str, region: str,
                    category: str, role: str = "student", platform: str = "amazon") -> dict[str, Any]:
    view = kn.filter_rules(knowledge_doc, as_of=as_of, region=region, category=category,
                           platform=platform, role=role)
    view["chunks_count"] = len(kn.all_chunks(knowledge_doc))
    view["rules_count"] = len(kn.all_rules(knowledge_doc))
    return view


def chunks_for(knowledge_doc: dict[str, Any], rule_id: Optional[str] = None) -> list[dict[str, Any]]:
    chunks = kn.all_chunks(knowledge_doc)
    if rule_id:
        chunks = [c for c in chunks if c.get("rule_id") == rule_id]
    return chunks


def conflict_demo(knowledge_doc: dict[str, Any]) -> dict[str, Any]:
    rules = {str(r.get("rule_id")): r for r in kn.all_rules(knowledge_doc)}
    ids = ["US-PRICE-001", "US-PRICE-002", "RET-US-001", "RET-US-DRAFT-003", "SIZE-US-002"]
    candidates = [rules[i] for i in ids if i in rules]
    result = kn.detect_conflicts(candidates, target_region="US", target_category="apparel")
    result["candidates"] = [{"rule_id": r["rule_id"], "version": r.get("version"), "status": r.get("status"),
                             "topic": r.get("topic")} for r in candidates]
    return result


def search(knowledge_doc: dict[str, Any], query: str, *, api_key: str = "key-cs-student",
           requested_role: Optional[str] = None, as_of: Optional[str] = None,
           region: Optional[str] = None, category: Optional[str] = None,
           limit: int = 5, limiter: Any = None,
           simulated_queue_seconds: float = 0.0) -> dict[str, Any]:
    res = kn.search_knowledge(knowledge_doc, query, limit=limit, api_key=api_key,
                              requested_role=requested_role, limiter=limiter,
                              simulated_queue_seconds=simulated_queue_seconds)
    if as_of and region and category:
        res["validation"] = kn.validate_hits(res["hits"], as_of=as_of, region=region, category=category)
    else:
        res["validation"] = None
    return res


def citation_demo(knowledge_doc: dict[str, Any]) -> dict[str, Any]:
    search_res = kn.search_knowledge(knowledge_doc, "签收后 30 天内可申请退货退款", limit=6,
                                     api_key="key-cs-student")
    hits = search_res["hits"]
    citation_ok = {"source": "售后政策手册", "section": "3.1 美国站普通商品退货窗口",
                   "quote": "买家签收后 30 天内可申请退货退款。", "rule_id": "RET-US-001"}
    cases = [
        {"label": "引用存在且支持结论", "citation": citation_ok, "claim": "签收后 30 天内可申请退货退款"},
        {"label": "引用存在但过度承诺（已批准 / 保证到账）", "citation": citation_ok,
         "claim": "退货已批准，退款保证明天到账"},
        {"label": "原文被改写（无条件退款）", "citation": dict(citation_ok, quote="无条件退款，随时可退"),
         "claim": "可以无条件退款"},
        {"label": "来源不在 hits 中", "citation": {"source": "不存在的规则库", "section": "9.9 神秘条款",
                                                    "quote": "本店支持 365 天无理由退货"},
         "claim": "支持 365 天无理由退货"},
        {"label": "可申请 ≠ 已批准", "citation": citation_ok, "claim": "支持退货退款，无需申请"},
    ]
    results = []
    for case in cases:
        r = kn.verify_citation(case["citation"], case["claim"], hits)
        r["label"] = case["label"]
        results.append(r)
    return {"hits": hits, "cases": results, "note": "引用必须来自 hits 的 source / section，且原文须支持当前这一个结论。"}


def draft(data: dict[str, Any], knowledge_doc: dict[str, Any], *, order_no: Optional[str],
          customer_text: str, as_of: Optional[str] = None, lang: str = "zh",
          api_key: str = "key-cs-student") -> dict[str, Any]:
    as_of = as_of or as_of_default(data)
    result = responses.generate_draft(data, knowledge_doc, order_no=order_no,
                                      customer_text=customer_text, as_of=as_of, lang=lang, api_key=api_key)
    result["localized"] = responses.multilingual_view(result, lang)
    return result


def three_c(data: dict[str, Any]) -> dict[str, Any]:
    return responses.three_c_view(data)


def compliance_view(data: dict[str, Any], knowledge_doc: dict[str, Any], *, product_id: Optional[str] = None,
                    as_of: Optional[str] = None) -> dict[str, Any]:
    as_of = as_of or as_of_default(data)
    products = data.get("compliance_products") or []
    if product_id:
        target = next((p for p in products if p.get("product_id") == product_id), None)
        if target is None:
            raise KeyError(f"未知合规预审产品：{product_id}")
        return compliance.compliance_precheck(target, knowledge_doc, as_of=as_of)
    return {"reports": [compliance.compliance_precheck(p, knowledge_doc, as_of=as_of) for p in products],
            "as_of": as_of}


def privacy(data: dict[str, Any]) -> dict[str, Any]:
    return compliance.privacy_view(data)


def versioning(data: dict[str, Any], knowledge_doc: dict[str, Any], *, as_of: Optional[str] = None) -> dict[str, Any]:
    return compliance.versioning_view(data, knowledge_doc, as_of=as_of or as_of_default(data))


def metrics(data: dict[str, Any]) -> dict[str, Any]:
    return compliance.metrics_view(data.get("service_records") or [])


def knowledge_index(knowledge_doc: dict[str, Any]) -> dict[str, Any]:
    chunks = kn.all_chunks(knowledge_doc)
    return {
        "index_model": "本地确定性词法索引（离线演示）",
        "dimension": "n/a（词法相似度代理向量相似度）",
        "sources": len({c.get("source") for c in chunks}),
        "chunks": len(chunks),
        "rules": len(kn.all_rules(knowledge_doc)),
        "note": "线上接口 /data-lab/knowledge/status 的离线等价物。",
    }
