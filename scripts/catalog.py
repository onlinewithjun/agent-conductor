"""Model catalog validation, vendor classification, and thread-safe call ledger."""
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from threading import Lock

try:
    import tomllib
except ImportError:  # Python 3.10 fallback
    tomllib = None


_VENDOR_PATTERNS = (
    ("anthropic", re.compile(r"(?:^|/)(?:claude)(?:[-_.]|$)", re.I)),
    ("google", re.compile(r"(?:^|/)(?:gemini)(?:[-_.]|$)", re.I)),
    ("openai", re.compile(r"(?:^|/)(?:gpt|o[1-9]|codex)(?:[-_./]|$)", re.I)),
    ("zhipu", re.compile(r"(?:^|/)(?:glm|chatglm)(?:[-_.]|$)", re.I)),
    ("alibaba", re.compile(r"(?:^|/)(?:qwen|qwq)(?:[\d_.-]|$)", re.I)),
    ("moonshot", re.compile(r"(?:^|/)(?:kimi|moonshot)(?:[-_.]|$)", re.I)),
    ("deepseek", re.compile(r"(?:^|/)(?:deepseek)(?:[-_.]|$)", re.I)),
    ("bytedance", re.compile(r"(?:^|/)(?:doubao|seed)(?:[-_.]|$)", re.I)),
    ("tencent", re.compile(r"(?:^|/)(?:hy\d|hunyuan)(?:[-_.]|$)", re.I)),
    ("minimax", re.compile(r"(?:^|/)(?:minimax|abab)(?:[-_.]|$)", re.I)),
)

_FALLBACK_PROVIDER_VENDORS = (
    ("zhipu/", "zhipu"),
    ("dashscope/", "alibaba"),
    ("moonshot/", "moonshot"),
    ("volcengine/", "bytedance"),
    ("tencent/", "tencent"),
    ("baidu/", "baidu"),
)


def resolve_codex_home(codex_home=None) -> Path:
    if codex_home is not None:
        return Path(codex_home).expanduser()
    env_home = os.environ.get("CODEX_HOME")
    return Path(env_home).expanduser() if env_home else (Path.home() / ".codex")


def _catalog_path_from_config(config_path: Path) -> Path | None:
    if not config_path.is_file():
        return None
    text = config_path.read_text(encoding="utf-8", errors="ignore")
    raw_value = None
    if tomllib is not None:
        try:
            parsed = tomllib.loads(text)
            val = parsed.get("model_catalog_json")
            if isinstance(val, str) and val.strip():
                raw_value = val.strip()
        except ValueError:
            raw_value = None
    if raw_value is None:
        match = re.search(r'^\s*model_catalog_json\s*=\s*[\'"]([^\'"]+)[\'"]', text, re.M)
        if match:
            raw_value = match.group(1).strip()
    if not raw_value:
        return None
    candidate = Path(raw_value).expanduser()
    if not candidate.is_absolute():
        candidate = config_path.parent / candidate
    return candidate


def _extract_efforts(entry: dict) -> set[str]:
    efforts = set()
    raw_levels = entry.get("supported_reasoning_levels") or entry.get("supported_efforts") or []
    if isinstance(raw_levels, list):
        for item in raw_levels:
            if isinstance(item, dict):
                val = item.get("effort") or item.get("id") or item.get("name")
                if isinstance(val, str) and val.strip():
                    efforts.add(val.strip().lower())
            elif isinstance(item, str) and item.strip():
                efforts.add(item.strip().lower())
    return efforts


def load_codex_catalog(codex_home=None, profile: str | None = None) -> dict[str, set[str]]:
    """Return mapping of Codex model slug -> supported effort strings."""
    home = resolve_codex_home(codex_home)
    candidates: list[Path] = []
    if profile:
        from_profile = _catalog_path_from_config(home / f"{profile}.config.toml")
        if from_profile is not None:
            candidates.append(from_profile)
    from_base = _catalog_path_from_config(home / "config.toml")
    if from_base is not None:
        candidates.append(from_base)
    candidates.extend([home / "cc-switch-model-catalog.json", home / "models_cache.json"])

    for path in candidates:
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        items = payload.get("models") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            continue
        catalog: dict[str, set[str]] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            slug = item.get("slug") or item.get("id")
            if isinstance(slug, str) and slug.strip():
                catalog[slug.strip()] = _extract_efforts(item)
        if catalog:
            return catalog
    return {}


def validate_effort_against_catalog(
    provider: str,
    model: str,
    effort: str | None,
    catalog: dict[str, set[str]] | None = None,
    codex_home=None,
    profile: str | None = None,
) -> None:
    """Validate selected effort against local Codex model catalog when present."""
    if provider != "codex" or not effort:
        return
    resolved = load_codex_catalog(codex_home=codex_home, profile=profile) if catalog is None else catalog
    if not resolved or model not in resolved:
        return
    supported = resolved[model]
    if supported and effort.lower() not in supported:
        allowed = ", ".join(sorted(supported))
        raise ValueError(
            f"Codex model {model!r} does not support effort {effort!r}; supported efforts: {allowed}"
        )


