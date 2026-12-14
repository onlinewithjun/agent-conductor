---
name: agent-conductor
description: >-
  Bridge Codex CLI and Antigravity (Claude & Gemini) in one orchestrated workflow
  — with role-based model routing, cross-vendor blind code review, isolated Git
  worktrees, protected verification gates, and durable DAGs, plus optional custom
  gateways via cc-switch or Codex profiles. Skip for trivial single-file edits or
  [ROLE: DELEGATED_WORKER].
---

# Agent Conductor: Single-Lead Multi-Agent Orchestration

The current session acts as the **single lead coordinator** responsible for scoping deliverables, dispatching tasks, verifying workspace state, reviewing evidence, and reporting results. Explicit user model preferences always take precedence. Handle trivial single-step tasks directly.

For complex tasks—cross-layer changes, multi-module refactoring, architecture or UI design handoffs, repeated debugging failures, parallel subtasks, or cross-vendor review—route work using [Model Routing Guide](references/model-routing.md) and [routes.json](routes.json) (overridable at `~/.agent-conductor/routes.json` or via `AGENT_CONDUCTOR_ROUTES_PATH`).

Prefer the unified MCP server [orchestrator_server.py](scripts/orchestrator_server.py) backed by persistent ACP and Codex App-Server pools (`python3 scripts/install_mcp.py doctor` / `install`), or fall back to the zero-dependency CLI [delegate.py](scripts/delegate.py) and [Consultation & MCP Guide](references/consultation.md).

If the task begins with `[ROLE: DELEGATED_WORKER]` or `AGENT_ROLE=worker`, execute only the assigned handoff without spawning sub-agents. Both `delegate.py` and the MCP servers reject recursive worker launches at startup while preserving each host's sandbox and permission boundaries.

## Routing & Division of Labor

- Define deliverables, scope boundaries, and verification commands before dispatching. Provide reviewers only the relevant diffs, call sites, and test evidence.
- Discover active host catalogs before dispatch: run `agy models` for Antigravity, and inspect `CODEX_HOME` or `~/.codex/config.toml` (`model_catalog_json` / `models_cache.json`) for Codex model slugs and supported reasoning efforts.
- If `~/.agent-conductor/routes.json` exists, read it first so user-configured models, Codex profiles, and custom gateways (e.g., via `cc-switch`) are respected in both MCP and CLI modes.
- Always pass an explicit `effort` to Codex (`low` by default when omitted) to avoid inheriting unexpected global defaults. Use `--codex-profile` (CLI) or `codex_profile` (MCP) to target specific Codex profiles; omit to use the host's default profile.
- Follow the **three-tier division of labor** (14 SDLC roles, effort constraints, and cooldown rules are detailed in [Model Routing Guide](references/model-routing.md)):
  1. **Planning & Design Tier**: Use high-reasoning models for system architecture, security audits, and UI/design-system specifications before code generation begins.
  2. **Execution Tier**: Route implementation, unit tests, DevOps scripts, and long-context scans to fast, cost-effective Codex or Antigravity models — or attach additional OpenAI-compatible gateways via `cc-switch`, custom Codex profiles, and `~/.agent-conductor/routes.json`.
  3. **Cross-Vendor Blind Review**: Enforce vendor separation between author and reviewer (`run_verified_pipeline` automatically excludes the coder's vendor when selecting reviewers). By default, `code_review` runs a **3-model parallel panel (`role_panels.code_review = 3`: GPT + Gemini + Claude)** across distinct vendors in both `route_consult` and `run_verified_pipeline` (overridable via `panel_size` or `reviewer_count`).
- Read-only subtasks may run in parallel; concurrent write tasks must use isolated Git worktrees (`--auto-worktree`). Write each handoff file in UTF-8 starting with `[ROLE: DELEGATED_WORKER]`. When using `.agent-handoff/`, add it to the local exclude file returned by `git rev-parse --path-format=absolute --git-path info/exclude`.
- **Lead-session context hygiene**: Keep the coordinator context lean to reduce host stream/timeout failures—offload multi-step read-only codebase or remote environment exploration (especially when context exceeds ~120k–150k tokens) to read-only sub-agents/workers (host sub-agents, `dispatch_workspace` read-only, `delegate.py` without `--write`, or MCP `pack_context`) instead of chaining dozens of exploratory tool calls inline, and suggest `/compact` or a fresh session before starting a heavy implementation and build/verification phase in an already long conversation.

## Dispatch, Verification Gates & MCP Tools

Use `py` on Windows or `python3` on macOS/Linux:

```bash
python3 scripts/delegate.py codex <model> <taskPath> --root <projectRoot> --context-only --effort medium
python3 scripts/delegate.py agy <model> <taskPath> --root <projectRoot> --write --auto-worktree --progress
python3 scripts/delegate.py codex <model> <taskPath> --root <worktreeDir> --write --effort high --persist-session
```

- **Context-only consultation** runs inside an isolated temp directory with file/command/network/MCP actions disabled (`material` passed via UTF-8 stdin).
- **Isolated worktrees & protected verification (`--auto-worktree`, `--verify-cmd`, `--verify-trusted`)**: Candidates run in detached worktrees. Edits to `--verify-trusted` paths are rejected, verification commands run inside a clean snapshot checkout with stripped credentials (supporting `--verify-link` / `verify_readonly_links` for `node_modules` or `.venv`), and assertion failures trigger bounded self-repair with sanitized diagnostics and duplicate-error circuit breaking.
- **Session continuity (`--persist-session` / `--resume`)**: Retained handles preserve model, effort, profile, mode, worktree, and verification binding across follow-up turns.
- **Timeouts**: Default total budget is `720s` (`--total-timeout`), with `360s` per turn/verification (`--timeout`) and a `120s` silent-stall watchdog.
- **Unified MCP Server (`scripts/orchestrator_server.py`)** exposes 13 tools: `consult`, `consult_antigravity`, `route_consult`, `dispatch_workspace`, `run_verified_pipeline`, `fork_parallel`, `steer_turn`, `pack_context` (with multi-language Symbol RepoMap), `merge_and_verify` (multi-patch merging, conflict resolution, and regression verification), `run_dag` (SQLite-persisted resumable parallel DAG), `worktree_manage`, `pool_status`, and `get_ledger` (including KV Cache hit ratio).

## Fault Recovery & Checkpoints

- On Antigravity errors, inspect the `trajectory_diag` matching the returned `session_id` (requires a session ID to correlate traces).
- After rate limits (`429`) or timeouts on write tasks, confirm the previous worker has exited and inspect its worktree, commits, and verification output before resuming or switching routes.
- Record handoff state for long-running or interrupted tasks in `.agent-handoff/checkpoint.md` (goals, worktree path, test evidence, open issues, next steps—never write credentials).

## Model Division Report

At the end of the final response, list every model that actually participated (one line each):
`<model> (<channel>, effort: <value-or-unconfirmed>) — <task summary>`
Include the lead session and all invoked sub-agents/workers. If none were invoked, explicitly state that no sub-agents were used.
