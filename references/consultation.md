# Context-Only Consultation & Unified MCP Orchestration

Context-only consultation sends curated snippets to a selected model (`consult` for Codex, `consult_antigravity` for Antigravity) without granting workspace write access. For repository reads/writes, protected verification gates, and multi-agent pipelines, use the unified MCP server [scripts/orchestrator_server.py](../scripts/orchestrator_server.py) (`dispatch_workspace`, `run_verified_pipeline`, `merge_and_verify`, `run_dag`) or the zero-dependency CLI [scripts/delegate.py](../scripts/delegate.py).

## Unified MCP Server (Recommended)

Set up the isolated virtual environment and register the MCP server in one step:

```bash
# macOS / Linux
python3 -m venv .venv
./.venv/bin/python -m pip install -e .
python3 scripts/install_mcp.py doctor
python3 scripts/install_mcp.py install --dry-run
python3 scripts/install_mcp.py install
```

```powershell
# Windows
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
py scripts/install_mcp.py doctor
py scripts/install_mcp.py install --dry-run
py scripts/install_mcp.py install
```

Key capabilities provided by `scripts/orchestrator_server.py`:

- **Persistent Dual-Backend Pools**: Keeps `agy acp --stdio --sandbox` (via `agent-client-protocol`) and `codex app-server` (JSON-RPC 2.0) warm, isolated by `(codex_profile, windows_sandbox, context_only)`, with automatic fallback to single-shot CLI if pool startup fails.
- **13 MCP Tools**:
  - `consult` / `consult_antigravity` / `route_consult`: Context-only analysis up to `256,000` characters, optional `session_id` / `persist_session` multi-turn reuse, `notifications/progress` heartbeats, `120s` silent-stall watchdog, and 14-role cooldown failover (`route_consult`).
  - `dispatch_workspace` / `run_verified_pipeline`: Explicit model or role-based routing (`routing_role`, `coder_role`, `reviewer_role`), `--auto-worktree` isolation, `verify_readonly_links` for mounting heavy dependency folders (`node_modules`, `.venv`), duplicate-error fingerprint circuit breaking, and automatic cross-vendor blind review.
  - `fork_parallel` / `steer_turn` / `pack_context` / `merge_and_verify` / `run_dag`: Session forking with prefix KV-cache reuse, live turn steering on Codex App-Server, budget-aware repo packing with multi-language Symbol RepoMap, multi-patch conflict arbitration + verification, and SQLite-persisted resumable parallel DAGs (`${nodes.<id>.<field>}`).
  - `worktree_manage` / `pool_status` / `get_ledger`: Worktree inspection/GC (`diff_stat`, `apply_check`, `merge_check`, `remove`, `gc`), pool health/cooldown diagnostics, and per-model token/cache-hit ledgering.

## Lightweight Stdlib Fallback (`consult_server.py`)

If you do not want to install third-party packages, pass `--server consult` to `scripts/install_mcp.py install` to register [scripts/consult_server.py](../scripts/consult_server.py) (pure Python 3.10+ stdlib).

- **Input limits**: `consult_server.py` accepts up to `64,000` chars of `material` (`orchestrator_server.py` accepts `256,000` chars). Long payloads are delivered via UTF-8 stdin.
- **Model & effort**: `model` must match the host catalog ID. Codex defaults `effort` to `low` when omitted; Antigravity uses the model ID's built-in tier or explicit effort. `timeout_sec` ranges from `30` to `900` (default `360`, overridable via `AGENT_CONSULT_TIMEOUT_SEC`).
- **Profile selection**: Pass `codex_profile` to `consult` to target a specific Codex profile (`<CODEX_HOME>/<profile>.config.toml`).
- **Receipt fields**: Returns `status`, `model`, `result`, `effort`, `session_id`, `usage`, `usage_scope`, `duration_sec`, and `session_event_sec`.
- **Concurrency**: Up to 4 concurrent requests per connection (returns `busy` when full); cancellation notifications terminate active child calls cleanly.

## Execution & Security Boundaries

- **Strict Read-Only Isolation**: Context-only consultations run in an isolated temp directory. Codex disables `shell_tool`, `web_search`, plugins, and hooks, rejecting any non-text tool events. Antigravity runs with a dedicated `--gemini-dir` denying file, command, URL, and MCP permissions and aborts if any tool event appears.
- **Manual / Custom MCP Config**:
  - **Codex (`~/.codex/config.toml`)**: Register `[mcp_servers.agent_conductor]` (or `agent_conductor_consult`) with `command` pointing to `<skillRoot>/.venv/bin/python` (or `<skillRoot>\.venv\Scripts\python.exe`), `args = ["<skillRoot>/scripts/orchestrator_server.py"]`, and `tool_timeout_sec = 420`.
  - **Antigravity (`~/.gemini/config/mcp_config.json`, or `~/.gemini/antigravity/mcp_config.json` on legacy installs)**: Register `mcpServers.agent-conductor` (or `agent-conductor-consult`) with `timeoutSeconds: 420`.

References: [Antigravity Headless CLI](https://antigravity.google/docs/cli/headless/) · [Antigravity Permission Rules](https://antigravity.google/docs/permissions?tab=cli)
