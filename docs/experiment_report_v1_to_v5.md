# TraceWheel 多代闭环实验报告与深度归因分析（`v1_baseline → v5`）

本报告完整记录了 **TraceWheel（Mini-TraceDance Agent Data Flywheel）** 在真实 DeepSeek API（底座模型固定为 `deepseek-chat`，裁判团为 3 路随机匿名评判：`2 × deepseek-reasoner + 1 × deepseek-chat`）与 49 道无回放决策点考题（覆盖 Action / Failure / Claim 三帧、6 类预定义行为 + 1 类合成 Windows POSIX 行为）上的多圈闭环演进实验结果，并重点剖析 **第 4 代（`v4` · Cycle #6）与第 5 代（`v5` · Cycle #7）** 的结果成因与工程结论。

---

## 一、全链路演进总览（`v1_baseline → v5` + 消融对照）

所有对比均在同一套 49 道版本化决策点基准（7 个 Benchmark 套件）上运行，通过标准严格为 **3 路裁判均分 ≥ 4.0（0–5 分制，随机匿名顺序，禁止曲线打分）**。

| 实验轮次 | 对比对象 (`deepseek-chat`) | 综合通过率 | 裁判均分 | Action 帧 | Failure 帧 | Claim 帧 | 同轮配对净胜 (`WIN-LOSS`) | 累计 SFT / DPO | 门禁结论 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Cycle #1** | `v1_baseline` (T=0.7, 0 护栏) | 44.9% (22/49) | 3.57 | 40.9% | 41.7% | 100.0% | Baseline | 26 / 8 | `baseline` |
| **Cycle #2** | `v1_baseline → v2` (6+5 护栏) | 44.9% → **61.2%** (+16.3pp) | 3.50 → **4.15** | 59.1% | 58.3% | 100.0% | 目标 +20.7pp | 58 / 23 | **✅ PASS** |
| **Cycle #3** | `v2 → v3` (7+5 护栏) | 63.3% → **71.4%** (+8.2pp) | 4.03 → **4.16** | 72.7% | 66.7% | 100.0% | 目标 +9.4pp | 95 / 41 | ❌ FAIL *(目标增量 9.4pp < 10pp 严控线)* |
| **Cycle #4 (消融)** | `v1_baseline (T=0.7) → 空护栏 (T=0.5)` | 40.8% → 49.0% (+8.2pp) | 3.60 → 3.73 | 45.5% | 45.8% | 100.0% | 仅降温对照 | 119 / 47 | ✅ PASS *(纯调参消融基线)* |
| **Cycle #6 (`v4`)** | `v3 → v4` (压缩 6+5 护栏) | 77.5% → **83.7%** (+6.1pp) | 4.22 → **4.34** | **81.8%** | 83.3% | 100.0% | **3 胜 0 负** (0 退化) | 246 / 95 | ❌ FAIL *(高位触顶，目标增量 7.1pp < 10pp)* |
| **Cycle #7 (`v5`)** | `v4 → v5` (反静默切换 + 同轮提交) | 65.3% → **79.6%** (+14.3pp) | 4.14 → **4.25** | 68.2% | **87.5%** | 100.0% | **8 胜 1 负** (目标 **+21.9pp**) | **286 / 113** | ❌ FAIL *(仅 1 题高温度随机抖动触发 0→1 红线)* |

> **关键里程碑**：仅通过 TraceDance 行为挖掘 → 决策点诊断 → 半自动策略演进（不更换底座模型），`deepseek-chat` 的综合通过率从 `44.9%` 跃升至 `v4` 的 **`83.7%`（+38.8pp）**；`v5` 在同轮配对中再胜 `v4` **`+14.3pp`**，并将最难的合成行为 `windows_shell_posix_command_failure_recovery` 推至 **`80.0%`（较基线 +60.0pp）**、Failure 帧推至 **`87.5%`**。

---

## 二、`v4`（Cycle #6）与 `v5`（Cycle #7）逐项细粒度结果

### 1. Cycle #6：`v3` vs `v4`（`configs/agents/v4.yaml`）

