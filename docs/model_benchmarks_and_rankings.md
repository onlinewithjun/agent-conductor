# Codex（cc-switch）与 Antigravity 模型目录及权威榜单基线

> **核验时间**：2026-12-14
> **目录快照**：`agy models`（20 IDs）；Codex `cc-switch-model-catalog.json`（mtime `2026-12-14T09:36:29+08:00`，49 models：13 direct + 36 gateway）；`models_cache.json`（`fetched_at: 2026-12-04T07:43:03Z`，`client_version: 0.173.0`，12 models；`gpt-6.3-astra` 已随 `cc-switch-model-catalog.json` 生效）。
> **榜单版本**：Artificial Analysis Intelligence Index `v5.0.2`；Terminal-Bench `v4.1`（`tbench.ai` 2026-12-11 更新 + AA 标准化评测）；LMArena / Arena AI（`arena.ai` 2026-11/12，含 3D WebDev 与 Alignment Index）；SWE-bench（Verified / Pro / Multilingual / SWE-Marathon v1.2）；OSWorld（Verified / 2.0 / 2.1）；HLE-Diamond。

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

### 2. Codex 直连（13 个：9 `list` + 4 `hide`）

| Slug | `visibility` | `default` | `supported_reasoning_levels` | 说明与榜单 |
| --- | :---: | :---: | --- | --- |
| `gpt-6.3-astra` | `list` | `low` | `low, medium, high, xhigh, max, ultra, persistent` | **2026-12-14 上线本机（272K）**：AA v5.0.2 **64**（本机全通道 #1）；`tbench.ai` TB 4.1 **68.2% ± 2.1%**（全球 #2 / 本机 #1）；HLE-Diamond **73.9%–74.6%**（Reasoning **86.6%–88.0%**）；FrontierCode-AA 2.0 **48.4%**；原生音视频多模态、`low`/`medium` 成本较 6.2 降 ~40%；支持 24h `persistent`（仅按需显式调用） |
| `gpt-6.2-astra` | `list` | `low` | `low, medium, high, xhigh, max, ultra` | AA v5.0.2 **~62**；TB 4.1 **62.1%**（AA 标准化 **64.7%**）；OSWorld 2.0 **72.6%**；上代科研/算法旗舰，作限流备选 |
| `gpt-6.2-sol` | `list` | `low` | `low, medium, high, xhigh, max, ultra` | AA v5.0.2 **~57**；TB 4.1 **61.5%**（AA 标准化 **60.1%**）；日常工程与跨厂商盲审主力 |
| `gpt-6.1-terra` | `list` | `low` | `low, medium, high, xhigh, max, ultra` | AA v5.0.2 **~51**；低成本视觉理解与常规 Computer Use 专精 |
| `gpt-reserve` | `hide` | `medium` | `low, medium, high, xhigh, max` | Codex Plus/Pro 额度耗尽时的隐藏保底容错通道（替代已移除的 `gpt-daybreak-*` / `gpt-5.5`）；勿写入静态首选路由 |
| `gpt-6.1-sol` / `gpt-6-astra` / `gpt-6-sol` | `list` | `low` / `low` / `medium` | `low, medium, high, xhigh, max, ultra` | 上代主力型号，仅作限流兼容备选 |
| `gpt-6-luna` / `gpt-5.6-luna` | `list` | `medium` | `low, medium, high, xhigh, max` | 极速轻量任务型号 |
| `gpt-5.6-sol` / `gpt-5.6-terra` | `hide` | `low` / `medium` | `low, medium, high, xhigh, max, ultra` | Legacy 隐藏型号 |
| `codex-auto-review` | `hide` | `medium` | `low, medium, high, xhigh, max` | Codex 内部自动审批复核模型 |

### 3. Codex 火山网关（`ccs-gateway/` 占位前缀，36 个 Slug，均 `visibility: list`）

