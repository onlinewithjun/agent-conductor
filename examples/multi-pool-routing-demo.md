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
  - `gpt-6.3-astra` reserved for difficult algorithms, concurrency, security cross-checks, complex desktop/multimodal automation, and heavy CI escalation (replacing `gpt-6.2-astra`, which remains available as a backup).
  - `gpt-6.2-sol` for general engineering and **cross-vendor blind review** of Antigravity/gateway patches.
  - `gpt-6.1-terra` for screenshot verification and routine GUI automation.
- **Pool C — Multi-Upstream Gateway via `cc-switch` (High-Throughput Execution Factory)**:
  - Distributes daily workloads across distinct model families to avoid single-provider throttling: `qwen4-max` (backend & fast frontend components), `MiniMax-M4` (1M-context general engineering, CI escalation, and deep repo reads — excluded from `security_audit` due to public security attenuation), `glm-5.4` across 4 upstreams (`volcengine/`/`tencent/`/`baidu/` with 1M context at `high`/`max`, plus `zhipu/` with 128K at `medium`/`high` for data analytics & complex interactive UI), `doubao-seed-2.1-pro` (backend/orchestration fallback), `hy4` (polyglot repo fixes), `volcengine/deepseek-v4.1-flash` (DevOps/unit tests), `kimi-k3.1-pro` across 4 upstreams (`moonshot/`/`dashscope/`/`tencent/`/`baidu/` for heavy architecture, CI escalation, security & blind code review), and `MiniMax-M3.1-Flash` / `qwen3.8-flash` (low-cost 1M scanning).
  - **Optional Codex Profile Isolation**: If your gateway uses a separate Codex profile (`<CODEX_HOME>/<profile>.config.toml`) instead of the active `cc-switch` default, set `"codex_profile": "gateway"` (or your profile name) on those candidates instead of `null`.

---

## 2. Complete 14-Role Division Table

Aligned 1-to-1 with [routes.example.json](../routes.example.json):

| # | Role (`role`) | Primary Route | Escalation / Direct Backup | Gateway Fallback (`ccs-gateway/...`) | Design Rationale |
| :-: | --- | --- | --- | --- | --- |
| 1 | `architecture` | `gemini-4-carbon-high` (`agy`, `high`) | `gpt-6.3-astra` (`high`) → `gemini-4-neon-xhigh` (`xhigh`) | `moonshot/kimi-k3.1-pro` → `dashscope/kimi-k3.1-pro` → `tencent/kimi-k3.1-pro` → `MiniMax-M4` → `qwen4-max` (`high`) | Frontier reasoning for system boundaries & API contracts |
| 2 | `ui_design` | `claude-opus-5-5-high` (`agy`, `high`) | `claude-sonnet-5-5-high` (`agy`, `high`) | `zhipu/glm-5.4` → `volcengine/glm-5.4` → `qwen4-max` (`high`) | Design system & visual polish first, then gateway handoff (`high` required on `volcengine/glm-5.4`) |
| 3 | `orchestrator` | `gemini-4-neon-medium` (`agy`, `medium`) | `gpt-6.2-sol` (`codex`, `medium`) | `doubao-seed-2.1-pro` (`medium`) → `qwen4-max` (`high`) → `MiniMax-M4` (`medium`) | Fast task decomposition & reliable structured handoffs |
| 4 | `frontend_impl` | `ccs-gateway/qwen4-max` (`high`) | `claude-sonnet-5-5-medium` (`agy`, `medium`) | `MiniMax-M4` (`high`) → `zhipu/glm-5.4` (`medium`) | Fast routine UI on Qwen4-Max / Sonnet / MiniMax-M4; complex interactive UI on GLM-5.4 |
| 5 | `backend_impl` | `ccs-gateway/qwen4-max` (`high`) | `gpt-6.2-sol` (`codex`, `medium`) | `MiniMax-M4` (`high`) → `doubao-seed-2.1-pro` (`medium`) → `volcengine/deepseek-v4.1-flash` (`high`) → `tencent/deepseek-v4.1-flash` (`high`) | Spreads high-volume backend edits across 5 families |
| 6 | `multilingual_repo` | `ccs-gateway/hy4` (`high`) | `claude-opus-5-5-medium` (`agy`, `medium`) | `dashscope/kimi-k3.1-pro` → `tencent/kimi-k3.1-pro` → `baidu/kimi-k3.1-pro` → `MiniMax-M4` (`high`) | Strong polyglot SWE & 1M cross-file performance |
| 7 | `algorithm` | `gpt-6.3-astra` (`codex`, `xhigh`; on-demand `ultra`/`persistent`) | `gemini-4-neon-xhigh` (`agy`, `xhigh`) | `baidu/kimi-k3.1-pro` → `moonshot/kimi-k3.1-pro` → `tencent/kimi-k3.1-pro` → `MiniMax-M4` → `deepseek-v4-pro` (`max`) | Maximum reasoning budget for math & concurrency |
| 8 | `data_analytics` | `ccs-gateway/volcengine/glm-5.4` (`high`) | `gpt-6.3-astra` (`codex`, `high`) | `tencent/glm-5.4` → `baidu/glm-5.4` (1M) → `zhipu/glm-5.4` (128K) → `MiniMax-M4` → `deepseek-v4-pro` → `qwen4-max` (`high`) | 1M-context GLM-5.4 upstreams first for large tables/pipelines, then MiniMax-M4 (Finance 53) |
| 9 | `devops_ci` | `ccs-gateway/volcengine/deepseek-v4.1-flash` (`high`) | `gpt-6.3-astra` (`codex`, `high` escalation) | `tencent/` → `dashscope/` → `baidu/deepseek-v4.1-flash` → `MiniMax-M4` (TB 4.1 56.1%) → `moonshot/` → `tencent/kimi-k3.1-pro` (`high`) | High-speed terminal/CI fixes with 4-upstream flash rotation, MiniMax-M4, Kimi K3.1 Pro & GPT-6.3 Astra (TB 4.1 68.2%) escalation |
| 10 | `gui_vision` | `gpt-6.1-terra` (`codex`, `medium`) | `gpt-6.3-astra` (`high`) → `claude-sonnet-5-5-medium` | `hy4` → `zhipu/glm-5.4` (`medium`) | Specialized vision-first routing for GUI checks |
| 11 | `unit_test` | `ccs-gateway/tencent/deepseek-v4.1-flash` (`medium`) | `gpt-6.2-sol` (`codex`, `low`) | `volcengine/` → `dashscope/deepseek-v4.1-flash` → `MiniMax-M3.1-Flash` | Keeps high-output test boilerplate off personal quotas |
| 12 | `security_audit` | `gemini-4-carbon-high` (`agy`, `high`) | `gpt-6.3-astra` (`codex`, `high`) | `zhipu/glm-5.3` → `volcengine/glm-5.3` (`max`) → `moonshot/kimi-k3.1-pro` → `tencent/kimi-k3.1-pro` (`high`) | Deep vulnerability hunting + cross-vendor audit (`MiniMax-M4` excluded) |
| 13 | `code_review` | `gpt-6.2-sol` (`codex`, `medium`) | `claude-opus-5-5-medium` → `gemini-4-carbon-high` | `moonshot/kimi-k3.1-pro` → `tencent/kimi-k3.1-pro` → `qwen4-max` → `MiniMax-M4` → `hy4` (`high`) | Pairs with `exclude_vendors` for true blind review (GPT-6.2 Sol & Kimi K3.1 Pro lead Alignment Index) |
| 14 | `long_context` | `ccs-gateway/MiniMax-M3.1-Flash` (`low`) | `gemini-4-hydrogen-low` (`agy`, `low`) | `qwen3.8-flash` → `deepseek-v4-flash` → `MiniMax-M4` (`low`) | Absorbs 128K–1M log/doc reads on flash models, escalating to `MiniMax-M4` (`low`) for deep 1M repo scans |

