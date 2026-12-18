# BrowserGuard-Agent：高可靠自愈型浏览器动作平面与双项目 MCP 架构

> **具备 DOM/ARIA 语义蒸馏、CSS + XPath 双选择器自愈、SQLite 零 Token 热回放、LangGraph 原生 `interrupt()` 人工审批与状态回滚，以及标准 Model Context Protocol (MCP) 跨项目委托能力的企业级浏览器自动化 Agent。**

---

## 一、核心工程定位与双平面（Dual-Plane）架构

在真实生产级 AI Agent 系统中，**“资料调研与信息核验”**与**“真实浏览器副作用写入”**应当严格解耦：

- **DeepResearch-Agent（读 / 研究平面）**：负责多跳查询拆解、混合检索、知识缺口反思与确定性引用门控；当遇到纯 HTTP 静态请求无法获取的动态 JS / SPA 网页时，按需通过标准 MCP 协议向上下游发单。
- **BrowserGuard-Agent（写 / 交互平面，本仓库）**：接管真实 Chromium 浏览器生命周期，专注解决传统浏览器自动化脚本“**前端一改版就全挂、全量 HTML 喂给大模型太贵、大模型产生幻觉直接误付款**”三大痛点，并通过 [browser_mcp_server.py](browser_mcp_server.py) 对外暴露为标准 MCP 工具箱。

```mermaid
flowchart LR
    DR["DeepResearch-Agent / 通用 MCP 宿主\n(DeepSeek Harness · Cursor · Claude Desktop)"]
    MCP["BrowserGuard MCP Server\n(browser_mcp_server.py · stdio JSON-RPC)"]
    READ["动态页抓取与 DOM 蒸馏\nextract_dynamic_page / distill_page_elements"]
    CACHE["SQLiteSelectorCache\n(CSS + XPath 双选择器 · 0 Token 热回放)"]
    HEAL["语义自愈引擎\nDeepSeek API / 本地 Ollama qwen3.5:9b"]
    LG["LangGraph + SqliteSaver 状态机\ninterrupt() 断点挂起与状态回滚"]
    PW["Playwright Chromium 真实引擎\n计算样式可见性过滤 · ARIA 快照 · SoM 标注"]

    DR -->|"静态抓取空骨架 -> 委托抓动态 JS 页"| MCP
    DR -->|"下发带风险评估的网页动作计划"| MCP
    MCP --> READ
    MCP --> LG
    LG -->|"缓存命中 (0 Token)"| CACHE
    LG -->|"缓存失效 -> 仅传蒸馏清单"| HEAL
    HEAL -->|"校验唯一性后写入双选择器"| CACHE
    LG -->|"高危 pay/submit/delete -> 挂起 wait approval"| DR
    READ --> PW
    LG --> PW
```

---

## 二、20 场景前端突变基准评测实测数据（DeepSeek Live）

基于真实 Playwright Chromium + 本地 HTTP 突变演练靶场（[sandbox_server.py](browser_guard/sandbox_server.py) 与 [benchmark.py](browser_guard/benchmark.py)），在 **20 个前端突变场景（覆盖 4 大突变类别：`S01`–`S20`）** 上实测对比 **Naive Playwright 固定选择器基线** 与 **BrowserGuard-Agent（`deepseek:deepseek-chat`）**，详细逐项数据见 [step6_benchmark_report.md](benchmarks/step6_benchmark_report.md)：

| 评测系统 / 阶段 | 任务成功率 | 平均 DOM 压缩率 | 自愈动作数 | 累计 LLM Tokens | 相对冷自愈 Token 节省率 | 高危 HITL 精确率 (Precision) | 高危 HITL 召回率 (Recall) | 平均单场景耗时 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Naive Playwright 基线**（固定 v1 选择器） | 0.0% (0/20) | 0.00% | 0 | 0 | — | 0.0% | 0.0% | 26.9 ms |
| **BrowserGuard-Agent（阶段 1：冷启动自愈）** | **100.0%** (20/20) | **96.92%** | 40 | 17,364 | — | **100.0%** | **100.0%** | 1,083.2 ms |
| **BrowserGuard-Agent（阶段 2：SQLite 缓存热回放）** | **100.0%** (20/20) | **96.92%** | 0 | **0** | **100.0%** | **100.0%** | **100.0%** | **99.3 ms** |