| 模型家族 | 代表 Slug（前缀 `ccs-gateway/`） | 上下文 | Effort 兼容约束 | 权威榜单数据（2026-12-14） |
| --- | --- | :---: | --- | --- |
| **MiniMax-M4** | `MiniMax-M4` | 1M | `low, medium, high, xhigh, max` | **2026-12 新入榜**：**AA v5.0.2 = 47**（与 Kimi K3.1 Pro 并列国产 #1；Engineering 51 / Finance 53 / Strategy & Ops 55）；**AA TB 4.1 = 56.1%**（厂商 max 56.6%）；WebDev ~1,725；SWE-Marathon v1.2 **44.0%**；*(注：公开版已衰减高危网络安全/0-day 能力，勿用于 `security_audit`)* |
| **Kimi K3.1 Pro** | `{baidu,dashscope,moonshot,tencent}/kimi-k3.1-pro` | 1049K | `low, high, max` *(无 `medium`)* | **AA v5.0.2 ~47**（国产 #1）；TB 4.1 **59.7%**（Claude Code）/ **AA 标准化 68.2%**；Arena Alignment Index **#9（开源权重 #1）** |
| **Qwen4-Max** | `qwen4-max` | 1M | `none, low, high, xhigh` *(无 `medium`)* | **AA v5.0.2 ~43**；WebDev Arena ~1,749 Elo；工具调用与 JSON 回执稳定 |
| **GLM-5.4** | `zhipu/glm-5.4` / `{baidu,tencent,volcengine}/glm-5.4` | 128K (`zhipu/`) / **1M** (`baidu,tencent,volcengine`) | `zhipu/`: `low, medium, high, xhigh`；**其余 3 上游**: `low, high, max` *(无 `medium`/`xhigh`)* | **AA v5.0.2 = 42**；**TB 4.1 = 44.2% (±3.4%)**；DataAnalyticsBench 91%；单任务平均耗时 ~13.1 分钟，适合数据分析与复杂交互 UI（>128K 任务优先走 1M 上游且配 `high`） |
| **Hunyuan 4 (Hy4)** | `hy4`, `hy4-flash`, `hy3` | 128K *(网关)* | `low, medium, high, xhigh` | AA v5.0.2 ~35；SWE-bench Pro **65.7%** / Multilingual **82.9%**；TB 2.1 **85.4%** |
| **DeepSeek V4.1-Flash / V4-Pro** | `{baidu,dashscope,tencent,volcengine}/deepseek-v4.1-flash`, `deepseek-v4-{pro,flash}` | 128K / 1049K | Flash: `low, medium, high, xhigh`；V4 Pro/Flash: `low, high, max` | V4.1-Flash AA v5.0.2 ~32.6，TB 2.1 **90.6%**，极致性价比高并发执行主力 |
| **GLM-5.3 / 5.2** | `{baidu,dashscope,tencent,volcengine,zhipu}/glm-5.3`, `glm-5.3-flash`, `glm-5.2` | 1M | 5.3: `low, high, max`；5.2: `high, max` | GLM-5.3 AA v5.0.2 ~31.7，TB 4.1 **41.2%**，终端安全审计专精 |
| **MiniMax M3.1-Flash / M3** | `MiniMax-M3.1-Flash`, `MiniMax-M3` | 1M | M3.1-Flash: `low, medium, high, xhigh, max`；M3: 不含 `max` | M3.1-Flash AA v5.0.2 **29**，超低成本 1M 文档/日志扫描主力（复杂长程工程升级由 `MiniMax-M4` 承接） |
| **Doubao Seed 2.1 Pro** | `doubao-seed-2.1-pro` | 128K *(网关)* | `low, medium, high, xhigh` | TB 2.1 ~71.0%，火山原生低延迟与高稳工具回执 |
| **历史/辅助系列** | `kimi-k3`, `tencent/kimi-k3`, `kimi-k2.7-code`, `qwen3.8-{max,flash}`, `qwen3.7-{max,plus}` | 262K–1049K | `qwen3.8-*` 仅支持 `low, medium, xhigh` *(无 `high`)* | `qwen3.8-flash` 作 1M 长文低价备选（注：`ccs-gateway/gpt-5.6-sol` 已从网关下线） |

---

## 二、2026-12-14 榜单变动与路由决策要点

