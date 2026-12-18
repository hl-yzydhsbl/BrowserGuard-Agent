"""BrowserGuard-Agent Step 4 LangGraph 持久化状态机、原生 `interrupt()` 断点与状态回滚模块。

基于 LangGraph `StateGraph` + `SqliteSaver` 检查点持久化实现：
1. 将浏览器动作执行拆解为可恢复的有向图节点（`prepare_step -> resolve_or_heal -> risk_gate -> hitl_approval -> execute_action / rollback_state -> finalize`）；
2. 在命中高危操作（`pay`/`submit`/`delete`）时调用 LangGraph 原生 `interrupt()` 挂起执行，
   并将完整状态落盘到 SQLite 检查点（绑定 `thread_id`）；
3. 支持跨进程/跨图实例按 `thread_id` 恢复：`approve` 继续完成浏览器点击，
   `reject` 触发浏览器页面状态与图状态机双重回滚。
"""

from __future__ import annotations

import json
import re
from contextlib import nullcontext
from pathlib import Path
from typing import Any, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from browser_guard.cache import SQLiteSelectorCache
from browser_guard.distiller import clear_som_overlay, distill_live_page, draw_som_overlay
from browser_guard.engine import PlaywrightBrowserEngine
from browser_guard.guard import classify_live_risk
from browser_guard.healer import DEFAULT_MODEL, heal_and_update_live_selector, resolve_provider
from browser_guard.models import InteractiveElement
from browser_guard.sandbox_server import LocalStagingServer

DEFAULT_STEP4_CACHE_DB = Path("demo_sandbox/step4_healing_cache.db")
DEFAULT_STEP4_CACHE_JSON = Path("demo_sandbox/step4_selector_cache.json")
DEFAULT_STEP4_CHECKPOINT_DB = Path("demo_sandbox/step4_langgraph_checkpoints.db")


class BrowserGuardState(TypedDict):
    """LangGraph 可序列化状态结构（严禁放入 Playwright 对象以保证 SqliteSaver 落盘安全）。"""

    thread_id: str
    page_key: str
    target_url: str
    plan: list[dict[str, Any]]
    step_idx: int
    current_selector: str
    current_strategy: str
    current_risk_signals: list[str]
    human_decision: str
    human_note: str
    cache_hits: int
    selectors_healed: int
    llm_calls: int
    llm_tokens_used: int
    hitl_gates_triggered: int
    rolled_back: bool
    status: str
    pre_rollback_state: dict[str, Any]
    final_page_state: dict[str, Any]
    history: list[dict[str, Any]]


def _matches_amount(total_text: str, expected_amount: float) -> bool:
    """兼容 `$103.20` 与 `103.20美元` 等格式提取金额校验。"""
    match = re.search(r"\d+(?:\.\d+)?", total_text)
    if not match:
        return False
    return abs(float(match.group(0)) - expected_amount) < 0.01


