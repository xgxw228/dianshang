"""模块一 选品调研 —— CLI 交互界面（FR-017）。

支持命令：/help、/tools、/clear、/cache（/cache clear）、/exit；其他输入按意图路由执行。
用法：
    python -X utf8 -m module1_research.cli              # 交互模式
    python -X utf8 -m module1_research.cli --once "帮我完整调研宠物饮水机 US 站"
    python -X utf8 -m module1_research.cli --offline    # 不访问网络，直接用演示数据
    python -X utf8 -m module1_research.cli --refresh --once "宠物饮水机"   # 忽略缓存强制重抓
    python -X utf8 -m module1_research.cli --clear-cache                 # 清空内存与磁盘缓存后退出
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Optional

from core.llm import LLMClient
from module1_research.intent import INTENT_LABELS, INTENTS, route
from module1_research.tools import ResearchTools

HELP_TEXT = """可用命令：
  /help            显示本帮助
  /tools           列出支持的意图（工具）类型
  /clear           清空本会话历史
  /cache           查看内存缓存 + 磁盘缓存（结果/品牌）统计；/cache clear 一并清空
  /exit            退出
直接输入自然语言即可，例如：
  帮我完整调研宠物饮水机 US 站
  宠物饮水机 趋势
  宠物饮水机 利润
  怎么选品
"""


def _print_pipeline(result: dict[str, Any]) -> None:
    print("\n== 执行步骤 ==")
    icons = {"completed": "[完成]", "failed": "[失败]", "skipped": "[跳过]", "pending": "[待执行]", "running": "[运行中]"}
    for s in result["stages"]:
        print(f"  {icons.get(s['status'], s['status'])} {s['label']}：{s['summary']}")
    if result.get("terminated"):
        print(f"\n!! 提前终止：{result.get('terminate_message')}")
    meta = result.get("report_meta", {})
    print(f"\n报告生成方式：{meta.get('generated_by')}" + (f"（{meta.get('fallback_reason')}）" if meta.get("fallback_reason") else ""))
    print("\n== 调研报告 ==\n")
    print(result.get("report", ""))


def _print_tool(env: dict[str, Any]) -> None:
    flag = "【演示数据】" if env.get("is_demo") else ""
    cached = "（缓存命中）" if env.get("cached") else ""
    print(f"\n{flag}来源：{env.get('source')}｜置信度：{env.get('confidence')}｜更新时间：{env.get('updated_at')}{cached}")
    if env.get("note"):
        print(f"说明：{env['note']}")
    print(json.dumps(env.get("data"), ensure_ascii=False, indent=2))


def _print_route_output(out: dict[str, Any]) -> None:
    rec = out["recognition"]
    print(f"\n意图：{out['intent_label']}（{out['intent']}，识别方式：{rec.get('method')}）｜关键词：{out['keyword']}｜站点：{out['marketplace']}")
    if rec.get("llm_error"):
        print(f"LLM 意图识别降级原因：{rec['llm_error']}")
    path = out["path"]
    if path == "pipeline":
        _print_pipeline(out["result"])
    elif path == "tool":
        _print_tool(out["result"])
    elif path in ("qna", "qna_fallback"):
        if path == "qna_fallback":
            print(f"单工具「{code_label(out['degraded_from'])}」执行失败（{out.get('degrade_reason')}），已降级为通用问答。")
        ans = out["result"]
        print(f"\n回答（{ans.get('method')}）：\n{ans.get('answer')}")


def code_label(intent: Optional[str]) -> str:
    return INTENT_LABELS.get(intent or "", intent or "")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="选品调研 Agent CLI")
    parser.add_argument("--once", help="只执行一次查询后退出")
    parser.add_argument("--offline", action="store_true", help="不访问网络，直接用演示数据兜底")
    parser.add_argument("--marketplace", default=None, help="覆盖目标站点（US/UK/DE/JP/CA）")
    parser.add_argument("--no-llm", action="store_true", help="禁用 LLM，全部走规则兜底")
    parser.add_argument("--refresh", action="store_true",
                        help="忽略内存/磁盘结果缓存与失败负缓存，强制重新抓取")
    parser.add_argument("--clear-cache", action="store_true",
                        help="清空内存缓存与磁盘缓存（结果信封 / 品牌）后退出")
    args = parser.parse_args(argv)

    tools = ResearchTools(online=not args.offline)
    if args.clear_cache:
        cleared = tools.clear_caches(include_disk=True)
        print(f"已清空缓存：内存 {cleared['memory']} 条、结果缓存 {cleared['result_cache']} 条、"
              f"品牌缓存 {cleared['brand_cache']} 条、失败负缓存 {cleared['negative_cache']} 条")
        return 0
    llm = None if args.no_llm else LLMClient(tools.settings)
    history: list[dict[str, Any]] = []

    def run_query(text: str) -> None:
        out = route(text, tools=tools, llm=llm, use_llm=not args.no_llm,
                    marketplace_override=args.marketplace, refresh=args.refresh)
        history.append(out)
        _print_route_output(out)

    if args.once:
        run_query(args.once)
        return 0

    print("选品调研 Agent CLI 已启动（输入 /help 查看命令）")
    while True:
        try:
            line = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已退出")
            return 0
        if not line:
            continue
        if line.startswith("/"):
            cmd, _, arg = line[1:].partition(" ")
            cmd = cmd.lower().strip()
            if cmd in ("exit", "quit"):
                print("已退出")
                return 0
            if cmd == "help":
                print(HELP_TEXT)
            elif cmd == "tools":
                print("支持的意图：" + "、".join(f"{k}（{INTENT_LABELS[k]}）" for k in INTENTS))
            elif cmd == "clear":
                history.clear()
                print("已清空会话历史")
            elif cmd == "cache":
                if arg.strip().lower() == "clear":
                    cleared = tools.clear_caches(include_disk=True)
                    print(f"已清空缓存：内存 {cleared['memory']} 条、结果缓存 {cleared['result_cache']} 条、"
                          f"品牌缓存 {cleared['brand_cache']} 条、失败负缓存 {cleared['negative_cache']} 条")
                else:
                    print(json.dumps(tools.cache_overview(), ensure_ascii=False, indent=2))
            else:
                print(f"未知命令 /{cmd}，输入 /help 查看可用命令")
            continue
        run_query(line)


if __name__ == "__main__":
    sys.exit(main())
