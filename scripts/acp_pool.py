"""Persistent Antigravity ACP worker pool built on the official agent-client-protocol SDK."""
import asyncio
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable

import acp
from acp.schema import (
    AgentMessageChunk,
    AllowedOutcome,
    DeniedOutcome,
    RequestPermissionResponse,
    SelectedPermissionOutcome,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    UsageUpdate,
)

from agent_process import attach_windows_job, terminate_async_process_tree
from workers import (
    DELIVERY,
    TEXT_ONLY,
    WORKER,
    Worker,
    WorkerFailure,
    ensure_parent,
    parse_result,
    strip_worker_header,
)
from worktree import remaining

STREAM_LIMIT = 4 * 1024 * 1024
READ_ONLY_KINDS = {"read", "search", "think"}
WORKSPACE_WRITE_KINDS = {"read", "edit", "delete", "move", "search", "execute", "think"}

_POLICY_SETTINGS = {
    "context_only": {
        "permissions": {
            "deny": [
                "read_file(*)",
                "write_file(*)",
                "command(*)",
                "unsandboxed(*)",
                "read_url(*)",
                "download_url(*)",
                "execute_url(*)",
                "mcp(*)",
            ]
        }
    },
    "read_only": {
        "permissions": {
            "deny": [
                "write_file(*)",
                "unsandboxed(*)",
                "execute_url(*)",
                "mcp(*)",
            ]
        }
    },
    "write": {
        "agentMode": "accept-edits",
        "permissions": {
            "deny": [
                "unsandboxed(*)",
                "execute_url(*)",
                "mcp(*)",
            ]
        },
    },
}


def _policy_key(worker: Worker) -> str:
    if worker.context_only:
        return "context_only"
    return "write" if worker.write else "read_only"


@dataclass
class _AcpTurnState:
    context_only: bool
    write: bool
    on_progress: Callable[[str, str], Any] | None = None
    chunks: list[str] = field(default_factory=list)
    unauthorized_tool: str | None = None
    usage: dict[str, int] | None = None
    last_activity: float = field(default_factory=time.monotonic)
    model_options: set[str] = field(default_factory=set)
    thought_options: set[str] = field(default_factory=set)
    cancel_task: asyncio.Task | None = None


def _split_acp_model_and_effort(worker: Worker, available_models: set[str]) -> tuple[str, str | None]:
    effort = worker.selected_effort
    base_suffix = worker.agy_model_effort
    if base_suffix and worker.model.endswith(f"-{base_suffix}"):
        stripped = worker.model[: -(len(base_suffix) + 1)]
        if not available_models or stripped in available_models:
            return stripped, effort
    return worker.model, effort


def _pick_option(options, allowed_kinds: tuple[str, ...]):
    for kind in allowed_kinds:
        for opt in options:
            if getattr(opt, "kind", None) == kind:
                return opt
    return None


