"""Non-interactive adapters for Codex and Antigravity workers."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid

from agy_trajectory import inspect_agy_trajectory
from agent_process import run_process
from worktree import remaining

WORKER = "[ROLE: DELEGATED_WORKER]"
DEFAULT_TIMEOUT = 360
DEFAULT_CODEX_EFFORT = "low"
CODEX_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent")
AGY_EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,159}")
PROFILE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")
OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {"status": {"type": "string", "enum": ["done", "blocked"]}, "result": {"type": "string"}},
    "required": ["status", "result"],
    "additionalProperties": False,
}
DELIVERY = (
    "\n\nOnce sufficient evidence is gathered—or if more items qualify than a requested cap—"
    "commit to a selection immediately and write the response without re-ranking in a loop. "
    "Final output protocol (overrides any plain-text reply instruction above): output ONLY one raw "
    'JSON object with exact keys {"status":"done","result":"..."} (or {"status":"blocked","result":"..."}) '
    "and a nonempty result string; put any requested exact text inside the JSON result value, with no "
    "surrounding prose or extra keys."
)
AGY_DELIVERY = (
    "\n\nUse the configured output schema to deliver the result as soon as the evidence is sufficient. "
    'Set status to "done" when complete or "blocked" when progress is impossible. Put only the '
    "requested answer or blocker in the result string. Do not put a second status/result object "
    "inside that string or print a separate response."
)
TEXT_ONLY = (
    "Use only the supplied material. Do not call tools, access files, search the web, "
    "run commands, or delegate. Make a single linear pass over the supplied text: if helpers, "
    "callers, or UI code are omitted or truncated, mark the affected conclusion as unverified "
    "and proceed immediately with the parts supported by the supplied text. If more candidates "
    "qualify than a requested cap (e.g. 'up to N'), pick the first N strongest items immediately "
    "and transition directly to writing the response.\n\n"
)
AGY_TEXT_STEPS = {"user_input", "agent_response", "checkpoint", "finish"}
AGY_DENY = ["unsandboxed(*)", "execute_url(*)", "mcp(*)"]


@dataclass(frozen=True)
class Worker:
    provider: str
    model: str
    root: Path
    timeout: int = DEFAULT_TIMEOUT
    effort: str | None = None
    write: bool = False
    context_only: bool = False
    windows_sandbox: str | None = None
    progress: bool = False
    codex_profile: str | None = None

    def __post_init__(self):
        if self.provider not in ("agy", "codex") or not MODEL_ID.fullmatch(self.model):
            raise ValueError("expected a valid worker and full model ID")
        if self.timeout < 15:
            raise ValueError("worker timeout must be at least 15 seconds")
        if self.write and self.context_only:
            raise ValueError("context-only workers cannot write")
        if self.windows_sandbox and (self.provider != "codex" or sys.platform != "win32"):
            raise ValueError("--windows-sandbox applies to Codex on Windows")
        if self.codex_profile is not None:
            if self.provider != "codex" or not PROFILE_NAME.fullmatch(self.codex_profile):
                raise ValueError("codex_profile requires Codex and a profile name using letters, digits, '_' or '-'")
            codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser()
            if not (codex_home / f"{self.codex_profile}.config.toml").is_file():
                raise ValueError(f"Codex profile not found: {self.codex_profile}.config.toml")
        allowed = CODEX_EFFORTS if self.provider == "codex" else AGY_EFFORTS
        if self.effort is not None and self.effort not in allowed:
            raise ValueError(f"unsupported {self.provider} effort: {self.effort}")
        if self.provider == "agy" and self.effort and self.agy_model_effort not in (None, self.effort):
            raise ValueError("Antigravity --effort conflicts with the selected model ID; use the corresponding model ID")

    @property
    def agy_model_effort(self):
        suffix = self.model.rsplit("-", 1)[-1]
        return suffix if suffix in AGY_EFFORTS else None

    @property
    def selected_effort(self):
        if self.provider == "codex":
            return self.effort or DEFAULT_CODEX_EFFORT
        return self.effort or self.agy_model_effort


class WorkerFailure(RuntimeError):
    def __init__(self, message, *, session_id=None):
        super().__init__(message)
        self.session_id = session_id


def ensure_parent():
    if os.environ.get("AGENT_ROLE", "").casefold() == "worker":
        raise RuntimeError("delegated workers cannot dispatch or start the consultation server")


def canonical_session(value):
    if not isinstance(value, str):
        return None
    try:
        result = str(uuid.UUID(value))
    except ValueError:
        return None
    return result if value.lower() == result else None


def strip_worker_header(text):
    first, _, rest = text.lstrip("\ufeff").partition("\n")
    return rest.strip() if first.rstrip() == WORKER else text.strip()


def probe_codex_mxc(root, deadline=None):
    try:
        result = run_process(
            [
                "codex", "-c", "windows.sandbox=mxc", "sandbox", "--include-managed-config",
                "--permission-profile", ":workspace", "--", "cmd.exe", "/d", "/c", "echo", "MXC_OK",
            ],
            root, remaining(deadline, 15), capture_limit=8192,
        )
        return not result.timed_out and result.returncode == 0 and "MXC_OK" in result.stdout.split()
    except OSError:
        return False


def codex_args(worker, schema, result, session_id, persist, deadline=None):
    sandbox = worker.windows_sandbox
    if sys.platform == "win32" and not worker.context_only and not sandbox and probe_codex_mxc(worker.root, deadline):
        sandbox = "mxc"
    args = [
        "codex", "-a", "never", "-C", str(worker.root),
        "-s", "workspace-write" if worker.write else "read-only",
        "-c", "mcp_servers={}", "-c", f"model_reasoning_effort={worker.selected_effort}",
        "-c", 'shell_environment_policy.set.AGENT_ROLE="worker"',
        "--disable", "hooks", "--disable", "plugins", "--disable", "multi_agent_v2",
    ]
    if worker.codex_profile is not None:
        args += ["--profile", worker.codex_profile]
    if sandbox:
        args += ["-c", f"windows.sandbox={sandbox}"]
    if worker.context_only:
        args += ["--disable", "shell_tool", "-c", 'web_search="disabled"']
    args += [
        "exec", "--skip-git-repo-check", "--json", "-m", worker.model,
        "--output-schema", str(schema), "-o", str(result),
    ]
    if session_id:
        args += ["resume", session_id]
    elif not persist:
        args += ["--ephemeral"]
    return args + ["-"]


def agy_args(worker, schema, session_id, timeout=None):
    deny = list(AGY_DENY)
    if not worker.write:
        deny.append("write_file(*)")
    if worker.context_only:
        deny.extend(["read_file(*)", "command(*)", "read_url(*)", "download_url(*)"])
    settings = {"agentMode": "accept-edits" if worker.write else "", "permissions": {"deny": deny}}
    # Give the CLI time to emit its timeout receipt before the parent kills the process.
    budget = worker.timeout if timeout is None else timeout
    print_timeout = max(1, int(budget) - 5)
    args = [
        "agy", "--model", worker.model, "--sandbox", "--disable-slash-commands",
        "--settings", json.dumps(settings), "--input-format", "stream-json",
        "--output-format", "stream-json", "--json-schema", str(schema), "--print-timeout", f"{print_timeout}s",
    ]
    if worker.write:
        args += ["--mode", "accept-edits"]
    if worker.effort:
        args += ["--effort", worker.effort]
    if session_id:
        args += ["--conversation", session_id]
    return args


def decode_lines(output):
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def event_session(event):
    if event.get("event") == "init":
        return canonical_session(event.get("conversation_id"))
    if event.get("type") == "thread.started":
        return canonical_session(event.get("thread_id"))
    return None


def parse_result(value):
    if isinstance(value, str):
        # Resume clients and gateways may produce JSON as text. Validate it identically.
        value = value.strip()
        fence = re.fullmatch(r"\x60\x60\x60(?:json)?[ \t]*\r?\n(.*?)\r?\n\x60\x60\x60", value, flags=re.S | re.I)
        value = json.loads(fence[1] if fence else value)
    if not isinstance(value, dict) or value.keys() != {"status", "result"}:
        raise ValueError("expected exactly status and result in the worker's structured response")
    if value["status"] not in ("done", "blocked") or not isinstance(value["result"], str) or not value["result"].strip():
        raise ValueError("invalid worker status or empty result in the structured response")
    if value["status"] == "blocked":
        raise RuntimeError(f"worker blocked: {value['result'].strip()[:700]}")
    return value["result"].strip()


def checked_usage(value):
    if isinstance(value, dict):
        return {key: count for key, count in value.items() if type(count) is int and count >= 0}
    return None


def parse_worker(worker, completed, result_file, events):
    if worker.provider == "agy":
        reply = next((event.get("result") for event in reversed(events) if event.get("event") == "result"), None)
        if not isinstance(reply, dict):
            detail = completed.stderr.strip()[-700:] or "no final result event"
            raise RuntimeError(f"Antigravity exited {completed.returncode}: {detail}")
        if reply.get("denied_actions"):
            raise RuntimeError(f"Antigravity denied actions: {str(reply['denied_actions'])[:700]}")
        finished_reason = reply.get("finished_reason")
        if (completed.returncode or reply.get("status") != "SUCCESS" or reply.get("error")
                or finished_reason == "print_timeout"):
            detail = (
                reply.get("error")
                or (f"print timeout ({finished_reason})" if finished_reason == "print_timeout" else None)
                or completed.stderr.strip()[-700:]
                or reply.get("status")
            )
            raise RuntimeError(f"Antigravity exited {completed.returncode}: {str(detail)[:700]}")
        for event in events:
            if worker.context_only and event.get("event") == "step_update":
                step = event["step_update"].get("step_type")
                if step not in AGY_TEXT_STEPS:
                    raise RuntimeError(f"context-only Antigravity worker attempted a tool action: {step}")
        structured = reply.get("structured_output")
        if structured is None:
            structured = reply.get("response")
        if structured is None or (isinstance(structured, str) and not structured.strip()):
            reason = f" (finished_reason={finished_reason})" if finished_reason else ""
            raise RuntimeError(f"Antigravity returned an empty response{reason}")
        return parse_result(structured), checked_usage(reply.get("usage"))

    if completed.returncode or any(event.get("type") == "turn.failed" for event in events):
        detail = completed.stderr.strip()[-700:] or "turn failed"
        raise RuntimeError(f"Codex exited {completed.returncode}: {detail}")
    if worker.context_only:
        for event in events:
            if event.get("type", "").startswith("item."):
                item = event["item"].get("type")
                if item not in {"agent_message", "reasoning"}:
                    raise RuntimeError(f"context-only Codex worker attempted a tool action: {item}")
    turn = next((event for event in reversed(events) if event.get("type") == "turn.completed"), None)
    if turn is None or not result_file.is_file():
        raise RuntimeError("Codex returned no completed result")
    return parse_result(result_file.read_text(encoding="utf-8-sig")), checked_usage(turn.get("usage"))


def run_worker(worker, material, *, persist=False, session_id=None, cancel=None, deadline=None):
    ensure_parent()
    started = time.monotonic()
    deadline = min(deadline if deadline is not None else float('inf'), started + worker.timeout)
    last_progress = started
    progress_session = session_id
    started_event_sec = None

    def progress(reader):
        nonlocal last_progress, progress_session, started_event_sec
        now = time.monotonic()
        while started_event_sec is None:
            offset = reader.tell()
            line = reader.readline()
            if not line.endswith(b"\n"):
                reader.seek(offset)
                break
            observed = next((sid for event in decode_lines(line.decode("utf-8", errors="replace"))
                             if (sid := event_session(event))), None)
            if observed:
                progress_session = observed
                started_event_sec = round(now - started, 2)
        if worker.progress and now - last_progress >= 15:
            last_progress = now
            print(f"{worker.provider} {worker.model}: {now - started:.0f}s elapsed"
                  + (f", session={progress_session}" if progress_session else ""), file=sys.stderr, flush=True)

    delivery = AGY_DELIVERY if worker.provider == "agy" else DELIVERY
    prompt = f"{WORKER}\n" + (TEXT_ONLY if worker.context_only else "") + strip_worker_header(material) + delivery
    env = dict(os.environ, AGENT_ROLE="worker")
    with tempfile.TemporaryDirectory(prefix="agent-result-", ignore_cleanup_errors=True) as temp:
        schema = Path(temp) / "schema.json"
        schema.write_text(json.dumps(OUTPUT_SCHEMA), encoding="utf-8")
        result_file = Path(temp) / "result.json"
        if worker.provider == "agy":
            command = agy_args(worker, schema, session_id, remaining(deadline, worker.timeout))
            prompt = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
        else:
            command = codex_args(worker, schema, result_file, session_id, persist, deadline)
        completed = run_process(command, worker.root, remaining(deadline, worker.timeout), prompt=prompt, env=env, cancel=cancel,
                                on_tick=progress)
        events = list(decode_lines(completed.stdout))
        observed_id = next((sid for event in events if (sid := event_session(event))), None)
        if worker.provider == "agy" and observed_id is None:
            for event in reversed(events):
                if event.get("event") == "result" and isinstance(event.get("result"), dict):
                    observed_id = canonical_session(event["result"].get("conversation_id"))
                    break
        if session_id and observed_id and session_id != observed_id:
            raise WorkerFailure("worker returned a different session from the one requested")
        try:
            if completed.timed_out:
                raise RuntimeError(f"{worker.provider} worker reached its dispatch deadline")
            if session_id and session_id != observed_id:
                raise RuntimeError("worker did not confirm the requested session")
            result, usage = parse_worker(worker, completed, result_file, events)
        except (KeyError, TypeError, ValueError, RuntimeError, OSError) as exc:
            diag = inspect_agy_trajectory(observed_id) if worker.provider == "agy" and observed_id else ""
            raise WorkerFailure(f"{exc}" + (f" [{diag}]" if diag else ""), session_id=observed_id) from exc
    return {
        "status": "done", "model": worker.model, "result": result,
        "worker": worker.provider, "codex_profile": worker.codex_profile,
        "effort": worker.selected_effort, "session_id": observed_id, "usage": usage,
        "usage_scope": "session" if worker.provider == "agy" else "turn",
        "duration_sec": round(time.monotonic() - started, 2), "session_event_sec": started_event_sec,
    }

