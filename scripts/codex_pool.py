"""Persistent Codex App-Server worker pool over bidirectional JSON-RPC stdio."""
import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
import inspect
import json
import os
import subprocess
import sys
import time
from typing import Any, Callable

from agent_process import attach_windows_job, terminate_async_process_tree
from catalog import validate_effort_against_catalog
from workers import (
    DELIVERY,
    OUTPUT_SCHEMA,
    TEXT_ONLY,
    WORKER,
    Worker,
    WorkerFailure,
    ensure_parent,
    parse_result,
    probe_codex_mxc,
    strip_worker_header,
)
from worktree import remaining

STREAM_LIMIT = 4 * 1024 * 1024
TEXT_ONLY_ITEM_TYPES = {"userMessage", "hookPrompt", "agentMessage", "reasoning", "plan"}

_MXC_CACHE: dict[str, tuple[float, bool]] = {}
_MXC_CACHE_TTL_SEC = 300.0


def cached_probe_codex_mxc(root, deadline=None) -> bool:
    """Cache Windows MXC sandbox probe per session to avoid cold-start penalty."""
    if sys.platform != "win32":
        return False
    now = time.monotonic()
    cached = _MXC_CACHE.get(sys.platform)
    if cached and (now - cached[0]) < _MXC_CACHE_TTL_SEC:
        return cached[1]
    ok = probe_codex_mxc(root, deadline)
    _MXC_CACHE[sys.platform] = (now, ok)
    return ok


def _normalize_usage(token_usage: dict[str, Any] | None) -> dict[str, int] | None:
    if not isinstance(token_usage, dict):
        return None
    bucket = token_usage.get("last") or token_usage.get("total")
    if not isinstance(bucket, dict):
        return None
    mapping = {
        "inputTokens": "input_tokens",
        "cachedInputTokens": "cached_input_tokens",
        "outputTokens": "output_tokens",
        "reasoningOutputTokens": "reasoning_output_tokens",
        "totalTokens": "total_tokens",
    }
    normalized: dict[str, int] = {}
    for src, dst in mapping.items():
        val = bucket.get(src)
        if type(val) is int and val >= 0:
            normalized[dst] = val
    return normalized or None


def _server_request_reply(req_id: Any, method: str) -> dict[str, Any]:
    """Return schema-accurate decline replies for approval requests or -32601 otherwise."""
    if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
        return {"jsonrpc": "2.0", "id": req_id, "result": {"decision": "decline"}}
    if method in ("applyPatchApproval", "execCommandApproval"):
        return {"jsonrpc": "2.0", "id": req_id, "result": {"decision": "denied"}}
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Unsupported client request method: {method}"},
    }


@dataclass
class _CodexTurnState:
    thread_id: str
    context_only: bool
    on_progress: Callable[[str, str], Any] | None = None
    turn_id: str | None = None
    deltas: list[str] = field(default_factory=list)
    final_messages: list[str] = field(default_factory=list)
    unauthorized_tool: str | None = None
    usage: dict[str, int] | None = None
    error_message: str | None = None
    last_activity: float = field(default_factory=time.monotonic)
    done: asyncio.Event = field(default_factory=asyncio.Event)


