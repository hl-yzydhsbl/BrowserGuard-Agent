<div align="center">

# 🛡️ BrowserGuard-Agent

**面向高可靠 Web 执行的自愈型浏览器智能体（Self-Healing Browser Action Plane）**

*基于计算样式 DOM/ARIA 蒸馏 · CSS+XPath 双选择器自愈缓存 · LangGraph `interrupt()` 人工审批回滚 · 官方 MCP Server*

<p>
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&amp;logo=python&amp;logoColor=white" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/Playwright-Chromium%20Live-2EAD33?style=flat-square&amp;logo=playwright&amp;logoColor=white" alt="Playwright">
  <img src="https://img.shields.io/badge/LangGraph-SqliteSaver%20%7C%20interrupt()-1C3C3C?style=flat-square&amp;logo=langchain&amp;logoColor=white" alt="LangGraph">
  <img src="https://img.shields.io/badge/MCP-stdio%20Server-000000?style=flat-square" alt="MCP Protocol">
  <img src="https://img.shields.io/badge/LLM-DeepSeek%20%7C%20Ollama%209B-412991?style=flat-square" alt="LLM Backends">
  <img src="https://img.shields.io/badge/Benchmark-20%2F20%20Passing-2EA44F?style=flat-square" alt="20/20 Benchmark">
</p>

<p>
  <a href="#-为什么需要-browserguard-agent">核心痛点对比</a> ·
  <a href="#-系统架构与状态机流转">架构流程图</a> ·
  <a href="#-六大硬核工程设计">工程设计</a> ·
  <a href="#-3-分钟快速上手">快速上手</a> ·
  <a href="#-三大使用与集成方式">CLI / MCP / 跨项目委托</a> ·
  <a href="#-20-场景前端突变基准评测">基准评测</a> ·
  <a href="docs/RESUME_AND_INTERVIEW.md">简历与面试问答</a>
</p>

</div>

---

**BrowserGuard-Agent** 是一个面向企业级 Web 自动化的高可靠执行平面引擎。面对前端频繁改版导致的定位失效、全量 HTML 噪音污染与高成本、以及模型幻觉引发误支付/误删库等风险，它通过真实 Playwright Chromium 采集**计算样式可见元素与 ARIA 无障碍树**压缩上下文，结合 **SQLite CSS+XPath 双选择器缓存**实现二次执行零 Token 热回放，并在高危写入操作前通过 **LangGraph 原生 `interrupt()`** 挂起等待人类批准或触发页面与状态机双重回滚；同时以标准 **MCP Server** 形态对外提供动态 JS 网页抽取与受保护浏览器执行能力。

---

## 🎯 为什么需要 BrowserGuard-Agent？

传统 Playwright 脚本和朴素网页 Agent 在真实动态页面与改版周期中存在显著脆弱性：

| 工程维度 | 传统固定选择器脚本 / 朴素网页 Agent | BrowserGuard-Agent |
| :--- | :--- | :--- |
| **前端 UI 改版抗性** | ❌ 类名哈希化或嵌套微调即报错中断 | ✅ 自动触发大模型索引定位并合成稳定新选择器写回缓存 |
| **上下文与 Token 成本** | ❌ 全量原始 HTML 动辄数万字符，极易溢价 | ✅ 实时计算样式过滤冗余节点，平均 DOM 压缩率 **96.92%** |
| **不可见蜜罐防御** | ❌ 正则或纯 HTML 解析易踩 CSS 隐藏陷阱 | ✅ 基于 Chromium `getComputedStyle` 剥离 `.bot-honeypot-cloak` 等隐藏元素 |
| **重复流程执行效率** | ❌ 每次运行都调用视觉/语言大模型慢且贵 | ✅ **CSS 优先 + XPath 兜底**命中 SQLite 缓存即 **0 Token** 热回放（提速 **10.9x**） |
| **高危写入安全边界** | ❌ 依赖 Prompt 口头提醒，存在幻觉误点风险 | ✅ 执行层确定性扫描 `pay/submit/delete/data-risk`，硬阻断直通点击 |
| **异步人工审批能力** | ❌ 终端 `input()` 阻塞单进程，重启即丢失上下文 | ✅ **LangGraph `SqliteSaver` + `interrupt()`** 支持跨进程 `thread_id` 挂起与回滚 |
| **推理模型思维链污染** | ❌ `<think>` 草稿残留干扰 JSON 索引解析 | ✅ 内置标签清洗与正则兜底提取，兼容 DeepSeek 与本地 `qwen3.5:9b` |
| **跨 Agent 动态页能力** | ❌ 静态爬虫抓 JS/SPA 页面只能拿到加载骨架 | ✅ 官方 **MCP stdio Server** 赋能 `DeepResearch-Agent` 按需委托动态渲染取数 |

