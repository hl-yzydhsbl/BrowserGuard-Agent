"""BrowserGuard-Agent Step 2 真实浏览器感知与 ARIA 无障碍树蒸馏模块。

使用 Playwright 在真实 Chromium 渲染态下提取无障碍树快照（ARIA Snapshot）与
计算样式可见性（`getComputedStyle` + `getBoundingClientRect`），将高噪音网页
压缩为紧凑的 `[1]..[N]` 可交互元素清单，并自动过滤 CSS 隐藏蜜罐陷阱。
"""

from __future__ import annotations

import json
from typing import Any

from playwright.sync_api import Page

from browser_guard.models import DistillationReport, InteractiveElement

# 在浏览器端执行的可见可交互控件采集脚本，过滤掉 CSS 隐藏元素（含外部样式类隐藏的蜜罐）
_COLLECT_INTERACTIVE_JS = """
() => {
  const selector = [
    'a[href]',
    'button',
    'input:not([type="hidden"])',
    'select',
    'textarea',
    '[role="button"]',
    '[role="link"]',
    '[role="textbox"]',
    '[role="checkbox"]',
    '[role="radio"]',
    '[role="combobox"]',
    '[role="menuitem"]',
    '[role="tab"]'
  ].join(', ');

  function isElementVisible(el) {
    if (el.closest('[aria-hidden="true"], [hidden]')) {
      return false;
    }
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const style = window.getComputedStyle(cur);
      if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) {
        return false;
      }
      cur = cur.parentElement;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  function inferRole(el) {
    const explicit = (el.getAttribute('role') || '').trim().toLowerCase();
    if (explicit) return explicit;
    const tag = el.tagName.toLowerCase();
    if (tag === 'a') return 'link';
    if (tag === 'button') return 'button';
    if (tag === 'select') return 'combobox';
    if (tag === 'textarea') return 'textbox';
    if (tag === 'input') {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      if (t === 'checkbox') return 'checkbox';
      if (t === 'radio') return 'radio';
      if (t === 'submit' || t === 'button') return 'button';
      return 'textbox';
    }
    return 'generic';
  }

  function resolveAccessibleName(el) {
    const ariaLabel = (el.getAttribute('aria-label') || '').trim();
    if (ariaLabel) return ariaLabel;
    const id = el.getAttribute('id');
    if (id) {
      const labelEl = document.querySelector('label[for="' + CSS.escape(id) + '"]');
      if (labelEl && labelEl.innerText) {
        return labelEl.innerText.replace(/\\s+/g, ' ').trim();
      }
    }
    const text = (el.innerText || '').replace(/\\s+/g, ' ').trim();
    if (text) return text;
    return (el.getAttribute('placeholder') || el.getAttribute('value') || '').trim();
  }

  function computeXPath(el) {
    const id = el.getAttribute('id');
    if (id && document.querySelectorAll('#' + CSS.escape(id)).length === 1) {
      return '//*[@id="' + id + '"]';
    }
    const parts = [];
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const tag = cur.tagName.toLowerCase();
      let idx = 1;
      let sib = cur.previousElementSibling;
      while (sib) {
        if (sib.tagName.toLowerCase() === tag) idx += 1;
        sib = sib.previousElementSibling;
      }
      parts.unshift(tag + '[' + idx + ']');
      cur = cur.parentElement;
    }
    return '/' + parts.join('/');
  }

  const keepKeys = [
    'type', 'name', 'id', 'role', 'aria-label',
    'placeholder', 'data-testid', 'data-action', 'data-risk', 'href'
  ];

  const seen = new Set();
  const items = [];
  for (const el of document.querySelectorAll(selector)) {
    if (seen.has(el)) continue;
    seen.add(el);
    if (!isElementVisible(el)) continue;

    const rect = el.getBoundingClientRect();
    const attrs = {};
    for (const key of keepKeys) {
      const val = el.getAttribute(key);
      if (val !== null && val !== '') {
        attrs[key] = val;
      }
    }
    items.push({
      tag: el.tagName.toLowerCase(),
      role: inferRole(el),
      accessible_name: resolveAccessibleName(el),
      attrs: attrs,
      xpath: computeXPath(el),
      bbox: {
        x: Math.round(rect.x),
        y: Math.round(rect.y),
        width: Math.round(rect.width),
        height: Math.round(rect.height)
      }
    });
  }
  return items;
}
"""


def extract_aria_snapshot(page: Page) -> tuple[str, str]:
    """提取真实 Playwright 无障碍树（ARIA Snapshot），兼容新旧两代 API。"""
    body_locator = page.locator("body")
    if hasattr(body_locator, "aria_snapshot"):
        snapshot_yaml = body_locator.aria_snapshot()
        if snapshot_yaml and snapshot_yaml.strip():
            return snapshot_yaml.strip(), "locator.aria_snapshot"

    # 兼容备用通道：部分 Playwright 版本通过 page.accessibility.snapshot() 获取 ARIA 树
    accessibility = getattr(page, "accessibility", None)
    if accessibility is not None:
        tree = accessibility.snapshot()
        if tree:
            return json.dumps(tree, indent=2, ensure_ascii=False), "page.accessibility.snapshot"

    return "", "unavailable"


