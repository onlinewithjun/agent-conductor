# Multi-Pool & Multi-Upstream Gateway Routing Demo

This demo shows a complete, real-world configuration pattern for [routes.example.json](../routes.example.json) combining **Antigravity**, **Codex CLI direct**, and a **multi-upstream OpenAI-compatible gateway** (such as Volcengine, DashScope, Tencent, Zhipu, Moonshot, or Baidu endpoints bridged via **`cc-switch`** or a custom Codex profile).

> **Note**: `ccs-gateway/` in [routes.example.json](../routes.example.json) is a **placeholder prefix**. Replace it with your own gateway prefix from `~/.codex/cc-switch-model-catalog.json` or `~/.codex/models_cache.json`, or let an AI agent populate `~/.agent-conductor/routes.json` using the prompt at the bottom of this page.

---

## 1. Three-Pool Quota & Specialization Architecture

The core idea is to keep fallback chains **lean (3 high-signal slots per role; 4 slots for `code_review`)** while routing **8 of 14 execution/coordination roles** to the `cc-switch` gateway first so GPT Plus and Google AI Pro quotas are preserved for high-leverage design, hard algorithms, GUI vision, security audits, and blind review:

- **Pool A — Google AI Pro / Antigravity (Dual-Pool: Generous Gemini 4 + Scarce Claude 5.5)**:
  - `gemini-4-carbon-high` (Text Arena #1 ~1,527 Elo, TB 4.1 64.5%) for `architecture`, `security_audit`, and #2 cross-vendor `code_review`.
  - `gemini-4-neon` (`high` / `xhigh`) as #2 backup for `gui_vision` and `algorithm`, and #3 safety net for `orchestrator`.
  - `gemini-4-hydrogen-low` as #3 `long_context` direct fallback.
  - `claude-opus-5-5-high` & `claude-sonnet-5-5-medium` (WebDev Arena #1 ~1,818 Elo; scarce partner sub-pool that drains 5h/weekly quotas rapidly) reserved for `ui_design` primary and #3 `code_review` / `frontend_impl` fallback.
- **Pool B — ChatGPT Plus / Codex Direct (Expanded 3× `gpt-6.3-astra` + `gpt-6.2-sol` Backup)**:
  - `gpt-6.3-astra` (AA v5.0.2 = 64, TB 4.1 = 68.2%, ~3× 5h quota vs 6.2-astra, native multimodal) leads `code_review` (`high`), `gui_vision` (`medium`), and `algorithm` (`xhigh`), and serves as #2/#3 escalation for `architecture`, `ui_design`, `security_audit`, `backend_impl`, `multilingual_repo`, and `data_analytics`.
  - `gpt-6.2-sol` (500K context, Alignment Index #1) kept as #3 `unit_test` low-cost fallback.
- **Pool C — Multi-Upstream Gateway via `cc-switch` (8/14 Roles Primary, Zero Subscription Burn)**:
  - Takes primary ownership of routine/high-volume roles (`orchestrator`, `frontend_impl`, `backend_impl`, `multilingual_repo`, `data_analytics`, `devops_ci`, `unit_test`, `long_context`) using `qwen4-max`, `MiniMax-M4` (1M ctx, AA = 47, TB 4.1 = 56.1% — excluded from `security_audit`), `volcengine/glm-5.4` (1M ctx), `hy4`, `deepseek-v4.1-flash`, `MiniMax-M3.1-Flash`, and `qwen3.8-flash`, plus `kimi-k3.1-pro` / `zhipu/glm-5.4` / `zhipu/glm-5.3` as slot-3 gateway safety nets on frontier roles.
  - **Optional Codex Profile Isolation**: If your gateway uses a separate Codex profile (`<CODEX_HOME>/<profile>.config.toml`) instead of the active `cc-switch` default, set `"codex_profile": "gateway"` (or your profile name) on those candidates instead of `null`.

---

## 2. Complete 14-Role Division Table

Aligned 1-to-1 with [routes.example.json](../routes.example.json) (43 total candidates across 14 roles: 3 slots per role, 4 slots for `code_review`):

| # | Role (`role`) | Slot 1 (Primary) | Slot 2 (Distinct Backup) | Slot 3 / Slot 4 (Safety Net) | Design Rationale |
| :-: | --- | --- | --- | --- | --- |
| 1 | `architecture` | `agy/gemini-4-carbon-high` (`high`) | `codex/gpt-6.3-astra` (`high`) | `ccs-gateway/moonshot/kimi-k3.1-pro` (`high`) | Frontier reasoning for system boundaries & API contracts |
| 2 | `ui_design` | `agy/claude-opus-5-5-high` (`high`) | `codex/gpt-6.3-astra` (`high`) | `ccs-gateway/zhipu/glm-5.4` (`high`) | Design system & visual polish first, preserving Claude quota for UI |
| 3 | `orchestrator` | `ccs-gateway/qwen4-max` (`high`) | `ccs-gateway/MiniMax-M4` (`medium`) | `agy/gemini-4-neon-high` (`high`) | Offloads frequent coordination off GPT Plus / AI Pro onto fast gateway flagships |
| 4 | `frontend_impl` | `ccs-gateway/qwen4-max` (`high`) | `ccs-gateway/MiniMax-M4` (`high`) | `agy/claude-sonnet-5-5-medium` (`medium`) | Fast routine UI on Qwen4-Max & MiniMax-M4, saving Claude Sonnet quota |
| 5 | `backend_impl` | `ccs-gateway/qwen4-max` (`high`) | `ccs-gateway/MiniMax-M4` (`high`) | `codex/gpt-6.3-astra` (`medium`) | High-volume gateway edits first, escalating to `gpt-6.3-astra` (`medium`) |
| 6 | `multilingual_repo` | `ccs-gateway/hy4` (`high`) | `ccs-gateway/dashscope/kimi-k3.1-pro` (`high`) | `codex/gpt-6.3-astra` (`medium`) | Strong polyglot SWE & 1M cross-file performance |
| 7 | `algorithm` | `codex/gpt-6.3-astra` (`xhigh`; on-demand `ultra`/`persistent`) | `agy/gemini-4-neon-xhigh` (`xhigh`) | `ccs-gateway/baidu/kimi-k3.1-pro` (`max`) | Maximum reasoning budget for math & concurrency |
| 8 | `data_analytics` | `ccs-gateway/volcengine/glm-5.4` (`high`) | `ccs-gateway/MiniMax-M4` (`high`) | `codex/gpt-6.3-astra` (`high`) | 1M-context GLM-5.4 first for large tables/pipelines, then MiniMax-M4 (Finance 53) |
| 9 | `devops_ci` | `ccs-gateway/volcengine/deepseek-v4.1-flash` (`high`) | `ccs-gateway/MiniMax-M4` (`high`) | `ccs-gateway/moonshot/kimi-k3.1-pro` (`high`) | Full gateway CI stack: fast flash primary, MiniMax-M4 (TB 4.1 56.1%) & Kimi K3.1 Pro backup |
| 10 | `gui_vision` | `codex/gpt-6.3-astra` (`medium`) | `agy/gemini-4-neon-high` (`high`) | `ccs-gateway/hy4` (`medium`) | Native multimodal `gpt-6.3-astra` primary + `neon-high` & `hy4` backups |
| 11 | `unit_test` | `ccs-gateway/tencent/deepseek-v4.1-flash` (`medium`) | `ccs-gateway/MiniMax-M3.1-Flash` (`medium`) | `codex/gpt-6.2-sol` (`low`) | Keeps high-output test boilerplate off GPT Plus & Google AI Pro weekly caps |
| 12 | `security_audit` | `agy/gemini-4-carbon-high` (`high`) | `codex/gpt-6.3-astra` (`high`) | `ccs-gateway/zhipu/glm-5.3` (`max`) | Deep vulnerability hunting + cross-vendor audit (`MiniMax-M4` excluded) |
| 13 | `code_review` | `codex/gpt-6.3-astra` (`high`) | `agy/gemini-4-carbon-high` (`high`) | `agy/claude-opus-5-5-high` (`high`) → `ccs-gateway/moonshot/kimi-k3.1-pro` (`high`) | 3-model parallel panel (`role_panels.code_review=3`: GPT + Gemini + Claude run together; Kimi acts as failover or 3rd reviewer if OpenAI coded) |
| 14 | `long_context` | `ccs-gateway/MiniMax-M3.1-Flash` (`low`) | `ccs-gateway/qwen3.8-flash` (`low`) | `agy/gemini-4-hydrogen-low` (`low`) | Absorbs 128K–1M log/doc reads on low-cost flash models |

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
   - **Planning Pool**: Antigravity (`claude-opus-5-5` / `gemini-4-carbon`) ↔ Codex (`gpt-6.3-astra`) fail over to each other, then fall back to a gateway safety net (`kimi-k3.1-pro` / `zhipu/glm-5.4` / `zhipu/glm-5.3`).
   - **Gateway Pool**: Kept lean at 3 slots (primary gateway family → distinct secondary gateway family → direct subscription safety net such as `gpt-6.3-astra`, `gpt-6.2-sol` `low`, `gemini-4-hydrogen-low`, or `claude-sonnet-5-5-medium`). Note that you can still expand any gateway role with extra provider prefixes (listed in Section 4.1) if a single upstream throttles frequently.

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
