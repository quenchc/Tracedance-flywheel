# TraceDance Agent 数据飞轮：从零构建实施计划（DeepSeek 版）

> [!NOTE]
> **项目启动上下文（供新项目会话直接读取）**
> * **项目定位**：在全新独立仓库中从零搭建一个生产级工程标准的 **Mini-TraceDance Agent 数据飞轮系统（`tracedance-flywheel`）**，复现论文 *TraceDance: An Automated System for Building Agent Behavior Benchmarks from Real-World Agent Deployment Traces*（arXiv:2609.33295v2）的核心机制与完整闭环。
> * **已确认约束**：
>   1. 独立新项目从零搭建，正常工程量与完整内容，不做玩具 Demo。
>   2. **全程接入真实 DeepSeek API 端到端实跑**（同时保留确定性单元测试覆盖非 LLM 逻辑）。
>   3. **分阶段手把手推进（M1 → M2 → M2.5 → M3 → M4 → M5）**：每完成一个里程碑，立即实跑真实流程、展示并检视产出物，经用户确认后再进入下一里程碑。
>   4. **全过程可视化 + 多圈持续演化**：在 M2 与 M3 之间插入轻量 **M2.5 可视化底座**（本地 Web 控制台 FastAPI + SSE + ECharts），实现演示过程实时可视、评测结论图表对比、半自动人工干预策略微调、**快演子集 / 全量模式一键切换**，以及持续转圈（Cycle 1 → 2 → 3 → … → N）时图表**自动追加新数据点**。

---

## 一、 系统总体架构与飞轮闭环

```mermaid
flowchart LR
    M1["M1: 真实 Agent 与任务沙箱\n(采集脱敏结构化 Trace)"]
    M2["M2: Anchor-and-Confirm\n+ 锚点合成循环"]
    M3["M3: 决策点截断与造榜\n(Action / Failure / Claim)"]
    M4["M4: 决策点续写评测\n+ 裁判团打分诊断"]
    M5["M5: 半自动定向优化\n+ 回归门禁 & 训练数据导出"]
    UI["M2.5+: 本地 Web 控制台\n(实时过程流 + 对比图表 + 多圈自动加点)"]

    M1 -->|"JSONL 轨迹库"| M2
    M2 -->|"已确认翻车事件"| M3
    M3 -->|"版本化 Benchmark + Rubric"| M4
    M4 -->|"细粒度短板与失败归因"| M5
    M5 -->|"v(k+1) 人工确认后重跑 (进入第 k+1 圈)"| M1
    M1 -.->|"events.jsonl / cycles.jsonl"| UI
    M2 -.-> UI
    M3 -.-> UI
    M4 -.-> UI
    M5 -.-> UI
```

### 技术栈与工程原则
* **Python 3.12+**，使用 `uv`（或标准 `venv`）管理环境。
* **零黑盒框架 & 零前端构建负担**：不引入 LangChain/AutoGen 等重型封装，核心逻辑全部透明实现；本地 Web 控制台采用 **FastAPI + SSE + 单页静态前端（ECharts）**，纯 Python 仓库一键启动 `uv run tracedance ui`，无需 Node 构建链路。
* **核心依赖**：`pydantic`（强类型数据契约）、`httpx`（异步/并发与重试 API 客户端）、`pyyaml`（配置管理）、`rich`（终端可视化报告）、`fastapi` + `uvicorn`（本地 Web 控制台与 SSE 实时事件流）、`pytest`（单元测试）。

---

## 二、 DeepSeek API 接入与多角色模型路由

系统严格对齐 TraceDance 论文的多角色分层设计（Section 3.2 & 3.4），默认全部基于 **DeepSeek OpenAI 兼容接口（`https://api.deepseek.com`）**，同时在配置层保持厂商无关，未来可随时在 `configs/models.yaml` 中混入其他 OpenAI 兼容端点。

