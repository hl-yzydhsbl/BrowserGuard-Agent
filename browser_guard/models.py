"""BrowserGuard-Agent Step 2 核心数据契约定义。

定义感知蒸馏结果、动作步骤与元素元数据等结构化数据模型，
为后续升级到 LangGraph 持久化状态机预留统一接口。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class InteractiveElement:
    """经过真实浏览器渲染过滤后的可交互元素摘要（含空间坐标与 XPath）。"""

    index: int
    tag: str
    role: str
    accessible_name: str
    attrs: dict[str, str] = field(default_factory=dict)
    summary: str = ""
    xpath: str = ""
    bbox: dict[str, int] = field(default_factory=dict)


@dataclass
class DistillationReport:
    """真实页面 DOM 与 ARIA 无障碍树蒸馏结果报告。"""

    url: str
    title: str
    raw_html_chars: int
    aria_snapshot_yaml: str
    aria_snapshot_chars: int
    aria_tree_source: str
    elements: list[InteractiveElement]
    distilled_view: str
    distilled_chars: int
    dom_compression_ratio_pct: float
    dom_compression_ratio: str

    @property
    def raw_estimated_tokens(self) -> int:
        """按约 4 字符 ≈ 1 Token 估算原始页面上下文长度。"""
        return max(1, self.raw_html_chars // 4)

    @property
    def distilled_estimated_tokens(self) -> int:
        """按约 4 字符 ≈ 1 Token 估算蒸馏后交互清单长度。"""
        return max(1, self.distilled_chars // 4)


@dataclass(frozen=True)
class ActionStep:
    """浏览器自动化测试或执行计划中的单步意图指令。"""

    intent: str
    action: str
    value: str | None = None