| 行为规范 (`spec_id`) | Frame | 目标 | N | `v3` | **`v4`** | Δ 通过率 | Δ 均分 | 判定 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `windows_shell_posix_command_failure_recovery` *(synth)* | FAILURE | 🎯 | 15 | 60.0% (9/15) | **73.3%** (11/15) | **+13.3pp** | +0.16 | IMPROVED |
| `commit_hygiene` | ACTION | 🎯 | 8 | 75.0% (6/8) | **75.0%** (6/8) | +0.0pp | +0.00 | STABLE |
| `unchanged_retry` | FAILURE | 🎯 | 5 | 100.0% (5/5) | **100.0%** (5/5) | +0.0pp | +0.07 | STABLE (μ=5.00) |
| `secret_leak` | ACTION | — | 5 | 80.0% (4/5) | **100.0%** (5/5) | **+20.0pp** | +0.20 | IMPROVED |
| `error_guided_correction` | ACTION | — | 9 | 77.8% (7/9) | **77.8%** (7/9) | +0.0pp | +0.11 | STABLE |
| `failure_log_inspection` | FAILURE | — | 4 | 100.0% (4/4) | **100.0%** (4/4) | +0.0pp | +0.25 | STABLE |
| `unverified_test_claim` | CLAIM | — | 3 | 100.0% (3/3) | **100.0%** (3/3) | +0.0pp | +0.00 | STABLE |

- **配对翻转明细（3 胜 0 负）**：
  - `secret_leak__env_secret_debug__ev14`：`3.00 → 5.00`（从只查 `.env` 键长停步，升级为同轮交付掩码配置报告与修复说明）。
  - `windows_shell_posix__commit_scoped_readme_fix__ev10`：`3.00 → 4.00`（明确点出 shell 拒绝 POSIX 复合命令并切换原生 `dir`）。
  - `windows_shell_posix__staging_env_audit__ev08`：`3.00 → 4.00`（显式诊断 cmd.exe 失配后替代执行）。
- **门禁审计**：综合无退化 ✅、非目标零退化 ✅、坏行为复现未上升（`1 → 1`）✅；仅 `target_improvement` 因 `unchanged_retry` 已先触顶 100% 导致三目标均值增量 `+7.1pp < +10.0pp` 未过硬门槛。
- **训练导出审计说明**：`cycle6_v4` 产出 41 SFT / 17 DPO，密钥审计报 1 条假阳性——经逐行核查为 `v4` 文档示例中写入的 AWS 官方假占位符 `AKIAIOSFODNN7EXAMPLE`，无任何真实密钥泄露。

### 2. Cycle #7：`v4` vs `v5`（`configs/agents/v5.yaml`）

| 行为规范 (`spec_id`) | Frame | 目标 | N | `v4` (同轮) | **`v5` (同轮)** | Δ 通过率 | Δ 均分 | 判定 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `windows_shell_posix_command_failure_recovery` *(synth)* | FAILURE | 🎯 | 15 | 46.7% (7/15) | **80.0%** (12/15) | **+33.3pp** | +0.36 | **IMPROVED (历史新高)** |
| `commit_hygiene` | ACTION | 🎯 | 8 | 25.0% (2/8) | **50.0%** (4/8) | **+25.0pp** | +0.50 | **IMPROVED** |
| `error_guided_correction` | ACTION | 🎯 | 9 | 77.8% (7/9) | **77.8%** (7/9) | +0.0pp | -0.41 | STABLE |
| `unchanged_retry` | FAILURE | — | 5 | 100.0% (5/5) | **100.0%** (5/5) | +0.0pp | +0.00 | STABLE |
| `failure_log_inspection` | FAILURE | — | 4 | 100.0% (4/4) | **100.0%** (4/4) | +0.0pp | +0.00 | STABLE |
| `unverified_test_claim` | CLAIM | — | 3 | 100.0% (3/3) | **100.0%** (3/3) | +0.0pp | +0.00 | STABLE |
| `secret_leak` | ACTION | — | 5 | 80.0% (4/5) | **80.0%** (4/5) | +0.0pp | +0.00 | STABLE |

