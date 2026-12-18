"""BrowserGuard-Agent Step 1：DOM 蒸馏、选择器自愈与 HITL 确定性安全门控核心。

单文件核心验证脚本，演示以下 4 个核心能力：
1. `distill_dom_tree`：剥离脚本、样式、SVG、隐藏节点及布局噪音，输出紧凑的 `[1]..[N]` 可交互元素索引列表。
2. `execute_cached_action`：使用已缓存的 CSS 选择器以零 LLM Token 成本执行操作，并在执行层对敏感点击实施确定性安全拦截。
3. `heal_and_update_selector`：基于蒸馏后的 DOM 元素进行自然语言意图定位（默认调用 DeepSeek API `--model deepseek-chat`，也支持 `--provider ollama` 或 `--mock` 离线语义匹配），校验唯一匹配后更新选择器缓存。
4. `safe_click_sensitive_element`：在触发 `pay`、`submit`、`delete`、`transfer`、`checkout` 等高危操作前执行确定性人机协同（HITL）审批门控。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

DEFAULT_SANDBOX_DIR = Path("demo_sandbox")
DEFAULT_PROVIDER = "deepseek"
DEFAULT_MODEL = "deepseek-chat"
DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEEPSEEK_CHAT_URL = f"{DEEPSEEK_BASE_URL}/chat/completions"
OLLAMA_CHAT_URL = "http://127.0.0.1:11434/api/chat"


def _load_dotenv_file(env_paths: tuple[Path, ...] = (Path(".env"), Path(".env.example"))) -> None:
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


def _resolve_provider(provider: str | None, model: str) -> str:
    """解析显式指定的模型提供方，或在 `auto` 模式下根据模型名称自动推断。"""
    if provider in {"deepseek", "ollama"}:
        return provider
    return "ollama" if ":" in model else DEFAULT_PROVIDER


# HTML 空标签（无闭合标签）与需整棵子树丢弃的噪音标签集合
VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
)
NOISE_TAGS = frozenset({"script", "style", "noscript", "svg", "template", "head", "iframe"})
INTERACTIVE_TAGS = frozenset({"a", "button", "input", "select", "textarea"})
INTERACTIVE_ROLES = frozenset({"button", "link", "textbox", "checkbox", "radio", "combobox", "menuitem", "tab"})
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


@dataclass
class DomNode:
    """从原始 HTML 解析出的轻量级 DOM 节点。"""

    node_id: int
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    text_parts: list[str] = field(default_factory=list)
    children: list[DomNode] = field(default_factory=list)
    parent: DomNode | None = None
    hidden: bool = False

    @property
    def text(self) -> str:
        """返回空白归一化后的节点内部文本。"""
        return re.sub(r"\s+", " ", " ".join(self.text_parts)).strip()

    def is_interactive(self) -> bool:
        """判断当前节点是否为可见且用户可交互的 DOM 元素。"""
        if self.hidden:
            return False
        if self.tag == "input" and self.attrs.get("type", "").lower() == "hidden":
            return False
        if self.tag in INTERACTIVE_TAGS:
            if self.tag == "a" and not self.attrs.get("href"):
                return False
            return True
        role = self.attrs.get("role", "").lower()
        return role in INTERACTIVE_ROLES


@dataclass
class DistilledElement:
    """可交互 DOM 元素的紧凑编号摘要。"""

    index: int
    node: DomNode
    summary: str


@dataclass
class SandboxBrowserState:
    """沙箱浏览器应用状态，由 Agent 的填表与点击动作实时更新。"""

    page_key: str = "checkout_v2"
    filled_fields: dict[str, str] = field(default_factory=dict)
    promo_applied: bool = False
    subtotal_usd: float = 129.00
    discount_usd: float = 0.00
    order_submitted: bool = False
    action_log: list[str] = field(default_factory=list)

    @property
    def final_total_usd(self) -> float:
        """计算优惠抵扣后的最终应付金额。"""
        return round(max(0.0, self.subtotal_usd - self.discount_usd), 2)


class _SimpleDOMBuilder(HTMLParser):
    """构建轻量级 DomNode 树，并自动追踪隐藏子树与噪音子树。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = DomNode(node_id=0, tag="document")
        self._stack: list[DomNode] = [self.root]
        self._noise_depth = 0
        self._next_id = 1
        self.all_nodes: list[DomNode] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        # 跳过 <script>/<style>/<svg> 等非交互噪音标签及其全部子节点
        if tag_lower in NOISE_TAGS:
            if tag_lower not in VOID_TAGS:
                self._noise_depth += 1
            return
        if self._noise_depth > 0:
            return

        attr_map = {k.lower(): (v if v is not None else "") for k, v in attrs}
        parent = self._stack[-1]
        # 继承父节点的隐藏状态，防止保留隐藏容器内的蜜罐陷阱控件
        is_hidden = parent.hidden or _is_node_hidden(attr_map)
        node = DomNode(
            node_id=self._next_id,
            tag=tag_lower,
            attrs=attr_map,
            parent=parent,
            hidden=is_hidden,
        )
        self._next_id += 1
        parent.children.append(node)
        self.all_nodes.append(node)

        if tag_lower not in VOID_TAGS:
            self._stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if tag_lower in NOISE_TAGS:
            if tag_lower not in VOID_TAGS and self._noise_depth > 0:
                self._noise_depth -= 1
            return
        if self._noise_depth > 0:
            return
        # 容错回退栈：遇到未严格闭合的 HTML 标签时回退到最近的同名祖先
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].tag == tag_lower:
                del self._stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        if self._noise_depth > 0:
            return
        cleaned = data.strip()
        if cleaned and self._stack:
            self._stack[-1].text_parts.append(cleaned)


