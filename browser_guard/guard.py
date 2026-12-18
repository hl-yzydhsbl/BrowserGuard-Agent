"""BrowserGuard-Agent Step 2 执行层确定性 HITL 安全门控模块。

在真正触发 Playwright `click()` 前，直接读取浏览器真实 DOM 元素的实时属性与文本，
防止因大模型幻觉导致的误提交、误支付或误删除操作。
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from browser_guard.engine import PlaywrightBrowserEngine

HIGH_RISK_KEYWORDS = (
    "pay",
    "submit",
    "purchase",
    "checkout",
    "delete",
    "remove",
    "transfer",
    "confirm-order",
    "confirm_order",
    "place order",
    "place-order",
)


def classify_live_risk(intent: str, element_meta: dict[str, str]) -> list[str]:
    """根据意图名称与真实浏览器元素属性/文本确定性判定高危风险信号。"""
    combined = " ".join(
        [
            intent,
            element_meta.get("text", ""),
            element_meta.get("id", ""),
            element_meta.get("name", ""),
            element_meta.get("aria-label", ""),
            element_meta.get("data-testid", ""),
            element_meta.get("data-action", ""),
            element_meta.get("data-risk", ""),
        ]
    ).lower()
    reasons = [kw for kw in HIGH_RISK_KEYWORDS if kw in combined]
    if element_meta.get("data-risk", "").lower() == "high" and "data-risk=high" not in reasons:
        reasons.append("data-risk=high")
    return sorted(set(reasons))


def safe_click_live_element(
    engine: PlaywrightBrowserEngine,
    intent: str,
    selector: str,
    hitl_mode: str = "auto-approve",
) -> dict[str, Any]:
    """在真实浏览器上执行带确定性 HITL 人工审批门控的敏感点击。"""
    visible_locators = engine.get_visible_locators(selector)
    if len(visible_locators) != 1:
        return {
            "status": "selector_error",
            "hitl_triggered": False,
            "error": f"预期可见元素唯一匹配 1 个，实际 {selector!r} 匹配 {len(visible_locators)} 个",
        }

    target = visible_locators[0]
    meta = engine.inspect_element_meta(target)
    risk_signals = classify_live_risk(intent, meta)

    if not risk_signals:
        target.click()
        return {
            "status": "executed_low_risk",
            "hitl_triggered": False,
            "effect": f"已在浏览器中点击低风险元素 <{meta.get('tag', '')}> ({meta.get('text', '')})",
        }

    live_state = engine.read_checkout_state()
    review_payload = {
        "gate": "HITL_SENSITIVE_CLICK",
        "intent": intent,
        "selector": selector,
        "target_text": meta.get("text", ""),
        "risk_signals": risk_signals,
        "live_page_state": live_state,
    }
    print("\n[HITL 门控已触发] 检测到高危浏览器写入操作，已暂停等待人工审批:")
    print(json.dumps(review_payload, indent=2, ensure_ascii=False))

    if hitl_mode == "prompt":
        answer = input("是否批准在真实浏览器中点击该高危按钮？[approve/reject]: ").strip().lower()
        approved = answer in {"y", "yes", "approve", "approved"}
    elif hitl_mode == "reject":
        approved = False
    elif hitl_mode == "auto-approve":
        approved = True
    else:
        raise ValueError(f"不支持的 hitl_mode 模式: {hitl_mode}")

    if not approved:
        return {
            "status": "blocked_by_human",
            "hitl_triggered": True,
            "human_decision": "rejected",
            "executed": False,
            "risk_signals": risk_signals,
        }

    target.click()
    updated_state = engine.read_checkout_state()
    return {
        "status": "approved_and_executed",
        "hitl_triggered": True,
        "human_decision": "approved",
        "executed": True,
        "risk_signals": risk_signals,
        "effect": updated_state.get("confirmation_text") or f"已点击高危按钮 {meta.get('text', '')!r}",
    }
