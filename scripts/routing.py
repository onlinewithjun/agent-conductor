"""Role-based smart routing, 429 multi-upstream rotation, and exponential cooldowns."""
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Lock
import time
from typing import Any

from catalog import load_codex_catalog, model_vendor, resolve_codex_home, validate_effort_against_catalog
from workers import PROFILE_NAME


@dataclass(frozen=True)
class RouteCandidate:
    provider: str
    model: str
    effort: str | None = None
    codex_profile: str | None = None

    @property
    def key(self) -> tuple[str, str, str | None]:
        return (self.provider, self.model, self.codex_profile)


ROLE_ROUTES: dict[str, list[RouteCandidate]] = {
    "architecture": [
        RouteCandidate("agy", "gemini-4-carbon-high", "high"),
        RouteCandidate("codex", "gpt-6.3-astra", "high"),
        RouteCandidate("agy", "gemini-4-neon-xhigh", "xhigh"),
        RouteCandidate("agy", "claude-opus-5-5-high", "high"),
    ],
    "ui_design": [
        RouteCandidate("agy", "claude-opus-5-5-high", "high"),
        RouteCandidate("agy", "claude-sonnet-5-5-high", "high"),
        RouteCandidate("codex", "gpt-6.3-astra", "high"),
        RouteCandidate("agy", "gemini-4-carbon-high", "high"),
    ],
    "orchestrator": [
        RouteCandidate("agy", "gemini-4-neon-high", "high"),
        RouteCandidate("codex", "gpt-6.3-astra", "medium"),
        RouteCandidate("codex", "gpt-6.2-sol", "medium"),
        RouteCandidate("agy", "claude-sonnet-5-5-medium", "medium"),
    ],
    "frontend_impl": [
        RouteCandidate("agy", "claude-sonnet-5-5-medium", "medium"),
        RouteCandidate("codex", "gpt-6.3-astra", "medium"),
        RouteCandidate("agy", "gemini-4-neon-medium", "medium"),
    ],
    "backend_impl": [
        RouteCandidate("codex", "gpt-6.3-astra", "medium"),
        RouteCandidate("agy", "gemini-4-neon-medium", "medium"),
        RouteCandidate("codex", "gpt-6.2-sol", "medium"),
        RouteCandidate("agy", "claude-sonnet-5-5-medium", "medium"),
    ],
    "multilingual_repo": [
        RouteCandidate("codex", "gpt-6.3-astra", "medium"),
        RouteCandidate("agy", "gemini-4-carbon-high", "high"),
        RouteCandidate("agy", "claude-opus-5-5-medium", "medium"),
        RouteCandidate("codex", "gpt-6.2-sol", "medium"),
    ],
    "algorithm": [
        RouteCandidate("codex", "gpt-6.3-astra", "xhigh"),
        RouteCandidate("agy", "gemini-4-neon-xhigh", "xhigh"),
        RouteCandidate("agy", "gemini-4-carbon-high", "high"),
        RouteCandidate("agy", "claude-opus-5-5-high", "high"),
    ],
    "data_analytics": [
        RouteCandidate("codex", "gpt-6.3-astra", "high"),
        RouteCandidate("agy", "gemini-4-neon-high", "high"),
        RouteCandidate("codex", "gpt-6.2-sol", "medium"),
    ],
    "devops_ci": [
        RouteCandidate("codex", "gpt-6.3-astra", "medium"),
        RouteCandidate("agy", "gemini-4-carbon-high", "high"),
        RouteCandidate("codex", "gpt-6.2-sol", "medium"),
        RouteCandidate("agy", "claude-sonnet-5-5-high", "high"),
    ],
    "gui_vision": [
        RouteCandidate("codex", "gpt-6.3-astra", "medium"),
        RouteCandidate("agy", "gemini-4-neon-high", "high"),
        RouteCandidate("codex", "gpt-6.1-terra", "medium"),
        RouteCandidate("agy", "claude-sonnet-5-5-medium", "medium"),
    ],
    "unit_test": [
        RouteCandidate("agy", "gemini-4-hydrogen-low", "low"),
        RouteCandidate("codex", "gpt-6.2-sol", "low"),
        RouteCandidate("agy", "claude-sonnet-5-5-medium", "medium"),
    ],
    "security_audit": [
        RouteCandidate("agy", "gemini-4-carbon-high", "high"),
        RouteCandidate("codex", "gpt-6.3-astra", "high"),
        RouteCandidate("agy", "claude-opus-5-5-high", "high"),
    ],
    "code_review": [
        RouteCandidate("codex", "gpt-6.3-astra", "high"),
        RouteCandidate("agy", "gemini-4-carbon-high", "high"),
        RouteCandidate("agy", "claude-opus-5-5-high", "high"),
        RouteCandidate("codex", "gpt-6.2-sol", "high"),
    ],
    "long_context": [
        RouteCandidate("agy", "gemini-4-hydrogen-low", "low"),
        RouteCandidate("agy", "gemini-4-neon-medium", "medium"),
        RouteCandidate("codex", "gpt-6.2-sol", "low"),
    ],
}