1. **`MiniMax-M4` 跻身国产第一梯队（本机网关已上线）**：AA Intelligence Index v5.0.2 取得 **47 分**（与 `Kimi K3.1 Pro` 并列国产 #1），AA 标准化 Terminal-Bench 4.1 达 **56.1%**（显著高于 `GLM-5.4` 的 44.2%），SWE-Marathon v1.2 **44.0%**，且具备 **1M 上下文**与全 5 档 `effort`。路由上补充至 `frontend_impl`、`backend_impl`、`multilingual_repo`、`devops_ci`、`code_review` 与深度 `long_context`；但因公开版对高危网络安全/0-day 能力做了安全衰减，**不列入 `security_audit`**。
2. **`GLM-5.4` 扩展至 4 上游且 `effort` / 上下文分化**：新增 `{baidu,tencent,volcengine}/glm-5.4`（均 **1M 上下文**），但仅支持 `low, high, max`（无 `medium`/`xhigh`），与原有 `zhipu/glm-5.4`（**128K**、`low, medium, high, xhigh`）不同。`data_analytics` 优先路由至 1M 新上游（`high`），而需 `medium` 档的 `frontend_impl`/`gui_vision` 保留 `zhipu/glm-5.4`。
3. **`Kimi K3.1 Pro` 扩展 4 上游并领跑开源 Alignment**：网关新增 `tencent/kimi-k3.1-pro`（共 4 上游轮转）；在 Arena AI 2026-11 刷新的 Alignment Index 中，`gpt-6.2-sol` 领跑公开榜、`kimi-k3.1-pro` 位列 **#9（开源权重 #1）**，进一步巩固二者在 `code_review` 与 `orchestrator` 的主力地位。
4. **`GPT-6.3 Astra` 已上线本机目录并接管主力重推理与终端升级位**：`cc-switch-model-catalog.json`（2026-12-14）已推送 `gpt-6.3-astra`（272K 上下文，AA v5.0.2 **64 分**、`tbench.ai` TB 4.1 **68.2% #2**、HLE-Diamond ~73.9%–74.6%，且 `low`/`medium` 档成本较 6.2 降 ~40%）。路由表已全面以 `gpt-6.3-astra` 接替 `gpt-6.2-astra` 覆盖 `algorithm`、`data_analytics`、`architecture`、`security_audit`、`gui_vision`、`multilingual_repo`、`backend_impl`、`code_review`，并加入 `devops_ci` 终端重型升级位；新增的 `persistent`（24 小时马拉松模式）仅限按需显式调用，调用时须同步调高 `--timeout`/`--total-timeout` 以防触发默认 360s/720s 超时看门狗。
5. **目录清理与规模**：`ccs-gateway/gpt-5.6-sol` 已从 `cc-switch-model-catalog.json` 移除（直连隐藏条目 `gpt-5.6-sol` 仍在），网关 Slug 由 32 个增至 **36 个**，直连新增 `gpt-6.3-astra` 后由 12 个增至 **13 个**，总目录达 **49 个**。
6. **GPT Plus + Google AI Pro 双窗配额与精简高网关路由策略（2026-12-14 重构）**：
   - **精简顺位链（3 槽主架构）**：去掉冗余 6–8 槽长链，多池模板与本机路由统一精简为每角色 **3 个高信号顺位**（主选 → 异构备选 → 跨池兜底），仅 `code_review` 保留 **4 个顺位**（三大海外旗舰盲审互斥 + 1 个网关兜底），总候选数由 88 条降至 **43 条**。
   - **网关覆盖扩至 8/14 角色**：将 `orchestrator` 也切为火山网关首发（`qwen4-max` → `MiniMax-M4` → `gemini-4-neon-high`），连同 `frontend_impl`、`backend_impl`、`multilingual_repo`、`data_analytics`、`devops_ci`、`unit_test`、`long_context`，常规高频调度与执行全面由网关承接，最大程度节省 GPT Plus 与 Google AI Pro 周额度。
   - **高杠杆/审查角色保留旗舰首发与三模型并行会审**：`code_review` 通过 `role_panels.code_review = 3` 默认启用 **GPT (`gpt-6.3-astra`) + Gemini (`gemini-4-carbon-high`) + Claude (`claude-opus-5-5-high`) 三模型并行会审**（任一阻断即保守判为 `VERDICT: REJECT`，若 OpenAI 写码则自动切为 Gemini + Claude + `kimi-k3.1-pro`）；`gui_vision` 为 `gpt-6.3-astra (medium)` → `gemini-4-neon-high` → `hy4`；`ui_design` 为 `claude-opus-5-5-high` → `gpt-6.3-astra (high)` → `zhipu/glm-5.4 (high)`（保护稀缺的 Claude 5.5 合作池）。