class _OrchestratorAcpClient(acp.Client):
    """ACP Client tracking per-session streaming updates and enforcing tool permissions."""

    def __init__(self):
        self._turns: dict[str, _AcpTurnState] = {}
        self.conn: Any = None

    def register_turn(self, session_id: str, state: _AcpTurnState) -> None:
        self._turns[session_id] = state

    def unregister_turn(self, session_id: str, expected_state: _AcpTurnState) -> None:
        if self._turns.get(session_id) is expected_state:
            self._turns.pop(session_id, None)

    def _emit_progress(self, state: _AcpTurnState, stage: str, detail: str) -> None:
        if state.on_progress is None:
            return
        try:
            res = state.on_progress(stage, detail)
            if inspect.isawaitable(res):
                asyncio.create_task(res)
        except Exception:
            pass

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        state = self._turns.get(session_id)
        if state is None:
            return
        state.last_activity = time.monotonic()

        if isinstance(update, AgentMessageChunk):
            content = getattr(update, "content", None)
            text = getattr(content, "text", None)
            if isinstance(text, str) and text:
                state.chunks.append(text)
                self._emit_progress(state, "delta", f"{sum(len(c) for c in state.chunks)} chars")
            return

        if isinstance(update, UsageUpdate):
            state.usage = {"input_tokens": int(update.used), "context_window": int(update.size)}
            return

        if isinstance(update, (ToolCallStart, ToolCallProgress)):
            name = getattr(update, "name", None) or getattr(update, "title", None) or getattr(update, "kind", None) or "tool"
            kind = getattr(update, "kind", None) or "other"
            if state.context_only:
                if not state.unauthorized_tool:
                    state.unauthorized_tool = f"{name}({kind})"
                if self.conn is not None and state.cancel_task is None:
                    state.cancel_task = asyncio.create_task(self._cancel_unauthorized(session_id))
            self._emit_progress(state, "tool", f"{name} [{kind}]")
            return

        config_opts = getattr(update, "config_options", None)
        if isinstance(config_opts, list):
            for opt in config_opts:
                opt_id = getattr(opt, "id", None)
                vals = {getattr(o, "value", None) for o in (getattr(opt, "options", None) or [])}
                vals.discard(None)
                if opt_id == "model" and vals:
                    state.model_options = vals
                elif opt_id == "thought_level" and vals:
                    state.thought_options = vals

    async def _cancel_unauthorized(self, session_id: str) -> None:
        with suppress(Exception):
            if self.conn is not None:
                await asyncio.wait_for(self.conn.cancel(session_id=session_id), timeout=3.0)

    async def request_permission(
        self, session_id: str, tool_call: Any, options: list[Any], **kwargs: Any
    ) -> RequestPermissionResponse:
        state = self._turns.get(session_id)
        kind = getattr(tool_call, "kind", None) or "other"
        name = getattr(tool_call, "name", None) or getattr(tool_call, "title", None) or kind
        lowered = f"{name} {kind}".lower()

        allow = False
        if state is not None:
            if state.context_only:
                state.unauthorized_tool = f"{name}({kind})"
                allow = False
            elif "mcp" in lowered or "url" in lowered or kind == "fetch":
                allow = False
            elif state.write:
                allow = kind in WORKSPACE_WRITE_KINDS
            else:
                allow = kind in READ_ONLY_KINDS

        if allow:
            picked = _pick_option(options, ("allow_once", "allow_always"))
            if picked is not None:
                return RequestPermissionResponse(
                    outcome=AllowedOutcome(option_id=picked.option_id, outcome="selected")
                    if "outcome" in AllowedOutcome.model_fields
                    else AllowedOutcome(option_id=picked.option_id)
                )

        picked_reject = _pick_option(options, ("reject_once", "reject_always"))
        if picked_reject is not None:
            return RequestPermissionResponse(
                outcome=SelectedPermissionOutcome(option_id=picked_reject.option_id)
                if hasattr(SelectedPermissionOutcome, "model_fields")
                and "option_id" in SelectedPermissionOutcome.model_fields
                else DeniedOutcome()
            )
        return RequestPermissionResponse(outcome=DeniedOutcome())


def _extract_config_choices(session_resp: Any) -> tuple[set[str], set[str]]:
    models: set[str] = set()
    thoughts: set[str] = set()
    for opt in getattr(session_resp, "config_options", None) or []:
        opt_id = getattr(opt, "id", None)
        values = {getattr(item, "value", None) for item in (getattr(opt, "options", None) or [])}
        values.discard(None)
        if opt_id == "model":
            models |= values
        elif opt_id == "thought_level":
            thoughts |= values
    return models, thoughts


@dataclass
class _AcpConnEntry:
    policy: str
    proc: asyncio.subprocess.Process
    conn: Any
    client: _OrchestratorAcpClient
    policy_dir: Path
    job_handle: int | None = None
    stderr_task: asyncio.Task | None = None
    stderr_tail: deque[str] = field(default_factory=lambda: deque(maxlen=40))
    active_turns: int = 0
    last_used: float = field(default_factory=time.monotonic)
    retired: bool = False

    def is_alive(self) -> bool:
        return not self.retired and self.proc.returncode is None

    async def close(self) -> None:
        self.retired = True
        if self.conn is not None:
            with suppress(Exception):
                await asyncio.wait_for(self.conn.close(), timeout=2.0)
        await terminate_async_process_tree(self.proc, self.job_handle)
        self.job_handle = None
        if self.stderr_task and not self.stderr_task.done():
            self.stderr_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self.stderr_task
        shutil.rmtree(self.policy_dir, ignore_errors=True)