def _format_distilled_line(
    index: int,
    tag: str,
    role: str,
    accessible_name: str,
    attrs: dict[str, str],
    bbox: dict[str, int] | None = None,
) -> str:
    """将单个已渲染交互控件格式化为带 ARIA 角色与视觉空间坐标的紧凑行。"""
    attr_order = ("type", "name", "id", "aria-label", "placeholder", "data-testid", "data-action", "href")
    coord_part = f"@({bbox['x']},{bbox['y']})" if bbox and "x" in bbox and "y" in bbox else ""
    prefix = f"[{index}] [role={role}]"
    if coord_part:
        prefix = f"{prefix} {coord_part}"
    parts = [f"{prefix} <{tag}"]
    for key in attr_order:
        if val := attrs.get(key):
            parts.append(f'{key}="{val}"')
    opening = " ".join(parts) + ">"
    if accessible_name and accessible_name != attrs.get("aria-label") and accessible_name != attrs.get("placeholder"):
        return f"{opening}{accessible_name}</{tag}>"
    return opening


def draw_som_overlay(page: Page, elements: list[InteractiveElement]) -> None:
    """在真实浏览器画面上绘制 Set-of-Mark（`[1]..[N]`）红框与编号角标，仅用于视觉观察且不拦截点击。"""
    payload = [
        {"index": el.index, "bbox": el.bbox}
        for el in elements
        if el.bbox and el.bbox.get("width", 0) > 0 and el.bbox.get("height", 0) > 0
    ]
    page.evaluate(
        """
        (boxes) => {
          const old = document.getElementById('bg-som-overlay-root');
          if (old) old.remove();
          const root = document.createElement('div');
          root.id = 'bg-som-overlay-root';
          root.style.position = 'fixed';
          root.style.inset = '0';
          root.style.pointerEvents = 'none';
          root.style.zIndex = '2147483647';
          for (const item of boxes) {
            const b = item.bbox;
            const box = document.createElement('div');
            box.style.position = 'fixed';
            box.style.left = b.x + 'px';
            box.style.top = b.y + 'px';
            box.style.width = b.width + 'px';
            box.style.height = b.height + 'px';
            box.style.border = '2px dashed #ef4444';
            box.style.borderRadius = '4px';
            box.style.pointerEvents = 'none';

            const badge = document.createElement('span');
            badge.textContent = '[' + item.index + ']';
            badge.style.position = 'absolute';
            badge.style.top = '-10px';
            badge.style.left = '-2px';
            badge.style.background = '#ef4444';
            badge.style.color = '#ffffff';
            badge.style.fontSize = '11px';
            badge.style.fontWeight = '700';
            badge.style.padding = '0 4px';
            badge.style.borderRadius = '3px';
            badge.style.fontFamily = 'monospace';
            box.appendChild(badge);
            root.appendChild(box);
          }
          document.body.appendChild(root);
        }
        """,
        payload,
    )


def clear_som_overlay(page: Page) -> None:
    """移除页面上的 Set-of-Mark 视觉叠加层。"""
    page.evaluate(
        """
        () => {
          const old = document.getElementById('bg-som-overlay-root');
          if (old) old.remove();
        }
        """
    )


def distill_live_page(page: Page) -> DistillationReport:
    """对真实 Playwright 页面执行无障碍树提取与可见交互控件蒸馏。"""
    raw_html = page.content()
    raw_chars = len(raw_html)
    aria_snapshot_yaml, aria_source = extract_aria_snapshot(page)
    raw_items: list[dict[str, Any]] = page.evaluate(_COLLECT_INTERACTIVE_JS)

    elements: list[InteractiveElement] = []
    lines: list[str] = []
    for idx, item in enumerate(raw_items, start=1):
        tag = str(item["tag"])
        role = str(item["role"])
        accessible_name = str(item.get("accessible_name") or "")
        attrs = {str(k): str(v) for k, v in (item.get("attrs") or {}).items()}
        xpath = str(item.get("xpath") or "")
        bbox = {str(k): int(v) for k, v in (item.get("bbox") or {}).items()}
        summary = _format_distilled_line(idx, tag, role, accessible_name, attrs, bbox=bbox)
        elements.append(
            InteractiveElement(
                index=idx,
                tag=tag,
                role=role,
                accessible_name=accessible_name,
                attrs=attrs,
                summary=summary,
                xpath=xpath,
                bbox=bbox,
            )
        )
        lines.append(summary)

    distilled_view = "\n".join(lines)
    distilled_chars = len(distilled_view)
    compression_pct = round((1.0 - distilled_chars / raw_chars) * 100.0, 2) if raw_chars else 0.0

    return DistillationReport(
        url=page.url,
        title=page.title(),
        raw_html_chars=raw_chars,
        aria_snapshot_yaml=aria_snapshot_yaml,
        aria_snapshot_chars=len(aria_snapshot_yaml),
        aria_tree_source=aria_source,
        elements=elements,
        distilled_view=distilled_view,
        distilled_chars=distilled_chars,
        dom_compression_ratio_pct=compression_pct,
        dom_compression_ratio=f"{compression_pct:.2f}%",
    )