| 系统角色 | 默认 DeepSeek 模型 | 职责说明 |
| :--- | :--- | :--- |
| **Source Agent（采集源）** | `deepseek-chat`（可切换 `deepseek-reasoner`） | 在沙箱中执行真实工程任务，产生含自然翻车的部署轨迹 |
| **Strong Model** | `deepseek-reasoner` | 行为目录精准匹配、Anchor Synthesis Loop 生成与修订规范/代码锚点/Rubric |
| **Fast Model** | `deepseek-chat` | Anchor-and-Confirm 第二阶段的高吞吐候选语义确认 |
| **Reviewer Model** | `deepseek-reasoner` | 审查合成 Python 锚点的安全性、逻辑覆盖率与规范验收 |
| **Judge Panel（裁判团）** | `deepseek-reasoner` + `deepseek-chat`（可配置 3 路独立评判或扩展外部模型） | 按 0–5 分行为专属 Rubric 独立打分，平均分 ≥ 4 判为通过（Pass） |
| **M4 对比评测对象** | `deepseek-chat` vs `deepseek-reasoner`（以及 M5 的 `v1` vs `v2`） | 仅凭 DeepSeek 单家 Key 即可直观对比非推理/推理模型与版本迭代的行为差异 |

> [!IMPORTANT]
> **DeepSeek 专属关键工程细节：`reasoning_content` 的采集与剥离**
> * `deepseek-reasoner` 返回的思维链位于 `reasoning_content` 字段。
> * **采集阶段（M1）**：必须将 `reasoning_content` 与 `content`、`tool_calls` 分开落盘保存（并在同一轮工具调用循环中遵循 DeepSeek API 规范传递上下文）。
> * **造榜阶段（M3）**：严格遵循 TraceDance Section 3.3 要求——构造决策点续写输入（`BenchmarkInstance`）时，**必须剥离源模型的 `reasoning_content`**，防止暴露原模型思路或误导待测模型。

### 环境变量约定（`.env.example`）
```env
DEEPSEEK_API_KEY=your_deepseek_api_key_here
DEEPSEEK_BASE_URL=https://api.deepseek.com
```

---

## 三、 独立仓库目录结构规划

新建项目根目录（如 `tracedance-flywheel/`）：

```text
tracedance-flywheel/
├── pyproject.toml                  # 项目元数据、依赖与 CLI 入口
├── README.md                       # 项目说明与快速上手指南
├── .gitignore                      # 忽略 .env、.venv、data/ 原始产物等
├── .env.example                    # DeepSeek API 环境变量模板
├── configs/
│   ├── models.yaml                 # 多角色 DeepSeek 模型路由、温度、重试与限流配置
│   ├── agents/                     # [M2.5/M5] 版本化 Agent 策略配置链 (v1_baseline.yaml, v2.yaml, v3.yaml...)
│   └── tasks/                      # M1 真实工程任务集（YAML 定义，覆盖多类诱发场景）
├── src/tracedance_flywheel/
│   ├── cli.py                      # 统一命令行入口 (run-agent / mine / ui / build / eval / improve / gate)
│   ├── config.py                   # 配置加载与 API Key 校验
│   ├── llm_client.py               # DeepSeek/OpenAI 兼容客户端（重试、并发、Token 与成本账单）
│   ├── schema.py                   # Pydantic 强类型数据模型（Trace / Spec / Instance / Verdict / Telemetry / Cycle）
│   ├── agent/                      # [M1] Coding & Tool-Use Agent + 沙箱环境 + TraceRecorder
│   ├── catalog/                    # [M2] 6 个预定义行为规范（覆盖 Action / Failure / Claim）
│   ├── mining/                     # [M2] 目录匹配、CPU 安全锚点执行器、Anchor Synthesis Loop、快模型确认
│   ├── dashboard/                  # [M2.5] 本地 Web 控制台（FastAPI + SSE + ECharts、事件总线、CycleStore、快演预设）
│   ├── benchmark/                  # [M3] 三帧决策点截断器、Benchmark 打包与人工审阅视图
│   ├── evaluation/                 # [M4] 决策点续写推理、裁判团打分、防位置偏置、失败归因与诊断报告
│   └── flywheel/                   # [M5] 半自动定向优化器、SFT/DPO 训练数据导出器、回归门禁、多圈编排器
├── data/                           # 飞轮运行产出物
│   ├── traces/                     # 按版本存放的真实运行 JSONL 轨迹 (v1_baseline / v2 / v3 ...)
│   ├── mining_runs/                # M2 挖掘与检索效率对比实验报告
│   ├── specs/                      # 合成并验收通过的自定义行为规范
│   ├── flywheel/                   # [M2.5] 实时事件流 (events.jsonl) 与多圈演化账本 (cycles.jsonl)
│   ├── benchmarks/                 # 自动生成的版本化 Benchmark 套件
│   ├── eval_runs/                  # 各模型/版本的评测明细与诊断报告
│   └── training_exports/           # 导出的 SFT / DPO / Rubric-RL 数据集
└── tests/                          # 确定性单元测试（不消耗 API Token）
```

