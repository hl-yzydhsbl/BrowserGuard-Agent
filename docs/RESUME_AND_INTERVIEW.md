# BrowserGuard-Agent 简历 STAR 法则模板与高频面试答辩手册

> 本文档中所有 BrowserGuard-Agent 量化指标均来自 `benchmarks/step6_benchmark_results.json` 与 `step5` 真实本地联调输出；若与 `DeepResearch-Agent` 联合陈述，请将方括号 `[待补 DeepResearch 实测值]` 替换为你另一个仓库的实测数据，严禁虚构指标。

---

## 一、可直接放入简历的 STAR 项目经历模板

### 版本 A：BrowserGuard-Agent 独立精简版（3–4 行，高密度量化）

**BrowserGuard-Agent —— 自愈型浏览器执行 Agent 与 MCP 动作平面**  
*核心技术栈：Python、Playwright (Chromium)、LangGraph (`SqliteSaver`/`interrupt`)、SQLite、MCP (stdio)、DeepSeek API / Ollama (`qwen3.5:9b`)*
- **Context / Task**：针对传统 Playwright 自动化脚本在前端 UI 改版后即失效、全量 HTML 输入大模型上下文成本高、且缺乏高危操作（支付/提交/删除）安全防护的工程痛点，设计并实现了“感知蒸馏—语义自愈—持久化缓存—HITL 门控”闭环浏览器 Agent。
- **Action**：
  1. 基于 Playwright `aria_snapshot` 与浏览器实时计算样式（`getComputedStyle` + `getBoundingClientRect`）构建 DOM 蒸馏器，剥离隐藏蜜罐（`.bot-honeypot-cloak`）与冗余装饰节点，输出极简 `[1]..[N]` 交互清单与 Set-of-Mark 视觉坐标。
  2. 设计“SQLite 双选择器缓存（CSS 优先 + XPath 兜底）+ LLM 索引自愈”分级定位机制，仅在缓存缺失或匹配唯一性失效时调用 DeepSeek / 本地 `qwen3.5:9b` 重新定位并写回审计库，支持二次执行 0 Token 热回放。
  3. 基于 LangGraph `StateGraph` + `SqliteSaver` 实现持久化状态机，在执行高危写入动作前通过原生 `interrupt()` 挂起并落盘 `thread_id`，支持跨进程恢复审批或拒绝后自动重置浏览器页面与状态机回滚。
  4. 通过官方 MCP `stdio` 协议封装为 [browser_mcp_server.py](../browser_mcp_server.py)，解决引擎日志污染 JSON-RPC 流与跨调用无状态页面重放问题。
- **Result**：在自建 20 场景前端突变基准集（哈希 ID 重构、DOM 深层嵌套、CSS 隐藏蜜罐及纯安全对照）实测中，Naive 固定选择器基线成功率 **0.0% (0/20)**，本系统冷自愈与热回放任务成功率均达 **100.0% (20/20)**；平均 DOM 压缩率 **96.92%**；热回放阶段实现 **0 LLM Tokens（节省率 100.0%）** 且单场景均值耗时从 **1,083.2 ms 降至 99.3 ms（提速约 10.9x）**；高危 HITL 拦截 **Precision 100.0% / Recall 100.0%（15 拦 0 误报）**。

---

### 版本 B：双项目架构联动版（凸显“读写分离 + MCP 生态”系统思维）

**双平面 AI Agent 架构：DeepResearch-Agent（读平面） × BrowserGuard-Agent（写平面）**
- **架构亮点**：将负责深度检索与报告生成的 **DeepResearch-Agent** 与负责真实浏览器执行与安全门控的 **BrowserGuard-Agent** 按“读写分离”解耦；当读平面遇到静态 HTTP 请求返回空骨架的 JS/SPA 网页时，通过 `DeepResearchBrowserMCPBridge` 经标准 MCP `stdio` 协议按需委托写平面渲染水合，实测可将静态抓取无法识别的 SPA 指标页以 **98.01%** DOM 压缩率抽取并生成可直接注入引用门控的 `[WEB-MCP-xxxxxxxx]` 证据卡，避免在多个 Agent 中重复维护重型浏览器依赖。