DEFAULT_ROLE_PANELS: dict[str, int] = {
    "code_review": 3,
}

_NON_RETRYABLE_MARKERS = (
    "attempted a tool action",
    "does not support effort",
    "conflicts with the selected model id",
    "worker blocked",
    "profile not found",
    "requires codex",
    "invalid worker status",
    "validation",
)

_RETRYABLE_MARKERS = (
    "429",
    "rate limit",
    "ratelimit",
    "too many requests",
    "quota",
    "resource_exhausted",
    "overloaded",
    "502",
    "503",
    "504",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "temporarily unavailable",
    "connection reset",
    "stalled with no activity",
)


def is_retryable_upstream_error(exc: Exception) -> bool:
    """Return True when exc looks like a transient upstream/rate-limit failure."""
    msg = str(exc).lower()
    if any(marker in msg for marker in _NON_RETRYABLE_MARKERS):
        return False
    return any(marker in msg for marker in _RETRYABLE_MARKERS)


def classify_error_code(reason: str) -> str:
    """Map raw failure text to a sanitized allowlisted diagnostic code."""
    low = (reason or "").lower()
    if any(k in low for k in ("429", "rate limit", "ratelimit", "too many requests")):
        return "rate_limit_429"
    if any(k in low for k in ("quota", "resource_exhausted")):
        return "quota_exhausted"
    if "stalled with no activity" in low:
        return "stalled"
    if any(k in low for k in ("502", "503", "504", "overloaded", "bad gateway", "service unavailable", "gateway timeout")):
        return "upstream_5xx"
    return "transient_error"