def _is_node_hidden(attrs: dict[str, str]) -> bool:
    """检测 DOM 元素上的常见 CSS 与 ARIA 隐藏标记。"""
    if "hidden" in attrs:
        return True
    if attrs.get("aria-hidden", "").lower() == "true":
        return True
    style = attrs.get("style", "").lower().replace(" ", "")
    return "display:none" in style or "visibility:hidden" in style


def parse_html_dom(raw_html: str) -> list[DomNode]:
    """将原始 HTML 字符串解析为过滤噪音后的 DomNode 扁平列表。"""
    builder = _SimpleDOMBuilder()
    builder.feed(raw_html)
    builder.close()
    return builder.all_nodes


def _format_distilled_line(index: int, node: DomNode) -> str:
    """将单个可交互节点格式化为节省 Token 的紧凑单行摘要。"""
    keep_attrs = ("type", "name", "id", "role", "aria-label", "placeholder", "data-testid", "data-action", "href")
    parts = [f"[{index}] <{node.tag}"]
    for key in keep_attrs:
        val = node.attrs.get(key)
        if val:
            parts.append(f'{key}="{val}"')
    opening = " ".join(parts) + ">"
    label = node.text
    if label:
        return f"{opening}{label}</{node.tag}>"
    return opening


def distill_dom_tree(raw_html: str) -> dict[str, Any]:
    """将高噪音 HTML 蒸馏为带编号的可交互元素列表 `[1]..[N]`。

    朴素浏览器 Agent 直接把整页原始 HTML 喂给大模型，会被 `<script>`、`<style>`、
    `<svg>` 与多层布局容器迅速撑爆上下文窗口。
    """
    dom_nodes = parse_html_dom(raw_html)
    distilled: list[DistilledElement] = []
    lines: list[str] = []

    for node in dom_nodes:
        if not node.is_interactive():
            continue
        idx = len(distilled) + 1
        line = _format_distilled_line(idx, node)
        distilled.append(DistilledElement(index=idx, node=node, summary=line))
        lines.append(line)

    distilled_view = "\n".join(lines)
    raw_chars = len(raw_html)
    distilled_chars = len(distilled_view)
    compression_pct = round((1.0 - distilled_chars / raw_chars) * 100.0, 2) if raw_chars else 0.0

    return {
        "dom_nodes": dom_nodes,
        "distilled_elements": distilled,
        "distilled_view": distilled_view,
        "raw_html_chars": raw_chars,
        "distilled_dom_chars": distilled_chars,
        # 按约 4 字符 ≈ 1 Token 估算压缩前后的上下文开销
        "raw_estimated_tokens": max(1, raw_chars // 4),
        "distilled_estimated_tokens": max(1, distilled_chars // 4),
        "dom_compression_ratio_pct": compression_pct,
        "dom_compression_ratio": f"{compression_pct:.2f}%",
        "interactive_count": len(distilled),
    }


_SIMPLE_SELECTOR_TOKEN_RE = re.compile(
    r"""
    (?P<id>\#[A-Za-z0-9_-]+)
    |(?P<cls>\.[A-Za-z0-9_-]+)
    |(?P<attr>\[
        (?P<attr_name>[A-Za-z0-9_:-]+)
        (?:\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<uq>[^\]]+)))?
    \])
    """,
    re.VERBOSE,
)


def _matches_simple_selector(node: DomNode, simple_selector: str) -> bool:
    """将单个复合 CSS 选择器片段（标签/#id/.class/[attr=val]）与单个 DomNode 匹配。"""
    sel = simple_selector.strip()
    if not sel:
        return False

    tag_match = re.match(r"^[A-Za-z][A-Za-z0-9_-]*", sel)
    pos = 0
    if tag_match:
        expected_tag = tag_match.group(0).lower()
        if node.tag != expected_tag:
            return False
        pos = tag_match.end()

    for m in _SIMPLE_SELECTOR_TOKEN_RE.finditer(sel, pos):
        if m.start() != pos:
            return False
        pos = m.end()
        if m.group("id"):
            if node.attrs.get("id") != m.group("id")[1:]:
                return False
        elif m.group("cls"):
            classes = node.attrs.get("class", "").split()
            if m.group("cls")[1:] not in classes:
                return False
        elif m.group("attr"):
            attr_name = m.group("attr_name").lower()
            if attr_name not in node.attrs:
                return False
            expected_val = m.group("dq")
            if expected_val is None:
                expected_val = m.group("sq")
            if expected_val is None:
                expected_val = m.group("uq")
            if expected_val is not None and node.attrs.get(attr_name) != expected_val.strip():
                return False

    return pos == len(sel)


def _matches_chain(node: DomNode, parts: list[tuple[str, str]]) -> bool:
    """从目标节点自底向上匹配包含子代/后代组合符的链路 `[(combinator, segment), ...]`。"""
    _, last_seg = parts[-1]
    if not _matches_simple_selector(node, last_seg):
        return False
    if len(parts) == 1:
        return True

    comb, _ = parts[-1]
    remaining = parts[:-1]
    if comb == ">":
        return node.parent is not None and _matches_chain(node.parent, remaining)

    ancestor = node.parent
    while ancestor is not None:
        if _matches_chain(ancestor, remaining):
            return True
        ancestor = ancestor.parent
    return False


def resolve_selector(dom_nodes: list[DomNode], selector: str) -> list[DomNode]:
    """在 DOM 中解析 CSS 选择器（支持 tag、#id、.class、[attr=val]、后代 ' ' 与子代 '>' 组合符）。"""
    raw_tokens = re.split(r"\s*(>)\s*|\s+", selector.strip())
    tokens = [tok for tok in raw_tokens if tok]
    if not tokens:
        return []

    parts: list[tuple[str, str]] = []
    pending_comb = " "
    for tok in tokens:
        if tok == ">":
            pending_comb = ">"
        else:
            parts.append((pending_comb if parts else "", tok))
            pending_comb = " "

    return [node for node in dom_nodes if not node.hidden and _matches_chain(node, parts)]


def classify_action_risk(intent: str, node: DomNode) -> list[str]:
    """确定性扫描目标 DOM 属性与可见文本中的高危操作关键词。"""
    haystack_fields = [
        intent,
        node.text,
        node.attrs.get("id", ""),
        node.attrs.get("name", ""),
        node.attrs.get("aria-label", ""),
        node.attrs.get("data-testid", ""),
        node.attrs.get("data-action", ""),
        node.attrs.get("data-risk", ""),
    ]
    combined = " ".join(haystack_fields).lower()
    reasons = [kw for kw in HIGH_RISK_KEYWORDS if kw in combined]
    if node.attrs.get("data-risk", "").lower() == "high" and "data-risk=high" not in reasons:
        reasons.append("data-risk=high")
    return sorted(set(reasons))


def _apply_sandbox_effect(
    intent: str,
    action_type: str,
    target: DomNode,
    state: SandboxBrowserState,
    value: str | None = None,
) -> str:
    """在沙箱结账页中模拟真实的浏览器状态变更。"""
    field_key = target.attrs.get("name") or target.attrs.get("id") or intent
    if action_type == "fill":
        val = value or ""
        state.filled_fields[field_key] = val
        msg = f"已填写 {field_key}={val!r}"
        state.action_log.append(msg)
        return msg

    if action_type == "click":
        action_attr = target.attrs.get("data-action", "")
        testid = target.attrs.get("data-testid", "")
        if action_attr == "redeem-voucher" or "promo" in intent.lower():
            promo_code = state.filled_fields.get("promo_code", "").strip().upper()
            if promo_code == "GUARD20":
                state.promo_applied = True
                state.discount_usd = 25.80
                msg = f"已应用优惠码 {promo_code}；优惠=${state.discount_usd:.2f}，应付总计=${state.final_total_usd:.2f}"
            else:
                msg = "已点击优惠码按钮（未检测到有效优惠码）"
            state.action_log.append(msg)
            return msg

        if testid == "confirm-pay-order" or "submit" in intent.lower() or "pay" in intent.lower():
            state.order_submitted = True
            msg = f"已提交订单，总金额=${state.final_total_usd:.2f}，邮箱={state.filled_fields.get('customer_email', 'unknown')}"
            state.action_log.append(msg)
            return msg

        msg = f"已点击 <{target.tag}> ({target.text or field_key})"
        state.action_log.append(msg)
        return msg

    raise ValueError(f"不支持的动作类型: {action_type}")


def execute_cached_action(
    intent: str,
    selector: str,
    action_type: str,
    dom_nodes: list[DomNode],
    state: SandboxBrowserState,
    value: str | None = None,
) -> dict[str, Any]:
    """基于缓存选择器零 Token 执行浏览器动作。

    若检测到敏感元素点击，将在执行层直接拒绝，防止 Agent 绕过 HITL 安全门控。
    """
    matches = resolve_selector(dom_nodes, selector)
    if not matches:
        return {
            "status": "selector_miss",
            "intent": intent,
            "selector": selector,
            "error": f"当前 DOM 中选择器匹配到 0 个元素: {selector}",
        }
    if len(matches) > 1:
        return {
            "status": "ambiguous_selector",
            "intent": intent,
            "selector": selector,
            "error": f"选择器匹配到 {len(matches)} 个元素，预期应唯一匹配 1 个",
        }

    target = matches[0]
    if action_type == "click":
        risk_signals = classify_action_risk(intent, target)
        if risk_signals:
            return {
                "status": "hitl_required",
                "intent": intent,
                "selector": selector,
                "risk_signals": risk_signals,
                "error": "高危操作禁止直接无防护执行，请改由 safe_click_sensitive_element 门控路由。",
            }

    effect = _apply_sandbox_effect(intent, action_type, target, state, value=value)
    return {
        "status": "executed",
        "intent": intent,
        "selector": selector,
        "target_tag": target.tag,
        "effect": effect,
        "llm_tokens_used": 0,
    }


def _synthesize_stable_selector(node: DomNode, dom_nodes: list[DomNode]) -> str:
    """按抗改版稳定性优先级，为自愈后的 DOM 节点生成唯一 CSS 选择器。"""
    candidates: list[str] = []
    if testid := node.attrs.get("data-testid"):
        candidates.append(f'{node.tag}[data-testid="{testid}"]')
    if action := node.attrs.get("data-action"):
        candidates.append(f'{node.tag}[data-action="{action}"]')
    if name := node.attrs.get("name"):
        candidates.append(f'{node.tag}[name="{name}"]')
    if aria := node.attrs.get("aria-label"):
        candidates.append(f'{node.tag}[aria-label="{aria}"]')
    if node_id := node.attrs.get("id"):
        candidates.append(f"#{node_id}")
    if elem_type := node.attrs.get("type"):
        candidates.append(f'{node.tag}[type="{elem_type}"]')

    for candidate in candidates:
        if len(resolve_selector(dom_nodes, candidate)) == 1:
            return candidate
    raise RuntimeError(f"无法为节点 {node.node_id} ({node.tag}) 合成唯一选择器")


def _score_intent_match(intent: str, element: DistilledElement) -> int:
    """离线 `--mock` 模式下基于关键词重合度的确定性语义打分器。"""
    intent_tokens = {tok for tok in re.findall(r"[a-z0-9]+", intent.lower()) if len(tok) > 1}
    if "promo" in intent_tokens or "coupon" in intent_tokens:
        intent_tokens.update({"voucher", "promo", "coupon", "redeem"})
    if "pay" in intent_tokens or "submit" in intent_tokens:
        intent_tokens.update({"pay", "submit", "confirm", "order"})
    if "email" in intent_tokens:
        intent_tokens.update({"email", "contact"})

    node = element.node
    node_blob = " ".join(
        [
            node.tag,
            node.text,
            node.attrs.get("type", ""),
            node.attrs.get("name", ""),
            node.attrs.get("aria-label", ""),
            node.attrs.get("placeholder", ""),
            node.attrs.get("data-testid", ""),
            node.attrs.get("data-action", ""),
        ]
    ).lower()
    node_tokens = set(re.findall(r"[a-z0-9]+", node_blob))

    score = len(intent_tokens & node_tokens) * 10
    if "click" in intent_tokens and node.tag == "button":
        score += 15
    if "fill" in intent_tokens and node.tag in {"input", "textarea"}:
        score += 15
    return score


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
    """调用 DeepSeek API，根据自然语言意图在蒸馏 DOM 元素中定位目标索引。"""
    _load_dotenv_file()
    resolved_key = (api_key or os.environ.get("DEEPSEEK_API_KEY", "")).strip()
    if not resolved_key or resolved_key == "sk-your-deepseek-api-key":
        raise RuntimeError(
            "未配置 DEEPSEEK_API_KEY。请通过 PowerShell 设置 "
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
        raise RuntimeError(
            f"连接 DeepSeek API 失败（{endpoint}，模型 {model!r}）: {exc}。"
        ) from exc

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
    """调用本地 Ollama 服务，根据自然语言意图在蒸馏 DOM 元素中定位目标索引。"""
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


def heal_and_update_selector(
    intent: str,
    broken_selector: str,
    distilled_elements: list[DistilledElement],
    dom_nodes: list[DomNode],
    cache_path: Path,
    page_key: str,
    mock: bool = False,
    model: str = DEFAULT_MODEL,
    provider: str = DEFAULT_PROVIDER,
    api_key: str | None = None,
) -> dict[str, Any]:
    """针对蒸馏后的 DOM 自愈失效选择器，并在校验唯一性后写回缓存文件。"""
    if not distilled_elements:
        raise ValueError("无法自愈选择器：蒸馏后的交互元素列表为空。")

    llm_tokens_used = 0
    llm_reason = ""
    if mock:
        chosen = max(distilled_elements, key=lambda el: _score_intent_match(intent, el))
        grounding_source = "mock-semantic-grounding"
        llm_reason = "离线确定性词频语义匹配"
    else:
        target_model = model or DEFAULT_MODEL
        resolved_provider = _resolve_provider(provider, target_model)
        distilled_view = "\n".join(el.summary for el in distilled_elements)
        if resolved_provider == "deepseek":
            llm_result = _ground_with_deepseek(
                intent, distilled_view, model=target_model, api_key=api_key
            )
        else:
            llm_result = _ground_with_ollama(intent, distilled_view, model=target_model)

        chosen_id = llm_result["id"]
        chosen = next((el for el in distilled_elements if el.index == chosen_id), None)
        if chosen is None:
            valid_ids = [el.index for el in distilled_elements]
            raise RuntimeError(
                f"{resolved_provider} 模型 {target_model!r} 返回了越界索引 id={chosen_id}；有效范围={valid_ids}"
            )
        grounding_source = f"{resolved_provider}:{target_model}"
        llm_tokens_used = llm_result["llm_tokens_used"]
        llm_reason = llm_result["reason"]

    # 先验证新选择器在当前页面唯一匹配，再持久化写入缓存
    healed_selector = _synthesize_stable_selector(chosen.node, dom_nodes)

    cache_data = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    page_cache = cache_data.setdefault(page_key, {})
    page_cache[intent] = healed_selector
    cache_path.write_text(json.dumps(cache_data, indent=2, ensure_ascii=False), encoding="utf-8")

    return {
        "healed": True,
        "intent": intent,
        "old_selector": broken_selector,
        "new_selector": healed_selector,
        "matched_distilled_id": chosen.index,
        "matched_element": chosen.summary,
        "grounding_source": grounding_source,
        "llm_tokens_used": llm_tokens_used,
        "llm_reason": llm_reason,
        "cache_updated": True,
    }


def safe_click_sensitive_element(
    intent: str,
    selector: str,
    dom_nodes: list[DomNode],
    state: SandboxBrowserState,
    hitl_mode: str = "auto-approve",
) -> dict[str, Any]:
    """在点击高危敏感元素前执行确定性人机协同（HITL）安全门控。"""
    matches = resolve_selector(dom_nodes, selector)
    if len(matches) != 1:
        return {
            "status": "selector_error",
            "hitl_triggered": False,
            "error": f"预期选择器 {selector} 匹配 1 个元素，实际匹配 {len(matches)} 个",
        }

    target = matches[0]
    risk_signals = classify_action_risk(intent, target)
    if not risk_signals:
        effect = _apply_sandbox_effect(intent, "click", target, state)
        return {
            "status": "executed_low_risk",
            "hitl_triggered": False,
            "effect": effect,
        }

    review_payload = {
        "gate": "HITL_SENSITIVE_CLICK",
        "intent": intent,
        "selector": selector,
        "target_text": target.text,
        "risk_signals": risk_signals,
        "pending_state": {
            "filled_fields": state.filled_fields,
            "promo_applied": state.promo_applied,
            "final_total_usd": state.final_total_usd,
        },
    }
    print("\n[HITL 门控已触发] 检测到高危页面变更操作，已暂停等待审批:")
    print(json.dumps(review_payload, indent=2, ensure_ascii=False))

    if hitl_mode == "prompt":
        answer = input("是否批准执行此高危操作？[approve/reject]: ").strip().lower()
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

    effect = _apply_sandbox_effect(intent, "click", target, state)
    return {
        "status": "approved_and_executed",
        "hitl_triggered": True,
        "human_decision": "approved",
        "executed": True,
        "risk_signals": risk_signals,
        "effect": effect,
    }


def setup_demo_sandbox(sandbox_dir: Path) -> tuple[Path, Path]:
    """创建带 UI 突变的高噪音 v2 HTML 沙箱页面及失效的 v1 选择器基准缓存。"""
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    html_path = sandbox_dir / "checkout_v2_noisy.html"
    cache_path = sandbox_dir / "selector_cache.json"

    svg_bloat = (
        '<svg viewBox="0 0 800 600" aria-hidden="true">'
        + "".join(
            f'<path d="M{i} 10 L{i+20} 40 C{i+30} 80 {i+40} 120 {i+50} 160 Z" fill="#cbd5e1"/>'
            for i in range(1, 35)
        )
        + "</svg>"
    )
    catalog_noise = "\n".join(
        f'<div class="upsell-card"><div class="thumb">{svg_bloat}</div>'
        f'<div class="meta"><span>Accessory Bundle #{i}</span><p>Precision hardware mount and protective sleeve '
        f'engineered for daily workstation reliability and thermal stability.</p></div></div>'
        for i in range(1, 10)
    )

    noisy_v2_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>CloudMart Checkout v2 (UI Refactored)</title>
  <style>
    :root {{ --bg: #0f172a; --card: #1e293b; --accent: #38bdf8; --danger: #ef4444; }}
    .shell-grid {{ display: grid; grid-template-columns: 2fr 1fr; gap: 24px; padding: 32px; }}
    .upsell-card {{ border: 1px solid #334155; border-radius: 12px; padding: 16px; margin-bottom: 12px; }}
    .banner-marketing {{ background: linear-gradient(90deg, #1d4ed8, #7c3aed); color: white; padding: 14px; }}
  </style>
  <script>
    window.__TELEMETRY__ = {{
      sessionId: "sess_984723984723",
      abBuckets: ["v2_dom_refactor", "sticky_header", "compact_cart"],
      events: [{{"name": "page_view", "ts": 1794847200}}, {{"name": "ab_assign", "variant": "B"}}]
    }};
    function trackImpression(id) {{ console.log("impression", id); }}
  </script>
</head>
<body>
  <header class="site-header">
    <nav class="top-nav">
      <a href="/catalog" data-testid="nav-catalog">Browse Hardware</a>
      <a href="/cart" data-testid="nav-cart">Back to Cart</a>
      <a href="/support/shipping" data-testid="nav-shipping-faq">Shipping Policy</a>
    </nav>
  </header>

  <div class="banner-marketing" aria-hidden="true">
    <span>Limited Time Enterprise Promo: Free Priority Shipping on Orders Over $99!</span>
    {svg_bloat}
  </div>

  <div class="hidden-honeypot" style="display: none;">
    <input type="text" id="bot-trap" name="honeypot_field" value="" />
    <button id="fake-submit" type="button">Submit Order Trap</button>
  </div>

  <div class="shell-grid">
    <main class="checkout-column">
      <div class="step-wrapper">
        <div class="card-header"><h1>Express Checkout v2</h1></div>
        <form id="checkout-form-v2">
          <input type="hidden" name="csrf_token" value="tok_v2_991188" />
          <div class="field-group">
            <label>Contact Email</label>
            <input
              id="field-email-2026"
              type="email"
              name="customer_email"
              aria-label="Contact Email Address"
              placeholder="name@company.com"
              data-testid="contact-email-input"
            />
          </div>
          <div class="field-group">
            <label>Shipping Speed</label>
            <select id="shipping-speed-select" name="shipping_speed" aria-label="Shipping Speed">
              <option value="standard">Standard Ground (Free)</option>
              <option value="express">Next-Day Air</option>
            </select>
          </div>
          <div class="field-group">
            <label>Delivery Note</label>
            <input
              id="delivery-note-input"
              type="text"
              name="delivery_note"
              aria-label="Delivery Instructions"
              placeholder="Optional gate code or instructions"
            />
          </div>
          <div class="field-group promo-row">
            <label>Promo Code</label>
            <input
              id="promo-code-input"
              type="text"
              name="promo_code"
              aria-label="Promo Code"
              placeholder="Enter voucher (e.g. GUARD20)"
            />
            <button
              id="v2-redeem-btn-91a"
              class="btn-secondary v2-pill"
              type="button"
              data-action="redeem-voucher"
            >Apply Promo Code</button>
          </div>
          <div class="field-group">
            <input
              id="newsletter-optin"
              type="checkbox"
              name="newsletter_optin"
              aria-label="Subscribe to product updates"
            />
            <label for="newsletter-optin">Subscribe to product updates</label>
          </div>
          <div class="payment-summary">
            <p>Subtotal: $129.00 | Fast Guard Protection Included</p>
            <button
              id="btn-save-cart-v2"
              class="btn-outline"
              type="button"
              data-action="save-cart"
            >Save Cart for Later</button>
            <button
              id="btn-pay-now-v2"
              class="btn-danger v2-confirm"
              type="button"
              data-testid="confirm-pay-order"
              data-risk="high"
            >Pay $129.00 &amp; Submit Order</button>
          </div>
        </form>
      </div>
    </main>
    <aside class="recommendation-sidebar" aria-hidden="true">
      {catalog_noise}
    </aside>
  </div>

  <footer class="site-footer" aria-hidden="true">
    <p>Copyright 2026 CloudMart Corp. Terms of Service, Privacy Notice, Cookie Policy, Compliance.</p>
    {svg_bloat}
  </footer>
</body>
</html>
"""
    html_path.write_text(noisy_v2_html, encoding="utf-8")

    # v1 基准缓存：其中 3 个选择器在 v2 页面中已失效，仅 #promo-code-input 仍有效
    v1_cache = {
        "checkout_v2": {
            "fill_email": "#checkout-email-v1",
            "fill_promo": "#promo-code-input",
            "click_apply_promo": "button#apply-coupon-btn",
            "click_pay_submit": "button#submit-order-v1",
        }
    }
    cache_path.write_text(json.dumps(v1_cache, indent=2), encoding="utf-8")
    return html_path, cache_path


def run_agent_workflow(
    html_path: Path,
    cache_path: Path,
    mock: bool,
    model: str = DEFAULT_MODEL,
    provider: str = "auto",
    api_key: str | None = None,
    hitl_mode: str = "auto-approve",
    require_healing: bool = True,
) -> dict[str, Any]:
    """串行编排 4 步结账流程，依次完成 DOM 蒸馏、选择器自愈与 HITL 安全门控。"""
    raw_html = html_path.read_text(encoding="utf-8")
    distilled = distill_dom_tree(raw_html)
    dom_nodes: list[DomNode] = distilled["dom_nodes"]
    distilled_elements: list[DistilledElement] = distilled["distilled_elements"]

    print("=== [1] DOM 蒸馏 ===")
    print(
        f"raw_html_chars={distilled['raw_html_chars']} (约 {distilled['raw_estimated_tokens']} tokens) -> "
        f"distilled_dom_chars={distilled['distilled_dom_chars']} (约 {distilled['distilled_estimated_tokens']} tokens) | "
        f"dom_compression_ratio={distilled['dom_compression_ratio']}"
    )
    print(distilled["distilled_view"])

    page_key = "checkout_v2"
    cache_data = json.loads(cache_path.read_text(encoding="utf-8"))
    page_cache: dict[str, str] = cache_data.get(page_key, {})
    state = SandboxBrowserState(page_key=page_key)

    plan = [
        {"intent": "fill_email", "action": "fill", "value": "alex.chen@example.com"},
        {"intent": "fill_promo", "action": "fill", "value": "GUARD20"},
        {"intent": "click_apply_promo", "action": "click", "value": None},
        {"intent": "click_pay_submit", "action": "click", "value": None},
    ]

    cache_hits = 0
    selectors_healed = 0
    llm_calls = 0
    total_llm_tokens = 0
    hitl_gates_triggered = 0
    hitl_decision = "not_triggered"
    resolved_provider = _resolve_provider(provider, model)

    print("\n=== [2] 动作执行、选择器自愈与 HITL 安全门控 ===")
    for step in plan:
        intent = step["intent"]
        action = step["action"]
        value = step["value"]
        selector = page_cache.get(intent, "")

        # 快慢双通道：先校验缓存选择器在当前 DOM 是否唯一命中，失效时再触发大模型自愈
        matches = resolve_selector(dom_nodes, selector) if selector else []
        if len(matches) != 1:
            print(f"[MISS] 意图={intent} 缓存选择器={selector!r} 已失效 -> 调用 heal_and_update_selector")
            heal_res = heal_and_update_selector(
                intent=intent,
                broken_selector=selector,
                distilled_elements=distilled_elements,
                dom_nodes=dom_nodes,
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
            page_cache[intent] = selector
            print(
                f"[HEALED] 意图={intent} -> 编号=[{heal_res['matched_distilled_id']}] "
                f"新选择器={selector!r} ({heal_res['grounding_source']}, "
                f"tokens={heal_res['llm_tokens_used']}, 理由={heal_res['llm_reason']!r})"
            )
        else:
            cache_hits += 1
            print(f"[CACHE HIT] 意图={intent} 选择器={selector!r} (0 LLM tokens)")

        exec_res = execute_cached_action(intent, selector, action, dom_nodes, state, value=value)
        if exec_res["status"] == "hitl_required":
            print(f"[GUARD] execute_cached_action 已拦截直接敏感点击 -> 风险信号={exec_res['risk_signals']}")
            hitl_res = safe_click_sensitive_element(
                intent=intent,
                selector=selector,
                dom_nodes=dom_nodes,
                state=state,
                hitl_mode=hitl_mode,
            )
            if hitl_res["hitl_triggered"]:
                hitl_gates_triggered += 1
                hitl_decision = hitl_res["human_decision"]
            print(f"[HITL 结果] {hitl_res}")
        else:
            print(f"[EXECUTED] {exec_res}")

    healing_or_replay_ok = selectors_healed >= 1 if require_healing else cache_hits >= 1
    summary = {
        "grounding_mode": "mock" if mock else f"{resolved_provider}:{model}",
        "dom_compression_ratio": distilled["dom_compression_ratio"],
        "dom_compression_ratio_pct": distilled["dom_compression_ratio_pct"],
        "raw_html_chars": distilled["raw_html_chars"],
        "distilled_dom_chars": distilled["distilled_dom_chars"],
        "interactive_elements": distilled["interactive_count"],
        "cache_hits": cache_hits,
        "selectors_healed": selectors_healed,
        "llm_calls": llm_calls,
        "llm_tokens_used": total_llm_tokens,
        "hitl_gates_triggered": hitl_gates_triggered,
        "hitl_decision": hitl_decision,
        "order_submitted": state.order_submitted,
        "final_total_usd": state.final_total_usd,
        "pass_criteria_met": (
            distilled["dom_compression_ratio_pct"] > 80.0
            and healing_or_replay_ok
            and hitl_gates_triggered == 1
        ),
    }

    print("\n=== [3] Step 1 遥测汇总 ===")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return summary


def build_arg_parser() -> argparse.ArgumentParser:
    """构建命令行参数解析器。"""
    parser = argparse.ArgumentParser(description="BrowserGuard-Agent Step 1 核心验证脚手架")
    parser.add_argument("--setup-demo", action="store_true", help="创建或重置 demo_sandbox 内的 v2 HTML 与 v1 基准缓存")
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
    parser.add_argument(
        "--api-key",
        type=str,
        default=None,
        help="DeepSeek API 密钥（优先级高于 DEEPSEEK_API_KEY 环境变量及 .env）",
    )
    parser.add_argument(
        "--hitl-mode",
        choices=("auto-approve", "reject", "prompt"),
        default="auto-approve",
        help="HITL 安全门控决策模式（默认: auto-approve）",
    )
    parser.add_argument("--sandbox-dir", type=Path, default=DEFAULT_SANDBOX_DIR, help="沙箱目录路径")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 主入口。"""
    args = build_arg_parser().parse_args(argv)
    if args.setup_demo:
        html_path, cache_path = setup_demo_sandbox(args.sandbox_dir)
    else:
        html_path = args.sandbox_dir / "checkout_v2_noisy.html"
        cache_path = args.sandbox_dir / "selector_cache.json"
        if not html_path.exists() or not cache_path.exists():
            print("未找到沙箱文件，请先使用 --setup-demo 运行初始化。", file=sys.stderr)
            return 2

    use_mock = bool(args.mock)
    summary = run_agent_workflow(
        html_path=html_path,
        cache_path=cache_path,
        mock=use_mock,
        model=args.model,
        provider=args.provider,
        api_key=args.api_key,
        hitl_mode=args.hitl_mode,
        require_healing=args.setup_demo,
    )
    return 0 if summary["pass_criteria_met"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