---

## 二、8 道高频面试追问与标准答辩思路

### Q1：为什么不直接把整页 HTML 传给大模型找元素，而要做 DOM 蒸馏？
- **答辩要点**：
  1. **成本与窗口上限**：真实业务页面通常包含大量内联 SVG、埋点脚本、营销侧边栏与不可见容器（本地靶场约 `25KB–36KB`），直接塞入上下文既昂贵又极易分散注意力。
  2. **安全性（蜜罐过滤）**：静态正则或纯 HTML 解析无法识别仅靠外部 CSS 类（如 `.bot-honeypot-cloak { display: none !important; }`）隐藏的蜜罐陷阱；我们在真实 Chromium 中通过计算样式与包围盒尺寸过滤，只向模型暴露 `[1]..[N]` 真实可见可交互元素（实测平均压缩 **96.92%**）。
  3. **索引级输出防幻觉**：让模型只输出整型编号 `{"id": N}`，不让模型自己手写脆弱的长 CSS 路径，后续由确定性代码结合 Playwright 唯一性校验合成稳定选择器。

### Q2：模型定位出 `[id]` 之后，为什么不直接用 `nth` 点击，还要合成 CSS + XPath 双选择器写进 SQLite？
- **答辩要点**：
  1. **`[id]` 只对当前瞬时快照有效**：只要用户滚动、弹窗刷新或跨会话重放，编号就会变化。
  2. **抗后续小改版与跨会话零 Token 回放**：合成选择器按“语义稳定优先级”（`data-testid` > `data-action` > `name` > `aria-label` > `id` > 位置 XPath）经过 Playwright 实时 `count_visible == 1` 严格校验，同时存储 CSS 与 XPath 到 SQLite。下次跑同一流程时优先验证 CSS、失败再用 XPath 兜底，两者均有效即 **0 LLM Token** 完成执行（平均耗时从 `1083.2ms` 降到 `99.3ms`）。

### Q3：如何保证选择器“写死在缓存里”不会随着时间推移变成脏缓存导致点错按钮？
- **答辩要点**：
  1. 我们在 `engine.resolve_cached_entry()` 和 `execute_cached_action()` 里做了**双重要求**：不仅要求选择器存在，还要求在当前真实渲染页面的**可见匹配数量严格等于 `1`**（`== 0` 视为失效、`> 1` 视为歧义）。
  2. 一旦发生前端改版导致旧选择器失效或产生歧义，系统立即自动降级进入大模型自愈节点，将新选择器覆盖写回 `selector_entries`，同时向 `healing_audit_log` 追加一条不可变审计记录（记录旧选择器、新双选择器、消耗 Token 与原因）。

### Q4：LangGraph 的 `interrupt()` 挂起恢复和自己在终端写 `input()` 阻塞有什么本质区别？
- **答辩要点**：
  1. **`input()` 只能单进程内存阻塞**：一旦 Web 请求超时、用户关掉终端或服务重启，整条执行上下文直接丢失。
  2. **`interrupt()` + `SqliteSaver` 支持跨进程、跨时间持久化恢复**：命中高危风险信号时，LangGraph 自动把当前 `step_idx`、`history`、风险载荷完整序列化到 SQLite 并绑定 `thread_id`；外部系统可以在几分钟甚至几小时后用新进程加载同一 `thread_id`，通过 `Command(resume=...)` 精准恢复。
  3. **两个工程坑点**：① Playwright `Page`/浏览器句柄不可序列化，不能放入 `BrowserGuardState`，只能通过闭包注入图节点；② LangGraph 恢复断点时会重跑触发 `interrupt()` 的节点，因此我们在 `hitl_approval` 节点 `interrupt()` 之前严禁修改任何浏览器页面状态。

### Q5：当人类在 `interrupt()` 节点点击 `reject`（拒绝）时，你的状态回滚怎么做的？
- **答辩要点**：
  - 做到**图状态机 + 真实浏览器页面双重回滚**：`risk_gate` 会在真正 `click()` 之前就拦下高危操作，所以支付请求根本还没发出去；当收到人类 `reject` 时，图路由进入 `rollback_state` 节点，先记录 `pre_rollback_state`（已填邮箱、已选优惠券等）作为审计凭证，然后驱动浏览器重新 `navigate(target_url)` 清空未提交的表单和临时优惠状态，同时将图状态置为 `rolled_back=True, status="rolled_back"` 落盘到检查点。

