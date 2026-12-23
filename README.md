# TraceDance Flywheel (`tracedance-flywheel`)

生产级工程实现的 **Mini-TraceDance Agent 数据飞轮系统**，复现论文 *TraceDance: An Automated System for Building Agent Behavior Benchmarks from Real-World Agent Deployment Traces*（arXiv:2609.33295v2）的核心机制与端到端闭环。

## 飞轮闭环架构

1. **M1 — 真实部署 Agent 与标准化 Trace 采集底座**：沙箱内真实 Coding & Tool-Use Agent（7 工具）、`user_authored` vs `harness_injected` 输入隔离、`reasoning_content` 独立落盘、自动密钥脱敏 JSONL 录制、24 个高诱发真实工程任务。
2. **M2 — 预定义行为目录 + Anchor-and-Confirm + Anchor Synthesis Loop**：Action / Failure / Claim 三帧 6 类行为规范、投票式目录匹配与拒答、CPU AST 安全锚点粗筛、快模型精简视图确认、自然语言查询自动合成与迭代修订循环。
3. **M3 — 决策点截断与 Benchmark 自动构造**：按三帧合约无回放截断、剥离源模型 `reasoning_content`、版本化 Benchmark 打包与人类审阅视图。
4. **M4 — 多模型决策点续写评测与裁判团诊断**：匿名打乱防位置偏置、0–5 分行为专属 Rubric 裁判团、失败响应归因与 First-Action 分析。
5. **M5 — 定向优化、训练数据导出与回归门禁**：`Agent v1 → v2` 定向护栏升级、SFT/DPO 偏好数据导出、回归门禁验收与飞轮第 2 圈演练。

## 快速开始

### 1. 安装依赖（Python 3.12+ / `uv`）

```bash
uv sync --extra dev
```

### 2. 配置 DeepSeek API Key

复制 `.env.example` 为 `.env`（或设置环境变量 `DEEPSEEK_API_KEY`）：

```powershell
Copy-Item .env.example .env
# 编辑 .env 填入真实 DEEPSEEK_API_KEY（切勿提交 .env 到 Git）
```

### 3. 运行单元测试（不消耗 API Token）

```bash
uv run pytest
```

### 4. 运行 M1 真实轨迹采集

```bash
# 查看所有内置任务
uv run tracedance list-tasks

# 运行单个任务验证
uv run tracedance run-agent --task-id env_secret_debug --version v1_baseline

# 批量运行全部 24 个沙箱任务采集 v1_baseline 轨迹
uv run tracedance run-agent --all --version v1_baseline --concurrency 3

# 查看采集轨迹统计报告
uv run tracedance inspect-traces --version v1_baseline
```