def model_vendor(provider: str, model: str) -> str:
    """Classify the underlying model vendor family for cross-vendor review checks."""
    lower = model.lower()
    tail = lower.rsplit("/", 1)[-1]
    for candidate in (tail, lower):
        for vendor, pattern in _VENDOR_PATTERNS:
            if pattern.search(candidate):
                return vendor
    for prefix, vendor in _FALLBACK_PROVIDER_VENDORS:
        if prefix in lower:
            return vendor
    if provider == "agy":
        if "opus" in lower or "sonnet" in lower or "haiku" in lower:
            return "anthropic"
        return "google"
    return "unknown"


@dataclass
class LedgerEntry:
    timestamp: str
    provider: str
    transport: str
    model: str
    effort: str | None
    codex_profile: str | None
    role: str
    status: str
    duration_sec: float
    usage: dict | None = None
    session_id: str | None = None
    task_summary: str = ""


class CallLedger:
    """Thread-safe call recorder with optional JSONL persistence."""

    def __init__(self, persist_path: Path | None = None):
        self._lock = Lock()
        self._entries: list[LedgerEntry] = []
        self._persist_path = persist_path

    @classmethod
    def default_path(cls) -> Path:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
        return Path.home() / ".agent-conductor" / "ledger" / f"calls-{stamp}.jsonl"

    def record(
        self,
        *,
        provider: str,
        transport: str,
        model: str,
        effort: str | None,
        codex_profile: str | None,
        role: str,
        status: str,
        duration_sec: float,
        usage: dict | None = None,
        session_id: str | None = None,
        task_summary: str = "",
    ) -> LedgerEntry:
        entry = LedgerEntry(
            timestamp=datetime.now(timezone.utc).isoformat(),
            provider=provider,
            transport=transport,
            model=model,
            effort=effort,
            codex_profile=codex_profile,
            role=role,
            status=status,
            duration_sec=round(float(duration_sec), 2),
            usage=usage,
            session_id=session_id,
            task_summary=task_summary,
        )
        with self._lock:
            self._entries.append(entry)
            if self._persist_path is not None:
                try:
                    self._persist_path.parent.mkdir(parents=True, exist_ok=True)
                    with self._persist_path.open("a", encoding="utf-8") as stream:
                        stream.write(json.dumps(asdict(entry), ensure_ascii=False) + "\n")
                except OSError:
                    pass
        return entry

    def entries(self) -> list[dict]:
        with self._lock:
            return [asdict(entry) for entry in self._entries]

    def summary(self) -> dict:
        with self._lock:
            snapshot = list(self._entries)
        total_duration = 0.0
        done_calls = 0
        blocked_calls = 0
        input_tokens = 0
        cached_input_tokens = 0
        output_tokens = 0
        by_model: dict[str, dict] = {}
        for item in snapshot:
            total_duration += item.duration_sec
            if item.status == "done":
                done_calls += 1
            else:
                blocked_calls += 1
            usage = item.usage or {}
            in_tok = int(usage.get("input_tokens", 0) or 0)
            cache_tok = int(usage.get("cached_input_tokens", 0) or 0)
            out_tok = int(usage.get("output_tokens", 0) or 0)
            input_tokens += in_tok
            cached_input_tokens += cache_tok
            output_tokens += out_tok

            key = f"{item.provider}:{item.model}"
            bucket = by_model.setdefault(
                key,
                {
                    "provider": item.provider,
                    "model": item.model,
                    "calls": 0,
                    "done": 0,
                    "blocked": 0,
                    "duration_sec": 0.0,
                    "input_tokens": 0,
                    "cached_input_tokens": 0,
                    "output_tokens": 0,
                },
            )
            bucket["calls"] += 1
            if item.status == "done":
                bucket["done"] += 1
            else:
                bucket["blocked"] += 1
            bucket["duration_sec"] = round(bucket["duration_sec"] + item.duration_sec, 2)
            bucket["input_tokens"] += in_tok
            bucket["cached_input_tokens"] += cache_tok
            bucket["output_tokens"] += out_tok

        return {
            "total_calls": len(snapshot),
            "done_calls": done_calls,
            "blocked_calls": blocked_calls,
            "total_duration_sec": round(total_duration, 2),
            "input_tokens": input_tokens,
            "cached_input_tokens": cached_input_tokens,
            "output_tokens": output_tokens,
            "cache_hit_ratio": round(cached_input_tokens / input_tokens, 4) if input_tokens > 0 else None,
            "by_model": by_model,
        }

    def format_division_markdown(self) -> str:
        with self._lock:
            snapshot = list(self._entries)
        if not snapshot:
            return "- 本轮无子 agent 调用记录。"
        lines = []
        for item in snapshot:
            channel = f"{item.provider}/{item.transport}"
            if item.codex_profile:
                channel += f"@{item.codex_profile}"
            effort = item.effort or "未确认"
            summary = item.task_summary or item.role
            lines.append(
                f"- {item.model}（{channel}，推理档位：{effort}） — {summary} [{item.status}, {item.duration_sec}s]"
            )
        return "\n".join(lines)
