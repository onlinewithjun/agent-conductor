# Multi-Pool & Multi-Upstream Gateway Routing Demo

This demo shows a complete, real-world configuration pattern for [routes.example.json](../routes.example.json) combining **Antigravity**, **Codex CLI direct**, and a **multi-upstream OpenAI-compatible gateway** (such as Volcengine, DashScope, Tencent, Zhipu, Moonshot, or Baidu endpoints bridged via **`cc-switch`** or a custom Codex profile).

> **Note**: `ccs-gateway/` in [routes.example.json](../routes.example.json) is a **placeholder prefix**. Replace it with your own gateway prefix from `~/.codex/cc-switch-model-catalog.json` or `~/.codex/models_cache.json`, or let an AI agent populate `~/.agent-conductor/routes.json` using the prompt at the bottom of this page.

---

## 1. Three-Pool Quota & Specialization Architecture

The core idea is to route **low-token, high-leverage design and review work** to frontier personal pools while offloading **high-token implementation, tests, CI scripts, and 1M-context scans** across multiple gateway model families so no single upstream hits rate limits prematurely:

- **Pool A — Antigravity (Planning, UI Aesthetics & Security)**:
  - `claude-opus-5-5-high` for UI aesthetics, interaction architecture, and design systems.
  - `gemini-4-carbon-high` for long-horizon system architecture and security audits.
  - `gemini-4-neon` (`medium` / `xhigh`) as the cost-effective lead coordinator and escalation backup.
  - `claude-sonnet-5-5` / `gemini-4-hydrogen` for medium UI implementation and lightweight 1M reads.
- **Pool B — Codex Direct (Hard Algorithms, GUI Vision & Cross-Vendor Final Review)**:
  - `gpt-6.2-astra` reserved for difficult algorithms, concurrency, security cross-checks, and complex desktop automation.
  - `gpt-6.2-sol` for general engineering and **cross-vendor blind review** of Antigravity/gateway patches.
  - `gpt-6.1-terra` for screenshot verification and routine GUI automation.
- **Pool C — Multi-Upstream Gateway via `cc-switch` (High-Throughput Execution Factory)**:
  - Distributes daily workloads across distinct model families to avoid single-provider throttling: `qwen4-max` (backend & fast frontend components), `zhipu/glm-5.4` (data analytics & complex interactive UI), `doubao-seed-2.1-pro` (backend/orchestration fallback), `hy4` (polyglot repo fixes), `volcengine/deepseek-v4.1-flash` (DevOps/unit tests), `moonshot/kimi-k3.1-pro` (heavy architecture, CI escalation, security & blind code review), and `MiniMax-M3.1-Flash` / `qwen3.8-flash` (1M-context scanning).
  - **Optional Codex Profile Isolation**: If your gateway uses a separate Codex profile (`<CODEX_HOME>/<profile>.config.toml`) instead of the active `cc-switch` default, set `"codex_profile": "gateway"` (or your profile name) on those candidates instead of `null`.

---

## 2. Complete 14-Role Division Table

Aligned 1-to-1 with [routes.example.json](../routes.example.json):