class AcpWorkerPool:
    """Warm Antigravity ACP server connections isolated by permission policy."""

    def __init__(self, *, idle_ttl_sec: float = 600.0, max_concurrent: int = 4):
        self._idle_ttl_sec = idle_ttl_sec
        self._max_concurrent = max_concurrent
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._conn_lock = asyncio.Lock()
        self._conns: dict[str, _AcpConnEntry] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._total_turns: int = 0

    def is_alive(self) -> bool:
        return any(entry.is_alive() for entry in self._conns.values())

    def status(self) -> dict[str, Any]:
        now = time.monotonic()
        connections = [
            {
                "policy": policy,
                "alive": entry.is_alive(),
                "pid": entry.proc.pid if entry.proc.returncode is None else None,
                "active_turns": entry.active_turns,
                "idle_sec": round(max(0.0, now - entry.last_used), 2),
            }
            for policy, entry in self._conns.items()
        ]
        last_used = max((e.last_used for e in self._conns.values()), default=0.0)
        active_entry = next((e for e in self._conns.values() if e.is_alive()), None)
        return {
            "alive": self.is_alive(),
            "pid": active_entry.proc.pid if active_entry else None,
            "connections": connections,
            "active_turns": sum(e.active_turns for e in self._conns.values()),
            "total_turns": self._total_turns,
            "max_concurrent": self._max_concurrent,
            "idle_sec": round(max(0.0, now - last_used), 2) if last_used else None,
        }

    def _session_lock(self, session_id: str) -> asyncio.Lock:
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = self._session_locks[session_id] = asyncio.Lock()
        return lock

    async def _retire_entry(self, policy: str, entry: _AcpConnEntry) -> None:
        async with self._conn_lock:
            if self._conns.get(policy) is entry:
                self._conns.pop(policy, None)
        await asyncio.shield(entry.close())

    async def close(self) -> None:
        async with self._conn_lock:
            entries = list(self._conns.items())

        async def _close_one(policy: str, entry: _AcpConnEntry) -> None:
            try:
                await entry.close()
            finally:
                async with self._conn_lock:
                    if self._conns.get(policy) is entry:
                        self._conns.pop(policy, None)

        if entries:
            await asyncio.shield(asyncio.gather(*(_close_one(p, e) for p, e in entries), return_exceptions=True))

    async def _spawn_entry(self, policy: str) -> _AcpConnEntry:
        ensure_parent()
        policy_dir = Path(tempfile.mkdtemp(prefix=f"acp-policy-{policy}-"))
        proc = None
        conn = None
        job_handle = None
        stderr_task = None
        stderr_tail: deque[str] = deque(maxlen=40)
        try:
            (policy_dir / "settings.json").write_text(
                json.dumps(_POLICY_SETTINGS[policy], ensure_ascii=False),
                encoding="utf-8",
            )
            env = dict(os.environ, AGENT_ROLE="worker")
            cmd = [
                "agy",
                "acp",
                "--stdio",
                "--sandbox",
                "--include-default-customizations=false",
                "--gemini-dir",
                str(policy_dir),
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                limit=STREAM_LIMIT,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                start_new_session=os.name != "nt",
            )
            job_handle = attach_windows_job(proc.pid)

            async def _drain_stderr() -> None:
                assert proc and proc.stderr
                with suppress(Exception):
                    while True:
                        line = await proc.stderr.readline()
                        if not line:
                            break
                        text = line.decode("utf-8", errors="replace").rstrip()
                        if text:
                            stderr_tail.append(text)

            stderr_task = asyncio.create_task(_drain_stderr())
            client = _OrchestratorAcpClient()
            conn = acp.connect_to_agent(client, proc.stdin, proc.stdout)
            client.conn = conn
            await asyncio.wait_for(conn.initialize(protocol_version=acp.PROTOCOL_VERSION), timeout=30.0)
            return _AcpConnEntry(
                policy=policy,
                proc=proc,
                conn=conn,
                client=client,
                policy_dir=policy_dir,
                job_handle=job_handle,
                stderr_task=stderr_task,
                stderr_tail=stderr_tail,
            )
        except BaseException as exc:
            async def _cleanup_failed() -> None:
                if conn is not None:
                    with suppress(Exception):
                        await asyncio.wait_for(conn.close(), timeout=2.0)
                if proc is not None:
                    await terminate_async_process_tree(proc, job_handle)
                if stderr_task is not None and not stderr_task.done():
                    stderr_task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await stderr_task
                shutil.rmtree(policy_dir, ignore_errors=True)

            await asyncio.shield(_cleanup_failed())
            if isinstance(exc, asyncio.CancelledError):
                raise
            err_detail = " | ".join(stderr_tail)[-500:]
            detail = f"{exc} ({err_detail})" if err_detail else str(exc)
            raise RuntimeError(f"failed to initialize Antigravity ACP server: {detail}") from exc

    async def _ensure_entry(self, policy: str) -> _AcpConnEntry:
        async with self._conn_lock:
            existing = self._conns.get(policy)
            if existing is not None:
                expired = (
                    existing.active_turns == 0
                    and (time.monotonic() - existing.last_used) > self._idle_ttl_sec
                )
                if existing.is_alive() and not expired:
                    return existing
                self._conns.pop(policy, None)
                await asyncio.shield(existing.close())

            entry = await self._spawn_entry(policy)
            self._conns[policy] = entry
            return entry

    async def fork_session(
        self,
        worker: Worker,
        session_id: str,
        *,
        deadline: float | None = None,
    ) -> str:
        """Fork an existing Antigravity ACP session into a new branch session ID."""
        if worker.provider != "agy":
            raise ValueError("AcpWorkerPool only handles 'agy' workers")
        ensure_parent()
        policy = _policy_key(worker)
        entry = await self._ensure_entry(policy)
        budget = remaining(deadline, worker.timeout)
        resp = await asyncio.wait_for(
            entry.conn.fork_session(session_id=session_id, cwd=str(worker.root), mcp_servers=[]),
            timeout=min(30.0, budget),
        )
        forked_id = getattr(resp, "session_id", None)
        if not forked_id:
            raise WorkerFailure("Antigravity ACP fork_session returned no session_id")
        return forked_id

    async def run_turn(
        self,
        worker: Worker,
        material: str,
        *,
        persist: bool = False,
        session_id: str | None = None,
        on_progress: Callable[[str, str], Any] | None = None,
        deadline: float | None = None,
        stall_timeout_sec: float | None = 120.0,
    ) -> dict[str, Any]:
        if worker.provider != "agy":
            raise ValueError("AcpWorkerPool only handles 'agy' workers")
        ensure_parent()
        policy = _policy_key(worker)
        started = time.monotonic()

        session_lock = self._session_lock(session_id) if session_id else None
        async with self._semaphore:
            if session_lock is not None:
                await session_lock.acquire()
            entry: _AcpConnEntry | None = None
            state: _AcpTurnState | None = None
            owned_session_id: str | None = None
            retire_conn = False
            try:
                entry = await self._ensure_entry(policy)
                entry.active_turns += 1
                if on_progress:
                    with suppress(Exception):
                        res = on_progress("connected", f"agy acp[{policy}] pid={entry.proc.pid}")
                        if inspect.isawaitable(res):
                            await res

                turn_timeout = remaining(deadline, worker.timeout)
                if session_id:
                    session_resp = await asyncio.wait_for(
                        entry.conn.resume_session(session_id=session_id, cwd=str(worker.root), mcp_servers=[]),
                        timeout=min(30.0, turn_timeout),
                    )
                    owned_session_id = getattr(session_resp, "session_id", None) or session_id
                else:
                    session_resp = await asyncio.wait_for(
                        entry.conn.new_session(cwd=str(worker.root), mcp_servers=[]),
                        timeout=min(30.0, turn_timeout),
                    )
                    owned_session_id = getattr(session_resp, "session_id", None)
                if not owned_session_id:
                    raise WorkerFailure("Antigravity ACP server returned no session_id")

                available_models, available_thoughts = _extract_config_choices(session_resp)
                base_model, effort = _split_acp_model_and_effort(worker, available_models)

                state = _AcpTurnState(
                    context_only=worker.context_only,
                    write=worker.write,
                    on_progress=on_progress,
                    model_options=available_models,
                    thought_options=available_thoughts,
                )
                entry.client.register_turn(owned_session_id, state)

                mode_id = "accept-edits" if worker.write else "default"
                await asyncio.wait_for(
                    entry.conn.set_session_mode(session_id=owned_session_id, mode_id=mode_id),
                    timeout=min(15.0, remaining(deadline, worker.timeout)),
                )
                await asyncio.wait_for(
                    entry.conn.set_config_option(config_id="model", session_id=owned_session_id, value=base_model),
                    timeout=min(15.0, remaining(deadline, worker.timeout)),
                )
                if effort and (not available_thoughts or effort in available_thoughts):
                    await asyncio.wait_for(
                        entry.conn.set_config_option(config_id="thought_level", session_id=owned_session_id, value=effort),
                        timeout=min(15.0, remaining(deadline, worker.timeout)),
                    )

                prompt_text = (
                    f"{WORKER}\n"
                    + (TEXT_ONLY if worker.context_only else "")
                    + strip_worker_header(material)
                    + DELIVERY
                )
                prompt_budget = remaining(deadline, worker.timeout)
                prompt_task = asyncio.create_task(
                    entry.conn.prompt(
                        session_id=owned_session_id,
                        prompt=[TextContentBlock(type="text", text=prompt_text)],
                    )
                )

                async def _watch_stall() -> None:
                    assert stall_timeout_sec is not None and stall_timeout_sec > 0
                    interval = min(1.0, max(0.05, stall_timeout_sec / 4.0))
                    while True:
                        await asyncio.sleep(interval)
                        if (time.monotonic() - state.last_activity) >= stall_timeout_sec:
                            return

                watchdog_task = (
                    asyncio.create_task(_watch_stall())
                    if stall_timeout_sec is not None and stall_timeout_sec > 0
                    else None
                )
                try:
                    if watchdog_task is None:
                        prompt_resp = await asyncio.wait_for(prompt_task, timeout=prompt_budget)
                    else:
                        done_tasks, _ = await asyncio.wait(
                            {prompt_task, watchdog_task},
                            timeout=prompt_budget,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if not done_tasks:
                            raise asyncio.TimeoutError()
                        if watchdog_task in done_tasks and prompt_task not in done_tasks:
                            prompt_task.cancel()
                            with suppress(asyncio.CancelledError, Exception):
                                await prompt_task
                            if not await self._confirm_cancel(entry, owned_session_id):
                                retire_conn = True
                            raise WorkerFailure(
                                f"agy worker stalled with no activity for {stall_timeout_sec:.0f}s",
                                session_id=owned_session_id,
                            )
                        prompt_resp = await prompt_task
                except asyncio.TimeoutError as exc:
                    prompt_task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await prompt_task
                    if not await self._confirm_cancel(entry, owned_session_id):
                        retire_conn = True
                    raise WorkerFailure("agy worker reached its dispatch deadline", session_id=owned_session_id) from exc
                except asyncio.CancelledError:
                    prompt_task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await prompt_task
                    if not await self._confirm_cancel(entry, owned_session_id):
                        retire_conn = True
                    raise
                finally:
                    if watchdog_task is not None and not watchdog_task.done():
                        watchdog_task.cancel()
                        with suppress(asyncio.CancelledError, Exception):
                            await watchdog_task

                if state.cancel_task is not None:
                    with suppress(Exception):
                        await asyncio.wait_for(state.cancel_task, timeout=2.0)

                if state.unauthorized_tool:
                    raise WorkerFailure(
                        f"context-only Antigravity worker attempted a tool action: {state.unauthorized_tool}",
                        session_id=owned_session_id,
                    )

                stop_reason = getattr(prompt_resp, "stop_reason", None)
                if stop_reason == "cancelled":
                    raise WorkerFailure("Antigravity ACP turn was cancelled", session_id=owned_session_id)

                raw_text = "".join(state.chunks).strip()
                if not raw_text:
                    raise WorkerFailure(
                        f"Antigravity ACP returned an empty response (stop_reason={stop_reason})",
                        session_id=owned_session_id,
                    )
                result_text = parse_result(raw_text)
                self._total_turns += 1
                entry.last_used = time.monotonic()

                return {
                    "status": "done",
                    "model": worker.model,
                    "result": result_text,
                    "worker": worker.provider,
                    "codex_profile": None,
                    "effort": worker.selected_effort,
                    "session_id": owned_session_id,
                    "usage": state.usage,
                    "usage_scope": "session",
                    "duration_sec": round(time.monotonic() - started, 2),
                    "session_event_sec": round(state.last_activity - started, 2),
                    "transport": "acp",
                }
            except WorkerFailure:
                raise
            except (BrokenPipeError, ConnectionError, EOFError) as exc:
                retire_conn = True
                raise WorkerFailure(str(exc), session_id=owned_session_id) from exc
            except (OSError, ValueError, RuntimeError, TimeoutError, asyncio.TimeoutError) as exc:
                if entry is not None and not entry.is_alive():
                    retire_conn = True
                raise WorkerFailure(str(exc), session_id=owned_session_id) from exc
            finally:
                if entry is not None:
                    if state is not None and owned_session_id:
                        entry.client.unregister_turn(owned_session_id, state)
                    if owned_session_id and not persist and not retire_conn and entry.is_alive():
                        with suppress(Exception):
                            await asyncio.wait_for(entry.conn.close_session(session_id=owned_session_id), timeout=3.0)
                    entry.active_turns = max(0, entry.active_turns - 1)
                    entry.last_used = time.monotonic()
                    if retire_conn:
                        await self._retire_entry(policy, entry)
                if session_lock is not None:
                    session_lock.release()

    @staticmethod
    async def _confirm_cancel(entry: _AcpConnEntry, session_id: str) -> bool:
        try:
            await asyncio.shield(asyncio.wait_for(entry.conn.cancel(session_id=session_id), timeout=3.0))
            return True
        except Exception:
            return False