class _CodexAppServerConn:
    """Single warm `codex app-server` process keyed by profile/sandbox isolation."""

    def __init__(self, key: tuple[str | None, str | None, bool], command: list[str]):
        self.key = key
        self.command = command
        self.proc: asyncio.subprocess.Process | None = None
        self.job_handle: int | None = None
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._write_lock = asyncio.Lock()
        self._next_id = 1
        self._pending: dict[int, asyncio.Future] = {}
        self._turns: dict[tuple[str, str | None], _CodexTurnState] = {}
        self._thread_turns: dict[str, _CodexTurnState] = {}
        self.quarantined_threads: set[str] = set()
        self.last_used: float = time.monotonic()
        self.active_turns: int = 0
        self.retired: bool = False

    def is_alive(self) -> bool:
        return (
            not self.retired
            and self.proc is not None
            and self.proc.returncode is None
            and self._reader_task is not None
            and not self._reader_task.done()
        )

    async def start(self) -> None:
        ensure_parent()
        env = dict(os.environ, AGENT_ROLE="worker")
        self.proc = await asyncio.create_subprocess_exec(
            *self.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            limit=STREAM_LIMIT,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            start_new_session=os.name != "nt",
        )
        self.job_handle = attach_windows_job(self.proc.pid)
        self._reader_task = asyncio.create_task(self._read_loop())
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        try:
            await asyncio.wait_for(
                self.request(
                    "initialize",
                    {"clientInfo": {"name": "agent-conductor", "version": "0.3.0"}},
                ),
                timeout=30.0,
            )
            await self.notify("initialized", {})
            self.last_used = time.monotonic()
        except BaseException:
            await asyncio.shield(self.close())
            raise

    async def _drain_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        with suppress(Exception):
            while True:
                line = await self.proc.stderr.readline()
                if not line:
                    break

    async def _send_raw(self, payload: dict[str, Any]) -> None:
        if not self.proc or not self.proc.stdin or self.proc.returncode is not None:
            raise RuntimeError("codex app-server process is not running")
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            self.proc.stdin.write(data)
            await self.proc.stdin.drain()

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        await self._send_raw(payload)

    async def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        req_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[req_id] = fut
        try:
            payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
            if params is not None:
                payload["params"] = params
            await self._send_raw(payload)
            return await fut
        except BaseException:
            self._pending.pop(req_id, None)
            raise

    def register_turn(self, thread_id: str, state: _CodexTurnState) -> None:
        self._thread_turns[thread_id] = state

    def bind_turn_id(self, thread_id: str, turn_id: str, state: _CodexTurnState) -> None:
        if state.turn_id is None:
            state.turn_id = turn_id
        self._turns[(thread_id, turn_id)] = state

    def unregister_turn(self, thread_id: str, turn_id: str | None, expected_state: _CodexTurnState) -> None:
        if self._thread_turns.get(thread_id) is expected_state:
            self._thread_turns.pop(thread_id, None)
        if turn_id is not None and self._turns.get((thread_id, turn_id)) is expected_state:
            self._turns.pop((thread_id, turn_id), None)

    def _emit_progress(self, state: _CodexTurnState, stage: str, detail: str) -> None:
        if state.on_progress is None:
            return
        try:
            res = state.on_progress(stage, detail)
            if inspect.isawaitable(res):
                asyncio.create_task(res)
        except Exception:
            pass

    def _find_turn(self, params: dict[str, Any]) -> _CodexTurnState | None:
        thread_id = params.get("threadId")
        turn_id = params.get("turnId")
        if not turn_id and isinstance(params.get("turn"), dict):
            turn_id = params["turn"].get("id")
        if thread_id and turn_id:
            exact = self._turns.get((thread_id, turn_id))
            if exact is not None:
                return exact
            active = self._thread_turns.get(thread_id)
            if active is not None and active.turn_id is not None and active.turn_id != turn_id:
                # Reject late events carrying a stale or mismatched turn ID.
                return None
            return active
        if thread_id:
            return self._thread_turns.get(thread_id)
        return None

    async def _read_loop(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue

                if "id" in msg and "method" not in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut and not fut.done():
                        if "error" in msg and msg["error"] is not None:
                            err = msg["error"]
                            detail = err.get("message") if isinstance(err, dict) else str(err)
                            fut.set_exception(RuntimeError(f"codex app-server error: {detail}"))
                        else:
                            fut.set_result(msg.get("result"))
                    continue

                method = msg.get("method")
                params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                if "id" in msg and method:
                    with suppress(Exception):
                        await self._send_raw(_server_request_reply(msg["id"], method))
                    continue

                if not method:
                    continue
                self._handle_notification(method, params)
        except Exception as exc:
            self._fail_all_waiters(f"codex app-server stream error: {exc}")
        finally:
            self._fail_all_waiters("codex app-server closed unexpectedly")

    def _fail_all_waiters(self, reason: str) -> None:
        for req_id, fut in list(self._pending.items()):
            self._pending.pop(req_id, None)
            if not fut.done():
                fut.set_exception(RuntimeError(reason))
        for state in list(self._thread_turns.values()):
            if not state.done.is_set():
                state.error_message = state.error_message or reason
                state.done.set()

    def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        state = self._find_turn(params)
        if state is None:
            return
        state.last_activity = time.monotonic()

        if method == "turn/started":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            tid = turn.get("id")
            if isinstance(tid, str) and tid:
                self.bind_turn_id(state.thread_id, tid, state)
            self._emit_progress(state, "turn_started", state.turn_id or "")
            return

        if method == "item/agentMessage/delta":
            delta = params.get("delta")
            if isinstance(delta, str) and delta:
                state.deltas.append(delta)
                self._emit_progress(state, "delta", f"{sum(len(d) for d in state.deltas)} chars")
            return

        if method in ("item/started", "item/completed"):
            item = params.get("item") if isinstance(params.get("item"), dict) else {}
            item_type = item.get("type")
            if isinstance(item_type, str):
                if state.context_only and item_type not in TEXT_ONLY_ITEM_TYPES:
                    state.unauthorized_tool = item_type
                if method == "item/completed" and item_type == "agentMessage":
                    text = item.get("text")
                    if isinstance(text, str) and text.strip():
                        state.final_messages.append(text)
                elif item_type not in ("userMessage", "hookPrompt", "agentMessage", "reasoning"):
                    self._emit_progress(state, "tool", item_type)
            return

        if method == "thread/tokenUsage/updated":
            usage = _normalize_usage(params.get("tokenUsage"))
            if usage:
                state.usage = usage
            return

        if method == "error":
            err = params.get("error")
            msg = err.get("message") if isinstance(err, dict) else str(err or "turn error")
            will_retry = bool(params.get("willRetry", False))
            if not will_retry:
                state.error_message = msg
                state.done.set()
            return

        if method == "turn/completed":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            status = turn.get("status")
            if status in ("failed", "interrupted"):
                err = turn.get("error")
                detail = err.get("message") if isinstance(err, dict) else str(err or f"turn {status}")
                state.error_message = detail
            for item in turn.get("items") or []:
                if isinstance(item, dict):
                    itype = item.get("type")
                    if state.context_only and isinstance(itype, str) and itype not in TEXT_ONLY_ITEM_TYPES:
                        state.unauthorized_tool = itype
                    if itype == "agentMessage" and isinstance(item.get("text"), str) and item["text"].strip():
                        state.final_messages.append(item["text"])
            state.done.set()

    async def close(self) -> None:
        self.retired = True
        self._fail_all_waiters("codex app-server shutting down")
        if self.proc and self.proc.stdin:
            with suppress(Exception):
                self.proc.stdin.close()
        if self.proc is not None or self.job_handle is not None:
            await terminate_async_process_tree(self.proc, self.job_handle)
            self.job_handle = None
        for task in (self._reader_task, self._stderr_task):
            if task and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
        self.proc = None
        self._reader_task = None
        self._stderr_task = None


class CodexAppServerPool:
    """Pool of warm `codex app-server` processes partitioned by profile and sandbox."""

    def __init__(self, *, idle_ttl_sec: float = 600.0, max_concurrent: int = 4):
        self._idle_ttl_sec = idle_ttl_sec
        self._max_concurrent = max_concurrent
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._lock = asyncio.Lock()
        self._conns: dict[tuple[str | None, str | None, bool], _CodexAppServerConn] = {}
        self._thread_locks: dict[str, asyncio.Lock] = {}
        self._total_turns = 0

    def status(self) -> dict[str, Any]:
        connections = []
        now = time.monotonic()
        for (profile, sandbox, context_only), conn in self._conns.items():
            connections.append({
                "codex_profile": profile,
                "windows_sandbox": sandbox,
                "context_only": context_only,
                "alive": conn.is_alive(),
                "pid": conn.proc.pid if conn.proc and conn.proc.returncode is None else None,
                "active_turns": conn.active_turns,
                "idle_sec": round(max(0.0, now - conn.last_used), 2),
            })
        return {
            "connections": connections,
            "total_turns": self._total_turns,
            "max_concurrent": self._max_concurrent,
        }

    def _thread_lock(self, thread_id: str) -> asyncio.Lock:
        lock = self._thread_locks.get(thread_id)
        if lock is None:
            lock = self._thread_locks[thread_id] = asyncio.Lock()
        return lock

    def _build_command(self, worker: Worker, sandbox: str | None) -> list[str]:
        cmd = [
            "codex",
            "-c", "mcp_servers={}",
            "-c", 'shell_environment_policy.set.AGENT_ROLE="worker"',
            "--disable", "hooks",
            "--disable", "plugins",
            "--disable", "multi_agent_v2",
        ]
        if worker.codex_profile is not None:
            cmd += ["--profile", worker.codex_profile]
        if sandbox:
            cmd += ["-c", f"windows.sandbox={sandbox}"]
        if worker.context_only:
            cmd += ["--disable", "shell_tool", "-c", 'web_search="disabled"']
        cmd.append("app-server")
        return cmd

    async def _retire_conn(self, key: tuple[str | None, str | None, bool], conn: _CodexAppServerConn) -> None:
        async with self._lock:
            if self._conns.get(key) is conn:
                self._conns.pop(key, None)
        await asyncio.shield(conn.close())

    async def _get_conn(self, worker: Worker, deadline: float | None) -> _CodexAppServerConn:
        sandbox = worker.windows_sandbox
        if sys.platform == "win32" and not worker.context_only and not sandbox:
            if await asyncio.to_thread(cached_probe_codex_mxc, worker.root, deadline):
                sandbox = "mxc"
        key = (worker.codex_profile, sandbox, worker.context_only)

        async with self._lock:
            existing = self._conns.get(key)
            if existing is not None:
                expired = (
                    existing.active_turns == 0
                    and (time.monotonic() - existing.last_used) > self._idle_ttl_sec
                )
                if existing.is_alive() and not expired:
                    return existing
                self._conns.pop(key, None)
                await asyncio.shield(existing.close())

            conn = _CodexAppServerConn(key, self._build_command(worker, sandbox))
            await conn.start()
            self._conns[key] = conn
            return conn

    async def close(self) -> None:
        async with self._lock:
            items = list(self._conns.items())

        async def _close_one(key: tuple[str | None, str | None, bool], conn: _CodexAppServerConn) -> None:
            try:
                await conn.close()
            finally:
                async with self._lock:
                    if self._conns.get(key) is conn:
                        self._conns.pop(key, None)

        if items:
            await asyncio.shield(asyncio.gather(*(_close_one(k, c) for k, c in items), return_exceptions=True))

    async def _interrupt_and_confirm(self, conn: _CodexAppServerConn, thread_id: str, state: _CodexTurnState) -> bool:
        try:
            if state.turn_id:
                await asyncio.shield(
                    asyncio.wait_for(
                        conn.request("turn/interrupt", {"threadId": thread_id, "turnId": state.turn_id}),
                        timeout=3.0,
                    )
                )
                await asyncio.shield(asyncio.wait_for(state.done.wait(), timeout=2.0))
                return True
        except Exception:
            pass
        return False

    async def fork_session(
        self,
        worker: Worker,
        session_id: str,
        *,
        deadline: float | None = None,
    ) -> str:
        """Fork an existing Codex thread into a new thread ID sharing context."""
        if worker.provider != "codex":
            raise ValueError("CodexAppServerPool only handles 'codex' workers")
        ensure_parent()
        conn = await self._get_conn(worker, deadline)
        sandbox_mode = "workspace-write" if worker.write else "read-only"
        budget = remaining(deadline, worker.timeout)
        res = await asyncio.wait_for(
            conn.request(
                "thread/fork",
                {
                    "threadId": session_id,
                    "cwd": str(worker.root),
                    "model": worker.model,
                    "approvalPolicy": "never",
                    "sandbox": sandbox_mode,
                    "ephemeral": False,
                },
            ),
            timeout=min(30.0, budget),
        )
        thread_obj = res.get("thread") if isinstance(res, dict) else None
        forked_id = thread_obj.get("id") if isinstance(thread_obj, dict) else None
        if not forked_id:
            raise WorkerFailure("codex app-server thread/fork returned no thread ID")
        return forked_id

    async def steer_turn(
        self,
        session_id: str,
        instruction: str,
        *,
        timeout_sec: float = 15.0,
    ) -> dict[str, Any]:
        """Inject a mid-turn steering instruction into an active Codex turn."""
        if not instruction or not instruction.strip():
            raise ValueError("steer instruction must be nonempty")
        for conn in list(self._conns.values()):
            state = conn._thread_turns.get(session_id)
            if state is not None and conn.is_alive():
                if not state.turn_id:
                    raise RuntimeError(f"thread {session_id} has no bound turn_id yet")
                res = await asyncio.wait_for(
                    conn.request(
                        "turn/steer",
                        {
                            "threadId": session_id,
                            "expectedTurnId": state.turn_id,
                            "input": [{"type": "text", "text": instruction}],
                        },
                    ),
                    timeout=timeout_sec,
                )
                return {
                    "status": "steered",
                    "thread_id": session_id,
                    "turn_id": state.turn_id,
                    "response": res,
                }
        raise RuntimeError(f"no active Codex turn found for session_id {session_id!r}")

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
        if worker.provider != "codex":
            raise ValueError("CodexAppServerPool only handles 'codex' workers")
        ensure_parent()
        validate_effort_against_catalog(
            worker.provider,
            worker.model,
            worker.selected_effort,
            profile=worker.codex_profile,
        )
        started = time.monotonic()

        thread_lock = self._thread_lock(session_id) if session_id else None
        async with self._semaphore:
            if thread_lock is not None:
                await thread_lock.acquire()
            conn: _CodexAppServerConn | None = None
            thread_id: str | None = None
            state: _CodexTurnState | None = None
            retire_conn = False
            try:
                conn = await self._get_conn(worker, deadline)
                conn.active_turns += 1
                if session_id and session_id in conn.quarantined_threads:
                    raise WorkerFailure(
                        f"thread {session_id} is quarantined after an unconfirmed interruption",
                        session_id=session_id,
                    )
                if on_progress:
                    with suppress(Exception):
                        res = on_progress("connected", f"codex app-server pid={conn.proc.pid if conn.proc else '?'}")
                        if inspect.isawaitable(res):
                            await res

                sandbox_mode = "workspace-write" if worker.write else "read-only"
                if session_id:
                    res = await asyncio.wait_for(
                        conn.request(
                            "thread/resume",
                            {
                                "threadId": session_id,
                                "model": worker.model,
                                "cwd": str(worker.root),
                                "approvalPolicy": "never",
                                "sandbox": sandbox_mode,
                            },
                        ),
                        timeout=min(30.0, remaining(deadline, worker.timeout)),
                    )
                else:
                    res = await asyncio.wait_for(
                        conn.request(
                            "thread/start",
                            {
                                "model": worker.model,
                                "cwd": str(worker.root),
                                "approvalPolicy": "never",
                                "sandbox": sandbox_mode,
                                "ephemeral": not persist,
                            },
                        ),
                        timeout=min(30.0, remaining(deadline, worker.timeout)),
                    )

                thread_obj = res.get("thread") if isinstance(res, dict) else None
                observed_thread_id = thread_obj.get("id") if isinstance(thread_obj, dict) else None
                thread_id = observed_thread_id or session_id
                if not thread_id:
                    raise WorkerFailure("codex app-server returned no thread ID")
                if session_id and thread_id != session_id:
                    raise WorkerFailure("worker returned a different session from the one requested", session_id=thread_id)

                state = _CodexTurnState(
                    thread_id=thread_id,
                    context_only=worker.context_only,
                    on_progress=on_progress,
                )
                conn.register_turn(thread_id, state)

                prompt_text = (
                    f"{WORKER}\n"
                    + (TEXT_ONLY if worker.context_only else "")
                    + strip_worker_header(material)
                    + DELIVERY
                )
                try:
                    turn_res = await asyncio.wait_for(
                        conn.request(
                            "turn/start",
                            {
                                "threadId": thread_id,
                                "input": [{"type": "text", "text": prompt_text}],
                                "model": worker.model,
                                "effort": worker.selected_effort,
                                "cwd": str(worker.root),
                                "approvalPolicy": "never",
                                "outputSchema": OUTPUT_SCHEMA,
                            },
                        ),
                        timeout=min(30.0, remaining(deadline, worker.timeout)),
                    )
                    turn_obj = turn_res.get("turn") if isinstance(turn_res, dict) else None
                    if isinstance(turn_obj, dict) and isinstance(turn_obj.get("id"), str):
                        conn.bind_turn_id(thread_id, turn_obj["id"], state)

                    turn_budget = remaining(deadline, worker.timeout)
                    wait_deadline = time.monotonic() + turn_budget
                    while not state.done.is_set():
                        now = time.monotonic()
                        left = wait_deadline - now
                        if left <= 0:
                            raise asyncio.TimeoutError()
                        if stall_timeout_sec is not None and stall_timeout_sec > 0:
                            idle = now - state.last_activity
                            if idle >= stall_timeout_sec:
                                confirmed = await self._interrupt_and_confirm(conn, thread_id, state)
                                if not confirmed:
                                    conn.quarantined_threads.add(thread_id)
                                    retire_conn = True
                                raise WorkerFailure(
                                    f"codex worker stalled with no activity for {stall_timeout_sec:.0f}s",
                                    session_id=thread_id,
                                )
                            step_wait = min(left, max(0.05, min(1.0, stall_timeout_sec / 4.0)))
                        else:
                            step_wait = left
                        with suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(state.done.wait(), timeout=step_wait)
                except asyncio.TimeoutError as exc:
                    confirmed = await self._interrupt_and_confirm(conn, thread_id, state)
                    if not confirmed:
                        conn.quarantined_threads.add(thread_id)
                        retire_conn = True
                    raise WorkerFailure("codex worker reached its dispatch deadline", session_id=thread_id) from exc
                except asyncio.CancelledError:
                    confirmed = await self._interrupt_and_confirm(conn, thread_id, state)
                    if not confirmed:
                        conn.quarantined_threads.add(thread_id)
                        retire_conn = True
                    raise

                if state.error_message:
                    raise WorkerFailure(f"Codex app-server failed: {state.error_message}", session_id=thread_id)
                if state.unauthorized_tool:
                    raise WorkerFailure(
                        f"context-only Codex worker attempted a tool action: {state.unauthorized_tool}",
                        session_id=thread_id,
                    )

                raw_text = (state.final_messages[-1] if state.final_messages else "".join(state.deltas)).strip()
                if not raw_text:
                    raise WorkerFailure("Codex app-server returned no completed result", session_id=thread_id)

                result_text = parse_result(raw_text)
                self._total_turns += 1
                conn.last_used = time.monotonic()

                return {
                    "status": "done",
                    "model": worker.model,
                    "result": result_text,
                    "worker": worker.provider,
                    "codex_profile": worker.codex_profile,
                    "effort": worker.selected_effort,
                    "session_id": thread_id,
                    "usage": state.usage,
                    "usage_scope": "turn",
                    "duration_sec": round(time.monotonic() - started, 2),
                    "session_event_sec": round(state.last_activity - started, 2),
                    "transport": "codex-app-server",
                }
            except WorkerFailure:
                raise
            except (BrokenPipeError, ConnectionError, EOFError) as exc:
                retire_conn = True
                raise WorkerFailure(str(exc), session_id=thread_id) from exc
            except (OSError, ValueError, RuntimeError, TimeoutError, asyncio.TimeoutError) as exc:
                if conn is not None and not conn.is_alive():
                    retire_conn = True
                raise WorkerFailure(str(exc), session_id=thread_id) from exc
            finally:
                if conn is not None:
                    if state is not None and thread_id:
                        conn.unregister_turn(thread_id, state.turn_id, state)
                    conn.active_turns = max(0, conn.active_turns - 1)
                    conn.last_used = time.monotonic()
                    if retire_conn:
                        await self._retire_conn(conn.key, conn)
                if thread_lock is not None:
                    thread_lock.release()