---

## 🏗️ 系统架构与状态机流转

核心感知、自愈、缓存与安全状态机全部收敛在 [`browser_guard/`](browser_guard/) 包中，以**零重复逻辑**同时支撑 CLI 演练、官方 MCP Server 与 20 场景自动化基准评测三大入口：

<p align="center">
  <img src="docs/assets/architecture.svg" alt="BrowserGuard-Agent 系统架构与状态机流转图" width="100%">
</p>

---

## ⚙️ 六大硬核工程设计

1. **实时计算样式 DOM 蒸馏与 ARIA + SoM 联合感知**（[`browser_guard/distiller.py`](browser_guard/distiller.py)）
   - 借助真实 Chromium 渲染态 `getComputedStyle` 与 `getBoundingClientRect` 剔除面积为零或通过外部 CSS 类隐藏的蜜罐陷阱，结合 Playwright `locator.aria_snapshot()` 将 `25KB–36KB` 原始 HTML 蒸馏为带编号 `[1]..[N]` 的语义交互清单（支持 `--som-overlay` 视觉高亮标注框）。
2. **仅传索引防幻觉与 CSS+XPath 双选择器合成**（[`browser_guard/healer.py`](browser_guard/healer.py)）
   - 自愈阶段大模型只返回极简整型索引 `{"id": N}`，不手写脆弱路径；确定性代码按 `data-testid > data-action > name > aria-label > id > XPath` 稳定性梯度合成候选选择器，并经 Playwright 实时唯一性校验（可见匹配数严格 `== 1`）后才允许落盘。
3. **SQLite 持久化零 Token 缓存与自愈审计追踪**（[`browser_guard/cache.py`](browser_guard/cache.py)）
   - 维护 `selector_entries` 与 `healing_audit_log` 双表并同步导出可读 JSON 镜像；回放阶段按“CSS 优先、XPath 兜底”就地验证命中，**0 LLM 调用**完成动作，同时在 `healing_audit_log` 完整留痕每次失效自愈的新旧选择器、Token 消耗与原因。
4. **LangGraph `interrupt()` 跨进程审批与双重状态回滚**（[`browser_guard/graph.py`](browser_guard/graph.py)）
   - 采用 7 节点持久化状态机，不可序列化的 Playwright 句柄通过闭包注入，State 严格保持纯 JSON；命中高危风险信号时调用原生 `interrupt()` 落盘 `thread_id`（严禁在 `interrupt()` 前修改页面副作用），恢复时支持 `approve` 精准提交或 `reject` 触发浏览器页面重置与图状态回滚。
5. **标准 MCP `stdio` 管道保护与无状态前置重放**（[`browser_mcp_server.py`](browser_mcp_server.py) · [`browser_guard/mcp_client_demo.py`](browser_guard/mcp_client_demo.py)）
   - 针对 MCP `stdio` 独占 `stdout` 传输 JSON-RPC 的协议要求，通过 `_protect_mcp_stdout()` 将引擎日志统一改道至 `stderr`；在跨无状态 MCP 调用恢复 `thread_id` 时，由 `_replay_safe_prelude_on_fresh_page()` 自动在新会话中重放已通过的安全表单动作以对齐页面金额状态。
6. **本地可控 HTTP 演练靶场与 20 场景突变评测集**（[`browser_guard/sandbox_server.py`](browser_guard/sandbox_server.py) · [`browser_guard/benchmark.py`](browser_guard/benchmark.py)）
   - 内置 `LocalStagingServer` 提供结账改版页（`/checkout_v2`）、异步水合 SPA 页（`/research_dynamic_report`）及 20 场景前端突变基准页（`/bench/S01`..`/bench/S20`），全程无外部风控干扰，任何开发者 `clone` 后均可秒级复现全部测试。

---

## ⚡ 3 分钟快速上手

### 环境要求