@contextmanager
def _locked_file(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    with lock_path.open("a+b") as stream:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    time.sleep(0.02)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


class CooldownTracker:
    """Cross-process atomic exponential-backoff cooldown registry."""

    BACKOFF_SEC = (60.0, 180.0, 600.0)
    STRIKE_DECAY_SEC = 3600.0

    def __init__(self, persist_path: Path | None = None):
        self._lock = Lock()
        self._persist_path = persist_path
        self._state: dict[str, dict] = {}
        if persist_path is not None:
            with self._lock, _locked_file(persist_path):
                self._state = self._read_disk_locked()

    @classmethod
    def default_path(cls) -> Path:
        return Path.home() / ".agent-conductor" / "cooldowns.json"

    @staticmethod
    def _key_str(candidate: RouteCandidate) -> str:
        return f"{candidate.provider}|{candidate.model}|{candidate.codex_profile or ''}"

    def _read_disk_locked(self) -> dict[str, dict]:
        if self._persist_path is None or not self._persist_path.is_file():
            return {}
        try:
            raw = json.loads(self._persist_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, ValueError) as exc:
            print(f"cooldown state reset after read error: {type(exc).__name__}", file=sys.stderr)
            return {}

    def _write_disk_locked(self, data: dict[str, dict]) -> None:
        if self._persist_path is None:
            return
        self._persist_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._persist_path.parent, delete=False
            ) as stream:
                tmp_path = Path(stream.name)
                json.dump(data, stream, ensure_ascii=False)
            tmp_path.replace(self._persist_path)
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    def _prune_stale_locked(self, state: dict[str, dict], now: float) -> bool:
        changed = False
        for key in list(state):
            entry = state[key]
            last_fail = float(entry.get("last_failure_at", 0.0))
            until = float(entry.get("until", 0.0))
            if until <= now and (now - last_fail) >= self.STRIKE_DECAY_SEC:
                del state[key]
                changed = True
        return changed

    def record_failure(self, candidate: RouteCandidate, reason: str = "") -> float:
        key = self._key_str(candidate)
        now = time.time()
        code = classify_error_code(reason)
        with self._lock, (_locked_file(self._persist_path) if self._persist_path else nullcontext()):
            state = self._read_disk_locked() if self._persist_path else dict(self._state)
            self._prune_stale_locked(state, now)
            entry = state.get(key) or {"strikes": 0}
            strikes = int(entry.get("strikes", 0)) + 1
            duration = self.BACKOFF_SEC[min(strikes - 1, len(self.BACKOFF_SEC) - 1)]
            state[key] = {
                "provider": candidate.provider,
                "model": candidate.model,
                "codex_profile": candidate.codex_profile,
                "strikes": strikes,
                "until": now + duration,
                "last_failure_at": now,
                "error_code": code,
            }
            self._state = state
            self._write_disk_locked(state)
        return duration

    def record_success(self, candidate: RouteCandidate) -> None:
        key = self._key_str(candidate)
        with self._lock, (_locked_file(self._persist_path) if self._persist_path else nullcontext()):
            state = self._read_disk_locked() if self._persist_path else dict(self._state)
            if key in state:
                del state[key]
                self._state = state
                self._write_disk_locked(state)

    def cooldown_remaining(self, candidate: RouteCandidate) -> float:
        key = self._key_str(candidate)
        now = time.time()
        with self._lock, (_locked_file(self._persist_path) if self._persist_path else nullcontext()):
            state = self._read_disk_locked() if self._persist_path else dict(self._state)
            changed = self._prune_stale_locked(state, now)
            if changed:
                self._state = state
                self._write_disk_locked(state)
            entry = state.get(key)
            if not entry:
                return 0.0
            return max(0.0, float(entry.get("until", 0.0)) - now)

    def is_cooled_down(self, candidate: RouteCandidate) -> bool:
        return self.cooldown_remaining(candidate) > 0.0

    def active_cooldowns(self) -> list[dict]:
        now = time.time()
        active: list[dict] = []
        with self._lock, (_locked_file(self._persist_path) if self._persist_path else nullcontext()):
            state = self._read_disk_locked() if self._persist_path else dict(self._state)
            if self._prune_stale_locked(state, now):
                self._state = state
                self._write_disk_locked(state)
            for entry in state.values():
                rem = float(entry.get("until", 0.0)) - now
                if rem > 0:
                    active.append({
                        "provider": entry.get("provider"),
                        "model": entry.get("model"),
                        "codex_profile": entry.get("codex_profile"),
                        "strikes": entry.get("strikes", 1),
                        "remaining_sec": round(rem, 1),
                        "error_code": entry.get("error_code", "transient_error"),
                    })
        return active


def default_routes_path() -> Path:
    return Path(__file__).resolve().parents[1] / "routes.json"


def user_routes_path() -> Path:
    return Path.home() / ".agent-conductor" / "routes.json"


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, val in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key in routes config: {key!r}")
        result[key] = val
    return result


def _load_json_strict(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_reject_duplicate_json_keys)


def _parse_routes_payload(raw: Any, source_label: str) -> dict[str, list[RouteCandidate]]:
    if not isinstance(raw, dict):
        raise ValueError(f"routes config {source_label} must be a JSON object")
    roles_obj = raw.get("roles") if "roles" in raw else raw
    if not isinstance(roles_obj, dict) or not roles_obj:
        raise ValueError(f"routes config {source_label} must contain a non-empty 'roles' mapping")
    parsed: dict[str, list[RouteCandidate]] = {}
    for role_name, entries in roles_obj.items():
        if not isinstance(role_name, str) or not role_name.strip():
            raise ValueError(f"invalid role name in {source_label}: {role_name!r}")
        norm_role = role_name.strip()
        if norm_role in parsed:
            raise ValueError(f"duplicate normalized role name in {source_label}: {norm_role!r}")
        if not isinstance(entries, list) or not entries:
            raise ValueError(f"role {norm_role!r} in {source_label} must have a non-empty candidate list")
        candidates: list[RouteCandidate] = []
        for idx, item in enumerate(entries):
            if not isinstance(item, dict):
                raise ValueError(f"role {norm_role!r}[{idx}] in {source_label} must be an object")
            provider = item.get("provider")
            model = item.get("model")
            effort = item.get("effort")
            codex_profile = item.get("codex_profile")
            if provider not in ("agy", "codex"):
                raise ValueError(f"role {norm_role!r}[{idx}] invalid provider: {provider!r}")
            if not isinstance(model, str) or not model.strip():
                raise ValueError(f"role {norm_role!r}[{idx}] requires a non-empty model string")
            if effort is not None and (not isinstance(effort, str) or not effort.strip()):
                raise ValueError(f"role {norm_role!r}[{idx}] effort must be a non-empty string or null")
            if codex_profile is not None:
                if not isinstance(codex_profile, str) or not PROFILE_NAME.fullmatch(codex_profile):
                    raise ValueError(
                        f"role {norm_role!r}[{idx}] invalid codex_profile {codex_profile!r}: "
                        "must match [A-Za-z0-9_][A-Za-z0-9_-]*"
                    )
            candidates.append(RouteCandidate(provider, model.strip(), effort, codex_profile))
        parsed[norm_role] = candidates
    return parsed