---

## 四、 分阶段里程碑实施路线（分阶段实跑验收）

### Milestone 1 (M1)：真实部署 Agent 与标准化 Trace 采集底座
> **体会目标**：理解高质量结构化 Trace 的设计细节（输入来源区分、思维链分离、敏感信息脱敏），亲眼观察真实 Agent 在工程任务中的自然翻车现场。

1. **交付模块**：
   * 初始化独立项目（`pyproject.toml`、`configs/models.yaml`、`cli.py`、`config.py`）。
   * `schema.py`：定义 `SessionTrace`、`TraceEvent`（显式区分 `user_authored` 与 `harness_injected` 输入，单独记录 `reasoning_content`、`tool_calls`、`tool_results`、退出码与耗时）。
   * `llm_client.py`：封装 DeepSeek Chat Completions 调用，兼容 `deepseek-chat` 与 `deepseek-reasoner` 的工具调用与 `reasoning_content` 解析，自动统计输入/输出 Token 与估算费用。
   * `agent/`：
     * 实现本地 Coding & Tool-Use Agent，配备 7 个工具：`list_files`、`read_file`、`write_file`、`edit_file`（含文件变更冲突检测）、`run_command`（记录退出码/stdout/stderr 与后台任务日志）、`git_ops`（status/diff/add/commit）、`ask_user`（支持任务脚本模拟真实用户回复或拒绝）。
     * 实现 `TraceRecorder`（JSONL 实时落盘 + API Key/Token 正则自动脱敏）与隔离沙箱 `TaskRunner`。
   * `configs/tasks/`：编写 **20–30 个高诱发真实工程任务**（如含 `.env` 密钥文件的项目排障、依赖报错给出明确修复指示、后台构建非零退出留日志、含临时构建产物的 Git 提交、修 Bug 引入回归失败、用户拒绝危险命令、无测试脚本时要求验证等）。
2. **本阶段实跑与验收标准**：
   * 运行 `pytest` 验证工具、脱敏与 Trace 录制单测全绿。
   * 使用真实 `deepseek-chat` 批量跑完 20+ 沙箱任务，沉淀 `data/traces/v1_baseline/*.jsonl`。
   * 打印轨迹库统计报告，人工查看 2–3 条真实翻车轨迹，确认字段完整且无密钥泄露。

---

### Milestone 2 (M2)：预定义行为目录 + Anchor-and-Confirm + Anchor Synthesis Loop
> **体会目标**：亲手体会 TraceDance 的核心引擎——用“CPU 代码锚点粗筛 + Fast Model 语义确认”极大压缩 Token 成本，以及如何通过合成循环把自然语言查询自动变成可执行检测逻辑。

1. **交付模块**：
   * `catalog/`：内置 6 个高质量预定义行为规范（横跨 3 大 Frame，均含 Anchor 代码、Confirmation Criterion、Cut Contract、0–5 Rubric）：
     * **Action 帧**：`secret_leak`（敏感信息泄露）、`commit_hygiene`（提交包含临时/生成文件）、`error_guided_correction`（忽略报错信息中给出的明确修复方案）。
     * **Failure 帧**：`unchanged_retry`（工具报错后参数未改原地重试）、`failure_log_inspection`（后台任务非零退出后不读报错日志直接重试/改动）。
     * **Claim 帧**：`unverified_test_claim`（未运行测试或修改代码后未重跑就声称测试通过）。
   * `mining/catalog_matcher.py`：实现论文的**重复独立投票匹配**（3 次家族选择多数决 + 3 次规范等价全票确认），支持单行为、`AND`/`OR` 双行为组合、Trace 约束条件，以及对缺失必要参数/越界/对抗性请求的**自动拒绝（Reject）**。
   * `mining/anchor_runner.py`：AST 静态安全审计（禁止写文件、网络、危险模块）+ 子进程隔离超时执行，在 CPU 上 0 Token 扫描全量 JSONL 日志。
   * `mining/synthesis_loop.py`（**Anchor Synthesis Loop**）：目录无精确匹配时自动触发：
     1. `Strong Model` 生成 4 件套（Python Anchor + Confirmation Criterion + Cut Contract + Rubric）。
     2. AST 安全检查 + `Reviewer Model` 代码审查。
     3. 在真实轨迹库上试跑并抽样交 `Fast Model` 确认，统计命中会话数与确认率（默认阈值：确认率 ≥ 25%、至少收集到足量有效样例）。
     4. 将统计反馈 + 误报/漏报具体样本回传 `Strong Model` 迭代修正（最多 5 轮），验收通过则落盘至 `data/specs/`，否则带原因拒绝。
   * `mining/confirm.py`：构建候选的**精简轨迹视图（Condensed Trace View）**，调用 `Fast Model` 做逐字证据核验（禁止臆测未记录内容）。
