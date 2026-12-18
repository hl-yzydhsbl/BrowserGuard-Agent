"""BrowserGuard-Agent Step 2 & Step 3 命令行入口与全流程编排模块。

支持两种验证工作流：
1. Step 2（`--setup-demo` / 默认回放）：真实 Playwright Chromium 导航、ARIA 无障碍树蒸馏、
   JSON 选择器缓存自愈与 HITL 门控；
2. Step 3（`--verify-step3`）：空间坐标 + Set-of-Mark 视觉标注 + SQLite/JSON 双选择器缓存，
   完整验证“冷启动建库 -> 0 Token 极速回放 -> 故意破坏选择器后自动自愈更新”闭环。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from browser_guard.cache import SQLiteSelectorCache
from browser_guard.distiller import clear_som_overlay, distill_live_page, draw_som_overlay
from browser_guard.engine import PlaywrightBrowserEngine
from browser_guard.graph import DEFAULT_STEP4_CHECKPOINT_DB, run_step4_langgraph_demo
from browser_guard.guard import safe_click_live_element
from browser_guard.healer import DEFAULT_MODEL, heal_and_update_live_selector, resolve_provider
from browser_guard.models import ActionStep
from browser_guard.sandbox_server import LocalStagingServer, seed_step2_v1_cache

DEFAULT_STEP2_CACHE_PATH = Path("demo_sandbox/step2_selector_cache.json")
DEFAULT_STEP3_DB_PATH = Path("demo_sandbox/step3_healing_cache.db")
DEFAULT_STEP3_JSON_MIRROR = Path("demo_sandbox/step3_selector_cache.json")


def _matches_expected_total(total_text: str, expected_amount: float = 103.20) -> bool:
    """从页面总价文本中提取数值进行比较，兼容 `$103.20` 与 `103.20美元` 等本地化格式。"""
    match = re.search(r"\d+(?:\.\d+)?", total_text)
    if not match:
        return False
    return abs(float(match.group(0)) - expected_amount) < 0.01


def _verify_checkout_live_state(live_state: dict[str, Any], hitl_decision: str) -> bool:
    """校验浏览器执行后的真实页面状态是否符合结账预期。"""
    expected_submitted = hitl_decision == "approved"
    return (
        live_state.get("customer_email") == "alex.chen@example.com"
        and live_state.get("shipping_speed") == "express"
        and live_state.get("promo_applied") is True
        and _matches_expected_total(str(live_state.get("total_text", "")), 103.20)
        and live_state.get("order_submitted") is expected_submitted
    )


def _execute_plan_with_sqlite_cache(
    engine: PlaywrightBrowserEngine,
    target_url: str,
    plan: list[ActionStep],
    cache: SQLiteSelectorCache,
    page_key: str,
    headless: bool,
    som_overlay: bool,
    mock: bool,
    model: str,
    resolved_provider: str,
    api_key: str | None,
    hitl_mode: str,
) -> dict[str, Any]:
    """在真实 Playwright 会话中基于 SQLite 缓存执行一轮完整工作流。"""
    engine.navigate(target_url)
    report = distill_live_page(engine.page)

    if som_overlay:
        draw_som_overlay(engine.page, report.elements)
        if not headless:
            engine.page.wait_for_timeout(600)

    cache_hits = 0
    selectors_healed = 0
    llm_calls = 0
    total_llm_tokens = 0
    hitl_gates_triggered = 0
    hitl_decision = "not_triggered"
    strategy_hits: dict[str, int] = {"css": 0, "xpath": 0}

    for step in plan:
        entry = cache.get(page_key, step.intent)
        active_selector: str | None = None
        strategy = "miss"
        old_selector = ""

        if entry is not None:
            active_selector, strategy = engine.resolve_cached_entry(entry)
            old_selector = entry.css_selector or entry.xpath_selector

        if active_selector is None:
            print(
                f"[MISS] 意图={step.intent!r} 缓存选择器={old_selector or '<空>'!r} "
                "-> 调用大模型进行视觉/DOM 语义定位并更新 SQLite 缓存"
            )
            heal_res = heal_and_update_live_selector(
                intent=step.intent,
                broken_selector=old_selector,
                elements=report.elements,
                engine=engine,
                cache_path=None,
                page_key=page_key,
                mock=mock,
                model=model,
                provider=resolved_provider,
                api_key=api_key,
                sqlite_cache=cache,
            )
            selectors_healed += 1
            if not mock:
                llm_calls += 1
                total_llm_tokens += heal_res["llm_tokens_used"]
            active_selector = heal_res["new_selector"]
            print(
                f"[HEALED] 意图={step.intent!r} -> 编号=[{heal_res['matched_distilled_id']}] "
                f"CSS={heal_res['new_css_selector']!r} | XPath={heal_res['new_xpath_selector']!r} "
                f"({heal_res['grounding_source']}, tokens={heal_res['llm_tokens_used']})"
            )
        else:
            cache_hits += 1
            strategy_hits[strategy] = strategy_hits.get(strategy, 0) + 1
            cache.record_hit(page_key, step.intent)
            print(
                f"[CACHE HIT:{strategy.upper()}] 意图={step.intent!r} "
                f"选择器={active_selector!r} (0 LLM tokens)"
            )

        exec_res = engine.execute_cached_action(
            intent=step.intent,
            selector=active_selector,
            action=step.action,
            value=step.value,
        )
        if exec_res["status"] == "hitl_required":
            print(f"[GUARD] 已拦截敏感点击 -> 风险信号={exec_res['risk_signals']}")
            hitl_res = safe_click_live_element(
                engine=engine,
                intent=step.intent,
                selector=active_selector,
                hitl_mode=hitl_mode,
            )
            if hitl_res["hitl_triggered"]:
                hitl_gates_triggered += 1
                hitl_decision = hitl_res["human_decision"]
            print(f"[HITL 结果] {hitl_res}")
        else:
            print(f"[EXECUTED] {exec_res}")

    if som_overlay:
        clear_som_overlay(engine.page)

    live_state = engine.read_checkout_state()
    if not headless:
        engine.page.wait_for_timeout(1200)

    return {
        "aria_tree_source": report.aria_tree_source,
        "aria_snapshot_chars": report.aria_snapshot_chars,
        "dom_compression_ratio": report.dom_compression_ratio,
        "dom_compression_ratio_pct": report.dom_compression_ratio_pct,
        "interactive_elements": len(report.elements),
        "cache_hits": cache_hits,
        "strategy_hits": strategy_hits,
        "selectors_healed": selectors_healed,
        "llm_calls": llm_calls,
        "llm_tokens_used": total_llm_tokens,
        "hitl_gates_triggered": hitl_gates_triggered,
        "hitl_decision": hitl_decision,
        "live_page_state": live_state,
        "live_state_verified": _verify_checkout_live_state(live_state, hitl_decision),
    }


def run_step3_verification(
    url: str | None = None,
    db_path: Path = DEFAULT_STEP3_DB_PATH,
    json_mirror_path: Path = DEFAULT_STEP3_JSON_MIRROR,
    headless: bool = True,
    slow_mo_ms: int = 0,
    som_overlay: bool = False,
    mock: bool = False,
    model: str = DEFAULT_MODEL,
    provider: str = "auto",
    api_key: str | None = None,
    hitl_mode: str = "auto-approve",
) -> dict[str, Any]:
    """执行 Step 3 完整三阶段闭环验证（冷启动建库 -> 0 Token 回放 -> 破坏选择器自动自愈）。"""
    page_key = "checkout_v2"
    cache = SQLiteSelectorCache(db_path=db_path, json_mirror_path=json_mirror_path)
    cache.reset()

    # 使用全中文自然语言意图，验证 Visual/DOM 语义定位与 SQLite 双选择器自愈闭环
    plan = [
        ActionStep(intent="填写联系邮箱", action="fill", value="alex.chen@example.com"),
        ActionStep(intent="选择加急快递配送方式", action="select", value="express"),
        ActionStep(intent="输入优惠码", action="fill", value="GUARD20"),
        ActionStep(intent="点击应用优惠码按钮", action="click"),
        ActionStep(intent="支付并提交订单", action="click"),
    ]

    resolved_provider = resolve_provider(provider, model)
    server_ctx = LocalStagingServer() if url is None else nullcontext(None)

    with server_ctx as server:
        target_url = url if url is not None else f"{server.base_url}/checkout_v2"
        with PlaywrightBrowserEngine(headless=headless, slow_mo_ms=slow_mo_ms) as engine:
            print("=== [阶段 1/3] 冷启动语义定位与 SQLite 建库 ===")
            phase1 = _execute_plan_with_sqlite_cache(
                engine=engine,
                target_url=target_url,
                plan=plan,
                cache=cache,
                page_key=page_key,
                headless=headless,
                som_overlay=som_overlay,
                mock=mock,
                model=model,
                resolved_provider=resolved_provider,
                api_key=api_key,
                hitl_mode=hitl_mode,
            )

            print("\n=== [阶段 2/3] 零 Token SQLite 缓存极速回放 ===")
            phase2 = _execute_plan_with_sqlite_cache(
                engine=engine,
                target_url=target_url,
                plan=plan,
                cache=cache,
                page_key=page_key,
                headless=headless,
                som_overlay=False,
                mock=mock,
                model=model,
                resolved_provider=resolved_provider,
                api_key=api_key,
                hitl_mode=hitl_mode,
            )

            broken_intent = "点击应用优惠码按钮"
            print(f"\n=== [阶段 3/3] 模拟前端突变破坏 {broken_intent!r} 选择器 -> 触发自动自愈与缓存更新 ===")
            cache.corrupt_entry(page_key, broken_intent)
            phase3 = _execute_plan_with_sqlite_cache(
                engine=engine,
                target_url=target_url,
                plan=plan,
                cache=cache,
                page_key=page_key,
                headless=headless,
                som_overlay=som_overlay,
                mock=mock,
                model=model,
                resolved_provider=resolved_provider,
                api_key=api_key,
                hitl_mode=hitl_mode,
            )
            browser_channel = engine.browser_channel

    sqlite_stats = cache.get_stats(page_key)
    phase1_ok = phase1["selectors_healed"] == len(plan) and phase1["live_state_verified"]
    phase2_zero_tokens = (
        phase2["cache_hits"] == len(plan)
        and phase2["selectors_healed"] == 0
        and phase2["llm_calls"] == 0
        and phase2["llm_tokens_used"] == 0
        and phase2["live_state_verified"]
    )
    phase3_healed_1 = (
        phase3["cache_hits"] == len(plan) - 1
        and phase3["selectors_healed"] == 1
        and (phase3["llm_calls"] == 1 if not mock else phase3["llm_calls"] == 0)
        and phase3["live_state_verified"]
    )
    token_savings_pct = (
        round((1.0 - phase2["llm_tokens_used"] / phase1["llm_tokens_used"]) * 100.0, 2)
        if phase1["llm_tokens_used"] > 0
        else 100.0
    )

    summary = {
        "step": "Step 3: Visual/DOM Grounding & SQLite Healing Cache",
        "engine": f"playwright:{browser_channel}",
        "browser_mode": "headless" if headless else "headed",
        "grounding_mode": "mock" if mock else f"{resolved_provider}:{model}",
        "sqlite_db_path": str(db_path),
        "json_mirror_path": str(json_mirror_path),
        "dom_compression_ratio": phase1["dom_compression_ratio"],
        "phase1_cold_start": {
            "selectors_healed": phase1["selectors_healed"],
            "llm_calls": phase1["llm_calls"],
            "llm_tokens_used": phase1["llm_tokens_used"],
            "live_state_verified": phase1["live_state_verified"],
        },
        "phase2_cached_replay": {
            "cache_hits": phase2["cache_hits"],
            "selectors_healed": phase2["selectors_healed"],
            "llm_calls": phase2["llm_calls"],
            "llm_tokens_used": phase2["llm_tokens_used"],
            "token_savings_pct": token_savings_pct,
            "live_state_verified": phase2["live_state_verified"],
        },
        "phase3_break_and_heal": {
            "corrupted_intent": broken_intent,
            "cache_hits": phase3["cache_hits"],
            "selectors_healed": phase3["selectors_healed"],
            "llm_calls": phase3["llm_calls"],
            "llm_tokens_used": phase3["llm_tokens_used"],
            "hitl_gates_triggered": phase3["hitl_gates_triggered"],
            "live_state_verified": phase3["live_state_verified"],
        },
        "sqlite_stats": sqlite_stats,
        "pass_criteria_met": phase1_ok and phase2_zero_tokens and phase3_healed_1,
    }

    print("\n=== [Step 3 闭环遥测汇总] ===")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return summary


def run_step2_workflow(
    url: str | None = None,
    cache_path: Path = DEFAULT_STEP2_CACHE_PATH,
    setup_demo: bool = False,
    headless: bool = True,
    slow_mo_ms: int = 0,
    som_overlay: bool = False,
    mock: bool = False,
    model: str = DEFAULT_MODEL,
    provider: str = "auto",
    api_key: str | None = None,
    hitl_mode: str = "auto-approve",
) -> dict[str, Any]:
    """在真实 Playwright Chromium 浏览器上执行 Step 2 端到端测试工作流。"""
    page_key = "checkout_v2"
    if setup_demo:
        seed_step2_v1_cache(cache_path, page_key=page_key)
    elif not cache_path.exists():
        raise FileNotFoundError(f"未找到缓存文件 {cache_path}，请先使用 `--setup-demo` 运行初始化。")

    cache_data = json.loads(cache_path.read_text(encoding="utf-8"))
    page_cache: dict[str, str] = cache_data.get(page_key, {})

    plan = [
        ActionStep(intent="fill_email", action="fill", value="alex.chen@example.com"),
        ActionStep(intent="select_shipping", action="select", value="express"),
        ActionStep(intent="fill_promo", action="fill", value="GUARD20"),
        ActionStep(intent="click_apply_promo", action="click"),
        ActionStep(intent="click_pay_submit", action="click"),
    ]

    resolved_provider = resolve_provider(provider, model)
    server_ctx = LocalStagingServer() if url is None else nullcontext(None)

    with server_ctx as server:
        target_url = url if url is not None else f"{server.base_url}/checkout_v2"
        with PlaywrightBrowserEngine(headless=headless, slow_mo_ms=slow_mo_ms) as engine:
            engine.navigate(target_url)
            report = distill_live_page(engine.page)
            if som_overlay:
                draw_som_overlay(engine.page, report.elements)

            print("=== [1] Playwright 真实页面感知与 ARIA 无障碍树蒸馏 ===")
            print(f"目标 URL: {report.url} | 页面标题: {report.title}")
            print(
                f"ARIA 快照来源={report.aria_tree_source} ({report.aria_snapshot_chars} 字符) | "
                f"raw_html_chars={report.raw_html_chars} (约 {report.raw_estimated_tokens} tokens) -> "
                f"distilled_chars={report.distilled_chars} (约 {report.distilled_estimated_tokens} tokens) | "
                f"dom_compression_ratio={report.dom_compression_ratio}"
            )
            aria_preview = "\n".join(report.aria_snapshot_yaml.splitlines()[:12])
            if aria_preview:
                print("--- ARIA Snapshot 节选 ---")
                print(aria_preview)
            print("--- 蒸馏后可交互元素清单 ---")
            print(report.distilled_view)

            cache_hits = 0
            selectors_healed = 0
            llm_calls = 0
            total_llm_tokens = 0
            hitl_gates_triggered = 0
            hitl_decision = "not_triggered"

            print("\n=== [2] Playwright 真实浏览器执行、自愈与 HITL 门控 ===")
            for step in plan:
                selector = page_cache.get(step.intent, "")
                visible_count = engine.count_visible(selector) if selector else 0

                if visible_count != 1:
                    print(
                        f"[MISS] 意图={step.intent} 缓存选择器={selector!r} 可见匹配={visible_count} "
                        "-> 调用 heal_and_update_live_selector"
                    )
                    heal_res = heal_and_update_live_selector(
                        intent=step.intent,
                        broken_selector=selector,
                        elements=report.elements,
                        engine=engine,
                        cache_path=cache_path,
                        page_key=page_key,
                        mock=mock,
                        model=model,
                        provider=resolved_provider,
                        api_key=api_key,
                    )
                    selectors_healed += 1
                    if not mock:
                        llm_calls += 1
                        total_llm_tokens += heal_res["llm_tokens_used"]
                    selector = heal_res["new_selector"]
                    page_cache[step.intent] = selector
                    print(
                        f"[HEALED] 意图={step.intent} -> 编号=[{heal_res['matched_distilled_id']}] "
                        f"新选择器={selector!r} ({heal_res['grounding_source']}, "
                        f"tokens={heal_res['llm_tokens_used']}, 理由={heal_res['llm_reason']!r})"
                    )
                else:
                    cache_hits += 1
                    print(f"[CACHE HIT] 意图={step.intent} 选择器={selector!r} (0 LLM tokens)")

                exec_res = engine.execute_cached_action(
                    intent=step.intent,
                    selector=selector,
                    action=step.action,
                    value=step.value,
                )
                if exec_res["status"] == "hitl_required":
                    print(f"[GUARD] execute_cached_action 已拦截直接敏感点击 -> 风险信号={exec_res['risk_signals']}")
                    hitl_res = safe_click_live_element(
                        engine=engine,
                        intent=step.intent,
                        selector=selector,
                        hitl_mode=hitl_mode,
                    )
                    if hitl_res["hitl_triggered"]:
                        hitl_gates_triggered += 1
                        hitl_decision = hitl_res["human_decision"]
                    print(f"[HITL 结果] {hitl_res}")
                else:
                    print(f"[EXECUTED] {exec_res}")

            if som_overlay:
                clear_som_overlay(engine.page)

            live_state = engine.read_checkout_state()
            browser_channel = engine.browser_channel
            if not headless:
                # 可视化模式下短暂驻留，方便在浏览器窗口中看清最终确认结果
                engine.page.wait_for_timeout(1500)

    healing_or_replay_ok = selectors_healed >= 1 if setup_demo else cache_hits >= 1
    live_state_verified = _verify_checkout_live_state(live_state, hitl_decision)

    summary = {
        "engine": f"playwright:{browser_channel}",
        "browser_mode": "headless" if headless else "headed",
        "aria_tree_source": report.aria_tree_source,
        "aria_snapshot_chars": report.aria_snapshot_chars,
        "grounding_mode": "mock" if mock else f"{resolved_provider}:{model}",
        "dom_compression_ratio": report.dom_compression_ratio,
        "dom_compression_ratio_pct": report.dom_compression_ratio_pct,
        "raw_html_chars": report.raw_html_chars,
        "distilled_dom_chars": report.distilled_chars,
        "interactive_elements": len(report.elements),
        "cache_hits": cache_hits,
        "selectors_healed": selectors_healed,
        "llm_calls": llm_calls,
        "llm_tokens_used": total_llm_tokens,
        "hitl_gates_triggered": hitl_gates_triggered,
        "hitl_decision": hitl_decision,
        "live_page_state": live_state,
        "live_state_verified": live_state_verified,
        "pass_criteria_met": (
            report.dom_compression_ratio_pct > 80.0
            and report.aria_snapshot_chars > 0
            and healing_or_replay_ok
            and hitl_gates_triggered == 1
            and live_state_verified
        ),
    }

    print("\n=== [3] Step 2 遥测汇总 ===")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return summary


def build_arg_parser() -> argparse.ArgumentParser:
    """构建 BrowserGuard-Agent 命令行参数解析器。"""
    parser = argparse.ArgumentParser(
        description="BrowserGuard-Agent CLI：Playwright 浏览器引擎、Visual/DOM 定位、SQLite 自愈缓存与 LangGraph 状态机"
    )
    parser.add_argument("--verify-step4", action="store_true", help="运行 Step 4 LangGraph interrupt() 断点恢复与状态回滚闭环")
    parser.add_argument("--verify-step3", action="store_true", help="运行 Step 3 三阶段闭环验证（冷启动 -> 0 Token 回放 -> 破坏自愈）")
    parser.add_argument("--setup-demo", action="store_true", help="重置 Step 2 的 v1 基准缓存，触发失效自愈演练")
    parser.add_argument("--headed", action="store_true", help="以可视化有头模式打开真实 Chromium 窗口（默认无头模式）")
    parser.add_argument("--som-overlay", action="store_true", help="在页面上绘制 Set-of-Mark [1]..[N] 红框标注（--headed 模式默认自动开启）")
    parser.add_argument("--slow-mo", type=int, default=0, help="Playwright 每步操作慢动作延迟毫秒数（可视化演示建议 400~800）")
    parser.add_argument("--url", type=str, default=None, help="自定义目标页面 URL（默认自动启动本地 Staging 测试站点）")
    parser.add_argument("--cache-path", type=Path, default=DEFAULT_STEP2_CACHE_PATH, help="Step 2 选择器缓存 JSON 路径")
    parser.add_argument("--db-path", type=Path, default=DEFAULT_STEP3_DB_PATH, help="SQLite 持久化自愈缓存数据库路径")
    parser.add_argument("--checkpoint-db", type=Path, default=DEFAULT_STEP4_CHECKPOINT_DB, help="Step 4 LangGraph SqliteSaver 检查点数据库路径")
    parser.add_argument("--mock", action="store_true", help="使用离线确定性语义匹配，不请求大模型 API")
    parser.add_argument(
        "--provider",
        choices=("auto", "deepseek", "ollama"),
        default="auto",
        help="选择器自愈使用的模型提供方（默认 auto：含 ':' 走 ollama，否则走 deepseek）",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=DEFAULT_MODEL,
        help=f"DeepSeek 或 Ollama 模型名称（默认: {DEFAULT_MODEL}）",
    )
    parser.add_argument("--api-key", type=str, default=None, help="DeepSeek API 密钥（优先级高于 .env 与环境变量）")
    parser.add_argument(
        "--hitl-mode",
        choices=("auto-approve", "reject", "prompt"),
        default="auto-approve",
        help="HITL 安全门控决策模式（默认: auto-approve）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 主入口。"""
    args = build_arg_parser().parse_args(argv)
    use_som = bool(args.som_overlay or args.headed)
    try:
        if args.verify_step4:
            summary = run_step4_langgraph_demo(
                url=args.url,
                checkpoint_db_path=args.checkpoint_db,
                headless=not args.headed,
                slow_mo_ms=args.slow_mo,
                som_overlay=use_som,
                mock=bool(args.mock),
                model=args.model,
                provider=args.provider,
                api_key=args.api_key,
                hitl_mode=args.hitl_mode,
            )
        elif args.verify_step3:
            summary = run_step3_verification(
                url=args.url,
                db_path=args.db_path,
                json_mirror_path=DEFAULT_STEP3_JSON_MIRROR,
                headless=not args.headed,
                slow_mo_ms=args.slow_mo,
                som_overlay=use_som,
                mock=bool(args.mock),
                model=args.model,
                provider=args.provider,
                api_key=args.api_key,
                hitl_mode=args.hitl_mode,
            )
        else:
            summary = run_step2_workflow(
                url=args.url,
                cache_path=args.cache_path,
                setup_demo=args.setup_demo,
                headless=not args.headed,
                slow_mo_ms=args.slow_mo,
                som_overlay=use_som,
                mock=bool(args.mock),
                model=args.model,
                provider=args.provider,
                api_key=args.api_key,
                hitl_mode=args.hitl_mode,
            )
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0 if summary["pass_criteria_met"] else 1


if __name__ == "__main__":
    _code = main()
    if _code != 0:
        raise SystemExit(_code)