def _parse_role_panels_payload(raw: Any, source_label: str) -> dict[str, int]:
    if not isinstance(raw, dict):
        raise ValueError(f"routes config {source_label} must be a JSON object")
    panels_obj = raw.get("role_panels")
    if panels_obj is None:
        return {}
    if not isinstance(panels_obj, dict):
        raise ValueError(f"role_panels in {source_label} must be a JSON object")
    parsed: dict[str, int] = {}
    for role_name, count in panels_obj.items():
        if not isinstance(role_name, str) or not role_name.strip():
            raise ValueError(f"invalid role name in role_panels of {source_label}: {role_name!r}")
        norm_role = role_name.strip()
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError(f"role_panels[{norm_role!r}] in {source_label} must be a positive integer")
        parsed[norm_role] = count
    return parsed


def load_role_panels(config_path: Path | str | None = None) -> dict[str, int]:
    """Load per-role parallel panel sizes with the same precedence as load_routes."""
    if config_path is not None:
        path = Path(config_path).expanduser()
        if not path.is_file():
            raise ValueError(f"routes config file not found: {path}")
        try:
            raw = _load_json_strict(path)
        except (OSError, ValueError) as exc:
            raise ValueError(f"invalid routes config {path}: {exc}") from exc
        merged = dict(DEFAULT_ROLE_PANELS)
        merged.update(_parse_role_panels_payload(raw, str(path)))
        return merged

    env_var = "AGENT_CONDUCTOR_ROUTES_PATH" if os.environ.get("AGENT_CONDUCTOR_ROUTES_PATH") else "COORD_ROUTES_PATH"
    env_path = os.environ.get(env_var)
    if env_path:
        path = Path(env_path).expanduser()
        if not path.is_file():
            raise ValueError(f"{env_var} file not found: {path}")
        try:
            raw = _load_json_strict(path)
        except (OSError, ValueError) as exc:
            raise ValueError(f"invalid {env_var} {path}: {exc}") from exc
        merged = dict(DEFAULT_ROLE_PANELS)
        merged.update(_parse_role_panels_payload(raw, str(path)))
        return merged

    merged = dict(DEFAULT_ROLE_PANELS)
    proj_path = default_routes_path()
    if proj_path.is_file():
        try:
            raw = _load_json_strict(proj_path)
        except (OSError, ValueError) as exc:
            raise ValueError(f"invalid project routes.json {proj_path}: {exc}") from exc
        merged.update(_parse_role_panels_payload(raw, str(proj_path)))

    usr_path = user_routes_path()
    if usr_path.is_file():
        try:
            raw = _load_json_strict(usr_path)
        except (OSError, ValueError) as exc:
            raise ValueError(f"invalid user routes.json {usr_path}: {exc}") from exc
        merged.update(_parse_role_panels_payload(raw, str(usr_path)))
    return merged