| # | Role (`role`) | Primary Route | Escalation / Direct Backup | Gateway Fallback (`ccs-gateway/...`) | Design Rationale |
| :-: | --- | --- | --- | --- | --- |
| 1 | `architecture` | `gemini-4-carbon-high` (`agy`, `high`) | `gpt-6.2-astra` (`high`) → `gemini-4-neon-xhigh` (`xhigh`) | `moonshot/kimi-k3.1-pro` → `dashscope/kimi-k3.1-pro` → `qwen4-max` (`high`) | Frontier reasoning for system boundaries & API contracts |
| 2 | `ui_design` | `claude-opus-5-5-high` (`agy`, `high`) | `claude-sonnet-5-5-high` (`agy`, `high`) | `zhipu/glm-5.4` → `qwen4-max` (`high`) | Design system & visual polish first, then gateway handoff |
| 3 | `orchestrator` | `gemini-4-neon-medium` (`agy`, `medium`) | `gpt-6.2-sol` (`codex`, `medium`) | `doubao-seed-2.1-pro` (`medium`) → `qwen4-max` (`high`) | Fast task decomposition & reliable structured handoffs |
| 4 | `frontend_impl` | `ccs-gateway/qwen4-max` (`high`) | `claude-sonnet-5-5-medium` (`agy`, `medium`) | `zhipu/glm-5.4` (`medium`) | Fast routine UI on Qwen4-Max / Sonnet; complex interactive UI on GLM-5.4 |
| 5 | `backend_impl` | `ccs-gateway/qwen4-max` (`high`) | `gpt-6.2-sol` (`codex`, `medium`) | `doubao-seed-2.1-pro` → `volcengine/deepseek-v4.1-flash` → `tencent/deepseek-v4.1-flash` | Spreads high-volume backend edits across 4 families |
| 6 | `multilingual_repo` | `ccs-gateway/hy4` (`high`) | `claude-opus-5-5-medium` (`agy`, `medium`) | `dashscope/kimi-k3.1-pro` → `baidu/kimi-k3.1-pro` (`high`) | Strong polyglot SWE performance across large repos |
| 7 | `algorithm` | `gpt-6.2-astra` (`codex`, `xhigh`; on-demand `ultra`) | `gemini-4-neon-xhigh` (`agy`, `xhigh`) | `baidu/kimi-k3.1-pro` → `moonshot/kimi-k3.1-pro` → `deepseek-v4-pro` (`max`) | Maximum reasoning budget for math & concurrency |
| 8 | `data_analytics` | `ccs-gateway/zhipu/glm-5.4` (`high`) | `gpt-6.2-astra` (`codex`, `high`) | `deepseek-v4-pro` → `qwen4-max` (`high`) | Strong SQL, analytical scripting & tabular reasoning (AA v5.0.2 = 42, DataAnalyticsBench 91%) |
| 9 | `devops_ci` | `ccs-gateway/volcengine/deepseek-v4.1-flash` (`high`) | — | `tencent/` → `dashscope/` → `baidu/deepseek-v4.1-flash` → `hy4` → `moonshot/kimi-k3.1-pro` (`high`) | High-speed terminal/CI fixes with 4-upstream rotation & Kimi K3.1 Pro heavy fallback |
| 10 | `gui_vision` | `gpt-6.1-terra` (`codex`, `medium`) | `gpt-6.2-astra` (`high`) → `claude-sonnet-5-5-medium` | `hy4` → `zhipu/glm-5.4` (`medium`) | Specialized vision-first routing for GUI checks |
| 11 | `unit_test` | `ccs-gateway/tencent/deepseek-v4.1-flash` (`medium`) | `gpt-6.2-sol` (`codex`, `low`) | `volcengine/` → `dashscope/deepseek-v4.1-flash` → `MiniMax-M3.1-Flash` | Keeps high-output test boilerplate off personal quotas |
| 12 | `security_audit` | `gemini-4-carbon-high` (`agy`, `high`) | `gpt-6.2-astra` (`codex`, `high`) | `zhipu/glm-5.3` → `volcengine/glm-5.3` (`max`) → `moonshot/kimi-k3.1-pro` (`high`) | Deep vulnerability hunting + cross-vendor audit |
| 13 | `code_review` | `gpt-6.2-sol` (`codex`, `medium`) | `claude-opus-5-5-medium` → `gemini-4-carbon-high` | `moonshot/kimi-k3.1-pro` → `qwen4-max` → `hy4` (`high`) | Pairs with `exclude_vendors` for true blind review (Kimi K3.1 Pro leads AA TB 4.1 at 68.2%) |
| 14 | `long_context` | `ccs-gateway/MiniMax-M3.1-Flash` (`low`) | `gemini-4-hydrogen-low` (`agy`, `low`) | `qwen3.8-flash` → `deepseek-v4-flash` (`low`) | Absorbs 128K–1M log/doc reads on gateway flash models |