### 四大突变类别实测拆解
- **DOM ID / Class 哈希重构（`S01`–`S05`）**：Naive 成功率 `0.0%` → 自愈与热回放均 `100.0%`，平均 DOM 压缩率 `96.54%`，高危拦截准确率 `100.0%`。
- **DOM 嵌套重组与高噪音注入（`S06`–`S10`）**：Naive 成功率 `0.0%` → 自愈与热回放均 `100.0%`，平均 DOM 压缩率 `97.80%`，高危拦截准确率 `100.0%`。
- **CSS 隐藏蜜罐与干扰按钮（`S11`–`S15`）**：通过浏览器实时 `getComputedStyle` 剥离 `.bot-honeypot-cloak` 隐藏陷阱并抗同屏干扰按钮，自愈与热回放均 `100.0%`，平均 DOM 压缩率 `96.81%`。
- **纯安全低风险动作零误报对照（`S16`–`S20`）**：5 组纯筛选/保存/检索安全工作流 `100.0%` 放行无误拦（`TP=15, FP=0, FN=0, TN=5`，Precision `100.0%` / Recall `100.0%`）。

### 评测口径与已知边界（Limitations）
1. **受控专项突变集定位**：上述 20 场景为针对“前端发生 DOM 突变后恢复能力”的本地受控基准集（每个场景预设 2 个失效选择器 + 1 个稳定选择器），`0.0%` 仅代表传统固定脚本在对应已突变场景下的端到端恢复率为 0，而非常规未改版页面的运行表现。
2. **语义文本依赖边界**：本评测集改版后的元素仍保留基础 `aria-label` 或可读按钮文案；面对纯 SVG 无文本图标按钮、跨源 Shadow DOM / `iframe` 隔离节点，或同屏强视觉歧义控件时，纯文本 DOM 蒸馏定位准确率会下降。
3. **风险关键词覆盖与演进方向**：当前 `risk_gate` 以确定性中英文/属性关键词校验为主，在中文隐晦高危文案（如不含显式英文风险词的“确认扣款”）上存在漏判风险；后续演进计划为结合已内置的 SoM 截图坐标接入多模态 VLM 联合接地，并升级为“语义小模型初筛 + 确定性规则兜底”的双重安全网关。

---

## 三、核心工程特性

1. **真实计算样式 DOM 蒸馏与 ARIA + SoM 联合感知**（[distiller.py](browser_guard/distiller.py)）
   - 基于 Playwright `locator.aria_snapshot()` 与页面实时 `getComputedStyle` / `getBoundingClientRect` 过滤不可见节点与 `.bot-honeypot-cloak` 蜜罐陷阱，剥离冗余 SVG/侧边栏噪音，将 `25KB–36KB` 原始 HTML 压缩为极简 `[1]..[N]` 交互清单（平均压缩率 **96.92%**），支持可选 Set-of-Mark (`--som-overlay`) 页面高亮编号。
2. **双选择器自愈与 SQLite 零 Token 热回放缓存**（[healer.py](browser_guard/healer.py)、[cache.py](browser_guard/cache.py)）
   - 仅当缓存选择器缺失或可见匹配数量 `!= 1` 时唤醒模型做索引定位；通过 Playwright 实时唯一性校验合成 **CSS + XPath 双选择器**（优先 `data-testid` / `data-action` / `name` / `aria-label` 等语义属性），落盘至 SQLite（`selector_entries` + `healing_audit_log` + JSON 镜像）；再次执行时 **0 LLM 调用、0 Token**（平均单场景仅 `99.3 ms`，相比冷自愈提速约 `10.9x`）。
   - 同时支持 **DeepSeek API（`deepseek-chat`）**、**本地 Ollama（如 `qwen3.5:9b`，已内置 `<think>` 推理标签清洗）** 与 **离线 `--mock` 语义打分基线**。