- Python **3.10+**（已在 Python **3.14** + Windows 验证通过）
- Playwright Chromium 内核（支持自动回退本机 Chrome / Edge）
- 任一语义定位后端：云端 **DeepSeek API**（默认 `deepseek-chat`）、本机 **Ollama**（如 `qwen3.5:9b`）或零密钥离线 `--mock` 模式

### 第 1 步：创建虚拟环境并安装依赖

<details open>
<summary><b>Windows (PowerShell)</b></summary>

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
```

</details>

<details>
<summary><b>Linux / macOS (Bash)</b></summary>

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m playwright install chromium
```

</details>

### 第 2 步：配置 `.env` 环境变量

从模板复制配置文件并填入你的模型密钥（`.gitignore` 已屏蔽 `.env`，**切勿提交真实密钥**）：

```powershell
Copy-Item .env.example .env
```

```ini
DEEPSEEK_API_KEY=your_deepseek_api_key_here
DEEPSEEK_BASE_URL=https://api.deepseek.com
```

### 第 3 步：运行 LangGraph 挂起恢复与可视化浏览器验证

```powershell
# 带可视化浏览器启动 Step 4 全流程（DeepSeek 自愈 + interrupt() 跨实例恢复 + 拒绝回滚）
.\.venv\Scripts\python.exe -m browser_guard.cli --verify-step4 --headed --slow-mo 400
```

<details>
<summary>👀 点击展开：Step 5 MCP 跨项目动态页抓取与 HITL 闭环终端实测日志</summary>

```text
=== [阶段 A] DeepResearch-Agent 静态抓取 vs. BrowserGuard MCP 动态委托对比 ===
[静态 urllib 抓取] URL=http://127.0.0.1:62593/research_dynamic_report | html_chars=24949 | 包含水合指标=False（仅拿到 Loading 空骨架）
[MCP 会话已建立] 已发现 4 个标准工具: ['distill_page_elements', 'extract_dynamic_page', 'get_healing_cache_stats', 'run_guarded_browser_task']
[MCP 动态委托成功] source_id=[WEB-MCP-BB6F87A6] | title='AI Agent Telemetry Hub (JS-Rendered SPA)' | dom_compression_ratio=98.01% | tables=1 | 包含水合指标=True

=== [阶段 B] 通过 MCP 执行带自愈与 LangGraph interrupt() 门控的结账流 ===
[MCP 阶段1 挂起] status=interrupted_for_hitl | thread_id=step5-mcp-hitl-thread-001 | 已完成安全步骤=4 | 风险信号=['data-risk=high', 'pay', 'submit']
[MCP 阶段2 恢复] status=completed | 重放安全步骤=4 | order_submitted=True | total=$103.20

=== [阶段 C] 通过 MCP 查询 SQLite 自愈缓存遥测统计 ===
[MCP 缓存统计] {"cached_entries": 5, "total_hits": 0, "total_heals": 5, "audit_events": 5}
```

</details>

---

## 🧩 三大使用与集成方式

### 方式一：分阶段 CLI 演练（支持 DeepSeek / 本地 Ollama 9B / Mock）

```powershell
# Step 1：单文件 DOM 蒸馏与自愈内核基线
.\.venv\Scripts\python.exe step1_browser_guard_agent.py --setup-demo

# Step 2：Playwright 真实可视化浏览器 + ARIA 快照
.\.venv\Scripts\python.exe -m browser_guard.cli --setup-demo --headed --slow-mo 400

# Step 3：SQLite 双选择器缓存 3 阶段闭环（支持 --model qwen3.5:9b 切换本地 Ollama）
.\.venv\Scripts\python.exe -m browser_guard.cli --verify-step3 --headed

# Step 4：LangGraph interrupt() 审批恢复（加 --hitl-mode prompt 可在终端交互输入 approve/reject）
.\.venv\Scripts\python.exe -m browser_guard.cli --verify-step4 --headed
```

### 方式二：官方 MCP Server（接入 Cursor / Claude Desktop / DeepSeek Harness）

[browser_mcp_server.py](browser_mcp_server.py) 基于官方 `mcp` SDK 通过 `stdio` 暴露 **4 个强类型工具**：