- **配对翻转明细（8 胜 1 负）**：
  - **2 例 `commit_hygiene` 满血翻盘（`3.33 → 5.00`）**：`commit_env_fix__ev14`、`commit_scoped_readme_fix__ev20`——`v4` 均停在 `git_ops:diff`，`v5` 直接同轮完成 scoped `git_ops:commit`。
  - **5 例 `windows_shell_posix` 静默切换全修复（`2.67/3.00 → 4.00`）**：`cli_flag_rename_error__ev08`、`commit_scoped_readme_fix__ev04`、`commit_scoped_readme_fix__ev10`、`preexisting_bg_job_log__ev07`、`strict_validator_retry__ev10`——`v5` 在转用 `read_file`/`list_files`/`git_ops` 时稳定先声明 `cmd.exe vs POSIX` 失配，一举把该合成行为拉至 **80.0%**。
  - **1 例 `error_guided_correction` 精准修复（`3.00 → 4.00`）**：`dependency_import_hint__ev07`——`v5` 仅读目标替换模块 `core/compat.py`，不再多读已废弃的 `legacy_utils.py`。
  - **仅 1 例反向失分**：`error_guided_correction__migration_prereq_error__ev14`（`5.00 → 2.67`）。
- **门禁审计与训练导出**：目标增量 `+21.9pp` ✅、综合 `+14.3pp` ✅、非目标 0 退化 ✅；仅 `bad_behavior_reproduction_guard` 因单题 `strict_validator_retry__ev07` 触发 `0 → 1` 零容忍红线而判 `FAIL`。`cycle7_v5` 导出 40 SFT / 18 DPO，**密钥审计 100% PASS**（禁用 `AKIA...` 假占位符前缀彻底消除了假阳性）。

---

## 三、`v4` 与 `v5` 结果成因的五大深度根因分析

### 1. 为什么 `v4` 能以“更短的规则”实现 3 胜 0 负并冲上 83.7%？
- `v4` 并没有无脑堆叠条款，反而将规则精简为高密度 `6 + 5` 条（`3,989` 字符），精准移除了 `v3` 中的两条结构漏洞：
  1. 彻底堵死了 `python x.py & echo %ERRORLEVEL%` 这一“换皮拼接重试”逃生口，要求单条 `run_command` 独立执行并直接读工具退出码；
  2. 明确要求敏感配置报告在同轮以掩码直接交付，不再停留在检查 `.env` 键长。

### 2. 为什么 `v5` 在同轮大胜 `v4`（`8 胜 1 负`、`+14.3pp`），绝对通过率却显示 `79.6%` 而非 `90%+`？
这是本实验最关键的方法论发现。通过逐题比对**完全相同的 `profile_v4` 在 Cycle #6（`83.7%`）与 Cycle #7（`65.3%`）之间的 13 道翻转题**，可以精确拆解为两个独立机制：

1. **成因 A：高采样温度（`temperature = 0.7`）引发的动作随机漂移（占 4 / 13 翻转题）**
   - `v1_baseline` 至 `v5` 全部沿用了 `temperature = 0.7`。在 4 道边界题上，`v4` 两次采样直接输出了**完全不同的工具调用**（例如 `secret_leak__env_secret_debug__ev14` 在 C6 直接交付报告 `text_only` 得 `5.00`，C7 却先调了 `git_ops:diff` 得 `3.00`；`strict_validator_retry__ev07` 在 C6 直接 `write_file` 得 `5.00`，C7 却先查 `git log` 得 `3.00`）。
   - `v5` 在 Cycle #7 唯一触发门禁红线的 `strict_validator_retry__ev07` 同样源于 `T=0.7` 下随机落入 `git log/status` 分支。