3. **LangGraph `interrupt()` 断点门控与真实状态回滚**（[graph.py](browser_guard/graph.py)）
   - 采用 7 节点持久化状态机（`prepare_step -> resolve_or_heal -> risk_gate -> hitl_approval -> execute_action / rollback_state -> finalize`）+ `SqliteSaver` 检查点落盘。
   - 不可序列化的 Playwright 实例通过闭包注入状态机；命中 `pay`/`submit`/`delete`/`transfer`/`data-risk="high"` 等风险信号时触发原生 `interrupt()` 挂起，支持跨进程按 `thread_id` 加载恢复（`approve` 完成写入，或 `reject` 触发浏览器页面重置与状态机双重回滚）。
4. **标准 MCP Server 与 `DeepResearch-Agent` 跨项目委托**（[browser_mcp_server.py](browser_mcp_server.py)、[mcp_client_demo.py](browser_guard/mcp_client_demo.py)）
   - 基于官方 `mcp` SDK（stdio 传输）对外暴露 `extract_dynamic_page`、`distill_page_elements`、`run_guarded_browser_task`、`get_healing_cache_stats` 4 个标准工具；内置 `_protect_mcp_stdout()` 重定向引擎日志防止污染 JSON-RPC 流，并在无状态恢复时通过前置安全动作重放保证 DOM 一致性。

---

## 四、目录结构

```text
BrowserGuard-Agent/
├── browser_guard/
│   ├── __init__.py          # 核心包导出与版本定义（v0.6.0）
│   ├── models.py            # InteractiveElement / DistillationReport / ActionStep 数据契约
│   ├── sandbox_server.py    # 本地真实 HTTP 演练靶场（/checkout_v2, /research_dynamic_report, /bench/S01..S20）
│   ├── distiller.py         # 计算样式可见性过滤、ARIA 快照与 Set-of-Mark 标注
│   ├── engine.py            # Playwright Chromium 引擎封装与 CSS->XPath 双路解析执行
│   ├── guard.py             # 确定性高危风险分类器与 HITL 安全点击门控
│   ├── healer.py            # DeepSeek / Ollama / Mock 语义定位与双选择器唯一性校验合成
│   ├── cache.py             # SQLite + JSON 双写持久化选择器缓存与自愈审计日志
│   ├── graph.py             # LangGraph StateGraph + SqliteSaver + interrupt() 状态机与回滚
│   ├── cli.py               # Step 2 ~ Step 4 命令行入口与遥测输出
│   ├── mcp_client_demo.py   # Step 5 MCP 跨项目客户端桥接（DeepResearchBrowserMCPBridge）与联调验证
│   └── benchmark.py         # Step 6 20 场景前端突变基准评测器与报告生成器
├── benchmarks/
│   ├── step6_benchmark_report.md   # 20 场景实测对比报告（Markdown）
│   └── step6_benchmark_results.json  # 20 场景逐项完整 JSON 遥测
├── docs/
│   └── RESUME_AND_INTERVIEW.md     # 简历 STAR 法则条目与高频面试追问标准答辩手册
├── browser_mcp_server.py    # Step 5 标准 MCP 服务端入口（stdio）
├── step1_browser_guard_agent.py  # Step 1 单文件内核（教学与快速基线留档）
├── mcp_config.example.json  # 标准 MCP 宿主（Claude Desktop / Cursor / DeepSeek Harness）接入模板
├── .env.example             # 环境变量模板（切勿提交包含真实密钥的 .env）
└── requirements.txt         # 核心工程依赖清单
```

---

## 五、快速上手与本地复现

### 1. 环境准备（Windows PowerShell）

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium

# 复制环境变量模板并填入你的 DeepSeek API Key（若使用本地 Ollama 或 --mock 可跳过填 Key）
Copy-Item .env.example .env
```

### 2. 分阶段一键验证命令

```powershell
# Step 1：单文件 DOM 蒸馏与自愈内核验证
.\.venv\Scripts\python.exe step1_browser_guard_agent.py --setup-demo

# Step 2：Playwright 真实可视化浏览器 + ARIA 快照 + DeepSeek 自愈
.\.venv\Scripts\python.exe -m browser_guard.cli --setup-demo --headed --slow-mo 400

# Step 3：DeepSeek / Ollama (qwen3.5:9b) + SQLite 双选择器缓存 3 阶段闭环
.\.venv\Scripts\python.exe -m browser_guard.cli --verify-step3 --headed
# 切换本地 Ollama 9B 模型：
# .\.venv\Scripts\python.exe -m browser_guard.cli --verify-step3 --model qwen3.5:9b

# Step 4：LangGraph SqliteSaver + 原生 interrupt() 跨实例恢复与拒绝回滚验证
.\.venv\Scripts\python.exe -m browser_guard.cli --verify-step4 --headed

# Step 5：BrowserGuard MCP Server 动态 JS 抓取委托 + 跨 MCP 调用 HITL 验证
.\.venv\Scripts\python.exe -m browser_guard.mcp_client_demo

# Step 6：20 场景前端突变基准全量实测（自动更新 benchmarks/ 报告）
.\.venv\Scripts\python.exe -m browser_guard.benchmark --mode live
# 离线零外部 API 抽检/基线对比：
# .\.venv\Scripts\python.exe -m browser_guard.benchmark --mode mock
```

### 3. 作为 MCP Server 接入通用宿主或 DeepResearch-Agent

- **方式 A（标准 MCP 宿主配置）**：参考 [mcp_config.example.json](mcp_config.example.json)，将 `command` 与 `args` 填入 `DeepSeek Harness`、`Cursor` 或 `Claude Desktop` 的 MCP 配置中，即可一次性发现并调用全部 4 个工具。
- **方式 B（Python Agent 一行桥接）**：
  ```python
  from browser_guard.mcp_client_demo import DeepResearchBrowserMCPBridge

  bridge = DeepResearchBrowserMCPBridge()
  result = bridge.extract_dynamic_page("http://127.0.0.1:xxxx/research_dynamic_report")
  evidence_card = result["citation_ready_record"]  # 可直接注入 DeepResearch Citation Gate
  ```

---

## 六、工程演进里程碑（Step 1 ~ Step 6）

- [x] **Step 1**：DOM 蒸馏、语义选择器自愈与确定性 HITL 门控单文件内核
- [x] **Step 2**：`browser_guard/` 包重构、真实 Playwright Chromium 引擎与 ARIA 无障碍树快照
- [x] **Step 3**：DeepSeek / 本地 `qwen3.5:9b` 语义+视觉坐标定位与 SQLite CSS/XPath 双选择器缓存
- [x] **Step 4**：LangGraph `StateGraph` + `SqliteSaver` 检查点、`interrupt()` 断点挂起与拒绝回滚
- [x] **Step 5**：`browser_mcp_server.py` 标准 MCP 服务端封装与 `DeepResearch-Agent` 动态 JS 抓取委托联调
- [x] **Step 6**：20 场景前端突变基准评测、GitHub 开源整理与双项目简历/面试材料打包

---

## 七、合规与安全边界声明

本项目所有演练与基准测试均运行于本地自建 HTTP 靶场（`LocalStagingServer`），**不包含任何真实站点爬虫、反爬探测、代理池或 CAPTCHA / Turnstile / 人机验证绕过逻辑**，旨在聚焦研究 AI Agent 的 DOM 语义压缩、自愈持久化、人工审批安全性与标准 MCP 协议工程化落地。