---

## 3. Gateway `effort` Compatibility Cheat Sheet

Different gateway models accept different `reasoning.effort` values. Always verify against your local `cc-switch-model-catalog.json` / `models_cache.json` (`RoleRouter` automatically skips candidates whose configured `effort` is absent from the local catalog):

- **`none / low / high / xhigh` (no `medium`)**: `qwen4-max`
- **`low / high / max` (no `medium`)**: `kimi-k3.1-pro`, `deepseek-v4-pro`, `deepseek-v4-flash`, `glm-5.3`, **`{baidu,tencent,volcengine}/glm-5.4` (1M ctx)**
- **`high / max` only (no `low` or `medium`)**: `glm-5.2`
- **`low / medium / xhigh` (no `high`)**: `qwen3.8-max`, `qwen3.8-flash`
- **`low / medium / high / xhigh`**: `deepseek-v4.1-flash`, `doubao-seed-2.1-pro`, `hy4`, `zhipu/glm-5.4` (128K ctx), `MiniMax-M3.1-Flash` & **`MiniMax-M4`** (1M ctx, also support `max`)
- **Codex Direct (`low / medium / high / xhigh / max / ultra / persistent`)**: `gpt-6.3-astra` (272K ctx; do not pin `ultra`/`persistent` in static routes—raise worker timeouts if invoking `persistent` explicitly)
- **Codex Direct (`low / medium / high / xhigh / max / ultra`)**: `gpt-6.2-sol`, `gpt-6.2-astra`, `gpt-6.1-terra`, `gpt-6.1-sol`, `gpt-6-astra`, `gpt-6-sol` (`gpt-reserve` is a hidden fallback quota pool supporting up to `max`; do not pin in static routes)

---

## 4. Multi-Upstream Rotation & Cross-Pool Circuit Breaking

1. **Same-Model Multi-Upstream Rotation** (handled automatically by `CooldownTracker` on `429` / timeout with `60s -> 180s -> 600s` backoff):
   - `deepseek-v4.1-flash`: `volcengine/` → `tencent/` → `dashscope/` → `baidu/`
   - `kimi-k3.1-pro`: `moonshot/` → `dashscope/` → `tencent/` → `baidu/`
   - `glm-5.4`: `volcengine/` → `tencent/` → `baidu/` (1M ctx, `high`/`max`) → `zhipu/` (128K ctx, `high`/`medium`)
   - `glm-5.3`: `zhipu/` → `volcengine/` → `tencent/` → `dashscope/` → `baidu/`
2. **Cross-Pool Fallback**:
   - **Planning Pool**: Antigravity (`claude-opus-5-5` / `gemini-4-carbon`) ↔ Codex (`gpt-6.3-astra`) fail over to each other, then fall back to heavy gateway models (`kimi-k3.1-pro` / `hy4` / `zhipu/glm-5.4`).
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