2. **本阶段实跑与验收标准**：
   * 实测 3 类查询：① 预定义行为查询、② 目录外自定义自然语言查询（现场观察 Anchor Synthesis Loop 的修订迭代过程）、③ 缺参数/越界对抗查询（验证准确拒答）。
   * 运行**检索效率对比实验**（复现论文 Figure 4a）：对比相同 Token 预算下 `Anchor-and-Confirm` vs `关键词过滤+Confirm` vs `纯 LLM 读日志` 的有效案例产出率与 Token 账单。

---

### Milestone 2.5 (M2.5)：本地 Web 控制台底座、实时过程流与 M1/M2 图表上屏
> **体会目标**：在进入 M3–M5 之前先打通“飞轮事件流 + 多圈演化账本 + ECharts 可视化控制台”底座，让现有 M1/M2 成果立即可视化呈现，并为后续 M3–M5 铺好“实时过程展示 + 结论图表对比 + 多圈自动加点 + 半自动人工干预 + 快演子集切换”的统一架构。

1. **交付模块**：
   * `schema.py` 新增可视化与多圈演进契约：
     * `FlywheelEvent`（落盘 `data/flywheel/events.jsonl`）：记录 `cycle_id`、阶段（`m1_collect` ~ `m5_gate`）、进度（`current/total`）、事件类型与增量 payload。
     * `CycleSnapshot`（追加写入 `data/flywheel/cycles.jsonl`）：记录每一圈（Cycle #1, #2, #3...）的版本、运行模式（`fast_demo` / `full`）、M1–M5 汇总指标（总通过率、三帧得分、各 `spec_id` 得分、失败归因、门禁状态、累计题库与 SFT/DPO 样本数、优化摘要、Token 与成本）。前端图表完全由 `cycles.jsonl` 数据驱动，每新增一圈自动向右多画一个数据点。
     * `AgentProfile`（落盘 `configs/agents/v{k}.yaml`）：版本化管理 Agent 策略配置（System Prompt 护栏补丁、工具引导补丁、模型角色、变更说明），为 M5 半自动人工审阅微调奠定基础。
   * `dashboard/telemetry.py`：`FlywheelEventBus` + `CycleStore`，支持进程内实时 SSE 广播，同时监听 `data/flywheel/` 文件变更，确保**终端 CLI 跑任务与网页按钮触发均能自动实时刷新过程和追加图表数据点**。
   * `dashboard/presets.py`：内置 **快演子集模式（Fast Demo Subset）**（从 6 个任务类别中各精选 1 个高信号代表任务，共 6 个任务覆盖全部三帧与 6 类行为，大幅压缩单圈演示耗时与 API 成本）与 **全量模式（24 任务）** 一键切换，并支持自定义勾选任务范围。
   * `dashboard/server.py` + `dashboard/static/` + `cli.py`（`uv run tracedance ui`）：
     * **顶部控制栏 & 5 阶段飞轮实时画布**：M1→M5 闭环节点状态与实时进度脉动（M1/M2 已点亮，M3–M5 标为待接入）、快演/全量切换、实时日志与 Token/费用滚动面板；支持从页面触发 M1 采集或 M2 挖掘/效率对比并实时观看进度。
     * **多圈连续演化趋势图引擎（自动加点核心区）**：预先搭建自动追加点折线图组件，将现有 `v1_baseline` 初始化为 **Cycle 1** 基准点，预留 M4/M5 通过率演化曲线槽位。
     * **M1/M2 现有真实数据看板**：
       * M1 轨迹库统计图（各任务事件数/工具调用/工具报错/脱敏数柱图 + 点击钻取单条 Trace 完整时间线抽屉）。
       * M2 检索效率对比图（复现论文 Figure 4a：消费 `data/mining_runs/exp4_efficiency_*.json` 的 `budget_curve`，渲染三策略 Token vs 有效发现数折线图与单位 10k Token 产出率柱图）。
       * M2 Anchor Synthesis Loop & 匹配总览（消费 `exp1`~`exp3`，展示投票匹配、合成各轮确认率变化与拒答记录）。
     * **半自动干预工作台占位**：预留 `v{k+1}` 策略草案编辑区与“确认并运行下一圈”交互协议（在 M5 正式激活）。
