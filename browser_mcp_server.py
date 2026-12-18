"""BrowserGuard-Agent Step 5 标准 Model Context Protocol (MCP) 服务端。

通过官方 `mcp.server.mcpserver.MCPServer`（兼容 `mcp 2.x` 与 `mcp 1.x FastMCP`）
以 stdio 传输协议将 BrowserGuard-Agent 封装为可被 DeepResearch-Agent、Claude Desktop、
Cursor 或任意 MCP 宿主调用的标准动态浏览器执行与网页抓取工具集：
1. `extract_dynamic_page`：使用真实 Playwright Chromium 渲染动态 JS/SPA 网页，
   提取结构化正文、ARIA 无障碍树快照、DOM 蒸馏清单与可直接接入 DeepResearch-Agent
   Citation Gate 的证据记录；
2. `distill_page_elements`：对目标页面执行计算样式可见性过滤与 `[1]..[N]` 交互元素蒸馏；
3. `run_guarded_browser_task`：通过 MCP 触发 Step 4 的 LangGraph + `SqliteSaver`
   自愈与 `interrupt()` 人工审批状态机，支持跨 MCP 调用按 `thread_id` 恢复或回滚；
4. `get_healing_cache_stats`：查询 SQLite 自愈选择器缓存命中率、自愈次数与审计统计。

工程注意：
- MCP stdio 协议严格占用 `stdout` 传输 JSON-RPC 帧，本服务内部调用 `browser_guard`
  引擎与 LangGraph 节点时统一将 `stdout` 重定向至 `stderr`，防止任何日志污染协议流。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sys
import uuid
from pathlib import Path
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # 兼容 mcp 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[no-redef]
from playwright.sync_api import Error as PlaywrightError

from browser_guard.cache import SQLiteSelectorCache
from browser_guard.distiller import distill_live_page
from browser_guard.engine import PlaywrightBrowserEngine
from browser_guard.graph import (
    BrowserGuardState,
    DEFAULT_STEP4_CACHE_DB,
    DEFAULT_STEP4_CACHE_JSON,
    DEFAULT_STEP4_CHECKPOINT_DB,
    build_browser_guard_graph,
)
from browser_guard.healer import DEFAULT_MODEL, load_dotenv_file, resolve_provider

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_MCP_CACHE_DB = PROJECT_ROOT / "demo_sandbox" / "step5_mcp_healing_cache.db"
DEFAULT_MCP_CACHE_JSON = PROJECT_ROOT / "demo_sandbox" / "step5_mcp_selector_cache.json"
DEFAULT_MCP_CHECKPOINT_DB = PROJECT_ROOT / "demo_sandbox" / "step5_mcp_langgraph_checkpoints.db"

# 启动时自动加载项目根目录 .env（供 DeepSeek API 等环境变量使用）
load_dotenv_file([PROJECT_ROOT / ".env"])

mcp = MCPServer(
    "browserguard-agent",
    instructions=(
        "BrowserGuard-Agent 动态浏览器动作平面 MCP 服务：提供 Playwright 动态 JS 网页抓取、"
        "DOM/ARIA 蒸馏、SQLite 自愈选择器缓存观测以及带 LangGraph interrupt() 门控的安全浏览器执行。"
    ),
)


@contextlib.contextmanager
def _protect_mcp_stdout():
    """在执行内部引擎或状态机期间将所有 print 输出重定向至 stderr，保护 MCP stdio JSON-RPC 通道。"""
    with contextlib.redirect_stdout(sys.stderr):
        yield


def _extract_visible_main_text(engine: PlaywrightBrowserEngine, max_chars: int = 8000) -> dict[str, Any]:
    """从完成 JS 水合后的实时浏览器 DOM 中提取语义正文、标题与结构化表格数据。"""
    raw: dict[str, Any] = engine.page.evaluate(
        """
        () => {
          const title = document.title || '';
          const root =
            document.querySelector('article') ||
            document.querySelector('main') ||
            document.querySelector('[role="main"]') ||
            document.body;
          const text = root ? (root.innerText || '').trim() : '';
          const hydratedEl = document.querySelector('[data-hydrated]');
          const hydrated = hydratedEl ? hydratedEl.getAttribute('data-hydrated') : null;

          const tables = Array.from(document.querySelectorAll('table')).map((tbl) => {
            const headers = Array.from(tbl.querySelectorAll('thead th')).map((th) =>
              (th.innerText || '').replace(/\\s+/g, ' ').trim()
            );
            const rows = Array.from(tbl.querySelectorAll('tbody tr')).map((tr) =>
              Array.from(tr.querySelectorAll('td')).map((td) =>
                (td.innerText || '').replace(/\\s+/g, ' ').trim()
              )
            );
            return { headers, rows };
          });

          return {
            title,
            final_url: window.location.href,
            hydrated_attr: hydrated,
            text,
            tables,
          };
        }
        """
    )
    full_text = str(raw.get("text") or "")
    truncated = len(full_text) > max_chars
    if truncated:
        full_text = full_text[:max_chars] + "\n...[已按 max_text_chars 截断]"
    return {
        "title": str(raw.get("title") or ""),
        "final_url": str(raw.get("final_url") or ""),
        "hydrated_attr": raw.get("hydrated_attr"),
        "main_text": full_text,
        "text_truncated": truncated,
        "tables": raw.get("tables") or [],
    }


def _wait_for_dynamic_render(
    engine: PlaywrightBrowserEngine,
    wait_selector: str = "",
    wait_ms: int = 400,
) -> None:
    """等待动态 JS/SPA 页面完成异步请求与客户端 DOM 水合。"""
    try:
        engine.page.wait_for_load_state("networkidle", timeout=5000)
    except PlaywrightError:
        pass

    if wait_selector and wait_selector.strip():
        engine.page.wait_for_selector(wait_selector.strip(), state="visible", timeout=6000)
    elif wait_ms > 0:
        engine.page.wait_for_timeout(wait_ms)


@mcp.tool()
def extract_dynamic_page(
    url: str,
    wait_selector: str = "",
    wait_ms: int = 400,
    include_aria: bool = True,
    max_text_chars: int = 8000,
) -> dict[str, Any]:
    """使用真实 Playwright Chromium 渲染动态 JS/SPA 网页并提取可供 DeepResearch-Agent 引用的结构化证据。

    当静态 HTTP 抓取（urllib/requests/httpx）仅能拿到空骨架或加载占位符时，
    调用此工具完成客户端 JS 水合、DOM 蒸馏、ARIA 快照采集与正文/表格抽取。

    Args:
        url: 目标网页完整 URL（支持 http/https）。
        wait_selector: 可选 CSS 选择器，指定水合完成后必定出现的可见节点（例如 `#hydrated-benchmark-report`）。
        wait_ms: 未提供 `wait_selector` 时额外等待异步渲染的毫秒数，默认 400ms。
        include_aria: 是否同时返回 ARIA 无障碍语义树快照，默认 True。
        max_text_chars: 返回正文的最大字符数上限，防止超长页面撑爆调用方上下文。
    """
    with _protect_mcp_stdout():
        with PlaywrightBrowserEngine(headless=True) as engine:
            engine.navigate(url)
            _wait_for_dynamic_render(engine, wait_selector=wait_selector, wait_ms=wait_ms)

            extracted = _extract_visible_main_text(engine, max_chars=max_text_chars)
            distill_report = distill_live_page(engine.page)

    url_hash = hashlib.sha256(extracted["final_url"].encode("utf-8")).hexdigest()[:8].upper()
    suggested_source_id = f"WEB-MCP-{url_hash}"

    return {
        "status": "ok",
        "source_type": "dynamic_browser_mcp",
        "url": extracted["final_url"],
        "title": extracted["title"],
        "hydrated_attr": extracted["hydrated_attr"],
        "main_text": extracted["main_text"],
        "text_truncated": extracted["text_truncated"],
        "tables": extracted["tables"],
        "dom_metrics": {
            "raw_html_chars": distill_report.raw_html_chars,
            "distilled_dom_chars": distill_report.distilled_chars,
            "dom_compression_ratio": distill_report.dom_compression_ratio,
            "dom_compression_ratio_pct": distill_report.dom_compression_ratio_pct,
            "interactive_elements_count": len(distill_report.elements),
        },
        "distilled_elements_text": distill_report.distilled_view,
        "aria_tree_source": distill_report.aria_tree_source if include_aria else "disabled",
        "aria_snapshot": distill_report.aria_snapshot_yaml if include_aria else "",
        # 可直接注入 DeepResearch-Agent 证据池与 Citation Gate 的标准结构
        "citation_ready_record": {
            "source_id": suggested_source_id,
            "source_type": "web_dynamic_mcp",
            "title": extracted["title"] or extracted["final_url"],
            "url": extracted["final_url"],
            "retrieval_engine": "BrowserGuard-Agent/Playwright-MCP",
            "content": extracted["main_text"],
        },
    }


@mcp.tool()
def distill_page_elements(
    url: str,
    wait_selector: str = "",
    wait_ms: int = 300,
    include_aria: bool = True,
) -> dict[str, Any]:
    """打开目标网页并执行实时计算样式可见性过滤，返回蒸馏后的 `[1]..[N]` 可交互元素目录。

    Args:
        url: 目标网页完整 URL。
        wait_selector: 可选等待水合完成的 CSS 选择器。
        wait_ms: 未提供 `wait_selector` 时额外等待的毫秒数。
        include_aria: 是否包含 ARIA 无障碍树快照。
    """
    with _protect_mcp_stdout():
        with PlaywrightBrowserEngine(headless=True) as engine:
            engine.navigate(url)
            _wait_for_dynamic_render(engine, wait_selector=wait_selector, wait_ms=wait_ms)
            final_url = engine.page.url
            distill_report = distill_live_page(engine.page)

    return {
        "status": "ok",
        "url": final_url,
        "raw_html_chars": distill_report.raw_html_chars,
        "distilled_dom_chars": distill_report.distilled_chars,
        "dom_compression_ratio": distill_report.dom_compression_ratio,
        "dom_compression_ratio_pct": distill_report.dom_compression_ratio_pct,
        "interactive_elements_count": len(distill_report.elements),
        "distilled_elements_text": distill_report.distilled_view,
        "elements": [
            {
                "index": el.index,
                "tag": el.tag,
                "role": el.role,
                "accessible_name": el.accessible_name,
                "summary": el.summary,
                "attrs": el.attrs,
                "xpath": el.xpath,
                "bbox": el.bbox,
            }
            for el in distill_report.elements
        ],
        "aria_tree_source": distill_report.aria_tree_source if include_aria else "disabled",
        "aria_snapshot": distill_report.aria_snapshot_yaml if include_aria else "",
    }


def _replay_safe_prelude_on_fresh_page(
    engine: PlaywrightBrowserEngine,
    history: list[dict[str, Any]],
    plan: list[dict[str, Any]],
) -> int:
    """在跨 MCP 调用恢复 `thread_id` 时，于新浏览器会话中重放已完成的安全前置步骤以对齐页面 DOM 状态。"""
    replayed = 0
    for item in history:
        if item.get("human_decision") != "not_required":
            continue
        step_idx = int(item.get("step_idx", -1))
        if not (0 <= step_idx < len(plan)):
            continue
        step = plan[step_idx]
        selector = str(item.get("selector") or "")
        if not selector:
            continue
        res = engine.execute_cached_action(
            intent=str(step["intent"]),
            selector=selector,
            action=str(step["action"]),
            value=step.get("value"),
        )
        if res.get("status") != "executed":
            raise RuntimeError(f"跨调用恢复前重放安全步骤失败 (step_idx={step_idx}): {res}")
        replayed += 1
    return replayed


@mcp.tool()
def run_guarded_browser_task(
    url: str,
    steps_json: str,
    page_key: str = "checkout_v2",
    thread_id: str = "",
    hitl_decision: str = "pause",
    hitl_reason: str = "",
    mock: bool = False,
    model: str = DEFAULT_MODEL,
    provider: str = "auto",
    cache_db_path: str = "",
    checkpoint_db_path: str = "",
) -> dict[str, Any]:
    """通过 MCP 执行带选择器自愈、SQLite 缓存与 LangGraph `interrupt()` 高危门控的浏览器任务。

    支持标准两阶段 HITL 协议：
    - 第一阶段（`hitl_decision="pause"`）：自动执行安全步骤；命中高危点击（pay/submit/delete）时
      通过 LangGraph `interrupt()` 挂起并将状态落盘到 SQLite，返回 `thread_id` 与待审风险载荷；
    - 第二阶段（传入同一 `thread_id` 与 `hitl_decision="approve"` 或 `"reject"`）：
      从 SQLite 检查点加载挂起状态，重放前置安全表单状态后恢复执行或触发浏览器状态回滚。

    Args:
        url: 目标页面 URL。
        steps_json: JSON 数组字符串，每项包含 `intent`、`action`（fill/select/click）及可选 `value`。
        page_key: 选择器缓存命名空间，默认 `checkout_v2`。
        thread_id: LangGraph 会话线程 ID；留空时自动生成，恢复挂起任务时必须传回原 `thread_id`。
        hitl_decision: `pause`（遇到高危动作即挂起返回审批载荷）、`approve`（批准恢复）或 `reject`（拒绝并回滚）。
        hitl_reason: 审批或拒绝的备注说明。
        mock: 是否使用离线语义匹配基线（True 时 0 外部 LLM 调用），默认 False。
        model: 在线自愈模型名（默认 `deepseek-chat`，亦可传 `qwen3.5:9b`）。
        provider: 模型提供方（`auto` / `deepseek` / `ollama`）。
        cache_db_path: 可选自定义 SQLite 选择器缓存库路径。
        checkpoint_db_path: 可选自定义 LangGraph SqliteSaver 检查点库路径。
    """
    decision_norm = hitl_decision.strip().lower()
    if decision_norm not in {"pause", "approve", "reject"}:
        raise ValueError(f"hitl_decision 仅支持 pause / approve / reject，收到: {hitl_decision!r}")

    plan = json.loads(steps_json)
    if not isinstance(plan, list) or not plan:
        raise ValueError("steps_json 必须为非空 JSON 动作列表。")

    resolved_thread_id = thread_id.strip() or f"mcp-thread-{uuid.uuid4().hex[:10]}"
    resolved_cache_db = Path(cache_db_path) if cache_db_path.strip() else DEFAULT_MCP_CACHE_DB
    resolved_cache_json = (
        resolved_cache_db.with_suffix(".json")
        if cache_db_path.strip()
        else DEFAULT_MCP_CACHE_JSON
    )
    resolved_checkpoint_db = (
        Path(checkpoint_db_path) if checkpoint_db_path.strip() else DEFAULT_MCP_CHECKPOINT_DB
    )
    resolved_checkpoint_db.parent.mkdir(parents=True, exist_ok=True)

    resolved_provider = "mock" if mock else resolve_provider(model=model, provider=provider)
    cache = SQLiteSelectorCache(resolved_cache_db, json_mirror_path=resolved_cache_json)
    config = {"configurable": {"thread_id": resolved_thread_id}}

    with _protect_mcp_stdout():
        with PlaywrightBrowserEngine(headless=True) as engine:
            engine.navigate(url)
            distill_report = distill_live_page(engine.page)

            with SqliteSaver.from_conn_string(str(resolved_checkpoint_db)) as checkpointer:
                graph = build_browser_guard_graph(
                    engine=engine,
                    cache=cache,
                    distilled_elements=distill_report.elements,
                    checkpointer=checkpointer,
                    mock=mock,
                    model=model,
                    resolved_provider=resolved_provider,
                )

                if decision_norm == "pause":
                    initial_state: BrowserGuardState = {
                        "thread_id": resolved_thread_id,
                        "page_key": page_key,
                        "target_url": url,
                        "plan": plan,
                        "step_idx": 0,
                        "current_selector": "",
                        "current_strategy": "",
                        "current_risk_signals": [],
                        "human_decision": "",
                        "human_note": "",
                        "cache_hits": 0,
                        "selectors_healed": 0,
                        "llm_calls": 0,
                        "llm_tokens_used": 0,
                        "hitl_gates_triggered": 0,
                        "rolled_back": False,
                        "status": "initialized",
                        "pre_rollback_state": {},
                        "final_page_state": {},
                        "history": [],
                    }
                    graph.invoke(initial_state, config=config)
                    snapshot = graph.get_state(config)
                    if snapshot.interrupts:
                        interrupt_payload = snapshot.interrupts[0].value
                        return {
                            "status": "interrupted_for_hitl",
                            "thread_id": resolved_thread_id,
                            "checkpoint_db": str(resolved_checkpoint_db),
                            "cache_db": str(resolved_cache_db),
                            "pending_interrupt": interrupt_payload,
                            "completed_safe_steps": len(snapshot.values.get("history", [])),
                            "telemetry": {
                                "cache_hits": int(snapshot.values.get("cache_hits", 0)),
                                "selectors_healed": int(snapshot.values.get("selectors_healed", 0)),
                                "llm_calls": int(snapshot.values.get("llm_calls", 0)),
                                "llm_tokens_used": int(snapshot.values.get("llm_tokens_used", 0)),
                            },
                        }

                    final_values = snapshot.values
                    return {
                        "status": str(final_values.get("status", "completed")),
                        "thread_id": resolved_thread_id,
                        "rolled_back": bool(final_values.get("rolled_back", False)),
                        "final_page_state": final_values.get("final_page_state", {}),
                        "history": final_values.get("history", []),
                        "telemetry": {
                            "cache_hits": int(final_values.get("cache_hits", 0)),
                            "selectors_healed": int(final_values.get("selectors_healed", 0)),
                            "llm_calls": int(final_values.get("llm_calls", 0)),
                            "llm_tokens_used": int(final_values.get("llm_tokens_used", 0)),
                            "hitl_gates_triggered": int(final_values.get("hitl_gates_triggered", 0)),
                        },
                    }

                # 第二阶段：按 thread_id 从 SQLite 检查点恢复挂起任务
                existing_snapshot = graph.get_state(config)
                if not existing_snapshot.interrupts:
                    raise RuntimeError(
                        f"thread_id={resolved_thread_id!r} 当前不存在待恢复的 interrupt() 断点，"
                        "请先以 hitl_decision='pause' 运行任务触发审批断点。"
                    )

                replayed_steps = _replay_safe_prelude_on_fresh_page(
                    engine=engine,
                    history=list(existing_snapshot.values.get("history", [])),
                    plan=list(existing_snapshot.values.get("plan", plan)),
                )
                result = graph.invoke(
                    Command(
                        resume={
                            "decision": decision_norm,
                            "reason": hitl_reason or f"MCP 调用方已下发决策: {decision_norm}",
                        }
                    ),
                    config=config,
                )
                return {
                    "status": str(result.get("status", "completed")),
                    "thread_id": resolved_thread_id,
                    "human_decision": str(result.get("human_decision", decision_norm)),
                    "replayed_prelude_steps": replayed_steps,
                    "rolled_back": bool(result.get("rolled_back", False)),
                    "pre_rollback_state": result.get("pre_rollback_state", {}),
                    "final_page_state": result.get("final_page_state", {}),
                    "history": result.get("history", []),
                    "telemetry": {
                        "cache_hits": int(result.get("cache_hits", 0)),
                        "selectors_healed": int(result.get("selectors_healed", 0)),
                        "llm_calls": int(result.get("llm_calls", 0)),
                        "llm_tokens_used": int(result.get("llm_tokens_used", 0)),
                        "hitl_gates_triggered": int(result.get("hitl_gates_triggered", 0)),
                    },
                }


@mcp.tool()
def get_healing_cache_stats(
    page_key: str = "checkout_v2",
    cache_db_path: str = "",
) -> dict[str, Any]:
    """查询 SQLite 自愈选择器缓存库统计指标（条目数、零 Token 命中次数、自愈次数与审计日志数）。

    Args:
        page_key: 页面缓存命名空间，默认 `checkout_v2`。
        cache_db_path: 可选 SQLite 数据库路径；留空时优先读取 Step 5 MCP 缓存库，若不存在则回退 Step 4 缓存库。
    """
    if cache_db_path.strip():
        target_db = Path(cache_db_path)
    elif DEFAULT_MCP_CACHE_DB.exists():
        target_db = DEFAULT_MCP_CACHE_DB
    else:
        target_db = PROJECT_ROOT / DEFAULT_STEP4_CACHE_DB

    cache = SQLiteSelectorCache(target_db)
    stats = cache.get_stats(page_key)
    return {
        "status": "ok",
        "page_key": page_key,
        "cache_db_path": str(target_db),
        "stats": stats,
    }


def main() -> None:
    """以标准 MCP stdio 传输协议启动 BrowserGuard-Agent MCP 服务端。"""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
