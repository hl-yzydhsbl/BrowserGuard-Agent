"""BrowserGuard-Agent Step 2 Playwright Chromium 浏览器执行引擎模块。

接管真实浏览器生命周期、可见元素唯一定位校验、表单填报/下拉选择/点击动作执行，
并在执行层配合 HITL 门控拦截直接的高危点击。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from playwright.sync_api import Browser, BrowserContext, Error as PlaywrightError, Locator, Page, Playwright, sync_playwright

from browser_guard.guard import classify_live_risk

if TYPE_CHECKING:
    from browser_guard.cache import CacheEntry


class PlaywrightBrowserEngine:
    """封装 Playwright 同步 Chromium 会话的浏览器执行引擎。"""

    def __init__(self, headless: bool = True, slow_mo_ms: int = 0, timeout_ms: int = 10000) -> None:
        self.headless = headless
        self.slow_mo_ms = slow_mo_ms
        self.timeout_ms = timeout_ms
        self.browser_channel = "chromium"
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None

    @property
    def page(self) -> Page:
        """返回当前活动的 Playwright Page 实例。"""
        if self._page is None:
            raise RuntimeError("PlaywrightBrowserEngine 尚未进入上下文或未初始化页面。")
        return self._page

    def __enter__(self) -> PlaywrightBrowserEngine:
        self._playwright = sync_playwright().start()
        # 优先启动 Playwright 内置 Chromium；若尚未下载内核则自动回退本机 Chrome / Edge
        last_error: Exception | None = None
        for channel in (None, "chrome", "msedge"):
            try:
                kwargs: dict[str, Any] = {
                    "headless": self.headless,
                    "slow_mo": self.slow_mo_ms,
                }
                if channel is not None:
                    kwargs["channel"] = channel
                self._browser = self._playwright.chromium.launch(**kwargs)
                self.browser_channel = channel or "chromium"
                break
            except PlaywrightError as exc:
                last_error = exc
        if self._browser is None:
            self._playwright.stop()
            self._playwright = None
            raise RuntimeError(
                f"无法启动 Chromium / 本机 Chrome / Edge 浏览器: {last_error}"
            ) from last_error

        self._context = self._browser.new_context(viewport={"width": 1280, "height": 840})
        self._page = self._context.new_page()
        self._page.set_default_timeout(self.timeout_ms)
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        try:
            if self._page is not None:
                self._page.close()
        finally:
            try:
                if self._context is not None:
                    self._context.close()
            finally:
                try:
                    if self._browser is not None:
                        self._browser.close()
                finally:
                    if self._playwright is not None:
                        self._playwright.stop()
                    self._page = None
                    self._context = None
                    self._browser = None
                    self._playwright = None

    def navigate(self, url: str) -> None:
        """导航到目标页面并等待 DOM 加载完成。"""
        self.page.goto(url, wait_until="domcontentloaded")

    def get_visible_locators(self, selector: str) -> list[Locator]:
        """返回给定 CSS 选择器在真实页面上所有可见的 Locator 列表。"""
        if not selector or not selector.strip():
            return []
        try:
            locator = self.page.locator(selector)
            total = locator.count()
        except PlaywrightError:
            return []

        visible: list[Locator] = []
        for idx in range(total):
            candidate = locator.nth(idx)
            try:
                if candidate.is_visible():
                    visible.append(candidate)
            except PlaywrightError:
                continue
        return visible

    def count_visible(self, selector: str) -> int:
        """统计选择器在当前渲染页面上可见匹配的个数。"""
        return len(self.get_visible_locators(selector))

    def resolve_cached_entry(self, entry: CacheEntry) -> tuple[str | None, str]:
        """按 CSS 优先、XPath 兜底顺序校验缓存条目在当前页面是否唯一命中（0 LLM Token）。"""
        if entry.css_selector and self.count_visible(entry.css_selector) == 1:
            return entry.css_selector, "css"
        if entry.xpath_selector:
            xpath_sel = (
                entry.xpath_selector
                if entry.xpath_selector.startswith("xpath=")
                else f"xpath={entry.xpath_selector}"
            )
            if self.count_visible(xpath_sel) == 1:
                return xpath_sel, "xpath"
        return None, "miss"

    def inspect_element_meta(self, locator: Locator) -> dict[str, str]:
        """读取真实浏览器元素的实时标签名、可见文本与关键风险属性。"""
        raw: dict[str, Any] = locator.evaluate(
            """
            (el) => ({
              tag: el.tagName.toLowerCase(),
              text: (el.innerText || el.value || '').replace(/\\s+/g, ' ').trim(),
              id: el.getAttribute('id') || '',
              name: el.getAttribute('name') || '',
              'aria-label': el.getAttribute('aria-label') || '',
              'data-testid': el.getAttribute('data-testid') || '',
              'data-action': el.getAttribute('data-action') || '',
              'data-risk': el.getAttribute('data-risk') || ''
            })
            """
        )
        return {str(k): str(v) for k, v in raw.items()}

    def execute_cached_action(
        self,
        intent: str,
        selector: str,
        action: str,
        value: str | None = None,
    ) -> dict[str, Any]:
        """使用已缓存选择器零 LLM Token 执行真实浏览器动作。

        若为 `click` 动作，先做确定性风险扫描；命中高危特征时直接拒绝并返回 `hitl_required`。
        """
        visible = self.get_visible_locators(selector)
        if not visible:
            return {
                "status": "selector_miss",
                "intent": intent,
                "selector": selector,
                "error": f"当前真实页面中未找到可见元素: {selector}",
            }
        if len(visible) > 1:
            return {
                "status": "ambiguous_selector",
                "intent": intent,
                "selector": selector,
                "error": f"选择器匹配到 {len(visible)} 个可见元素，预期应唯一匹配 1 个",
            }

        target = visible[0]
        meta = self.inspect_element_meta(target)

        if action == "click":
            risk_signals = classify_live_risk(intent, meta)
            if risk_signals:
                return {
                    "status": "hitl_required",
                    "intent": intent,
                    "selector": selector,
                    "risk_signals": risk_signals,
                    "error": "高危操作禁止直接无防护执行，请改由 safe_click_live_element 门控路由。",
                }
            target.click()
            effect = f"已在浏览器点击 <{meta['tag']}> ({meta['text'] or selector})"
        elif action == "fill":
            text_val = value or ""
            target.fill(text_val)
            effect = f"已在浏览器填写 {meta.get('name') or selector}={text_val!r}"
        elif action == "select":
            option_val = value or ""
            target.select_option(option_val)
            effect = f"已在浏览器选择 {meta.get('name') or selector}={option_val!r}"
        elif action == "check":
            target.check()
            effect = f"已在浏览器勾选 {meta.get('name') or selector}"
        else:
            raise ValueError(f"不支持的浏览器动作类型: {action}")

        return {
            "status": "executed",
            "intent": intent,
            "selector": selector,
            "action": action,
            "target_tag": meta["tag"],
            "effect": effect,
            "llm_tokens_used": 0,
        }

    def read_checkout_state(self) -> dict[str, Any]:
        """从真实 Chromium DOM 中读取当前表单填写与 JS 动态算价结果。"""
        state: dict[str, Any] = self.page.evaluate(
            """
            () => {
              const emailEl = document.querySelector('input[name="customer_email"]');
              const shipEl = document.querySelector('select[name="shipping_speed"]');
              const promoEl = document.querySelector('input[name="promo_code"]');
              const discountEl = document.getElementById('discount-display');
              const totalEl = document.getElementById('total-amount-display');
              const confirmEl = document.getElementById('order-confirmation-banner');
              return {
                customer_email: emailEl ? emailEl.value : '',
                shipping_speed: shipEl ? shipEl.value : '',
                promo_code: promoEl ? promoEl.value : '',
                promo_applied: document.body.dataset.promoApplied === 'true',
                discount_text: discountEl ? discountEl.textContent.trim() : '',
                total_text: totalEl ? totalEl.textContent.trim() : '',
                order_submitted: document.body.dataset.orderSubmitted === 'true',
                confirmation_text: confirmEl ? confirmEl.textContent.trim() : ''
              };
            }
            """
        )
        return state