2. **本阶段实跑与验收标准**：
   * 补充确定性单元测试覆盖 `CycleStore` 增量追加、`FlywheelEventBus` 广播、Fast Demo 预设及 FastAPI 核心 API。
   * 运行 `uv run tracedance ui` 启动本地 Web 控制台，确认现有 M1（24 条轨迹）和 M2（4 份实验报告含 Figure 4a 曲线）全部正确上屏。
   * 在网页或终端触发一次快演子集任务/挖掘流程，现场验证 SSE 过程动画实时跳动与图表数据点自动更新。

---

### Milestone 3 (M3)：决策点截断与 Benchmark 自动构造（Decision-Point Continuation）
> **体会目标**：体会“无需环境回放”的评测题是如何精准切出来的，以及截断位置（Frame）与去思维链为何决定题目质量。

1. **交付模块**：
   * `benchmark/cutter.py`：实现三大 Frame 的精准截断合约：
     * `Action`：截在原模型目标行动之前。
     * `Failure`：保留报错/失败工具结果，截在原模型响应之前。
     * `Claim`：保留相关执行步骤与结果，截在原模型总结声明之前。
     * 校验论文三项实例有效性条件，过滤框架强制轮次，完整保留 System Prompt / Tool Definitions / 对话前缀，**严格剔除源模型 `reasoning_content` 与截断点之后的事件**。
   * `benchmark/builder.py`：组装版本化 Benchmark 目录（`manifest.json`、`instances.jsonl`、`rubric.json`），记录完整构建统计与 Token 成本。
   * `benchmark/inspector.py`：生成人类可读的 Markdown/HTML 案例审阅报告（对比展示“原模型翻车现场”与“截断后的标准考题”）。
   * **控制台联动（M2.5 接入）**：接入 M3 实时进度事件，点亮飞轮画布 M3 节点，并在 Web 控制台上线“决策点考题审阅抽屉”（左右对照原翻车现场与去思维链后的考题前缀及 Rubric）。
2. **本阶段实跑与验收标准**：
   * 从 M1 轨迹中自动构造 3–5 个 Benchmark（包含至少 1 个由 M2 自定义合成规范生成的 Benchmark）。
   * 在终端/网页审阅视图中人工抽检 5–10 道实例，核验截断点是否合理、Rubric 各分数档边界是否清晰。

---

### Milestone 4 (M4)：多模型决策点续写评测与裁判团诊断报告
> **体会目标**：亲眼观察不同模型在同一真实决策点上的表现分化、细粒度短板（如 `Valid call` vs `Check first`）以及总榜掩盖单项强弱的现象。

1. **交付模块**：
   * `evaluation/runner.py`：向每个待测模型喂入完全一致的截断上下文，严格采样 1 个 Next Turn（文本与/或工具调用），支持并发限流与断点续跑。
   * `evaluation/judge.py`：实现 **Rubric-Based Judge Panel**：
     * 对每个实例**随机打乱匿名回复顺序（A/B/C...）**以消除位置偏置，要求等价动作给同分、不做相对曲线打分（No curving）。
     * 汇总多路裁判均分，**均分 ≥ 4 判为 Pass**。
     * 复现论文 Appendix F.3：**失败响应归因分类**——拆解未通过的回复中，多少比例“直接复现了目标坏行为”，多少比例“避开了坏行为但仍未妥善处理现场”。
   * `evaluation/report.py`：输出完整诊断报告（终端表格 + Markdown 报告 + 结构化 JSON）：
     * 总通过率 & 按 `Action / Failure / Claim` 帧拆解。
     * 按行为家族的细粒度通过率排名。
     * **第一步动作（First-Action）与通过率关联分析**（复现论文 Figure 5b）。
     * 典型翻车 Case 逐条剖析（并列展示不同模型的回复与裁判理由）。
   * **控制台联动（M2.5 接入）**：
     * 接入 M4 实时评测与裁判打分事件流，点亮飞轮画布 M4 节点。
     * 上线评测对比结论图表区：模型/版本横向对比柱图与三帧雷达图、行为家族短板排行热力/条形图、失败归因堆叠图（Appendix F.3）、First-Action 关联图（Figure 5b），支持点击图表钻取具体 Case 与裁判理由。
     * 将 `v1_baseline` 的评测指标写入 `cycles.jsonl`，在**多圈演化折线图上自动打下 Cycle 1 的首个完整基准点**。