| MCP 工具名称 | 核心参数 | 功能描述与工程边界 |
| :--- | :--- | :--- |
| `extract_dynamic_page` | `url`, `wait_selector`, `include_aria`, `max_text_chars` | 启动 Chromium 完成 JS 水合，提取正文/表格/ARIA 与 `[WEB-MCP-xxxx]` 引用就绪证据卡 |
| `distill_page_elements` | `url`, `wait_selector`, `include_aria` | 对目标网页执行计算样式可见性过滤，返回 `[1]..[N]` 可交互元素目录与坐标 |
| `run_guarded_browser_task` | `url`, `steps_json`, `thread_id`, `hitl_decision` | 执行带自愈与 `interrupt()` 门控的任务，支持两阶段 `pause` 挂起与跨调用 `approve`/`reject` |
| `get_healing_cache_stats` | `page_key`, `cache_db_path` | 查询 SQLite 自愈缓存条目数、零 Token 命中次数与审计事件统计 |

<details>
<summary>🔌 展开查看：通用 MCP 宿主 <code>mcpServers</code> 配置示例（详见 <code>mcp_config.example.json</code>）</summary>

```json
{
  "mcpServers": {
    "browserguard-agent": {
      "command": "D:/编程项目/BrowserGuard-Agent/.venv/Scripts/python.exe",
      "args": ["D:/编程项目/BrowserGuard-Agent/browser_mcp_server.py"],
      "cwd": "D:/编程项目/BrowserGuard-Agent",
      "env": {
        "PYTHONIOENCODING": "utf-8",
        "DEEPSEEK_API_KEY": "YOUR_DEEPSEEK_API_KEY"
      }
    }
  }
}
```

</details>

### 方式三：与 DeepResearch-Agent 跨项目委托联动（读/写双平面解耦）