---

## 3. Gateway `effort` Compatibility Cheat Sheet

Different gateway models accept different `reasoning.effort` values. Always verify against your local `cc-switch-model-catalog.json` / `models_cache.json` (`RoleRouter` automatically skips candidates whose configured `effort` is absent from the local catalog):

- **`none / low / high / xhigh` (no `medium`)**: `qwen4-max`
- **`low / high / max` (no `medium`)**: `kimi-k3.1-pro`, `deepseek-v4-pro`, `deepseek-v4-flash`, `glm-5.3`
- **`high / max` only (no `low` or `medium`)**: `glm-5.2`
- **`low / medium / xhigh` (no `high`)**: `qwen3.8-max`, `qwen3.8-flash`
- **`low / medium / high / xhigh`**: `deepseek-v4.1-flash`, `doubao-seed-2.1-pro`, `hy4`, `zhipu/glm-5.4`, `MiniMax-M3.1-Flash` (also supports `max`)
- **Codex Direct (`low / medium / high / xhigh / max / ultra`)**: `gpt-6.2-sol`, `gpt-6.2-astra`, `gpt-6.1-terra`, `gpt-6.1-sol`, `gpt-6-astra`, `gpt-6-sol` (`gpt-reserve` is a hidden fallback quota pool supporting up to `max`; do not pin in static routes)

---

## 4. Multi-Upstream Rotation & Cross-Pool Circuit Breaking

1. **Same-Model Multi-Upstream Rotation** (handled automatically by `CooldownTracker` on `429` / timeout with `60s -> 180s -> 600s` backoff):
   - `deepseek-v4.1-flash`: `volcengine/` → `tencent/` → `dashscope/` → `baidu/`
   - `kimi-k3.1-pro`: `moonshot/` → `dashscope/` → `baidu/`
   - `glm-5.3`: `zhipu/` → `volcengine/` → `tencent/` → `dashscope/` → `baidu/`
2. **Cross-Pool Fallback**:
   - **Planning Pool**: Antigravity (`claude-opus-5-5` / `gemini-4-carbon`) ↔ Codex (`gpt-6.2-astra`) fail over to each other, then fall back to heavy gateway models (`kimi-k3.1-pro` / `hy4` / `zhipu/glm-5.4`).
   - **Gateway Pool**: If all gateway upstreams throttle simultaneously, routes fall back to low-cost direct models (`gpt-6.2-sol` `low` / `gemini-4-hydrogen-low` / `claude-sonnet-5-5-medium`).

---

## 5. Quick Setup (For Humans & Agents)

### Manual Setup

```bash
# 1. Copy the blueprint to your user-level config (outside the git repo)
mkdir -p ~/.agent-conductor
cp routes.example.json ~/.agent-conductor/routes.json

# 2. Replace "ccs-gateway/" with your actual gateway prefix (or set "codex_profile")
# 3. Validate syntax, effort compatibility, and local catalogs:
python3 scripts/install_mcp.py doctor
```

```powershell
# Windows PowerShell
New-Item -ItemType Directory -Force "$env:USERPROFILE\.agent-conductor" | Out-Null
Copy-Item routes.example.json "$env:USERPROFILE\.agent-conductor\routes.json"
# Replace "ccs-gateway/" with your actual prefix, then verify:
py scripts/install_mcp.py doctor
```

### Prompt for Your AI Agent

> "Inspect my local `agy models` and Codex catalog (`~/.codex/config.toml` / `cc-switch-model-catalog.json`), use `examples/multi-pool-routing-demo.md` and `routes.example.json` as the template, write a customized `~/.agent-conductor/routes.json` matching my available models and gateway prefixes, and verify it with `install_mcp.py doctor`."