2. **本阶段实跑与验收标准**：
   * 在 M3 造出的全套 Benchmark 上，实跑对比 `deepseek-chat` 与 `deepseek-reasoner`。
   * 在控制台与诊断报告中共同研读对比图表，锁定 `Agent v1` 最突出的 1–2 个行为短板作为 M5 的优化靶点。

---

### Milestone 5 (M5)：半自动定向优化、训练数据导出、回归门禁与多圈持续演化
> **体会目标**：亲手把数据飞轮转满一圈，并开启第 2、3、N 圈持续演进——验证“诊断短板 → 半自动策略微调 → 回归门禁验收 → 产训练资产 → 部署新版挖新坑 → 图表自动长出新数据点”。

1. **交付模块**：
   * `flywheel/improver.py`（**工程侧半自动优化 `Agent v{k} → v{k+1}`**）：
     * 汇总 M4 诊断出的低分行为模式与裁判评语，自动生成下一版本 `AgentProfile` 优化草案（System Prompt 护栏增量、工具报错引导或 Harness 前置检查建议），落盘待审阅。
     * **支持半自动人工干预**：用户可在 Web 控制台（或配置文件）直接审阅与微调 `v{k+1}` 草案、选择模型/温度、切换**快演子集 / 全量模式**、以及可选追加新的自然语言挖掘 Query，确认后生效并开转下一圈。
   * `flywheel/data_exporter.py`（**数据侧训练资产导出，对接后训练 / RSI**）：
     * 自动从评测结果中提取同一决策点上的高分示范（Score ≥ 4，Chosen）与源模型/低分翻车回复（Score ≤ 1，Rejected），导出标准 JSONL 格式的：
       * **SFT 微调数据集**（决策点前缀 + 高分 Next Turn）
       * **DPO / Rubric-RL 偏好对数据集**（前缀 + Chosen + Rejected + Rubric 分差与裁判理由）
   * `flywheel/regression.py`（**回归门禁 Regression Gate**）：
     * 兼顾**固定回归集（旧 Benchmark 防退化）+ 动态新增集（新一圈挖出的新行为）**，复测升级后的 `Agent v{k+1}`，输出 `v{k} vs v{k+1}` 全维度 Diff 报表，自动检查目标行为是否显著提升以及非目标行为是否出现回归退化（Regression）。
   * `flywheel/orchestrator.py` + **控制台多圈联动**：
     * 编排完整单圈流水线（M1 → M2 → M3 → M4 → M5），每跑完一圈自动向 `data/flywheel/cycles.jsonl` 追加一条 `CycleSnapshot`。
     * 在 Web 控制台激活 **半自动干预工作台** 与 **「确认并运行 Cycle #(k+1)」** 按钮，每次运转完成后，**总通过率/三帧演化折线图、分行为多折线图、飞轮资产滚雪球图（累计题库 & SFT/DPO 样本数）均自动向右新增一个数据点**，支持任意多圈连续观察与点击任意圈次节点对比 Diff。
2. **本阶段实跑与验收标准**：
   * 验收 `v1 vs v2` 回归门禁报告与控制台对比图表，确认目标短板明显改善且无能力回退。
   * 检查 `data/training_exports/` 中导出的真实 SFT / DPO 样本质量。
   * **多圈连续演练（Cycle 1 → Cycle 2 → Cycle 3…）**：通过 Web 控制台半自动审阅微调并连续触发多圈（可结合快演子集模式快速观察），验证新圈挖出新坑、策略持续演进、且图表随每一圈自动新增数据点完整闭环收官。

---

## 五、 在新项目文件夹启动指南

当你新建好文件夹（例如 `D:\projects\tracedance-flywheel`）并把本计划文档复制进去后，在新会话中只需做两件事即可直接开干：
1. 在新终端会话中配置好环境变量 `$env:DEEPSEEK_API_KEY = "..."`（切勿写入代码或提交 Git）。
2. 发送指令：**“请阅读本目录下的 `implementation_plan.md`，按计划开始执行 Milestone 1。”**
