# Model Routing, Division of Labor & Failover Guide

This guide complements [SKILL.md](../SKILL.md) by defining the 14-role SDLC routing framework, effort compatibility checks, and cooldown/failover behavior used by `agent-conductor`. Always verify live availability against `agy models` and your local Codex catalog (`CODEX_HOME` / `~/.codex/config.toml` -> `model_catalog_json` or `models_cache.json`).

## 1. Three-Tier Capability & Quota Strategy

Rather than locking you to one provider, `agent-conductor` organizes models into three functional tiers:

- **Planning & Design Tier**: High-reasoning models reserved for architecture, security audits, algorithm design, and UI/design-system specifications where token volume is modest and decision leverage is high.
- **Execution Tier**: Fast, cost-effective Codex or Antigravity models — or additional OpenAI-compatible gateways attached via **`cc-switch`**, custom Codex profiles, and `~/.agent-conductor/routes.json` — for feature implementation, unit tests, DevOps scripts, and 1M-context repo exploration.
- **Cross-Vendor Blind Review**: `run_verified_pipeline` enforces vendor separation (`exclude_vendors={coder_vendor}`) so patches are never reviewed by the same model family that wrote them. When `role_panels.code_review` is set to `3` (the default), `route_consult` and `run_verified_pipeline` launch up to **3 distinct-vendor reviewers in parallel** (GPT + Gemini + Claude, or 2-3 remaining vendors after excluding the coder's vendor) and reject conservatively if any reviewer requests changes (overridable via `panel_size` / `reviewer_count`).

To customize routes with `cc-switch` model catalogs, your own Codex profiles, or multi-upstream gateway slugs, copy [routes.example.json](../routes.example.json) to `~/.agent-conductor/routes.json` (or set `AGENT_CONDUCTOR_ROUTES_PATH`). For a complete real-world blueprint covering three-pool specialization, gateway `effort` compatibility, and multi-upstream rotation, see [Multi-Pool & Multi-Upstream Gateway Routing Demo](../examples/multi-pool-routing-demo.md). Only the roles you override need to be specified; omitted roles fall back to the built-in [routes.json](../routes.json).

## 2. Default 14-Role SDLC Routing Table

| # | Role (`role`) | Primary Route (`provider / model / effort`) | Fallback Chain | Purpose |
| :-: | --- | --- | --- | --- |
| 1 | `architecture` | `agy` / `gemini-4-carbon-high` (`high`) | `gpt-6.3-astra` → `gemini-4-neon-xhigh` → `claude-opus-5-5-high` | System architecture, API contracts, design sign-off |
| 2 | `ui_design` | `agy` / `claude-opus-5-5-high` (`high`) | `claude-sonnet-5-5-high` → `gpt-6.3-astra` → `gemini-4-carbon-high` | Visual hierarchy, interaction design, design tokens |
| 3 | `orchestrator` | `agy` / `gemini-4-neon-high` (`high`) | `gpt-6.3-astra` → `gpt-6.2-sol` → `claude-sonnet-5-5-medium` | Task decomposition and coordination |
| 4 | `frontend_impl` | `agy` / `claude-sonnet-5-5-medium` (`medium`) | `gpt-6.3-astra` → `gemini-4-neon-medium` | UI components, styling, client state |
| 5 | `backend_impl` | `codex` / `gpt-6.3-astra` (`medium`) | `gemini-4-neon-medium` → `gpt-6.2-sol` → `claude-sonnet-5-5-medium` | Services, APIs, multi-file backend features |
| 6 | `multilingual_repo` | `codex` / `gpt-6.3-astra` (`medium`) | `gemini-4-carbon-high` → `claude-opus-5-5-medium` → `gpt-6.2-sol` | Cross-language polyglot repository fixes |
| 7 | `algorithm` | `codex` / `gpt-6.3-astra` (`xhigh`) | `gemini-4-neon-xhigh` → `gemini-4-carbon-high` → `claude-opus-5-5-high` | Complex algorithms, concurrency, math modeling (on-demand `ultra`/`persistent` supported) |
| 8 | `data_analytics` | `codex` / `gpt-6.3-astra` (`high`) | `gemini-4-neon-high` → `gpt-6.2-sol` | SQL tuning, data pipelines, analysis scripts |
| 9 | `devops_ci` | `codex` / `gpt-6.3-astra` (`medium`) | `gemini-4-carbon-high` → `gpt-6.2-sol` → `claude-sonnet-5-5-high` | Shell scripts, CI/CD, container & build debugging |
| 10 | `gui_vision` | `codex` / `gpt-6.3-astra` (`medium`) | `gemini-4-neon-high` → `gpt-6.1-terra` → `claude-sonnet-5-5-medium` | Desktop GUI automation & screenshot verification |
| 11 | `unit_test` | `agy` / `gemini-4-hydrogen-low` (`low`) | `gpt-6.2-sol` → `claude-sonnet-5-5-medium` | Unit tests, mocks, regression fixtures |
| 12 | `security_audit` | `agy` / `gemini-4-carbon-high` (`high`) | `gpt-6.3-astra` → `claude-opus-5-5-high` | Threat modeling, permission & vulnerability review |
| 13 | `code_review` | `codex` / `gpt-6.3-astra` (`high`) | `gemini-4-carbon-high` → `claude-opus-5-5-high` → `gpt-6.2-sol` | 3-model parallel panel (`role_panels.code_review=3`: GPT + Gemini + Claude, coder vendor auto-excluded) |
| 14 | `long_context` | `agy` / `gemini-4-hydrogen-low` (`low`) | `gemini-4-neon-medium` → `gpt-6.2-sol` | Large log scanning, codebase exploration, docs |

## 3. Effort Validation & Codex Profile Checks

- **Catalog-driven effort filtering**: Before selecting a Codex candidate, `RoleRouter` checks the model's `supported_reasoning_levels` / `supported_efforts` from the local Codex catalog (if present) and skips candidates whose configured `effort` is unsupported.
- **Direct Codex `ultra`/`persistent` effort & hidden fallback pools** *(verified 2026-12-14)*: `gpt-6.3-astra` is now live in `cc-switch-model-catalog.json` (272K context) and supports `low`/`medium`/`high`/`xhigh`/`max`/`ultra`/`persistent`, replacing `gpt-6.2-astra` in primary/escalation routes; keep `gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6.1-terra`, `gpt-6.1-sol`, `gpt-6-astra`, and `gpt-6-sol` (all up to `ultra`) as direct backups. Keep static defaults at `medium`/`high`/`xhigh`, and pass `ultra` or `persistent` explicitly only for extreme escalations (warning: `persistent` is a long-horizon marathon mode that can exceed standard 360s/720s worker timeouts unless `--timeout`/`--total-timeout` are raised). `gpt-reserve` is a hidden Codex fallback quota pool (replacing legacy `gpt-daybreak-*` / `gpt-5.5`) and should not be pinned as a static primary route.
- **Gateway `effort` divergence (`glm-5.4` & `MiniMax-M4`)**: In `cc-switch-model-catalog.json`, `{baidu,tencent,volcengine}/glm-5.4` expose a 1M context window but only accept `low`/`high`/`max` (no `medium` or `xhigh`), whereas `zhipu/glm-5.4` has 128K context and accepts `low`/`medium`/`high`/`xhigh`. `MiniMax-M4` (1M context) supports `low`/`medium`/`high`/`xhigh`/`max`.
- **Subscription quota economics (ChatGPT Plus + Google AI Pro)**:
  - **ChatGPT Plus (5h rolling + weekly cap)**: `gpt-6.3-astra` carries ~3x higher 5h allowance than `6.2-astra` and ~25% faster serving, making it the primary driver for `code_review` (`high`), `gui_vision` (`medium`), `algorithm` (`xhigh`), `data_analytics` (`high`), `devops_ci` (`medium`), `backend_impl` (`medium`), and `multilingual_repo` (`medium`); reserve `gpt-6.2-sol` (500K context) for `unit_test`/`long_context` boilerplate and large-diff fallbacks.
  - **Google AI Pro (5h rolling + weekly cap with sub-pool separation)**: Antigravity's native Gemini 4 pool (`gemini-4-carbon-high`, `gemini-4-neon-high`, `gemini-4-hydrogen-low`) offers higher baseline throughput than the partner Claude 5.5 pool, which depletes rapidly on reasoning-heavy sessions. Reserve `claude-opus-5-5-high` primarily for `ui_design` and #3 blind `code_review` fallback, while routing `orchestrator` (`gemini-4-neon-high`), `architecture` / `security_audit` (`gemini-4-carbon-high`), and `unit_test` / `long_context` (`gemini-4-hydrogen-low`) through Gemini 4.
- **Profile availability**: Candidates specifying a `codex_profile` require `<CODEX_HOME>/<profile>.config.toml` to exist; otherwise they are skipped automatically so missing profiles never break failover chains.

## 4. Cooldown & Multi-Upstream Failover

1. **Exponential Cooldown (`CooldownTracker`)**: Transient upstream failures (`429`, rate limits, connection timeouts) place the `(provider, model, codex_profile)` tuple into persistent cooldown (`~/.agent-conductor/cooldowns.json`) with exponential backoff: `60s -> 180s -> 600s`.
2. **Safe Write Failover**:
   - Read-only consultations (`route_consult`) fail over immediately to the next eligible candidate.
   - Workspace writes (`dispatch_workspace`, `run_verified_pipeline`) first confirm the previous worker has exited and retry the next candidate inside a clean, isolated worktree from the same baseline.
3. **Custom Multi-Upstream Rotation**: When using `cc-switch`, an OpenAI-compatible proxy, or a multi-provider gateway (see [routes.example.json](../routes.example.json) and [examples/multi-pool-routing-demo.md](../examples/multi-pool-routing-demo.md)), list multiple upstream slugs in order for the same role so `RoleRouter` automatically rotates across upstreams when any single provider throttles.