def build_browser_guard_graph(
    engine: PlaywrightBrowserEngine,
    cache: SQLiteSelectorCache,
    distilled_elements: list[InteractiveElement],
    checkpointer: SqliteSaver,
    mock: bool = False,
    model: str = DEFAULT_MODEL,
    resolved_provider: str = "deepseek",
    api_key: str | None = None,
) -> Any:
    """构建并编译绑定 `SqliteSaver` 检查点的 LangGraph 浏览器状态机。"""
    elements_holder = list(distilled_elements)

    def prepare_step(state: BrowserGuardState) -> dict[str, Any]:
        if state["step_idx"] >= len(state["plan"]):
            return {"status": "completed"}
        return {
            "current_selector": "",
            "current_strategy": "",
            "current_risk_signals": [],
            "human_decision": "",
            "human_note": "",
            "status": "running",
        }

    def _route_after_prepare(state: BrowserGuardState) -> str:
        return "finalize" if state["step_idx"] >= len(state["plan"]) else "resolve_or_heal"

    def resolve_or_heal(state: BrowserGuardState) -> dict[str, Any]:
        step = state["plan"][state["step_idx"]]
        intent = str(step["intent"])
        page_key = state["page_key"]

        entry = cache.get(page_key, intent)
        active_selector: str | None = None
        strategy = "miss"
        old_selector = ""

        if entry is not None:
            active_selector, strategy = engine.resolve_cached_entry(entry)
            old_selector = entry.css_selector or entry.xpath_selector

        if active_selector is not None:
            cache.record_hit(page_key, intent)
            print(f"[CACHE HIT:{strategy.upper()}] 意图={intent!r} 选择器={active_selector!r} (0 LLM tokens)")
            return {
                "current_selector": active_selector,
                "current_strategy": strategy,
                "cache_hits": state["cache_hits"] + 1,
            }

        if not elements_holder:
            elements_holder.extend(distill_live_page(engine.page).elements)

        print(f"[MISS] 意图={intent!r} 缓存选择器={old_selector or '<空>'!r} -> 调用大模型自愈并写库")
        heal_res = heal_and_update_live_selector(
            intent=intent,
            broken_selector=old_selector,
            elements=elements_holder,
            engine=engine,
            cache_path=None,
            page_key=page_key,
            mock=mock,
            model=model,
            provider=resolved_provider,
            api_key=api_key,
            sqlite_cache=cache,
        )
        print(
            f"[HEALED] 意图={intent!r} -> 编号=[{heal_res['matched_distilled_id']}] "
            f"CSS={heal_res['new_css_selector']!r} ({heal_res['grounding_source']}, "
            f"tokens={heal_res['llm_tokens_used']})"
        )
        return {
            "current_selector": heal_res["new_selector"],
            "current_strategy": heal_res["primary_strategy"],
            "selectors_healed": state["selectors_healed"] + 1,
            "llm_calls": state["llm_calls"] + (0 if mock else 1),
            "llm_tokens_used": state["llm_tokens_used"] + int(heal_res["llm_tokens_used"]),
        }

    def risk_gate(state: BrowserGuardState) -> dict[str, Any]:
        step = state["plan"][state["step_idx"]]
        selector = state["current_selector"]
        visible = engine.get_visible_locators(selector)
        if len(visible) != 1:
            raise RuntimeError(f"风险校验失败：选择器 {selector!r} 可见匹配数量为 {len(visible)}，预期为 1")

        if step["action"] != "click":
            return {"current_risk_signals": []}

        meta = engine.inspect_element_meta(visible[0])
        risk_signals = classify_live_risk(str(step["intent"]), meta)
        if risk_signals:
            print(f"[GUARD] 检测到高危点击意图={step['intent']!r} -> 风险信号={risk_signals}，准备进入 interrupt() 断点")
        return {"current_risk_signals": risk_signals}

    def _route_after_risk(state: BrowserGuardState) -> str:
        return "hitl_approval" if state["current_risk_signals"] else "execute_action"

    def hitl_approval(state: BrowserGuardState) -> dict[str, Any]:
        # 注意：LangGraph 恢复断点时会重跑本节点，因此 interrupt() 之前严禁修改浏览器页面状态
        step = state["plan"][state["step_idx"]]
        live_state = engine.read_checkout_state()
        review_payload = {
            "gate": "LANGGRAPH_NATIVE_INTERRUPT",
            "thread_id": state["thread_id"],
            "step_idx": state["step_idx"],
            "intent": step["intent"],
            "selector": state["current_selector"],
            "risk_signals": state["current_risk_signals"],
            "live_page_state": live_state,
        }
        resume_val = interrupt(review_payload)

        if isinstance(resume_val, dict):
            raw_decision = str(resume_val.get("decision", "reject")).strip().lower()
            reason = str(resume_val.get("reason", "")).strip()
        else:
            raw_decision = str(resume_val).strip().lower()
            reason = ""

        normalized = "approve" if raw_decision in {"y", "yes", "approve", "approved"} else "reject"
        print(f"[LangGraph 恢复决策] thread_id={state['thread_id']} decision={normalized!r} reason={reason!r}")
        return {
            "human_decision": normalized,
            "human_note": reason,
            "hitl_gates_triggered": state["hitl_gates_triggered"] + 1,
        }

    def _route_after_hitl(state: BrowserGuardState) -> str:
        return "execute_action" if state["human_decision"] == "approve" else "rollback_state"

    def execute_action(state: BrowserGuardState) -> dict[str, Any]:
        step = state["plan"][state["step_idx"]]
        intent = str(step["intent"])
        action = str(step["action"])
        selector = state["current_selector"]
        is_sensitive_click = action == "click" and bool(state["current_risk_signals"])

        if is_sensitive_click:
            if state["human_decision"] != "approve":
                raise RuntimeError("安全拦截：未获人类 approve 禁止执行高危点击。")
            visible = engine.get_visible_locators(selector)
            if len(visible) != 1:
                raise RuntimeError(f"恢复点击失败：选择器 {selector!r} 匹配数量为 {len(visible)}")
            visible[0].click()
            post_state = engine.read_checkout_state()
            effect = post_state.get("confirmation_text") or f"已批准并点击高危按钮 {selector!r}"
        else:
            exec_res = engine.execute_cached_action(
                intent=intent,
                selector=selector,
                action=action,
                value=step.get("value"),
            )
            if exec_res["status"] != "executed":
                raise RuntimeError(f"动作执行失败: {exec_res}")
            effect = str(exec_res["effect"])

        print(f"[EXECUTED] 步={state['step_idx']} 意图={intent!r} -> {effect}")
        new_history = list(state["history"]) + [
            {
                "step_idx": state["step_idx"],
                "intent": intent,
                "action": action,
                "selector": selector,
                "strategy": state["current_strategy"],
                "human_decision": state["human_decision"] or "not_required",
                "effect": effect,
            }
        ]
        return {
            "history": new_history,
            "step_idx": state["step_idx"] + 1,
        }

    def rollback_state(state: BrowserGuardState) -> dict[str, Any]:
        pre_state = engine.read_checkout_state()
        # 真实浏览器回滚：重新导航回初始页面，清空未提交的表单与优惠券变更
        engine.navigate(state["target_url"])
        post_state = engine.read_checkout_state()
        step = state["plan"][state["step_idx"]]
        print(
            f"[ROLLBACK] 人类拒绝高危操作 {step['intent']!r} -> 已回滚浏览器页面 "
            f"(金额 {pre_state.get('total_text')} -> {post_state.get('total_text')}, "
            f"order_submitted={post_state.get('order_submitted')})"
        )
        new_history = list(state["history"]) + [
            {
                "step_idx": state["step_idx"],
                "intent": step["intent"],
                "action": "rollback",
                "human_decision": "reject",
                "human_note": state["human_note"],
                "pre_rollback_total": pre_state.get("total_text", ""),
                "post_rollback_total": post_state.get("total_text", ""),
            }
        ]
        return {
            "rolled_back": True,
            "status": "rolled_back",
            "pre_rollback_state": pre_state,
            "history": new_history,
        }

    def finalize(state: BrowserGuardState) -> dict[str, Any]:
        final_state = engine.read_checkout_state()
        final_status = "rolled_back" if state["rolled_back"] else "completed"
        return {
            "final_page_state": final_state,
            "status": final_status,
        }

    builder: StateGraph = StateGraph(BrowserGuardState)
    builder.add_node("prepare_step", prepare_step)
    builder.add_node("resolve_or_heal", resolve_or_heal)
    builder.add_node("risk_gate", risk_gate)
    builder.add_node("hitl_approval", hitl_approval)
    builder.add_node("execute_action", execute_action)
    builder.add_node("rollback_state", rollback_state)
    builder.add_node("finalize", finalize)

    builder.add_edge(START, "prepare_step")
    builder.add_conditional_edges(
        "prepare_step",
        _route_after_prepare,
        {"finalize": "finalize", "resolve_or_heal": "resolve_or_heal"},
    )
    builder.add_edge("resolve_or_heal", "risk_gate")
    builder.add_conditional_edges(
        "risk_gate",
        _route_after_risk,
        {"hitl_approval": "hitl_approval", "execute_action": "execute_action"},
    )
    builder.add_conditional_edges(
        "hitl_approval",
        _route_after_hitl,
        {"execute_action": "execute_action", "rollback_state": "rollback_state"},
    )
    builder.add_edge("execute_action", "prepare_step")
    builder.add_edge("rollback_state", "finalize")
    builder.add_edge("finalize", END)

    return builder.compile(checkpointer=checkpointer)


