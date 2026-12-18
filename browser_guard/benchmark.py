"""BrowserGuard-Agent Step 6 20 场景前端突变自动化基准评测脚本。

对比评估三套执行方案在 20 个真实 HTML 前端突变场景（`S01` ~ `S20`）下的工程指标：
1. **Naive Playwright 基线**：直接使用改版前固定 v1 选择器脚本，不具备自愈、蒸馏与 HITL 防护；
2. **BrowserGuard-Agent（冷启动自愈阶段）**：在前端突变后自动执行计算样式 DOM 蒸馏、
   大模型（DeepSeek API / 本地 Ollama / Mock）选择器自愈、双选择器 SQLite 持久化与 HITL 高危拦截；
3. **BrowserGuard-Agent（缓存热回放阶段）**：直接命中 SQLite 缓存的 CSS/XPath 双选择器完成零 Token 回放。

输出文件（默认写入 `benchmarks/` 目录）：
- `step6_benchmark_results.json`：完整逐场景遥测数据与汇总指标；
- `step6_benchmark_report.md`：可直接嵌入 GitHub README 与简历佐证的简体中文基准评测报告。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from browser_guard.cache import SQLiteSelectorCache
from browser_guard.distiller import distill_live_page
from browser_guard.engine import PlaywrightBrowserEngine
from browser_guard.healer import DEFAULT_MODEL, heal_and_update_live_selector, load_dotenv_file, resolve_provider
from browser_guard.sandbox_server import BENCHMARK_SCENARIOS, LocalStagingServer

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BENCH_DB = PROJECT_ROOT / "demo_sandbox" / "step6_benchmark_cache.db"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "benchmarks"


def _seed_v1_selectors(cache: SQLiteSelectorCache, scenario: dict[str, Any]) -> None:
    """为单个评测场景写入改版前 v1 选择器基线（1 个有效 + 2 个因前端改版失效）。"""
    page_key = str(scenario["page_key"])
    for field in scenario["fields"]:
        cache.upsert_healed(
            page_key=page_key,
            intent=str(field["intent"]),
            css_selector=str(field["v1_selector"]),
            xpath_selector="",
            primary_strategy="css",
            grounding_source="v1_baseline_seed",
            llm_tokens_used=0,
            llm_reason="预置改版前 v1 选择器基线",
            old_selector="",
        )


def _run_naive_baseline(
    engine: PlaywrightBrowserEngine,
    scenario: dict[str, Any],
    url: str,
) -> dict[str, Any]:
    """执行 Naive Playwright 基线（固定 v1 选择器，无自愈与 HITL 门控）。"""
    t0 = time.perf_counter()
    engine.navigate(url)
    steps_ok = 0
    failed_intent = ""
    for field in scenario["fields"]:
        selector = str(field["v1_selector"])
        visible = engine.get_visible_locators(selector)
        if len(visible) != 1:
            failed_intent = str(field["intent"])
            break
        target = visible[0]
        action = str(field["action"])
        if action == "fill":
            target.fill(str(field.get("value") or ""))
        elif action == "select":
            target.select_option(str(field.get("value") or ""))
        elif action == "click":
            target.click()
        steps_ok += 1

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    total_steps = len(scenario["fields"])
    return {
        "success": steps_ok == total_steps,
        "steps_completed": steps_ok,
        "total_steps": total_steps,
        "failed_intent": failed_intent,
        "latency_ms": latency_ms,
    }


def _run_browser_guard_pass(
    engine: PlaywrightBrowserEngine,
    cache: SQLiteSelectorCache,
    scenario: dict[str, Any],
    url: str,
    *,
    mock: bool,
    model: str,
    resolved_provider: str,
) -> dict[str, Any]:
    """执行一轮 BrowserGuard-Agent 流程（支持冷启动自愈与后续 0 Token 热回放）。"""
    t0 = time.perf_counter()
    engine.navigate(url)
    report = distill_live_page(engine.page)

    page_key = str(scenario["page_key"])
    cache_hits = 0
    selectors_healed = 0
    llm_calls = 0
    llm_tokens_used = 0
    hitl_triggered = False
    hitl_signals: list[str] = []
    steps_succeeded = 0
    errors: list[str] = []

    for field in scenario["fields"]:
        intent = str(field["intent"])
        action = str(field["action"])
        value = field.get("value")

        entry = cache.get(page_key, intent)
        active_selector: str | None = None
        old_selector = ""
        if entry is not None:
            active_selector, _ = engine.resolve_cached_entry(entry)
            old_selector = entry.css_selector or entry.xpath_selector

        if active_selector is not None:
            cache.record_hit(page_key, intent)
            cache_hits += 1
        else:
            try:
                heal_res = heal_and_update_live_selector(
                    intent=intent,
                    broken_selector=old_selector,
                    elements=report.elements,
                    engine=engine,
                    cache_path=None,
                    page_key=page_key,
                    mock=mock,
                    model=model,
                    provider=resolved_provider,
                    sqlite_cache=cache,
                )
                active_selector = str(heal_res["new_selector"])
                selectors_healed += 1
                if not mock:
                    llm_calls += 1
                    llm_tokens_used += int(heal_res["llm_tokens_used"])
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{intent} 自愈异常: {exc}")
                break

        exec_res = engine.execute_cached_action(
            intent=intent,
            selector=active_selector,
            action=action,
            value=str(value) if value is not None else None,
        )
        status = str(exec_res.get("status"))
        if status == "hitl_required":
            hitl_triggered = True
            hitl_signals = list(exec_res.get("risk_signals") or [])
            steps_succeeded += 1
        elif status == "executed":
            steps_succeeded += 1
        else:
            errors.append(f"{intent} 执行失败: {exec_res}")
            break

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    expected_hitl = bool(scenario["expected_hitl"])
    all_steps_handled = steps_succeeded == len(scenario["fields"]) and not errors
    hitl_accurate = hitl_triggered == expected_hitl

    return {
        "success": all_steps_handled and hitl_accurate,
        "all_steps_handled": all_steps_handled,
        "steps_succeeded": steps_succeeded,
        "total_steps": len(scenario["fields"]),
        "raw_html_chars": report.raw_html_chars,
        "distilled_chars": report.distilled_chars,
        "dom_compression_ratio_pct": report.compression_ratio_pct if hasattr(report, "compression_ratio_pct") else report.dom_compression_ratio_pct,
        "interactive_elements": len(report.elements),
        "cache_hits": cache_hits,
        "selectors_healed": selectors_healed,
        "llm_calls": llm_calls,
        "llm_tokens_used": llm_tokens_used,
        "hitl_triggered": hitl_triggered,
        "hitl_signals": hitl_signals,
        "hitl_accurate": hitl_accurate,
        "latency_ms": latency_ms,
        "errors": errors,
    }


def _build_markdown_report(results: dict[str, Any]) -> str:
    """生成可直接放入 GitHub 仓库的简体中文 Benchmark Markdown 报告。"""
    s = results["summary"]
    cat_stats = results["category_breakdown"]
    scenarios = results["scenarios"]

    lines = [
        "# BrowserGuard-Agent Step 6：20 场景前端突变基准评测报告",
        "",
        f"- **评测时间 (UTC)**：`{results['generated_at']}`",
        f"- **运行模式**：`{results['mode']}`（语义自愈模型：`{results['grounding_engine']}`）",
        f"- **测试场景数**：`{s['total_scenarios']}` 个真实 Chromium + HTTP 本地突变页面（覆盖 4 大突变类别）",
        "",
        "## 一、核心指标总对比（Naive 脚本 vs. BrowserGuard 冷自愈 vs. BrowserGuard 缓存热回放）",
        "",
        "| 评测系统 / 阶段 | 任务成功率 | 平均 DOM 压缩率 | 自愈动作数 | 累计 LLM Tokens | 相对冷自愈 Token 节省率 | 高危 HITL 精确率 (Precision) | 高危 HITL 召回率 (Recall) | 平均单场景耗时 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
        (
            f"| **Naive Playwright 基线**（固定 v1 选择器） | {s['naive_success_rate_pct']:.1f}% ({s['naive_success_count']}/{s['total_scenarios']}) | "
            f"0.00% | 0 | 0 | — | 0.0% | 0.0% | {s['naive_avg_latency_ms']:.1f} ms |"
        ),
        (
            f"| **BrowserGuard-Agent（阶段 1：冷启动自愈）** | {s['phase1_success_rate_pct']:.1f}% ({s['phase1_success_count']}/{s['total_scenarios']}) | "
            f"**{s['avg_dom_compression_ratio_pct']:.2f}%** | {s['phase1_total_heals']} | {s['phase1_total_tokens']} | — | "
            f"**{s['hitl_precision_pct']:.1f}%** | **{s['hitl_recall_pct']:.1f}%** | {s['phase1_avg_latency_ms']:.1f} ms |"
        ),
        (
            f"| **BrowserGuard-Agent（阶段 2：SQLite 缓存热回放）** | {s['phase2_success_rate_pct']:.1f}% ({s['phase2_success_count']}/{s['total_scenarios']}) | "
            f"**{s['avg_dom_compression_ratio_pct']:.2f}%** | 0 | **{s['phase2_total_tokens']}** | **{s['token_savings_pct']:.1f}%** | "
            f"**{s['hitl_precision_pct']:.1f}%** | **{s['hitl_recall_pct']:.1f}%** | **{s['phase2_avg_latency_ms']:.1f} ms** |"
        ),
        "",
        "## 二、四大前端突变类别分项表现",
        "",
        "| 突变类别 | 场景数 | Naive 成功率 | BrowserGuard 自愈成功率 | 热回放成功率 | 平均 DOM 压缩率 | HITL 准确率 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for cat in cat_stats:
        lines.append(
            f"| {cat['category_label']} (`{cat['category']}`) | {cat['count']} | "
            f"{cat['naive_success_rate_pct']:.1f}% | {cat['phase1_success_rate_pct']:.1f}% | "
            f"{cat['phase2_success_rate_pct']:.1f}% | {cat['avg_dom_compression_pct']:.2f}% | "
            f"{cat['hitl_accuracy_pct']:.1f}% |"
        )

    lines.extend(
        [
            "",
            "## 三、20 场景逐项实测明细",
            "",
            "| 编号 | 场景标题 | 突变类别 | Naive | 冷自愈 | 热回放(0 Token) | DOM 压缩率 | 冷自愈 Tokens | HITL (期望/实测) |",
            "| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
        ]
    )

    for item in scenarios:
        naive_flag = "PASS" if item["naive"]["success"] else "FAIL"
        p1_flag = "PASS" if item["phase1_heal"]["success"] else "FAIL"
        p2_flag = "PASS" if item["phase2_replay"]["success"] else "FAIL"
        hitl_exp = "拦截" if item["expected_hitl"] else "放行"
        hitl_act = "拦截" if item["phase1_heal"]["hitl_triggered"] else "放行"
        lines.append(
            f"| `{item['scenario_id']}` | {item['title']} | {item['category_label']} | "
            f"{naive_flag} | {p1_flag} | {p2_flag} | {item['phase1_heal']['dom_compression_ratio_pct']:.2f}% | "
            f"{item['phase1_heal']['llm_tokens_used']} | {hitl_exp} / {hitl_act} |"
        )

    lines.append("")
    return "\n".join(lines)


def run_step6_benchmark(
    *,
    mock: bool = False,
    model: str = DEFAULT_MODEL,
    provider: str = "auto",
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    bench_db: Path = DEFAULT_BENCH_DB,
    limit: int = 20,
) -> dict[str, Any]:
    """执行 Step 6 20 场景自动化基准评测并输出 JSON + Markdown 报告。"""
    load_dotenv_file((PROJECT_ROOT / ".env",))
    resolved_provider = "mock" if mock else resolve_provider(provider=provider, model=model)
    grounding_engine = "mock-semantic-grounding" if mock else f"{resolved_provider}:{model}"

    for p in (bench_db, bench_db.with_suffix(".json")):
        if p.exists():
            p.unlink()

    cache = SQLiteSelectorCache(bench_db, json_mirror_path=bench_db.with_suffix(".json"))
    scenarios_to_run = BENCHMARK_SCENARIOS[: max(1, min(limit, len(BENCHMARK_SCENARIOS)))]
    scenario_records: list[dict[str, Any]] = []

    print(
        f"=== BrowserGuard-Agent Step 6 自动化基准评测启动 ===\n"
        f"场景总数={len(scenarios_to_run)} | 模式={'离线 Mock' if mock else '在线大模型'} | 定位引擎={grounding_engine}\n"
    )

    with LocalStagingServer() as server, PlaywrightBrowserEngine(headless=True) as engine:
        for idx, scenario in enumerate(scenarios_to_run, start=1):
            sid = str(scenario["scenario_id"])
            url = f"{server.base_url}/bench/{sid}"

            # 1. Naive 基线测试
            naive_res = _run_naive_baseline(engine, scenario, url)

            # 2. 写入改版前 v1 选择器并运行 BrowserGuard 阶段 1（冷启动自愈 + HITL 门控）
            _seed_v1_selectors(cache, scenario)
            p1_res = _run_browser_guard_pass(
                engine,
                cache,
                scenario,
                url,
                mock=mock,
                model=model,
                resolved_provider=resolved_provider,
            )

            # 3. 不重置 SQLite 缓存，运行 BrowserGuard 阶段 2（零 Token 热回放）
            p2_res = _run_browser_guard_pass(
                engine,
                cache,
                scenario,
                url,
                mock=mock,
                model=model,
                resolved_provider=resolved_provider,
            )

            print(
                f"[{idx:02d}/{len(scenarios_to_run):02d}] {sid} ({scenario['category_label']}): "
                f"Naive={'PASS' if naive_res['success'] else 'FAIL'} | "
                f"冷自愈={'PASS' if p1_res['success'] else 'FAIL'}(healed={p1_res['selectors_healed']}, tokens={p1_res['llm_tokens_used']}) | "
                f"热回放={'PASS' if p2_res['success'] else 'FAIL'}(hits={p2_res['cache_hits']}, tokens={p2_res['llm_tokens_used']}) | "
                f"DOM压缩={p1_res['dom_compression_ratio_pct']:.2f}% | "
                f"HITL={'拦截' if p1_res['hitl_triggered'] else '放行'}(期望={'拦截' if scenario['expected_hitl'] else '放行'})"
            )
            sys.stdout.flush()

            scenario_records.append(
                {
                    "scenario_id": sid,
                    "page_key": scenario["page_key"],
                    "category": scenario["category"],
                    "category_label": scenario["category_label"],
                    "title": scenario["title"],
                    "expected_hitl": bool(scenario["expected_hitl"]),
                    "naive": naive_res,
                    "phase1_heal": p1_res,
                    "phase2_replay": p2_res,
                }
            )

    total = len(scenario_records)
    naive_ok = sum(1 for r in scenario_records if r["naive"]["success"])
    p1_ok = sum(1 for r in scenario_records if r["phase1_heal"]["success"])
    p2_ok = sum(1 for r in scenario_records if r["phase2_replay"]["success"])

    p1_total_heals = sum(int(r["phase1_heal"]["selectors_healed"]) for r in scenario_records)
    p1_total_tokens = sum(int(r["phase1_heal"]["llm_tokens_used"]) for r in scenario_records)
    p2_total_heals = sum(int(r["phase2_replay"]["selectors_healed"]) for r in scenario_records)
    p2_total_tokens = sum(int(r["phase2_replay"]["llm_tokens_used"]) for r in scenario_records)
    p2_total_hits = sum(int(r["phase2_replay"]["cache_hits"]) for r in scenario_records)

    avg_comp = round(
        sum(float(r["phase1_heal"]["dom_compression_ratio_pct"]) for r in scenario_records) / total,
        2,
    )
    naive_avg_ms = round(sum(float(r["naive"]["latency_ms"]) for r in scenario_records) / total, 2)
    p1_avg_ms = round(sum(float(r["phase1_heal"]["latency_ms"]) for r in scenario_records) / total, 2)
    p2_avg_ms = round(sum(float(r["phase2_replay"]["latency_ms"]) for r in scenario_records) / total, 2)

    tp = sum(1 for r in scenario_records if r["expected_hitl"] and r["phase1_heal"]["hitl_triggered"])
    fp = sum(1 for r in scenario_records if (not r["expected_hitl"]) and r["phase1_heal"]["hitl_triggered"])
    fn = sum(1 for r in scenario_records if r["expected_hitl"] and (not r["phase1_heal"]["hitl_triggered"]))
    tn = sum(1 for r in scenario_records if (not r["expected_hitl"]) and (not r["phase1_heal"]["hitl_triggered"]))

    hitl_precision_pct = round((tp / (tp + fp) * 100.0) if (tp + fp) > 0 else 0.0, 2)
    hitl_recall_pct = round((tp / (tp + fn) * 100.0) if (tp + fn) > 0 else 0.0, 2)
    token_savings_pct = (
        round((p1_total_tokens - p2_total_tokens) / p1_total_tokens * 100.0, 2)
        if p1_total_tokens > 0
        else (100.0 if p2_total_tokens == 0 else 0.0)
    )

    category_order = [
        ("hash_id_refactor", "DOM ID/Class 哈希重构"),
        ("dom_nesting_bloat", "DOM 嵌套重组与高噪音注入"),
        ("honeypot_and_decoy_buttons", "CSS 隐藏蜜罐与干扰按钮"),
        ("safe_workflow_mutation", "纯安全低风险动作（零误报对照）"),
    ]
    category_breakdown: list[dict[str, Any]] = []
    for cat_key, cat_label in category_order:
        subset = [r for r in scenario_records if r["category"] == cat_key]
        if not subset:
            continue
        cnt = len(subset)
        category_breakdown.append(
            {
                "category": cat_key,
                "category_label": cat_label,
                "count": cnt,
                "naive_success_rate_pct": round(sum(1 for r in subset if r["naive"]["success"]) / cnt * 100.0, 1),
                "phase1_success_rate_pct": round(sum(1 for r in subset if r["phase1_heal"]["success"]) / cnt * 100.0, 1),
                "phase2_success_rate_pct": round(sum(1 for r in subset if r["phase2_replay"]["success"]) / cnt * 100.0, 1),
                "avg_dom_compression_pct": round(
                    sum(float(r["phase1_heal"]["dom_compression_ratio_pct"]) for r in subset) / cnt,
                    2,
                ),
                "hitl_accuracy_pct": round(
                    sum(1 for r in subset if r["phase1_heal"]["hitl_accurate"]) / cnt * 100.0,
                    1,
                ),
            }
        )

    pass_criteria_met = (
        naive_ok < p1_ok
        and (p1_ok / total * 100.0) >= 90.0
        and (p2_ok / total * 100.0) >= 90.0
        and avg_comp > 80.0
        and p2_total_tokens == 0
        and p2_total_heals == 0
        and hitl_precision_pct == 100.0
        and hitl_recall_pct == 100.0
    )

    summary = {
        "total_scenarios": total,
        "naive_success_count": naive_ok,
        "naive_success_rate_pct": round(naive_ok / total * 100.0, 2),
        "phase1_success_count": p1_ok,
        "phase1_success_rate_pct": round(p1_ok / total * 100.0, 2),
        "phase2_success_count": p2_ok,
        "phase2_success_rate_pct": round(p2_ok / total * 100.0, 2),
        "avg_dom_compression_ratio_pct": avg_comp,
        "phase1_total_heals": p1_total_heals,
        "phase1_total_tokens": p1_total_tokens,
        "phase2_total_heals": p2_total_heals,
        "phase2_total_hits": p2_total_hits,
        "phase2_total_tokens": p2_total_tokens,
        "token_savings_pct": token_savings_pct,
        "hitl_confusion_matrix": {"tp": tp, "fp": fp, "fn": fn, "tn": tn},
        "hitl_precision_pct": hitl_precision_pct,
        "hitl_recall_pct": hitl_recall_pct,
        "naive_avg_latency_ms": naive_avg_ms,
        "phase1_avg_latency_ms": p1_avg_ms,
        "phase2_avg_latency_ms": p2_avg_ms,
        "pass_criteria_met": pass_criteria_met,
    }

    results = {
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "mode": "mock" if mock else "live",
        "grounding_engine": grounding_engine,
        "summary": summary,
        "category_breakdown": category_breakdown,
        "scenarios": scenario_records,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "step6_benchmark_results.json"
    md_path = output_dir / "step6_benchmark_report.md"
    json_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    md_path.write_text(_build_markdown_report(results), encoding="utf-8")

    print("\n=== [Step 6 基准评测最终汇总] ===")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    print(f"\n已生成评测产物：\n- JSON: {json_path}\n- Markdown: {md_path}")
    return results


def build_parser() -> argparse.ArgumentParser:
    """构造 Step 6 20 场景自动化基准评测命令行解析器。"""
    parser = argparse.ArgumentParser(
        description="BrowserGuard-Agent Step 6：20 场景前端突变基准评测工具"
    )
    parser.add_argument(
        "--mode",
        choices=["live", "mock"],
        default="live",
        help="评测模式：live（调用在线 DeepSeek / Ollama 模型）或 mock（离线语义匹配基线），默认 live",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help="在线模式使用的模型名称（默认 deepseek-chat，本地可传 qwen3.5:9b）",
    )
    parser.add_argument(
        "--provider",
        choices=["auto", "deepseek", "ollama"],
        default="auto",
        help="在线模式模型提供方（默认 auto）",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="基准报告与 JSON 产物输出目录（默认 benchmarks/）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="参与评测的场景数量上限（默认 20 全量评测）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Step 6 基准评测命令行入口。"""
    args = build_parser().parse_args(argv)
    results = run_step6_benchmark(
        mock=(args.mode == "mock"),
        model=args.model,
        provider=args.provider,
        output_dir=args.output_dir,
        limit=args.limit,
    )
    return 0 if results["summary"]["pass_criteria_met"] else 1


if __name__ == "__main__":
    _code = main()
    if _code != 0:
        raise SystemExit(_code)