def load_routes(config_path: Path | str | None = None) -> dict[str, list[RouteCandidate]]:
    """Load role routes from explicit config, env override, user override, project routes.json, or defaults."""
    if config_path is not None:
        path = Path(config_path).expanduser()
        if not path.is_file():
            raise ValueError(f"routes config file not found: {path}")
        try:
            raw = _load_json_strict(path)
        except (OSError, ValueError) as exc:
            raise ValueError(f"invalid routes config {path}: {exc}") from exc
        return _parse_routes_payload(raw, str(path))

    env_var = "AGENT_CONDUCTOR_ROUTES_PATH" if os.environ.get("AGENT_CONDUCTOR_ROUTES_PATH") else "COORD_ROUTES_PATH"
    env_path = os.environ.get(env_var)
    if env_path:
        path = Path(env_path).expanduser()
        if not path.is_file():
            raise ValueError(f"{env_var} file not found: {path}")
        try:
            raw = _load_json_strict(path)
        except (OSError, ValueError) as exc:
            raise ValueError(f"invalid {env_var} {path}: {exc}") from exc
        return _parse_routes_payload(raw, str(path))

    base = dict(ROLE_ROUTES)
    proj_path = default_routes_path()
    if proj_path.is_file():
        try:
            raw = _load_json_strict(proj_path)
        except (OSError, ValueError) as exc:
            raise ValueError(f"invalid project routes.json {proj_path}: {exc}") from exc
        base.update(_parse_routes_payload(raw, str(proj_path)))

    usr_path = user_routes_path()
    if usr_path.is_file():
        try:
            raw = _load_json_strict(usr_path)
        except (OSError, ValueError) as exc:
            raise ValueError(f"invalid user routes.json {usr_path}: {exc}") from exc
        base.update(_parse_routes_payload(raw, str(usr_path)))
    return base


class RoleRouter:
    """Resolve ordered candidate chains for SDLC roles with vendor/catalog/cooldown filtering."""

    def __init__(
        self,
        cooldowns: CooldownTracker | None = None,
        routes: dict[str, list[RouteCandidate]] | None = None,
        *,
        config_path: Path | str | None = None,
        role_panels: dict[str, int] | None = None,
    ):
        self.cooldowns = cooldowns or CooldownTracker(CooldownTracker.default_path())
        self.routes = routes if routes is not None else load_routes(config_path=config_path)
        if role_panels is not None:
            self.role_panels = dict(role_panels)
        elif routes is not None and config_path is None:
            self.role_panels = dict(DEFAULT_ROLE_PANELS)
        else:
            self.role_panels = load_role_panels(config_path=config_path)

    def available_roles(self) -> list[str]:
        return sorted(self.routes.keys())

    def panel_size_for(self, role: str) -> int:
        return max(1, int(self.role_panels.get(role, 1)))

    def select_panel(self, candidates: list[RouteCandidate], panel_size: int) -> list[RouteCandidate]:
        """Select up to panel_size priority-ordered candidates from distinct vendors."""
        if panel_size <= 1 or len(candidates) <= 1:
            return candidates[:1]
        selected: list[RouteCandidate] = []
        seen_vendors: set[str] = set()
        for cand in candidates:
            vendor = model_vendor(cand.provider, cand.model)
            vendor_key = f"unknown:{cand.provider}:{cand.model}" if vendor == "unknown" else vendor
            if vendor_key in seen_vendors:
                continue
            seen_vendors.add(vendor_key)
            selected.append(cand)
            if len(selected) >= panel_size:
                break
        return selected or candidates[:1]

    def resolve_chain(
        self,
        role: str,
        *,
        exclude_vendors: set[str] | list[str] | tuple[str, ...] | None = None,
        codex_catalog: dict[str, set[str]] | None = None,
        codex_home=None,
    ) -> list[RouteCandidate]:
        if role not in self.routes:
            known = ", ".join(self.available_roles())
            raise ValueError(f"unknown routing role {role!r}; available roles: {known}")
        excluded = {v.lower() for v in (exclude_vendors or ())}
        home = resolve_codex_home(codex_home)
        catalog = load_codex_catalog(codex_home=home) if codex_catalog is None else codex_catalog

        valid: list[RouteCandidate] = []
        for cand in self.routes[role]:
            if excluded and model_vendor(cand.provider, cand.model) in excluded:
                continue
            if cand.codex_profile is not None:
                if not PROFILE_NAME.fullmatch(cand.codex_profile):
                    continue
                profile_file = (home / f"{cand.codex_profile}.config.toml").resolve()
                if not profile_file.is_relative_to(home.resolve()) or not profile_file.is_file():
                    continue
            try:
                validate_effort_against_catalog(
                    cand.provider, cand.model, cand.effort, catalog=catalog, codex_home=home, profile=cand.codex_profile
                )
            except ValueError:
                continue
            valid.append(cand)

        if not valid:
            raise ValueError(f"no eligible route candidates for role {role!r} after vendor/profile/catalog filtering")

        ready = [cand for cand in valid if not self.cooldowns.is_cooled_down(cand)]
        if ready:
            return ready
        return sorted(valid, key=lambda c: self.cooldowns.cooldown_remaining(c))
