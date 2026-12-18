"""BrowserGuard-Agent Step 5 MCP 跨项目客户端桥接与端到端委托验证脚本。

提供两项核心能力：
1. `DeepResearchBrowserMCPBridge`：面向 DeepResearch-Agent（读平面）的标准异步/同步
   MCP 客户端封装，直接拉起 `browser_mcp_server.py` 子进程并调用动态 JS 网页抓取、
   DOM 蒸馏、带 HITL 门控的浏览器执行与缓存遥测工具；
2. 命令行端到端闭环验证（`python -m browser_guard.mcp_client_demo`）：
   - 阶段 A（静态抓取 vs. MCP 动态委托对比）：用 `urllib` 静态请求 `/research_dynamic_report`
     证实空 SPA 骨架拿不到指标，再通过真实 MCP stdio 调用 `extract_dynamic_page`
     完成 Playwright 水合并产出典型的 `[WEB-MCP-xxxxxxxx]` 可引用证据；
   - 阶段 B（跨 MCP 调用的 LangGraph `interrupt()` 挂起与 `thread_id` 恢复）：
     第一次 MCP 调用 `run_guarded_browser_task(..., hitl_decision="pause")` 在高危支付按钮处
     挂起并返回审批载荷；第二次独立 MCP 调用传入同一 `thread_id` 与 `hitl_decision="approve"`
     从 SQLite 检查点恢复并完成真实结账；
   - 阶段 C（MCP 缓存遥测）：调用 `get_healing_cache_stats` 验证 SQLite 缓存统计可见。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any

# 预加载 jsonschema/attrs，避免在 VS Code debugpy（Python 3.14）单步调试期间
# 由 mcp.client.session 延迟导入 enum.auto() 时触发 pydevd 返回值字典注入 Bug
import jsonschema as _jsonschema  # noqa: F401
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from browser_guard.healer import DEFAULT_MODEL, load_dotenv_file
from browser_guard.sandbox_server import LocalStagingServer

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MCP_SERVER_SCRIPT = PROJECT_ROOT / "browser_mcp_server.py"
DEFAULT_DEMO_CACHE_DB = PROJECT_ROOT / "demo_sandbox" / "step5_mcp_healing_cache.db"
DEFAULT_DEMO_CHECKPOINT_DB = PROJECT_ROOT / "demo_sandbox" / "step5_mcp_langgraph_checkpoints.db"


def _parse_mcp_tool_result(result: Any) -> dict[str, Any]:
    """兼容 MCP 1.x 与 2.x 的 `CallToolResult` 结构，解析返回字典。"""
    if getattr(result, "isError", False) or getattr(result, "is_error", False):
        content = getattr(result, "content", []) or []
        err_texts = [getattr(item, "text", str(item)) for item in content]
        raise RuntimeError(f"MCP 工具调用返回错误: {' | '.join(err_texts)}")

    structured = getattr(result, "structured_content", None)
    if structured is None:
        structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        return structured

    content = getattr(result, "content", []) or []
    for item in content:
        text = getattr(item, "text", None)
        if isinstance(text, str) and text.strip():
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                return {"raw_text": text}
    return {"raw_result": str(result)}


def _matches_amount(total_text: str, expected_amount: float) -> bool:
    """兼容 `$103.20` 与 `103.20美元` 等格式提取金额校验。"""
    match = re.search(r"\d+(?:\.\d+)?", total_text)
    if not match:
        return False
    return abs(float(match.group(0)) - expected_amount) < 0.01


class DeepResearchBrowserMCPBridge:
    """面向 DeepResearch-Agent 的 BrowserGuard MCP 标准客户端桥接器。

    DeepResearch-Agent 只需实例化本类，即可在发现静态 HTTP 抓取命中空 SPA/JS 骨架时，
    按需通过标准 MCP stdio 协议将动态网页抓取委托给 BrowserGuard-Agent。
    """

    def __init__(
        self,
        server_script: Path = DEFAULT_MCP_SERVER_SCRIPT,
        python_executable: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        self.server_script = Path(server_script).resolve()
        self.python_executable = python_executable or sys.executable
        self.extra_env = dict(extra_env or {})

    def _build_server_params(self) -> StdioServerParameters:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env.update(self.extra_env)
        return StdioServerParameters(
            command=self.python_executable,
            args=[str(self.server_script)],
            cwd=str(self.server_script.parent),
            env=env,
        )

    async def extract_dynamic_page_async(
        self,
        url: str,
        wait_selector: str = "",
        include_aria: bool = True,
    ) -> dict[str, Any]:
        """异步通过 MCP 委托 BrowserGuard 抓取动态 JS 渲染页，返回含 `citation_ready_record` 的结构化字典。"""
        params = self._build_server_params()
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                result = await session.call_tool(
                    "extract_dynamic_page",
                    {
                        "url": url,
                        "wait_selector": wait_selector,
                        "include_aria": include_aria,
                    },
                )
                return _parse_mcp_tool_result(result)

    def extract_dynamic_page(
        self,
        url: str,
        wait_selector: str = "",
        include_aria: bool = True,
    ) -> dict[str, Any]:
        """同步封装：供 DeepResearch-Agent 同步工具函数直接一行调用。"""
        return asyncio.run(
            self.extract_dynamic_page_async(
                url=url,
                wait_selector=wait_selector,
                include_aria=include_aria,
            )
        )


def _fetch_static_html(url: str) -> str:
    """模拟传统静态爬虫 / DeepResearch 静态网页抓取器（不执行客户端 JS）。"""
    with urllib.request.urlopen(url, timeout=10) as resp:
        return resp.read().decode("utf-8", errors="replace")


async def run_step5_mcp_demo(
    mock: bool = False,
    model: str = DEFAULT_MODEL,
    provider: str = "auto",
    cache_db: Path = DEFAULT_DEMO_CACHE_DB,
    checkpoint_db: Path = DEFAULT_DEMO_CHECKPOINT_DB,
) -> dict[str, Any]:
    """运行 Step 5 MCP 服务端与跨项目委托端到端闭环验证。"""
    load_dotenv_file([PROJECT_ROOT / ".env"])
    # 预加载 jsonschema/attrs，避免在 VS Code debugpy（Python 3.14）单步调试期间
    # 由 mcp.client.session 延迟导入 enum.auto() 时触发 pydevd 返回值字典注入 Bug
    import jsonschema as _jsonschema  # noqa: F401
    import attrs as _attrs  # noqa: F401

    # 清理旧的 Step 5 验证库，确保每次验证结果可复现
    for path in (cache_db, cache_db.with_suffix(".json"), checkpoint_db):
        if path.exists():
            path.unlink()

    bridge = DeepResearchBrowserMCPBridge()
    server_params = bridge._build_server_params()

    with LocalStagingServer() as server:
        dynamic_report_url = f"{server.base_url}/research_dynamic_report"
        checkout_url = f"{server.base_url}/checkout_v2"

        print("=== [阶段 A] DeepResearch-Agent 静态抓取 vs. BrowserGuard MCP 动态委托对比 ===")
        static_html = _fetch_static_html(dynamic_report_url)
        static_has_metrics = (
            "BENCH-2026-Q4" in static_html
            or "96.4%" in static_html
            or "Citation Precision 98.2%" in static_html
        )
        print(
            f"[静态 urllib 抓取] URL={dynamic_report_url} | html_chars={len(static_html)} | "
            f"包含水合指标={static_has_metrics}（仅拿到 Loading 空骨架）"
        )

        async with stdio_client(server_params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                tools_resp = await session.list_tools()
                tool_names = sorted(tool.name for tool in tools_resp.tools)
                print(f"[MCP 会话已建立] 已发现 {len(tool_names)} 个标准工具: {tool_names}")

                # 1. 动态 JS 渲染网页抓取（DeepResearch-Agent 读平面委托场景）
                dynamic_res = _parse_mcp_tool_result(
                    await session.call_tool(
                        "extract_dynamic_page",
                        {
                            "url": dynamic_report_url,
                            "wait_selector": "#hydrated-benchmark-report",
                            "include_aria": True,
                        },
                    )
                )
                main_text = str(dynamic_res.get("main_text") or "")
                mcp_has_metrics = (
                    "BENCH-2026-Q4" in main_text
                    and "96.4%" in main_text
                    and "Citation Precision 98.2%" in main_text
                )
                dom_metrics = dynamic_res.get("dom_metrics") or {}
                citation_record = dynamic_res.get("citation_ready_record") or {}
                print(
                    f"[MCP 动态委托成功] source_id=[{citation_record.get('source_id')}] | "
                    f"title={dynamic_res.get('title')!r} | "
                    f"dom_compression_ratio={dom_metrics.get('dom_compression_ratio')} | "
                    f"tables={len(dynamic_res.get('tables') or [])} | 包含水合指标={mcp_has_metrics}"
                )

                # 2. 跨 MCP 调用的 LangGraph interrupt() 挂起 + 独立调用恢复
                print("\n=== [阶段 B] 通过 MCP 执行带自愈与 LangGraph interrupt() 门控的结账流 ===")
                checkout_plan = [
                    {"intent": "fill_email", "action": "fill", "value": "alex.chen@example.com"},
                    {"intent": "select_shipping", "action": "select", "value": "express"},
                    {"intent": "fill_promo", "action": "fill", "value": "GUARD20"},
                    {"intent": "click_apply_promo", "action": "click"},
                    {"intent": "click_pay_submit", "action": "click"},
                ]
                thread_id = "step5-mcp-hitl-thread-001"
                pause_res = _parse_mcp_tool_result(
                    await session.call_tool(
                        "run_guarded_browser_task",
                        {
                            "url": checkout_url,
                            "steps_json": json.dumps(checkout_plan, ensure_ascii=False),
                            "page_key": "checkout_v2",
                            "thread_id": thread_id,
                            "hitl_decision": "pause",
                            "mock": mock,
                            "model": model,
                            "provider": provider,
                            "cache_db_path": str(cache_db),
                            "checkpoint_db_path": str(checkpoint_db),
                        },
                    )
                )
                pending = pause_res.get("pending_interrupt") or {}
                print(
                    f"[MCP 阶段1 挂起] status={pause_res.get('status')} | thread_id={pause_res.get('thread_id')} | "
                    f"已完成安全步骤={pause_res.get('completed_safe_steps')} | "
                    f"风险信号={pending.get('risk_signals')}"
                )

                resume_res = _parse_mcp_tool_result(
                    await session.call_tool(
                        "run_guarded_browser_task",
                        {
                            "url": checkout_url,
                            "steps_json": json.dumps(checkout_plan, ensure_ascii=False),
                            "page_key": "checkout_v2",
                            "thread_id": thread_id,
                            "hitl_decision": "approve",
                            "hitl_reason": "DeepResearch/操作员已核验 $103.20 订单并批准支付",
                            "mock": mock,
                            "model": model,
                            "provider": provider,
                            "cache_db_path": str(cache_db),
                            "checkpoint_db_path": str(checkpoint_db),
                        },
                    )
                )
                final_checkout_state = resume_res.get("final_page_state") or {}
                print(
                    f"[MCP 阶段2 恢复] status={resume_res.get('status')} | "
                    f"重放安全步骤={resume_res.get('replayed_prelude_steps')} | "
                    f"order_submitted={final_checkout_state.get('order_submitted')} | "
                    f"total={final_checkout_state.get('total_text')}"
                )

                # 3. 查询 SQLite 缓存遥测统计
                print("\n=== [阶段 C] 通过 MCP 查询 SQLite 自愈缓存遥测统计 ===")
                stats_res = _parse_mcp_tool_result(
                    await session.call_tool(
                        "get_healing_cache_stats",
                        {
                            "page_key": "checkout_v2",
                            "cache_db_path": str(cache_db),
                        },
                    )
                )
                cache_stats = stats_res.get("stats") or {}
                print(f"[MCP 缓存统计] {json.dumps(cache_stats, ensure_ascii=False)}")

    dom_compression_pct = float(dom_metrics.get("dom_compression_ratio_pct") or 0.0)
    hitl_suspended = pause_res.get("status") == "interrupted_for_hitl"
    hitl_resumed_ok = (
        resume_res.get("status") == "completed"
        and final_checkout_state.get("order_submitted") is True
        and _matches_amount(str(final_checkout_state.get("total_text") or ""), 103.20)
    )
    pass_criteria_met = (
        len(tool_names) >= 4
        and (not static_has_metrics)
        and mcp_has_metrics
        and dom_compression_pct > 80.0
        and hitl_suspended
        and hitl_resumed_ok
        and int(cache_stats.get("cached_entries") or 0) >= 5
    )

    summary = {
        "mode": "step5_mcp_cross_project_delegation",
        "mcp_transport": "stdio",
        "server_script": str(DEFAULT_MCP_SERVER_SCRIPT),
        "tools_discovered": tool_names,
        "static_fetch_has_metrics": static_has_metrics,
        "mcp_dynamic_has_metrics": mcp_has_metrics,
        "dynamic_page_dom_compression_ratio": dom_metrics.get("dom_compression_ratio"),
        "dynamic_page_citation_source_id": citation_record.get("source_id"),
        "dynamic_page_tables_extracted": len(dynamic_res.get("tables") or []),
        "hitl_suspended_via_mcp": hitl_suspended,
        "hitl_resumed_via_mcp_ok": hitl_resumed_ok,
        "mcp_cache_stats": cache_stats,
        "pass_criteria_met": pass_criteria_met,
    }
    print("\n=== [Step 5 MCP 端到端验证遥测汇总] ===")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return summary


def build_parser() -> argparse.ArgumentParser:
    """构造 Step 5 MCP 跨项目验证命令行参数解析器。"""
    parser = argparse.ArgumentParser(
        description="BrowserGuard-Agent Step 5：MCP Server 跨项目委托与 HITL 闭环验证工具"
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="阶段 B 结账自愈使用离线语义匹配基线（0 外部 LLM 调用）；不传时默认调用 DeepSeek API",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help="阶段 B 结账自愈使用的在线模型名（默认 deepseek-chat，可传 qwen3.5:9b）",
    )
    parser.add_argument(
        "--provider",
        choices=["auto", "deepseek", "ollama"],
        default="auto",
        help="阶段 B 结账自愈模型提供方（默认 auto）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Step 5 MCP 客户端验证入口函数。"""
    args = build_parser().parse_args(argv)
    summary = asyncio.run(
        run_step5_mcp_demo(
            mock=args.mock,
            model=args.model,
            provider=args.provider,
        )
    )
    return 0 if summary["pass_criteria_met"] else 1


if __name__ == "__main__":
    _code = main()
    if _code != 0:
        raise SystemExit(_code)