### Q6：封装成 MCP Server 过程中遇到过哪些真实工程坑？怎么解决的？
- **答辩要点**：
  1. **stdio 协议管道污染坑**：MCP `stdio` 模式把标准输出 `stdout` 专用于传输 JSON-RPC 帧，而 `browser_guard` 内部引擎与 LangGraph 节点原本有 `print()` 日志。我们实现了 `_protect_mcp_stdout()` 上下文管理器，在工具执行期间把 `stdout` 临时重定向到 `stderr`，彻底隔离协议帧与日志。
  2. **无状态 MCP 调用下的 LangGraph 恢复态与页面对齐问题**：一次 MCP 工具返回 `interrupted_for_hitl` 后当前浏览器会话生命周期通常已结束；第二次独立 MCP 调用传入 `thread_id` 与 `approve` 时，服务端从 SQLite 检查点读取 `history` 里标记为 `not_required` 的安全前置动作，调用 `_replay_safe_prelude_on_fresh_page()` 在新浏览器里自动重放填表与优惠券应用，确认页面金额一致后再执行 `Command(resume=...)` 完成支付点击。

### Q7：为什么不用全交给大模型去判断某一步“危不危险”，而要用确定性风险门控？
- **答辩要点**：
  - **大模型存在概率性漏判且可能被网页提示词注入（Prompt Injection）诱导**。我们的 `risk_gate` 放在 `execute_action` 之前，由确定性规则直接从真实浏览器 DOM 读取 `innerText`、`id`、`aria-label`、`data-testid`、`data-risk` 并结合 `intent` 扫描高危动词。在 20 场景基准（含 15 个高危 + 5 个纯安全对照）中实测 **Precision 100.0% / Recall 100.0%**，既不漏放支付/删库，也不误拦正常筛选和保存草稿。

### Q8：为什么还要专门写一个 `20 场景前端突变 Benchmark`？它的评价维度是怎么设计的？
- **答辩要点**：
  - 只跑通一两个 Demo 没法证明鲁棒性和经济性。我们在本地可控靶场里构建了 4 类代表性前端突变（ID/Class 哈希随机化、DOM 深层嵌套+高噪音、CSS 隐藏蜜罐+同屏干扰按钮、纯安全零误报对照），在完全相同的真实 Chromium 环境下把 **Naive 脚本 vs. 冷启动自愈 vs. 缓存热回放** 同台对比，从而用硬数据同时证明三件事：**抗改版恢复能力（0% → 100%）**、**长程成本优化（96.92% DOM 压缩 + 100% 热回放 Token 节省 + 10.9x 延迟下降）**以及 **安全零妥协（100% Precision/Recall）**。

### Q9：你这 20 个突变场景都是 100%，是不是测试集太简单、自己出题自己做？
- **答辩要点**（主动坦诚边界，反而极显工程成熟度）：
  - “确实需要客观区分：**DOM 96.92% 压缩率、缓存热回放 0 Token 与 10.9x 提速、以及 LangGraph 跨进程恢复回滚**，这些属于架构机制带来的真实物理收益；而 `100%` 的自愈与拦截命中率，前提是在我们的受控靶场中，改版元素虽然打乱了 ID 与 DOM 嵌套、加了隐藏蜜罐，但仍保留了基础 `aria-label` / 按钮语义文本与规范高危标识。”
  - “如果放到更恶劣的真实边界上——例如**纯 SVG 图标无文字按钮**、**同屏多个近似文案按钮**、**跨源 `iframe`/Shadow DOM** 或**不含标准关键词的中文隐晦扣款文案**——纯文本 DOM 蒸馏+规则门控准确率一定会往下掉。我的演进方案是在现有 `--som-overlay` 视觉边框和 `bbox` 基础上接入多模态 VLM 做视觉-DOM 联合接地，并在规则门控外补充轻量级风险意图分类器。”
