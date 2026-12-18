"""BrowserGuard-Agent 核心工程包（Step 2 ~ Step 6）。

提供基于真实 Playwright Chromium 的浏览器执行引擎、ARIA 无障碍树与视觉坐标蒸馏、
DeepSeek / Ollama 选择器自愈、SQLite+JSON 持久化缓存、LangGraph 检查点状态机、
标准 MCP 跨项目客户端桥接，以及 20 场景前端突变基准评测套件。
"""

from browser_guard.cache import CacheEntry, SQLiteSelectorCache
from browser_guard.distiller import clear_som_overlay, distill_live_page, draw_som_overlay, extract_aria_snapshot
from browser_guard.engine import PlaywrightBrowserEngine
from browser_guard.graph import BrowserGuardState, build_browser_guard_graph, run_step4_langgraph_demo
from browser_guard.guard import classify_live_risk, safe_click_live_element
from browser_guard.healer import heal_and_update_live_selector
from browser_guard.models import ActionStep, DistillationReport, InteractiveElement
from browser_guard.sandbox_server import LocalStagingServer, seed_step2_v1_cache

__version__ = "0.6.0"

__all__ = [
    "ActionStep",
    "BrowserGuardState",
    "CacheEntry",
    "DistillationReport",
    "InteractiveElement",
    "LocalStagingServer",
    "PlaywrightBrowserEngine",
    "SQLiteSelectorCache",
    "__version__",
    "build_browser_guard_graph",
    "classify_live_risk",
    "clear_som_overlay",
    "distill_live_page",
    "draw_som_overlay",
    "extract_aria_snapshot",
    "heal_and_update_live_selector",
    "run_step4_langgraph_demo",
    "safe_click_live_element",
    "seed_step2_v1_cache",
]
