# Codex（cc-switch）与 Antigravity 模型目录及权威榜单基线

> **核验时间**：2026-12-07
> **目录快照**：`agy models`（20 IDs）；Codex `cc-switch-model-catalog.json`（mtime `2026-12-04T16:14:11+08:00`，44 models）；`models_cache.json`（`fetched_at: 2026-12-04T07:43:03Z`，`client_version: 0.173.0`，12 direct models）。
> **榜单版本**：Artificial Analysis Intelligence Index `v5.0.2`；Terminal-Bench `v4.1`（`tbench.ai` 2026-12-02 刷新 + AA 标准化评测）；LMArena / Arena（`arena.ai` 2026-12）；SWE-bench（Verified / Pro / Multilingual）；OSWorld（Verified / 2.0）；HLE-Diamond。

---

## 一、全量可用模型目录基线

### 1. Antigravity（20 IDs / 6 系列）

| 模型系列 | 可用 ID / 档位 | 核心优势与权威数据 |
| --- | --- | --- |
| **Claude Opus 5.5** | `claude-opus-5-5-{low,medium,high}` | TB 4.1 **65.8%**（Claude Code）；WebDev Arena ~1,817 Elo；AA v5.0.2 **58–59**（注：~65 分为本机未开放的 Claude Fable 5.2）；UI 审美与长程工程顶层 |
| **Claude Sonnet 5.5** | `claude-sonnet-5-5-{low,medium,high}` | AA v5.0.2 **55–56**；TB 4.1 **63.9%**（AA 标准化 **65.2%**）；轻量快速编码与视觉导航主力 |
| **Gemini 4 Carbon** | `gemini-4-carbon-{low,medium,high}` | LMArena Text **~1,526–1,527 Elo (#1)**；AA v5.0.2 **59–60**；TB 4.1 **64.5%**（AA 标准化 **66.2%**）；SEC-bench Pro 88.2% |
| **Gemini 4 Neon** | `gemini-4-neon-{low,medium,high,xhigh}` | AA v5.0.2 **60–62**（`xhigh`）；TB 4.1 **61.2%**（AA 标准化 **65.2%**）；HLE-Diamond **71.3%**；速度与性价比兼优 |
| **Gemini 4 Hydrogen** | `gemini-4-hydrogen-{low,medium,high,xhigh}` | AA v5.0.2 **~54**；TB 4.1 **56.4%**；高频低延迟与长文档轻量扫描首选 |
| **Gemini Pro Orchestrator** | `gemini-pro-orchestrator` / `-neon` / `-argon` | Antigravity 宿主编排专用封装 |

### 2. Codex 直连（12 个：8 `list` + 4 `hide`）

| Slug | `visibility` | `default` | `supported_reasoning_levels` | 说明与榜单 |
| --- | :---: | :---: | --- | --- |
| `gpt-6.2-astra` | `list` | `low` | `low, medium, high, xhigh, max, ultra` | AA v5.0.2 **~62**（本机直连 #1）；TB 4.1 **62.1%**（AA 标准化 **64.7%**）；OSWorld 2.0 **72.6%**；硬核科研/算法/桌面操控旗舰 |
| `gpt-6.2-sol` | `list` | `low` | `low, medium, high, xhigh, max, ultra` | AA v5.0.2 **~57**；TB 4.1 **61.5%**（AA 标准化 **60.1%**）；日常工程与跨厂商盲审主力 |
| `gpt-6.1-terra` | `list` | `low` | `low, medium, high, xhigh, max, ultra` | AA v5.0.2 **~51**；低成本视觉理解与常规 Computer Use 专精 |
| `gpt-reserve` | `hide` | `medium` | `low, medium, high, xhigh, max` | Codex Plus/Pro 额度耗尽时的隐藏保底容错通道（替代已移除的 `gpt-daybreak-*` / `gpt-5.5`）；勿写入静态首选路由 |
| `gpt-6.1-sol` / `gpt-6-astra` / `gpt-6-sol` | `list` | `low` / `low` / `medium` | `low, medium, high, xhigh, max, ultra` | 上代主力型号，仅作限流兼容备选 |
| `gpt-6-luna` / `gpt-5.6-luna` | `list` | `medium` | `low, medium, high, xhigh, max` | 极速轻量任务型号 |
| `gpt-5.6-sol` / `gpt-5.6-terra` | `hide` | `low` / `medium` | `low, medium, high, xhigh, max, ultra` | Legacy 隐藏型号 |
| `codex-auto-review` | `hide` | `medium` | `low, medium, high, xhigh, max` | Codex 内部自动审批复核模型 |

### 3. Codex 火山网关（`ccs-gateway/` 占位前缀，32 个 Slug，均 `visibility: list`）

| 模型家族 | 代表 Slug（前缀 `ccs-gateway/`） | 上下文 | Effort 兼容约束 | 权威榜单数据（2026-12-07） |
| --- | --- | :---: | --- | --- |
| **Kimi K3.1 Pro** | `{baidu,dashscope,moonshot}/kimi-k3.1-pro` | 1049K | `low, high, max` *(无 `medium`)* | **AA v5.0.2 = 47**（国产 #1）；TB 4.1 **59.7%**（Claude Code）/ **AA 标准化 68.2% (#1)** |
| **Qwen4-Max** | `qwen4-max` | 1M | `none, low, high, xhigh` *(无 `medium`)* | **AA v5.0.2 ~43**（国产 #2）；工具调用与 JSON 回执稳定 |
| **GLM-5.4** | `zhipu/glm-5.4` | 128K *(网关)* | `low, medium, high, xhigh` | **2026-12 新入榜**：**AA v5.0.2 = 42**；**TB 4.1 = 44.2% (±3.4%)**（Rank 21）；DataAnalyticsBench 91%；单任务平均耗时 ~13.1 分钟，适合数据分析与复杂交互 UI |
| **Hunyuan 4 (Hy4)** | `hy4`, `hy4-flash`, `hy3` | 128K *(网关)* | `low, medium, high, xhigh` | AA v5.0.2 ~35；SWE-bench Pro **65.7%** / Multilingual **82.9%**；TB 2.1 **85.4%** |
| **DeepSeek V4.1-Flash / V4-Pro** | `{baidu,dashscope,tencent,volcengine}/deepseek-v4.1-flash`, `deepseek-v4-{pro,flash}` | 128K / 1049K | Flash: `low, medium, high, xhigh`；V4 Pro/Flash: `low, high, max` | V4.1-Flash AA v5.0.2 ~32.6，TB 2.1 **90.6%**，极致性价比高并发执行主力 |
| **GLM-5.3 / 5.2** | `{baidu,dashscope,tencent,volcengine,zhipu}/glm-5.3`, `glm-5.3-flash`, `glm-5.2` | 1M | 5.3: `low, high, max`；5.2: `high, max` | GLM-5.3 AA v5.0.2 ~31.7，TB 4.1 **41.2%**，终端安全发现专精 |
| **MiniMax M3.1-Flash / M3** | `MiniMax-M3.1-Flash`, `MiniMax-M3` | 1M | M3.1-Flash: `low, medium, high, xhigh, max`；M3: 不含 `max` | M3.1-Flash AA v5.0.2 **29**，超低成本 1M 文档/日志扫描主力 |
| **Doubao Seed 2.1 Pro** | `doubao-seed-2.1-pro` | 128K *(网关)* | `low, medium, high, xhigh` | TB 2.1 ~71.0%，火山原生低延迟与高稳工具回执 |
| **历史/辅助系列** | `gpt-5.6-sol`, `kimi-k3`, `tencent/kimi-k3`, `kimi-k2.7-code`, `qwen3.8-{max,flash}`, `qwen3.7-{max,plus}` | 262K–1049K | `qwen3.8-*` 仅支持 `low, medium, xhigh` *(无 `high`)* | `qwen3.8-flash` 作 1M 长文低价备选 |

---

## 二、2026-12-07 榜单变动与路由决策要点

1. **GLM-5.4 正式入榜**：AA Intelligence Index v5.0.2 取得 **42 分**，Terminal-Bench 4.1 取得 **44.2%**；定位为数据分析与复杂交互/3D UI 国产强手，但因 Loop Transformer 推理耗时长（均值 13.1 分钟/任务），常规前端组件优先由 `qwen4-max` / `claude-sonnet-5-5-medium` 承接。
2. **Kimi K3.1 Pro 标准化终端能力领跑**：在 AA 标准化 Terminal-Bench 4.1 中以 **68.2%** 位列第一，在 `code_review`（国产盲审第 1 顺位）、`devops_ci`（重型兜底）、`security_audit`（安全复核）与 `architecture` / `algorithm` 中提升权重。
3. **Codex 目录更新**：`gpt-5.5`、`gpt-daybreak-blue/red-latest` 已移除；新增 `gpt-reserve`（隐藏保底通道）；主流 GPT-6.2/6.1 直连模型已支持 `ultra` 档位（按需用于极端算法/架构攻坚）。
