"""BrowserGuard-Agent Step 2 真实浏览器选择器自愈与持久化缓存模块。

当缓存中的选择器因前端 UI 改版失效时，仅将蒸馏后的 `[1]..[N]` 元素摘要发送给
大模型（DeepSeek API 或本地 Ollama）做索引级语义定位，再通过 Playwright 唯一性校验
合成最稳定的新 CSS 选择器写回缓存文件。
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any

from browser_guard.models import InteractiveElement

if TYPE_CHECKING:
    from browser_guard.cache import SQLiteSelectorCache
    from browser_guard.engine import PlaywrightBrowserEngine

DEFAULT_PROVIDER = "deepseek"
DEFAULT_MODEL = "deepseek-chat"
DEEPSEEK_BASE_URL = "https://api.deepseek.com"
OLLAMA_CHAT_URL = "http://127.0.0.1:11434/api/chat"


def load_dotenv_file(env_paths: tuple[Path, ...] = (Path(".env"), Path(".env.example"))) -> None:
    """不依赖第三方库，按顺序从本地 `.env`（及 `.env.example` 回退）加载环境变量。"""
    for env_path in env_paths:
        if not env_path.is_file():
            continue
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export ") :].strip()
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
                value = value[1:-1]
            if key:
                os.environ.setdefault(key, value)


def resolve_provider(provider: str | None, model: str) -> str:
    """解析显式指定的模型提供方，或在 `auto` 模式下根据模型名称自动推断。"""
    if provider in {"deepseek", "ollama"}:
        return provider
    return "ollama" if ":" in model else DEFAULT_PROVIDER


def _parse_distilled_id(raw_id: Any) -> int:
    """从整数或带方括号的字符串中解析出蒸馏元素编号。"""
    if isinstance(raw_id, bool):
        raise ValueError(f"无效的布尔值 id: {raw_id!r}")
    if isinstance(raw_id, int):
        return raw_id
    if isinstance(raw_id, str):
        match = re.search(r"\d+", raw_id)
        if match:
            return int(match.group(0))
    raise ValueError(f"无法从 {raw_id!r} 解析蒸馏元素编号")


def _build_grounding_prompt(intent: str, distilled_view: str) -> str:
    """构造多模型通用的 DOM 语义定位提示词。"""
    return (
        "You are a DOM grounding engine.\n"
        "Select the single distilled element index [1]..[N] that best matches the user intent.\n"
        'Return ONLY a JSON object with exact keys: {"id": <int>, "reason": "<short reason>"}.\n\n'
        f"Intent: {intent}\n\n"
        f"Distilled Elements:\n{distilled_view}\n"
    )


def _extract_grounding_choice(raw_content: str, provider_label: str, model: str) -> tuple[int, str]:
    """清理推理标签 `<think>`、解析 JSON 并返回 `(id, reason)`。"""
    cleaned_content = re.sub(r"<think>.*?</think>", "", raw_content, flags=re.DOTALL).strip()
    try:
        parsed = json.loads(cleaned_content)
    except json.JSONDecodeError as exc:
        match = re.search(r"\{.*\}", cleaned_content, flags=re.DOTALL)
        if not match:
            raise RuntimeError(
                f"{provider_label} 模型 {model!r} 返回了非 JSON 定位结果: {cleaned_content!r}"
            ) from exc
        parsed = json.loads(match.group(0))

    if not isinstance(parsed, dict) or "id" not in parsed:
        raise RuntimeError(f"{provider_label} 返回的 JSON 缺少必需字段 'id': {parsed!r}")

    chosen_id = _parse_distilled_id(parsed["id"])
    reason = str(parsed.get("reason", "")).strip()
    return chosen_id, reason


def _ground_with_deepseek(
    intent: str,
    distilled_view: str,
    model: str,
    api_key: str | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    """调用 DeepSeek API，根据自然语言意图在蒸馏元素清单中定位目标编号。"""
    load_dotenv_file()
    resolved_key = (api_key or os.environ.get("DEEPSEEK_API_KEY", "")).strip()
    if not resolved_key or resolved_key == "sk-your-deepseek-api-key":
        raise RuntimeError(
            "未配置 DEEPSEEK_API_KEY。请通过 PowerShell 设置"
            '（`$env:DEEPSEEK_API_KEY="sk-..."`）、写入 `.env` 或传入 `--api-key sk-...`。'
        )

    resolved_base = (base_url or os.environ.get("DEEPSEEK_BASE_URL") or DEEPSEEK_BASE_URL).strip().rstrip("/")
    endpoint = resolved_base if resolved_base.endswith("/chat/completions") else f"{resolved_base}/chat/completions"

    payload = json.dumps(
        {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a precise DOM grounding engine. "
                        'Return ONLY a JSON object with exact keys: {"id": <int>, "reason": "<short reason>"}.'
                    ),
                },
                {"role": "user", "content": _build_grounding_prompt(intent, distilled_view)},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0,
            "stream": False,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {resolved_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"DeepSeek API 返回 HTTP {exc.code}（模型 {model!r}）: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"连接 DeepSeek API 失败（{endpoint}，模型 {model!r}）: {exc}。") from exc

    choices = body.get("choices") or []
    if not choices:
        raise RuntimeError(f"DeepSeek API 返回空 choices（模型 {model!r}）: {body!r}")
    raw_content = choices[0].get("message", {}).get("content", "") or ""
    chosen_id, reason = _extract_grounding_choice(raw_content, "DeepSeek", model)

    usage = body.get("usage") or {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    eval_tokens = int(usage.get("completion_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or (prompt_tokens + eval_tokens))

    return {
        "id": chosen_id,
        "reason": reason,
        "llm_tokens_used": total_tokens,
        "prompt_tokens": prompt_tokens,
        "eval_tokens": eval_tokens,
    }


def _ground_with_ollama(intent: str, distilled_view: str, model: str) -> dict[str, Any]:
    """调用本地 Ollama 服务，根据自然语言意图在蒸馏元素清单中定位目标编号。"""
    payload = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": _build_grounding_prompt(intent, distilled_view)}],
            "stream": False,
            "think": False,
            "format": "json",
            "options": {"temperature": 0},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        OLLAMA_CHAT_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Ollama 返回 HTTP {exc.code}（模型 {model!r}）: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(
            f"连接本地 Ollama 失败（{OLLAMA_CHAT_URL}，模型 {model!r}）: {exc}。"
            "请确认已启动 Ollama（`ollama serve`）且模型已拉取。"
        ) from exc

    raw_content = body.get("message", {}).get("content", "") or ""
    chosen_id, reason = _extract_grounding_choice(raw_content, "Ollama", model)
    prompt_tokens = int(body.get("prompt_eval_count") or 0)
    eval_tokens = int(body.get("eval_count") or 0)

    return {
        "id": chosen_id,
        "reason": reason,
        "llm_tokens_used": prompt_tokens + eval_tokens,
        "prompt_tokens": prompt_tokens,
        "eval_tokens": eval_tokens,
    }


def _score_intent_match(intent: str, element: InteractiveElement) -> int:
    """离线 `--mock` 模式下基于中英文关键词重合度的确定性语义打分器。"""
    intent_lower = intent.lower()
    intent_tokens = {tok for tok in re.findall(r"[a-z0-9]+", intent_lower) if len(tok) > 1}
    if any(k in intent_lower for k in ("email", "邮箱", "邮件")):
        intent_tokens.update({"email", "contact"})
    if any(k in intent_lower for k in ("shipping", "express", "物流", "配送", "快递")):
        intent_tokens.update({"shipping", "speed", "select"})
    if any(k in intent_lower for k in ("promo", "coupon", "voucher", "优惠", "折扣")):
        intent_tokens.update({"voucher", "promo", "coupon", "redeem"})
    if any(k in intent_lower for k in ("apply", "redeem", "应用", "使用", "兑换")):
        intent_tokens.update({"apply", "redeem", "voucher", "promo", "button"})
    if any(k in intent_lower for k in ("pay", "submit", "order", "支付", "付款", "提交", "下单")):
        intent_tokens.update({"pay", "submit", "confirm", "order", "button"})

    node_blob = " ".join(
        [
            element.tag,
            element.role,
            element.accessible_name,
            element.attrs.get("type", ""),
            element.attrs.get("name", ""),
            element.attrs.get("aria-label", ""),
            element.attrs.get("placeholder", ""),
            element.attrs.get("data-testid", ""),
            element.attrs.get("data-action", ""),
        ]
    ).lower()
    node_tokens = set(re.findall(r"[a-z0-9]+", node_blob))

    score = len(intent_tokens & node_tokens) * 10
    if any(k in intent_lower for k in ("click", "apply", "pay", "submit", "点击", "应用", "支付", "提交")) and element.tag == "button":
        score += 15
    if any(k in intent_lower for k in ("fill", "input", "enter", "填写", "输入")) and element.tag in {"input", "textarea"}:
        score += 15
    if any(k in intent_lower for k in ("select", "choose", "选择")) and element.tag == "select":
        score += 15
    return score


def _synthesize_live_selector(element: InteractiveElement, engine: PlaywrightBrowserEngine) -> str:
    """按抗改版稳定性优先级生成候选 CSS 选择器，并在真实 Playwright 页面校验唯一性。"""
    attrs = element.attrs
    candidates: list[str] = []
    if testid := attrs.get("data-testid"):
        candidates.append(f'{element.tag}[data-testid="{testid}"]')
    if action := attrs.get("data-action"):
        candidates.append(f'{element.tag}[data-action="{action}"]')
    if name := attrs.get("name"):
        candidates.append(f'{element.tag}[name="{name}"]')
    if aria := attrs.get("aria-label"):
        candidates.append(f'{element.tag}[aria-label="{aria}"]')
    if elem_id := attrs.get("id"):
        candidates.append(f"#{elem_id}")
    if elem_type := attrs.get("type"):
        candidates.append(f'{element.tag}[type="{elem_type}"]')

    for candidate in candidates:
        if engine.count_visible(candidate) == 1:
            return candidate
    raise RuntimeError(f"无法为真实页面元素 [{element.index}] ({element.tag}) 合成唯一可见选择器")


def _synthesize_xpath_selector(element: InteractiveElement, engine: PlaywrightBrowserEngine) -> str:
    """按稳定性生成并在真实 Playwright 页面校验唯一的 XPath 选择器。"""
    attrs = element.attrs
    candidates: list[str] = []
    if testid := attrs.get("data-testid"):
        candidates.append(f'xpath=//{element.tag}[@data-testid="{testid}"]')
    if action := attrs.get("data-action"):
        candidates.append(f'xpath=//{element.tag}[@data-action="{action}"]')
    if name := attrs.get("name"):
        candidates.append(f'xpath=//{element.tag}[@name="{name}"]')
    if aria := attrs.get("aria-label"):
        candidates.append(f'xpath=//{element.tag}[@aria-label="{aria}"]')
    if elem_id := attrs.get("id"):
        candidates.append(f'xpath=//*[@id="{elem_id}"]')
    if element.xpath:
        raw_xp = element.xpath if element.xpath.startswith("xpath=") else f"xpath={element.xpath}"
        candidates.append(raw_xp)

    for candidate in candidates:
        if engine.count_visible(candidate) == 1:
            return candidate
    return ""


def _synthesize_dual_selectors(
    element: InteractiveElement,
    engine: PlaywrightBrowserEngine,
) -> tuple[str, str, str]:
    """同时合成并验证 CSS 与 XPath 双选择器，返回 `(css, xpath, primary_strategy)`。"""
    css_sel = ""
    try:
        css_sel = _synthesize_live_selector(element, engine)
    except RuntimeError:
        css_sel = ""
    xpath_sel = _synthesize_xpath_selector(element, engine)

    if not css_sel and not xpath_sel:
        raise RuntimeError(f"无法为真实页面元素 [{element.index}] ({element.tag}) 合成唯一 CSS 或 XPath 选择器")
    primary_strategy = "css" if css_sel else "xpath"
    return css_sel, xpath_sel, primary_strategy


def heal_and_update_live_selector(
    intent: str,
    broken_selector: str,
    elements: list[InteractiveElement],
    engine: PlaywrightBrowserEngine,
    cache_path: Path | None = None,
    page_key: str = "checkout_v2",
    mock: bool = False,
    model: str = DEFAULT_MODEL,
    provider: str = DEFAULT_PROVIDER,
    api_key: str | None = None,
    sqlite_cache: SQLiteSelectorCache | None = None,
) -> dict[str, Any]:
    """在真实浏览器页面上对失效选择器执行语义自愈并持久化回写 SQLite / JSON 缓存。"""
    if not elements:
        raise ValueError("无法自愈选择器：当前页面蒸馏出的可交互元素列表为空。")

    llm_tokens_used = 0
    llm_reason = ""
    if mock:
        chosen = max(elements, key=lambda el: _score_intent_match(intent, el))
        grounding_source = "mock-semantic-grounding"
        llm_reason = "离线确定性词频语义匹配"
    else:
        target_model = model or DEFAULT_MODEL
        resolved_provider = resolve_provider(provider, target_model)
        distilled_view = "\n".join(el.summary for el in elements)
        if resolved_provider == "deepseek":
            llm_result = _ground_with_deepseek(
                intent, distilled_view, model=target_model, api_key=api_key
            )
        else:
            llm_result = _ground_with_ollama(intent, distilled_view, model=target_model)

        chosen_id = llm_result["id"]
        chosen = next((el for el in elements if el.index == chosen_id), None)
        if chosen is None:
            valid_ids = [el.index for el in elements]
            raise RuntimeError(
                f"{resolved_provider} 模型 {target_model!r} 返回了越界索引 id={chosen_id}；有效范围={valid_ids}"
            )
        grounding_source = f"{resolved_provider}:{target_model}"
        llm_tokens_used = llm_result["llm_tokens_used"]
        llm_reason = llm_result["reason"]

    # 先通过真实 Playwright 校验唯一性，再同时生成 CSS 与 XPath 双选择器写入缓存
    css_selector, xpath_selector, primary_strategy = _synthesize_dual_selectors(chosen, engine)
    healed_selector = css_selector if primary_strategy == "css" else xpath_selector

    if sqlite_cache is not None:
        sqlite_cache.upsert_healed(
            page_key=page_key,
            intent=intent,
            css_selector=css_selector,
            xpath_selector=xpath_selector,
            primary_strategy=primary_strategy,
            grounding_source=grounding_source,
            llm_tokens_used=llm_tokens_used,
            llm_reason=llm_reason,
            old_selector=broken_selector,
        )

    if cache_path is not None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_data = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
        page_cache = cache_data.setdefault(page_key, {})
        page_cache[intent] = healed_selector
        cache_path.write_text(json.dumps(cache_data, indent=2, ensure_ascii=False), encoding="utf-8")

    return {
        "healed": True,
        "intent": intent,
        "old_selector": broken_selector,
        "new_selector": healed_selector,
        "new_css_selector": css_selector,
        "new_xpath_selector": xpath_selector,
        "primary_strategy": primary_strategy,
        "matched_distilled_id": chosen.index,
        "matched_element": chosen.summary,
        "grounding_source": grounding_source,
        "llm_tokens_used": llm_tokens_used,
        "llm_reason": llm_reason,
        "cache_updated": True,
    }