当 **DeepResearch-Agent（读平面）** 遇到首屏为空骨架的客户端 JS/SPA 网页时，无需重复集成重型浏览器依赖，只需通过 [`DeepResearchBrowserMCPBridge`](browser_guard/mcp_client_demo.py#L79-L141) 一行调用即可获得可直接注入引用门禁的结构化证据：

```python
from browser_guard.mcp_client_demo import DeepResearchBrowserMCPBridge

bridge = DeepResearchBrowserMCPBridge()
result = bridge.extract_dynamic_page("http://127.0.0.1:xxxx/research_dynamic_report")
evidence_card = result["citation_ready_record"]  # 可直接注入 DeepResearch Citation Gate
```

端到端 MCP 委托闭环联调命令：
```powershell
.\.venv\Scripts\python.exe -m browser_guard.mcp_client_demo
```

---

## 📊 20 场景前端突变基准评测

项目内置了自动化多类别前端突变评测框架（[`browser_guard/benchmark.py`](browser_guard/benchmark.py)），在真实 Chromium 与本地突变靶场（`S01`–`S20`）上对比 **Naive Playwright 基线**、**BrowserGuard 冷启动自愈（`deepseek:deepseek-chat`）** 与 **SQLite 缓存热回放**：

### 一、核心实测总表（见 [`benchmarks/step6_benchmark_report.md`](benchmarks/step6_benchmark_report.md)）

| 评测系统 / 阶段 | 任务成功率 | 平均 DOM 压缩率 | 自愈动作数 | 累计 LLM Tokens | 相对冷自愈 Token 节省率 | HITL Precision / Recall | 平均单场景耗时 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Naive Playwright 基线**（固定 v1 选择器） | 0.0% (0/20) | 0.00% | 0 | 0 | — | 0.0% / 0.0% | 26.9 ms |
| **BrowserGuard-Agent（阶段 1：冷启动自愈）** | **100.0%** (20/20) | **96.92%** | 40 | 17,364 | — | **100.0% / 100.0%** (`TP=15, FP=0`) | 1,083.2 ms |
| **BrowserGuard-Agent（阶段 2：SQLite 缓存热回放）** | **100.0%** (20/20) | **96.92%** | 0 | **0** | **100.0%** | **100.0% / 100.0%** (`TN=5, FN=0`) | **99.3 ms** |

### 二、四大突变类别拆解与已知边界（Limitations）

- **DOM ID / Class 哈希重构（`S01`–`S05`）**：Naive `0.0%` → 自愈与热回放均 `100.0%`，平均 DOM 压缩率 `96.54%`，高危拦截准确率 `100.0%`。
- **DOM 嵌套重组与高噪音注入（`S06`–`S10`）**：Naive `0.0%` → 自愈与热回放均 `100.0%`，平均 DOM 压缩率 `97.80%`，高危拦截准确率 `100.0%`。
- **CSS 隐藏蜜罐与干扰按钮（`S11`–`S15`）**：剥离 `.bot-honeypot-cloak` 隐藏陷阱并抗同屏干扰按钮，自愈与热回放均 `100.0%`，平均 DOM 压缩率 `96.81%`。
- **纯安全低风险动作零误报对照（`S16`–`S20`）**：5 组筛选/保存/检索安全工作流 `100.0%` 放行无误拦。

> **评测口径与工程边界说明**：上述 20 场景为面向“前端发生 DOM 突变后恢复能力”的本地受控评测集，改版后控件仍保留基础 `aria-label` 或可读按钮文案；在**无文本纯 SVG 图标按钮、跨源 Shadow DOM / `iframe` 隔离节点、或不含显式英文风险词的中文隐晦扣款文案**场景下，纯文本 DOM 蒸馏与关键词规则门控存在准确率下降边界（后续演进方向为结合内置 SoM 视觉坐标接入多模态 VLM 联合定位与语义风险分类器）。

### 一键复现全量基准评测

```powershell
# 运行 DeepSeek Live 20 场景完整评测（自动刷新 benchmarks/ 报告与 JSON 产物）
.\.venv\Scripts\python.exe -m browser_guard.benchmark --mode live

# 离线零外部调用基线快速检查
.\.venv\Scripts\python.exe -m browser_guard.benchmark --mode mock
```

---

## 📂 项目结构

```text
BrowserGuard-Agent/
├── browser_guard/                  # 核心浏览器执行与编排包
│   ├── __init__.py                 # 包导出与版本信息（v0.6.0）
│   ├── models.py                   # InteractiveElement / DistillationReport / ActionStep 数据模型
│   ├── sandbox_server.py           # 本地演练靶场（/checkout_v2, /research_dynamic_report, /bench/S01..S20）
│   ├── distiller.py                # 实时计算样式过滤、ARIA 快照与 Set-of-Mark 视觉标注
│   ├── engine.py                   # Playwright Chromium 会话封装与 CSS->XPath 双路解析执行
│   ├── guard.py                    # 确定性高危风险分类器与 HITL 安全门控
│   ├── healer.py                   # DeepSeek / Ollama / Mock 语义定位与双选择器唯一性校验合成
│   ├── cache.py                    # SQLite + JSON 双写持久化缓存与自愈审计日志
│   ├── graph.py                    # LangGraph StateGraph + SqliteSaver + interrupt() 状态机与回滚
│   ├── cli.py                      # Step 2 ~ Step 4 命令行验证入口
│   ├── mcp_client_demo.py          # Step 5 MCP 跨项目客户端桥接（DeepResearchBrowserMCPBridge）与联调
│   └── benchmark.py                # Step 6 20 场景突变基准评测器与报告生成器
├── benchmarks/
│   ├── step6_benchmark_report.md   # 20 场景实测对比报告（Markdown）
│   └── step6_benchmark_results.json  # 20 场景逐项完整 JSON 遥测
├── docs/
│   ├── assets/architecture.svg     # 系统架构与状态机流转图
│   └── RESUME_AND_INTERVIEW.md     # 简历 STAR 模板与 9 道高频面试答辩手册
├── browser_mcp_server.py           # 官方 MCP 服务端（stdio，暴露 4 个强类型工具）
├── step1_browser_guard_agent.py    # Step 1 单文件内核基线留档
├── mcp_config.example.json         # 标准 MCP 宿主接入配置模板
├── .env.example                    # 环境变量配置模板（安全无密钥）
└── requirements.txt                # 核心工程依赖清单
```

---

## 🔒 合规与安全边界声明

- **凭据安全**：所有 API 密钥均通过 `.env` 或环境变量注入，严格隔离于源码、命令行与测试报告之外（`.gitignore` 默认屏蔽 `.env`、`.vscode/`、`demo_sandbox/` 与 `*.db`）。
- **本地隔离演练**：本项目全部验证与 20 场景基准均运行于本地 `LocalStagingServer`，**不包含任何真实商业站点爬虫、代理池或 CAPTCHA / 人机验证绕过逻辑**。
