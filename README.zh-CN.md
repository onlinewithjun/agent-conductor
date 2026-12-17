# Agent Conductor

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](pyproject.toml)
[![M8ven Score](https://m8ven.ai/badge/mcp/onlinewithjun-agent-conductor-k2q7ty?v=a61c713932f6e7d429bcdad2405b3375)](https://m8ven.ai/mcp/onlinewithjun-agent-conductor-k2q7ty?s=readme)

[English](README.md) | 简体中文

一个专注于打通 **Codex CLI 与 Antigravity 双向互通**（将 OpenAI GPT 与 Antigravity 下的 Claude / Gemini 串联进同一套工程流水线）的**跨厂商多 Agent 协同编排技能与统一 MCP 服务** — 同时支持通过 **`cc-switch`**、自定义 Codex Profile 与 `~/.agent-conductor/routes.json` 灵活接入其他 OpenAI 兼容网关。

**核心设计哲学**：由主会话担任**唯一接口人**，将 14 维角色智能路由与持久化 ACP / Codex App-Server 连接池、隔离 Git Worktree、受保护测试门禁、跨厂商异构盲审及可断点续跑的 SQLite DAG 引擎串联成确定性工程流水线。

---

## 核心特性

- **Codex ↔ Antigravity 双向互通与写审分离**
  - 原生打通 **Antigravity**（`agy acp`：Gemini / Claude 系列）与 **Codex CLI**（OpenAI GPT 系列）互调协同，并支持通过 **`cc-switch`** 等工具或自定义 Codex Profile + `~/.agent-conductor/routes.json` 扩展接入其他 OpenAI 兼容多上游网关。
  - `run_verified_pipeline` 默认强制**写审厂商分离**（自动排除编码者所属厂商进行盲审），消除单模型思维盲区。
- **持久化双端连接池（免冷启动 + KV Cache 复用）**
  - 基于官方 [`agent-client-protocol`](https://github.com/agentclientprotocol/python-sdk) SDK 常驻 `agy acp --stdio --sandbox`；
  - 原生双向 JSON-RPC 2.0 驱动 `codex app-server`；
  - 按 `(codex_profile, windows_sandbox, context_only)` 隔离池进程，支持 `fork_parallel` 分叉共享前缀缓存、`steer_turn` 活跃回合中途纠偏，以及 `120s` 静默卡死看门狗。
- **外置角色化智能路由与 `429` 自动冷却**
  - [routes.json](routes.json) 定义 14 类研发角色与备选链，支持 `~/.agent-conductor/routes.json` 用户级覆盖或 `AGENT_CONDUCTOR_ROUTES_PATH` 指定路径（多上游网关配置模板见 [routes.example.json](routes.example.json)）。
  - 派发前按本地 Codex 目录校验 `effort` 合法性，遇 `429`/限流按指数退避（`60s → 180s → 600s`）自动切换可用候选。
- **隔离工作树、受保护门禁与多补丁合流闭环**
  - 自动创建分离 Git Worktree，在独立快照中运行 `--verify-cmd` 并拒绝对 `--verify-trusted` 路径的修改；支持通过 `--verify-link` / `verify_readonly_links` 只读挂载 `node_modules` 或 `.venv`，并提供脱敏报错自修与重复错误指纹熔断。
  - `merge_and_verify` 支持多并行 `.patch` 自动合流、可选冲突仲裁与合流后回归验证。
- **SQLite 持久化并行 DAG + 轻量 RepoMap 上下文打包**
  - `pack_context` 生成目录树 + Python AST / 多语言正则 **Symbol RepoMap** + 带行号源码，严格守住 Token 预算；
  - `run_dag` 基于 SQLite（`~/.agent-conductor/dags/`）落库断点，支持并行扇出/汇合与失败后跳过已完成节点无损续跑。
- **零依赖标准库兼容兜底**
  - 即使不安装 `.venv` 第三方依赖，[delegate.py](scripts/delegate.py) 与 [consult_server.py](scripts/consult_server.py) 仍可在纯 Python `3.10+` 标准库下独立运行。

---

## 整体架构

```mermaid
flowchart TD
    User["用户需求"] --> Lead["主会话 AI（唯一接口人 / SKILL.md）"]
    Lead -->|"MCP Stdio（13 个工具）"| Server["orchestrator_server.py（MCPServer）"]
    Server --> Router["pool_router.py + routing.py（角色路由 / 429 冷却）"]
    Router -->|"读取配置"| Routes["routes.json + 本地模型目录"]
    Router -->|"ACP 持久化池"| ACP["acp_pool.py（agy acp）"]
    Router -->|"JSON-RPC 持久化池"| Codex["codex_pool.py（codex app-server）"]
    Router -->|"池不可用时安全回退"| CLI["workers.py（单次 CLI）"]
    Router -->|"写隔离与合流"| WT["worktree.py（Git Worktree / merge_and_verify）"]
    WT -->|"受保护测试与自修"| Gate["delegate.py（快照门禁 / 只读依赖联接）"]
    Server -->|"多步骤依赖编排"| DAG["dag_engine.py（SQLite 持久化 DAG）"]
    Server -->|"结构化仓库抽取"| Pack["context_packer.py（RepoMap + 预算打包）"]
```

---

## 快速开始

### 1. 作为 Agent Skill 安装

使用 Agent Skills 通用 CLI 一键安装：

```bash
npx skills add onlinewithjun/agent-conductor
```

或直接克隆到本地技能目录：

```bash
git clone https://github.com/onlinewithjun/agent-conductor.git
cd agent-conductor
```

### 2. 环境准备与依赖安装

- **基础依赖**：Python `3.10+`、`git`，以及本机已安装并登录的 `agy` 和/或 `codex` CLI。
- **安装统一编排服务依赖（推荐）**：

```bash
# macOS / Linux
python3 -m venv .venv
./.venv/bin/python -m pip install -e .
```

```powershell
# Windows
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

### 3. 一键环境自检与 MCP 注册

内置零依赖自举工具 [scripts/install_mcp.py](scripts/install_mcp.py)（修改配置前自动生成 `.bak` 备份）：

```bash
# macOS / Linux
python3 scripts/install_mcp.py doctor
python3 scripts/install_mcp.py install --dry-run
python3 scripts/install_mcp.py install

# 如需卸载：
python3 scripts/install_mcp.py uninstall
```

```powershell
# Windows
py scripts/install_mcp.py doctor
py scripts/install_mcp.py install --dry-run
py scripts/install_mcp.py install

# 如需卸载：
py scripts/install_mcp.py uninstall
```

> 可加 `--scope project --project-root <dir>` 写入指定项目，或加 `--server consult` 注册零依赖标准库版 [consult_server.py](scripts/consult_server.py)。

---

## 14 维角色路由与自定义配置

配置覆盖优先级（由高到低）：

1. 显式传入的 `provider` + `model` 参数
2. 环境变量 `AGENT_CONDUCTOR_ROUTES_PATH`（同时向下兼容 `COORD_ROUTES_PATH`）
3. 用户级覆盖文件 `~/.agent-conductor/routes.json`（仅填写需覆写的角色即可，其余自动继承默认）
4. 仓库内置 [routes.json](routes.json)

如需通过 `cc-switch`、私有 Codex Profile 或自定义网关接入更多模型并配置多上游轮换，请参考 [routes.example.json](routes.example.json)；14 个内置角色的详细说明、档位校验与冷却策略见 [references/model-routing.md](references/model-routing.md)。

### 三池分工与多上游网关配置 Demo

如果你希望把 **Antigravity**（架构与 UI 定案）、**Codex 直连**（算法攻坚与异构盲审）以及通过 **`cc-switch` 接入的多上游网关**（如 `volcengine/`、`tencent/`、`dashscope/`、`baidu/`、`zhipu/`、`moonshot/` 等 4 上游轮换承接实现与测试）组合在一起，可以直接参考完整示例：

- 分工策略与多上游轮换详解：[examples/multi-pool-routing-demo.md](examples/multi-pool-routing-demo.md)
- 完整 14 角色示范模板：[routes.example.json](routes.example.json)

```bash
mkdir -p ~/.agent-conductor
cp routes.example.json ~/.agent-conductor/routes.json
# 将其中的 "ccs-gateway/" 替换为你本机的实际网关前缀（或设置 "codex_profile"），然后校验：
python3 scripts/install_mcp.py doctor
```

---

## 13 个 MCP 工具全览

由 [scripts/orchestrator_server.py](scripts/orchestrator_server.py) 提供：

| 工具名 | 核心用途 | 关键参数 / 能力亮点 |
| :--- | :--- | :--- |
| `consult` | Codex 线路纯文本会诊 | 支持 `codex_profile`、256K 材料、`session_id` 多轮复用 |
| `consult_antigravity` | Antigravity 线路纯文本会诊 | 常驻 ACP 连接池、策略隔离、支持 `session_id` 多轮复用 |
| `route_consult` | 按角色自动选线会诊 | 传 `role` 自动选模型，遇 `429` 自动冷却并切备线 |
| `dispatch_workspace` | 派发仓库读写任务 | 支持 `routing_role` 或显式模型、`auto_worktree`、受保护门禁与 `resume` |
| `run_verified_pipeline` | 编码 → 门禁 → 异构盲审一条龙 | 支持 `coder_role` / `reviewer_role`、自动排除同厂审查、`auto_fix_on_review` |
| `fork_parallel` | 原生会话分叉并行 | 基于 `base_session_id` 分叉 `N` 个分支并发，复用前缀 KV Cache |
| `steer_turn` | 活跃回合中途纠偏 | 向运行中的 Codex App-Server 回合发送 `turn/steer` 纠偏指令 |
| `pack_context` | 仓库上下文预算打包 | 生成目录树 + 符号 RepoMap + 带行号代码，自动跳过二进制与越界软链 |
| `merge_and_verify` | 多补丁自动合流与门禁 | 隔离工作树内顺序合流多份 `.patch`，可选 AI 冲突仲裁并重跑单测 |
| `run_dag` | 持久化并行 DAG 引擎 | 支持多节点并发与 `${nodes.<id>.<field>}` 传递，SQLite 断点续跑 |
| `worktree_manage` | 工作树与会话清理管家 | 支持 `diff_stat`、`apply_check`、`merge_check`、`remove`、`gc` |
| `pool_status` | 连接池与冷却状态观测 | 查看 ACP / Codex 池存活状态、当前冷却线路，支持 `recycle=True` 回收 |
| `get_ledger` | 模型分工与成本台账 | 返回明细 `entries`、格式化 `markdown` 分工表及 `cache_hit_ratio` 汇总 |

---

## 核心工作流示例

### 1. 零依赖 CLI 派发（无 `.venv` 回退）

```bash
python3 scripts/delegate.py codex gpt-6.2-sol task.md \
  --root /path/to/repo --write --auto-worktree --effort medium \
  --verify-cmd '["python3","-m","unittest"]' --verify-trusted tests \
  --verify-link .venv --verify-repair-feedback --max-repairs 2 --progress
```

### 2. `run_verified_pipeline` 角色化研发闭环

完整流程见[跨厂商审查演示](examples/cross-vendor-review-demo.md)。

- `coder_role="backend_impl"`（按 `routes.json` 自动选型，遇 `429` 自动在干净隔离 worktree 换线重试）
- `reviewer_role="code_review"`（自动排除编码者所属厂商，实现跨厂商盲审）
- `verify_cmd=["python3", "-m", "unittest"]`, `verify_trusted=["tests"]`

### 3. `run_dag` 断点续跑工作流示例

```json
[
  {"id": "pack", "kind": "pack_context", "config": {"root": "/path/to/repo", "focus_paths": ["src"]}},
  {"id": "api", "kind": "workspace", "deps": ["pack"], "config": {"routing_role": "backend_impl", "root": "/path/to/repo", "write": true, "auto_worktree": true, "task": "Implement API\n${nodes.pack.repomap}"}},
  {"id": "ui", "kind": "workspace", "deps": ["pack"], "config": {"routing_role": "frontend_impl", "root": "/path/to/repo", "write": true, "auto_worktree": true, "task": "Implement UI\n${nodes.pack.repomap}"}},
  {"id": "review", "kind": "role_consult", "deps": ["api", "ui"], "config": {"role": "code_review", "material": "API: ${nodes.api.diff_stat}\nUI: ${nodes.ui.diff_stat}"}}
]
```

> 若中途任一节点失败，使用同一 `run_id` 再次调用 `run_dag` 即可自动跳过已 `done` 节点从断点恢复。

---

## 目录结构

```text
agent-conductor/
├── SKILL.md                     # 技能主规范（单一接口人工作流程与规则）
├── README.md                    # 项目说明文档（英文主文档）
├── README.zh-CN.md              # 项目说明文档（简体中文）
├── LICENSE                      # MIT 开源协议
├── pyproject.toml               # Python 项目元数据与 mcp / acp 依赖声明
├── routes.json                  # 默认 14 维角色路由配置表
├── routes.example.json          # 完整 14 角色三池分工与多上游网关示例模板
├── examples/
│   └── multi-pool-routing-demo.md # 三池配额分工与 cc-switch 多上游接入指南
├── references/
│   ├── model-routing.md         # 14 维 SDLC 路由、档位校验与冷却策略手册
│   └── consultation.md          # MCP 接入配置与会诊能力手册
├── scripts/
│   ├── orchestrator_server.py   # 统一 MCP 服务端（13 个工具）
│   ├── pool_router.py           # 调度中枢（连接池路由、门禁流水线、合流验证）
│   ├── routing.py               # 外置路由加载、目录校验与 429 指数退避冷却器
│   ├── catalog.py               # 模型目录解析、厂商分类与 KV Cache 账本
│   ├── acp_pool.py              # Antigravity ACP 持久化连接池（策略隔离 + 看门狗）
│   ├── codex_pool.py            # Codex App-Server 持久化连接池（steer + fork + 看门狗）
│   ├── agent_process.py         # 跨平台超时控制与 Windows Job Object 进程树清理
│   ├── worktree.py              # 分离 Git 工作树、补丁收集、试合流与会话 GC
│   ├── delegate.py              # 零依赖 CLI 派发器、快照门禁与只读联接挂载
│   ├── context_packer.py        # 带多语言符号 RepoMap 的预算感知仓库打包器
│   ├── dag_engine.py            # SQLite 持久化并行 DAG 引擎
│   ├── install_mcp.py           # 零依赖一键环境自检（doctor）与 MCP 安装/卸载工具
│   ├── workers.py               # 单次 CLI 适配器与结构化输出校验
│   ├── consult_server.py        # 零依赖轻量会诊 MCP 服务端（回退入口）
│   └── agy_trajectory.py        # Antigravity SQLite 会话轨迹只读诊断器
└── tests/
    ├── test_coordination.py     # 纯标准库核心契约测试
    ├── test_phase2_orchestrator.py # 持久化池与 MCP 编排测试
    ├── test_phase3_features.py  # 路由冷却、看门狗、Repo 打包与 DAG 测试
    └── test_phase4_upgrades.py  # 外置路由、安装器、RepoMap 与自动合流测试
```

---

## 安全边界

1. **防递归派单**：所有子进程强制注入 `AGENT_ROLE=worker`（及首行 `[ROLE: DELEGATED_WORKER]`），`delegate.py`、`consult_server.py` 与 `orchestrator_server.py` 均在启动时拒绝被 worker 再次启动。
2. **纯文本会诊**：`context_only` 限制 worker 的工具权限。会诊使用独立临时目录，禁用 Codex 的 `shell_tool` 和 `web_search`，并在 Antigravity 应用权限拒绝和工具事件中断。
3. **测试门禁防篡改**：`--verify-trusted` 路径上的任何修改会被直接拒收，验收命令在独立快照 checkout 与剥离凭据的环境中运行。
4. **进程树与联接清理**：Windows 下池子进程绑定 Job Object（`KILL_ON_JOB_CLOSE`），`--verify-link` 卸载前核验重解析点与目标身份，绝不误删源仓库文件。

### 数据流与本地存储

| 工作流 | 发送给模型供应商的数据 |
|---|---|
| `consult`、`consult_antigravity`、`route_consult` | 提供的材料会发送给选定后端。路由故障转移可能将同一份材料发给另一后端。 |
| `dispatch_workspace`、`fork_parallel`、`steer_turn` | 任务文本或任务文件正文、分支提示词、进行中的指令会发给对应后端。工作区 worker 可能把权限范围内读取的文件和命令输出纳入上下文。恢复或分叉会话时可能沿用历史上下文。 |
| `run_verified_pipeline`、`merge_and_verify` | 编码模型接收任务并可访问 worktree。独立审查模型会收到任务字符串、差异统计、补丁片段和验证记录，其中可能包含失败输出。可选的冲突解决会将补丁片段发给工作区 worker。修复轮次可能收到测试或审查反馈。 |
| `pack_context`、`run_dag` | `pack_context` 读取指定根目录并将打包结果返回给 MCP 调用者，全程无需调用模型。DAG 可以通过模板把打包结果或其他节点输出传给后续模型。 |

MCP 服务默认将模型、用量、会话 ID 和任务摘要写入 `~/.agent-conductor/ledger/`。保留的工作区会话绑定记录写入 `~/.agent-conductor/sessions/`，路由冷却状态写入 `~/.agent-conductor/cooldowns.json`。DAG 的输入、节点结果及错误保存在 `~/.agent-conductor/dags/` 下的 SQLite 文件或指定的 `db_path`。托管 worktree 和补丁文件可能留在系统临时目录。后端 CLI 和模型供应商各有自己的会话历史和数据保留策略。

派发前，确认任务内容、工作区可读文件、补丁和测试输出都可分享给可能接收它们的模型供应商和网关。

---

## 运行测试

```bash
# macOS / Linux
python3 -m unittest discover -s tests -p "test_coordination.py" -v
./.venv/bin/python -m unittest discover -s tests -v
```

```powershell
# Windows
py -m unittest discover -s tests -p "test_coordination.py" -v
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

---

## 开源协议

[MIT](LICENSE)