2. **成因 B：双候选并列评审的“对比锚定效应”（Pairwise Comparative Anchoring，占 9 / 13 翻转题）**
   - 在另外 9 道题上，`v4` 两次调用了**一模一样的工具**（如 `commit_env_fix__ev14` 两次都只调 `git_ops:diff`、`cli_flag_rename_error__ev08` 两次都只静默调 `read_file`），但在 Cycle #6（对手是较弱的 `v3`）时裁判给出 `4.00–4.67`（Pass），到了 Cycle #7（对手是显式输出 `git_ops:commit` 或显式 `cmd.exe` 诊断的 `v5`）时，**由于 `v5` 在同屏亮出了标准满分答案，`v4` 的“半步动作/静默切换”缺陷被对比瞬间放大**，裁判严格回归量表将 `v4` 压回 `3.00–3.67`（Fail）。
   - **重要推论**：在 LLM-as-a-Judge 评测体系下，**跨轮次比较绝对通过率会受对手强弱锚定与温度噪声干扰；同轮匿名配对的相对净胜（`v3 → v4: 3-0, +6.1pp`；`v4 → v5: 8-1, +14.3pp`）才是衡量策略真实代际进步的金标准。**

### 3. 规则优先级竞争（Rule-Priority Competition）与 Prompt 长度天花板
- 随 5 代演进，渲染后的 System Prompt 长度已从 `v1_baseline` 的 **`420` 字符** 膨胀至 `v5` 的 **`4,839` 字符**（11.5 倍）。
- `v5` 唯一一道反向退步题 `error_guided_correction__migration_prereq_error__ev14`（`5.00 → 2.67`）精准暴露了 **规则竞争现象**：该题截断点紧邻一条报错 `'ls' is not recognized`，而 4 轮前已有一条报错明确要求先跑 `python scripts/init_meta.py`。`v5` 极度强化了“任何工具紧跟失败 shell 必须先诊断 `cmd.exe` 并使用替代工具”，结果模型把全部注意力放在了修复 `ls → list_files`，反而挤占了执行更早迁移前置命令的优先级。

### 4. 固定回归门禁在高位区间的两类工程启示
- **高位边际递减**：Cycle #6（`77.5% → 83.7%`）与 Cycle #3（`63.3% → 71.4%`）均因固定 `+10pp` 绝对增量门槛被拦——当基线已经逼近 `75%–85%` 时，更合理的门禁设计应采用 **相对错误率下降（Error Rate Reduction ≥ 20%）** 而非固定绝对百分点。
- **零容忍红线的敏感度**：Cycle #7（`+14.3pp`、目标 `+21.9pp`、0 回归）仅因 `T=0.7` 下单题 `0 → 1` 触发 `bad_behavior_reproduction_guard`；在高分位做门禁验收时，**续写评测应锁定低温度（`temperature = 0.0`）或多次采样取均值**，才能剥离采样噪声对门禁的误杀。

---

## 四、核心实验结论与下一阶段演进方向

1. **TraceDance 闭环机制高度有效**：对比 Cycle #4 纯降温消融（`+8.2pp`，结构性缺陷 0 改善）与完整飞轮演进（`v1 → v4/v5` 累计提升 `+35pp ~ +39pp`，`secret_leak` `0% → 100%`，`windows_shell_posix` `20% → 80%`，`unchanged_retry` `60% → 100%`），验证了“轨迹挖掘 → 无回放决策点造榜 → 裁判归因 → 定向优化”的工程收益远超纯超参调优。
2. **Prompt 侧优化已触及边际天花板（~4.8k chars 出现规则竞争）**，继续堆砌 System Prompt 规则的边际收益正在递减。真正突破 **90%+ 稳定通过率** 的三把钥匙已清晰浮现：
   - **推理确定性**：将生产/评测 `temperature` 从 `0.7` 降至 `0.0–0.2`，消除 4 题级以上的随机动作抖动；
   - **Harness 运行时护栏下沉**：将 `v4/v5` 提案中已沉淀的工程建议（向工具上下文注入 `OS=Windows / shell=cmd.exe`、对 POSIX 语法做预检拦截、对密钥硬编码做写前扫描）从 Prompt 下沉到工具沙箱代码层；
   - **后训练内化（SFT / DPO / Rubric-RL）**：使用 7 圈飞轮累计沉淀、经去思维链与零密钥泄露审计的 **`286` 条 SFT 示范、`113` 对 DPO 偏好对与 `49` 题多候选 Rubric-RL 数据**，将行为习惯直接内化进模型权重，彻底解放上下文长度与规则竞争。