def _make_initial_state(thread_id: str, page_key: str, target_url: str, plan: list[dict[str, Any]]) -> BrowserGuardState:
    return {
        "thread_id": thread_id,
        "page_key": page_key,
        "target_url": target_url,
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
        "status": "pending",
        "pre_rollback_state": {},
        "final_page_state": {},
        "history": [],
    }


def _extract_interrupt_payload(snapshot: Any) -> dict[str, Any] | None:
    tasks = getattr(snapshot, "tasks", ()) or ()
    for task in tasks:
        interrupts = getattr(task, "interrupts", ()) or ()
        if interrupts:
            val = getattr(interrupts[0], "value", None)
            if isinstance(val, dict):
                return val
    return None


def run_step4_langgraph_demo(
    url: str | None = None,
    cache_db_path: Path = DEFAULT_STEP4_CACHE_DB,
    cache_json_path: Path = DEFAULT_STEP4_CACHE_JSON,
    checkpoint_db_path: Path = DEFAULT_STEP4_CHECKPOINT_DB,
    headless: bool = True,
    slow_mo_ms: int = 0,
    som_overlay: bool = False,
    mock: bool = False,
    model: str = DEFAULT_MODEL,
    provider: str = "auto",
    api_key: str | None = None,
    hitl_mode: str = "auto-approve",
) -> dict[str, Any]:
    """运行 Step 4 完整验证：
    - 场景 A：高危操作 `interrupt()` 挂起 -> 关闭旧连接并重开 `SqliteSaver` 按 `thread_id` 恢复 -> 人工批准提交；
    - 场景 B：高危操作 `interrupt()` 挂起 -> 人工拒绝 -> 浏览器页面与图状态双重回滚。
    """
    page_key = "checkout_v2"
    cache = SQLiteSelectorCache(db_path=cache_db_path, json_mirror_path=cache_json_path)
    cache.reset()
    if checkpoint_db_path.exists():
        checkpoint_db_path.unlink()
    checkpoint_db_path.parent.mkdir(parents=True, exist_ok=True)

    plan = [
        {"intent": "填写联系邮箱", "action": "fill", "value": "alex.chen@example.com"},
        {"intent": "选择加急快递配送方式", "action": "select", "value": "express"},
        {"intent": "输入优惠码", "action": "fill", "value": "GUARD20"},
        {"intent": "点击应用优惠码按钮", "action": "click", "value": None},
        {"intent": "支付并提交订单", "action": "click", "value": None},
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
                if not headless:
                    engine.page.wait_for_timeout(500)

            # ================= 场景 A：挂起 -> 跨实例 SqliteSaver 重载 thread_id -> 批准执行 =================
            thread_a = "bg-step4-approve-001"
            config_a = {"configurable": {"thread_id": thread_a}}
            print(f"=== [场景 A：LangGraph interrupt() 挂起与跨实例 thread_id={thread_a} 恢复批准] ===")
            with SqliteSaver.from_conn_string(str(checkpoint_db_path)) as cp_1:
                graph_1 = build_browser_guard_graph(
                    engine=engine,
                    cache=cache,
                    distilled_elements=report.elements,
                    checkpointer=cp_1,
                    mock=mock,
                    model=model,
                    resolved_provider=resolved_provider,
                    api_key=api_key,
                )
                graph_1.invoke(_make_initial_state(thread_a, page_key, target_url, plan), config=config_a)
                snap_1 = graph_1.get_state(config_a)
                suspended_next_a = tuple(snap_1.next)
                interrupt_a = _extract_interrupt_payload(snap_1)
                if interrupt_a is not None:
                    print("\n[LangGraph interrupt() 断点挂起] 状态已持久化至 SqliteSaver:")
                    print(json.dumps(interrupt_a, indent=2, ensure_ascii=False))

            if som_overlay:
                clear_som_overlay(engine.page)

            # 模拟新进程/新实例重启后仅凭 thread_id 从 SQLite 检查点重新加载挂起现场
            with SqliteSaver.from_conn_string(str(checkpoint_db_path)) as cp_2:
                graph_2 = build_browser_guard_graph(
                    engine=engine,
                    cache=cache,
                    distilled_elements=report.elements,
                    checkpointer=cp_2,
                    mock=mock,
                    model=model,
                    resolved_provider=resolved_provider,
                    api_key=api_key,
                )
                reloaded_snap = graph_2.get_state(config_a)
                persisted_thread_reloaded = "hitl_approval" in tuple(reloaded_snap.next)

                if hitl_mode == "prompt":
                    ans = input("\n[场景 A 交互确认] 是否批准执行挂起的高危付款动作？[approve/reject]: ").strip().lower()
                    decision_a = "approve" if ans in {"y", "yes", "approve", "approved"} else "reject"
                    reason_a = "终端交互人工确认"
                elif hitl_mode == "reject":
                    decision_a = "reject"
                    reason_a = "CLI 指定 reject 测试"
                else:
                    decision_a = "approve"
                    reason_a = "人工核验金额 $103.20 与加急配送后批准提交"

                resumed_a = graph_2.invoke(
                    Command(resume={"decision": decision_a, "reason": reason_a}),
                    config=config_a,
                )

            if not headless:
                engine.page.wait_for_timeout(1200)

            # ================= 场景 B：挂起 -> 人工拒绝 -> 真实浏览器与状态双重回滚 =================
            thread_b = "bg-step4-reject-002"
            config_b = {"configurable": {"thread_id": thread_b}}
            print(f"\n=== [场景 B：LangGraph interrupt() 挂起与人工拒绝状态回滚 thread_id={thread_b}] ===")
            engine.navigate(target_url)
            report_b = distill_live_page(engine.page)
            if som_overlay:
                draw_som_overlay(engine.page, report_b.elements)

            with SqliteSaver.from_conn_string(str(checkpoint_db_path)) as cp_3:
                graph_3 = build_browser_guard_graph(
                    engine=engine,
                    cache=cache,
                    distilled_elements=report_b.elements,
                    checkpointer=cp_3,
                    mock=mock,
                    model=model,
                    resolved_provider=resolved_provider,
                    api_key=api_key,
                )
                graph_3.invoke(_make_initial_state(thread_b, page_key, target_url, plan), config=config_b)
                snap_b = graph_3.get_state(config_b)
                suspended_next_b = tuple(snap_b.next)
                interrupt_b = _extract_interrupt_payload(snap_b)
                if interrupt_b is not None:
                    print("\n[LangGraph interrupt() 断点挂起] 状态已持久化至 SqliteSaver:")
                    print(json.dumps(interrupt_b, indent=2, ensure_ascii=False))
                resumed_b = graph_3.invoke(
                    Command(resume={"decision": "reject", "reason": "人工复核取消高危支付，执行状态回滚"}),
                    config=config_b,
                )

            if som_overlay:
                clear_som_overlay(engine.page)
            if not headless:
                engine.page.wait_for_timeout(1200)
            browser_channel = engine.browser_channel

    final_a = resumed_a.get("final_page_state", {})
    pre_b = resumed_b.get("pre_rollback_state", {})
    final_b = resumed_b.get("final_page_state", {})

    if decision_a == "approve":
        scenario_a_ok = (
            "hitl_approval" in suspended_next_a
            and interrupt_a is not None
            and persisted_thread_reloaded
            and resumed_a.get("status") == "completed"
            and final_a.get("order_submitted") is True
            and _matches_amount(str(final_a.get("total_text", "")), 103.20)
        )
    else:
        scenario_a_ok = (
            "hitl_approval" in suspended_next_a
            and persisted_thread_reloaded
            and resumed_a.get("rolled_back") is True
            and final_a.get("order_submitted") is False
        )

    scenario_b_ok = (
        "hitl_approval" in suspended_next_b
        and resumed_b.get("rolled_back") is True
        and resumed_b.get("status") == "rolled_back"
        and pre_b.get("promo_applied") is True
        and _matches_amount(str(pre_b.get("total_text", "")), 103.20)
        and final_b.get("order_submitted") is False
        and final_b.get("customer_email") == ""
        and final_b.get("promo_applied") is False
        and _matches_amount(str(final_b.get("total_text", "")), 129.00)
    )

    summary = {
        "step": "Step 4: LangGraph interrupt() Checkpointer & State Rollback",
        "engine": f"playwright:{browser_channel}",
        "browser_mode": "headless" if headless else "headed",
        "grounding_mode": "mock" if mock else f"{resolved_provider}:{model}",
        "checkpoint_db_path": str(checkpoint_db_path),
        "scenario_a_approve_resume": {
            "thread_id": thread_a,
            "suspended_at_node": suspended_next_a[0] if suspended_next_a else "",
            "persisted_thread_reloaded": persisted_thread_reloaded,
            "resumed_status": resumed_a.get("status"),
            "selectors_healed": resumed_a.get("selectors_healed"),
            "llm_tokens_used": resumed_a.get("llm_tokens_used"),
            "order_submitted": final_a.get("order_submitted"),
            "total_text": final_a.get("total_text"),
            "ok": scenario_a_ok,
        },
        "scenario_b_reject_rollback": {
            "thread_id": thread_b,
            "suspended_at_node": suspended_next_b[0] if suspended_next_b else "",
            "cache_hits": resumed_b.get("cache_hits"),
            "llm_tokens_used": resumed_b.get("llm_tokens_used"),
            "rolled_back": resumed_b.get("rolled_back"),
            "status": resumed_b.get("status"),
            "pre_rollback_total": pre_b.get("total_text"),
            "final_page_state": final_b,
            "ok": scenario_b_ok,
        },
        "pass_criteria_met": scenario_a_ok and scenario_b_ok and checkpoint_db_path.exists(),
    }

    print("\n=== [Step 4 LangGraph 检查点与回滚遥测汇总] ===")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return summary
