"""Unified worker pool router, workspace gate runner, and cross-vendor pipeline."""
import asyncio
from contextlib import nullcontext, suppress
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable

from acp_pool import AcpWorkerPool
from catalog import CallLedger, model_vendor, validate_effort_against_catalog
from codex_pool import CodexAppServerPool
from delegate import (
    binding,
    candidate_tree,
    error_fingerprint,
    load_session,
    lock_session,
    parse_verify_command,
    prepare_repair_prompt,
    save_session,
    session_dir,
    trusted_paths,
    verify,
)
from routing import CooldownTracker, RoleRouter, is_retryable_upstream_error
from workers import (
    DEFAULT_TIMEOUT,
    WORKER,
    Worker,
    WorkerFailure,
    canonical_session,
    ensure_parent,
    run_worker,
)
from worktree import ManagedWorktree, diff_stat, git, merge_patches_to_worktree, remaining, remove_worktree, remove_worktree

VALID_TRANSPORTS = ("auto", "pool", "cli")
MAX_PATCH_REVIEW_CHARS = 48000


def _is_pool_boot_error(exc: Exception) -> bool:
    """Return True only when the persistent pool failed before executing a turn."""
    if isinstance(exc, WorkerFailure) and exc.session_id:
        return False
    msg = str(exc).lower()
    policy_markers = (
        "attempted a tool action",
        "worker blocked",
        "reached its dispatch deadline",
        "does not support effort",
        "conflicts with the selected model id",
        "profile not found",
        "requires codex",
    )
    if any(marker in msg for marker in policy_markers):
        return False
    boot_markers = (
        "failed to initialize",
        "not running",
        "closed unexpectedly",
        "filenotfounderror",
        "no such file",
        "broken pipe",
        "eof",
        "notimplementederror",
        "create_subprocess_exec",
    )
    return isinstance(exc, (FileNotFoundError, BrokenPipeError, ConnectionError, EOFError, NotImplementedError)) or any(
        marker in msg for marker in boot_markers
    )


def _read_task_material(task_or_path: str, root: Path, managed: ManagedWorktree | None) -> str:
    candidate = Path(task_or_path)
    resolved: Path | None = None
    if candidate.is_absolute():
        if candidate.is_file():
            resolved = candidate.resolve(strict=True)
    elif len(task_or_path) < 260 and "\n" not in task_or_path:
        joined = root / candidate
        if joined.is_file():
            resolved = joined.resolve(strict=True)

    if resolved is not None:
        if not resolved.is_relative_to(root) and not (managed and resolved.is_relative_to(managed.source)):
            raise ValueError("task file must be inside the worker root or the managed worktree's source")
        material = resolved.read_text(encoding="utf-8-sig")
        header, _, body = material.partition("\n")
        if header.rstrip() != WORKER or not body.strip():
            raise ValueError("task file must start with the worker marker on its own line and have a body")
        return material

    stripped = task_or_path.lstrip("\ufeff").strip()
    if not stripped:
        raise ValueError("task material must be nonempty")
    first, _, body = stripped.partition("\n")
    if first.rstrip() == WORKER:
        if not body.strip():
            raise ValueError("task material must include instructions after worker marker")
        return stripped
    return f"{WORKER}\n{stripped}"


def _git_status_snapshot(root: Path) -> bytes | None:
    try:
        return git(root, "status", "--porcelain=v1", "-z")
    except Exception:
        return None


def _review_requests_changes(review_text: str) -> bool:
    head = "\n".join(review_text.strip().splitlines()[:5]).upper()
    return any(token in head for token in ("VERDICT: REJECT", "VERDICT: CHANGES_REQUESTED", "[REJECT]", "REJECT\n"))


async def _run_cli_cancellable(
    worker: Worker,
    material: str,
    *,
    persist: bool,
    session_id: str | None,
    deadline: float | None,
) -> dict[str, Any]:
    cancel_evt = threading.Event()
    task = asyncio.create_task(
        asyncio.to_thread(
            run_worker,
            worker,
            material,
            persist=persist,
            session_id=session_id,
            cancel=cancel_evt,
            deadline=deadline,
        )
    )
    try:
        return await task
    except BaseException:
        cancel_evt.set()
        with suppress(Exception, asyncio.TimeoutError):
            await asyncio.shield(asyncio.wait_for(task, timeout=10.0))
        raise


class WorkerPoolManager:
    """Coordinates warm ACP and Codex App-Server pools with safe CLI fallback and ledgering."""

    def __init__(
        self,
        *,
        idle_ttl_sec: float = 600.0,
        max_concurrent: int = 4,
        ledger: CallLedger | None = None,
        router: RoleRouter | None = None,
    ):
        self.acp_pool = AcpWorkerPool(idle_ttl_sec=idle_ttl_sec, max_concurrent=max_concurrent)
        self.codex_pool = CodexAppServerPool(idle_ttl_sec=idle_ttl_sec, max_concurrent=max_concurrent)
        self.ledger = ledger or CallLedger(CallLedger.default_path())
        self.router = router or RoleRouter(CooldownTracker(CooldownTracker.default_path()))

    def status(self) -> dict[str, Any]:
        return {
            "acp": self.acp_pool.status(),
            "codex_app_server": self.codex_pool.status(),
            "ledger_entries": len(self.ledger.entries()),
            "active_cooldowns": self.router.cooldowns.active_cooldowns(),
        }

    async def close_all(self) -> None:
        await asyncio.gather(self.acp_pool.close(), self.codex_pool.close(), return_exceptions=True)

    async def run(
        self,
        worker: Worker,
        material: str,
        *,
        persist: bool = False,
        session_id: str | None = None,
        transport: str = "auto",
        role: str = "worker",
        task_summary: str = "",
        on_progress: Callable[[str, str], Any] | None = None,
        deadline: float | None = None,
        stall_timeout_sec: float | None = 120.0,
        extra_ledger: CallLedger | None = None,
    ) -> dict[str, Any]:
        if transport not in VALID_TRANSPORTS:
            raise ValueError(f"unsupported transport {transport!r}; expected one of {VALID_TRANSPORTS}")
        ensure_parent()
        validate_effort_against_catalog(
            worker.provider,
            worker.model,
            worker.selected_effort,
            profile=worker.codex_profile,
        )
        started = time.monotonic()
        used_transport = transport
        ledgers = (self.ledger, extra_ledger) if extra_ledger is not None else (self.ledger,)
        try:
            if transport == "cli":
                used_transport = "cli"
                receipt = await _run_cli_cancellable(
                    worker,
                    material,
                    persist=persist,
                    session_id=session_id,
                    deadline=deadline,
                )
                receipt.setdefault("transport", "cli")
            else:
                pool = self.acp_pool if worker.provider == "agy" else self.codex_pool
                try:
                    receipt = await pool.run_turn(
                        worker,
                        material,
                        persist=persist,
                        session_id=session_id,
                        on_progress=on_progress,
                        deadline=deadline,
                        stall_timeout_sec=stall_timeout_sec,
                    )
                    used_transport = receipt.get("transport", "pool")
                except Exception as exc:
                    if transport == "auto" and _is_pool_boot_error(exc):
                        print(
                            f"pool fallback to cli for {worker.provider}/{worker.model}: {exc}",
                            file=sys.stderr,
                            flush=True,
                        )
                        used_transport = "cli-fallback"
                        receipt = await _run_cli_cancellable(
                            worker,
                            material,
                            persist=persist,
                            session_id=session_id,
                            deadline=deadline,
                        )
                        receipt["transport"] = "cli-fallback"
                    else:
                        raise

            for target_ledger in ledgers:
                target_ledger.record(
                    provider=worker.provider,
                    transport=receipt.get("transport", used_transport),
                    model=worker.model,
                    effort=receipt.get("effort") or worker.selected_effort,
                    codex_profile=worker.codex_profile,
                    role=role,
                    status=receipt.get("status", "done"),
                    duration_sec=receipt.get("duration_sec", time.monotonic() - started),
                    usage=receipt.get("usage"),
                    session_id=receipt.get("session_id"),
                    task_summary=task_summary,
                )
            return receipt
        except Exception as exc:
            sid = exc.session_id if isinstance(exc, WorkerFailure) else session_id
            for target_ledger in ledgers:
                target_ledger.record(
                    provider=worker.provider,
                    transport=used_transport,
                    model=worker.model,
                    effort=worker.selected_effort,
                    codex_profile=worker.codex_profile,
                    role=role,
                    status="blocked",
                    duration_sec=time.monotonic() - started,
                    usage=None,
                    session_id=sid,
                    task_summary=task_summary or str(exc)[:120],
                )
            raise

    async def run_by_role(
        self,
        role: str,
        material: str,
        *,
        root: Path | None = None,
        exclude_vendors: list[str] | set[str] | tuple[str, ...] | None = None,
        panel_size: int | None = None,
        persist: bool = False,
        session_id: str | None = None,
        transport: str = "auto",
        timeout_sec: int = DEFAULT_TIMEOUT,
        stall_timeout_sec: float | None = 120.0,
        task_summary: str = "",
        on_progress: Callable[[str, str], Any] | None = None,
        deadline: float | None = None,
        extra_ledger: CallLedger | None = None,
    ) -> dict[str, Any]:
        """Dispatch a context-only consultation by SDLC role with automatic 429 cooldown failover or parallel panel."""
        effective_panel = self.router.panel_size_for(role) if panel_size is None else panel_size
        if isinstance(effective_panel, bool) or not isinstance(effective_panel, int) or effective_panel < 1:
            raise ValueError("panel_size must be a positive integer")
        candidates = self.router.resolve_chain(role, exclude_vendors=exclude_vendors)
        selected = self.router.select_panel(candidates, effective_panel) if effective_panel > 1 else candidates[:1]
        if effective_panel > 1 and len(selected) > 1:
            return await self._run_panel_role(
                role,
                material,
                candidates=candidates,
                selected=selected,
                root=root,
                persist=persist,
                session_id=session_id,
                transport=transport,
                timeout_sec=timeout_sec,
                stall_timeout_sec=stall_timeout_sec,
                task_summary=task_summary,
                on_progress=on_progress,
                deadline=deadline,
                extra_ledger=extra_ledger,
            )

        attempts: list[dict[str, Any]] = []
        last_exc: Exception | None = None
        with tempfile.TemporaryDirectory(prefix=f"agent-role-{role}-", ignore_cleanup_errors=True) as temp_dir:
            work_root = Path(root) if root is not None else Path(temp_dir)
            for cand in candidates:
                rem = remaining(deadline, timeout_sec) if deadline is not None else timeout_sec
                worker = Worker(
                    cand.provider,
                    cand.model,
                    work_root,
                    timeout=max(15, int(rem)),
                    effort=cand.effort,
                    write=False,
                    context_only=True,
                    codex_profile=cand.codex_profile,
                )
                try:
                    receipt = await self.run(
                        worker,
                        material,
                        persist=persist,
                        session_id=session_id,
                        transport=transport,
                        role=f"role:{role}",
                        task_summary=task_summary or f"routed {role}",
                        on_progress=on_progress,
                        deadline=deadline,
                        stall_timeout_sec=stall_timeout_sec,
                        extra_ledger=extra_ledger,
                    )
                    self.router.cooldowns.record_success(cand)
                    attempts.append({"provider": cand.provider, "model": cand.model, "status": "done"})
                    receipt.setdefault("worker", cand.provider)
                    receipt["routed_role"] = role
                    receipt["attempts"] = attempts
                    return receipt
                except Exception as exc:
                    last_exc = exc
                    attempts.append({
                        "provider": cand.provider,
                        "model": cand.model,
                        "status": "blocked",
                        "error": str(exc)[:300],
                    })
                    if is_retryable_upstream_error(exc):
                        self.router.cooldowns.record_failure(cand, str(exc))
                        continue
                    raise
        raise WorkerFailure(f"all route candidates for role {role!r} failed: {last_exc}") from last_exc

    async def _run_panel_role(
        self,
        role: str,
        material: str,
        *,
        candidates: list[RouteCandidate],
        selected: list[RouteCandidate],
        root: Path | None,
        persist: bool,
        session_id: str | None,
        transport: str,
        timeout_sec: int,
        stall_timeout_sec: float | None,
        task_summary: str,
        on_progress: Callable[[str, str], Any] | None,
        deadline: float | None,
        extra_ledger: CallLedger | None,
    ) -> dict[str, Any]:
        """Run distinct-vendor panel members in parallel with per-slot cooldown failover."""
        panel_started = time.monotonic()
        remaining_backups = [c for c in candidates if c not in selected]
        claimed_vendors = {model_vendor(c.provider, c.model) for c in selected}

        def _pop_backup() -> RouteCandidate | None:
            for idx, cand in enumerate(remaining_backups):
                v = model_vendor(cand.provider, cand.model)
                if v == "unknown" or v not in claimed_vendors:
                    remaining_backups.pop(idx)
                    if v != "unknown":
                        claimed_vendors.add(v)
                    return cand
            if remaining_backups:
                return remaining_backups.pop(0)
            return None

        async def _run_slot(initial_cand: RouteCandidate):
            slot_attempts: list[dict[str, Any]] = []
            cand: RouteCandidate | None = initial_cand
            last_slot_exc: Exception | None = None
            while cand is not None:
                rem = remaining(deadline, timeout_sec) if deadline is not None else timeout_sec
                with tempfile.TemporaryDirectory(prefix=f"agent-role-{role}-", ignore_cleanup_errors=True) as temp_dir:
                    work_root = Path(root) if root is not None else Path(temp_dir)
                    worker = Worker(
                        cand.provider,
                        cand.model,
                        work_root,
                        timeout=max(15, int(rem)),
                        effort=cand.effort,
                        write=False,
                        context_only=True,
                        codex_profile=cand.codex_profile,
                    )
                    try:
                        receipt = await self.run(
                            worker,
                            material,
                            persist=persist,
                            session_id=session_id,
                            transport=transport,
                            role=f"role:{role}",
                            task_summary=task_summary or f"routed {role} panel",
                            on_progress=on_progress,
                            deadline=deadline,
                            stall_timeout_sec=stall_timeout_sec,
                            extra_ledger=extra_ledger,
                        )
                        self.router.cooldowns.record_success(cand)
                        slot_attempts.append({"provider": cand.provider, "model": cand.model, "status": "done"})
                        receipt.setdefault("worker", cand.provider)
                        receipt["routed_role"] = role
                        return receipt, None, slot_attempts
                    except Exception as exc:
                        last_slot_exc = exc
                        slot_attempts.append({
                            "provider": cand.provider,
                            "model": cand.model,
                            "status": "blocked",
                            "error": str(exc)[:300],
                        })
                        if is_retryable_upstream_error(exc):
                            self.router.cooldowns.record_failure(cand, str(exc))
                            cand = _pop_backup()
                            continue
                        return None, {
                            "provider": cand.provider,
                            "model": cand.model,
                            "error": str(exc)[:300],
                            "exc": exc,
                        }, slot_attempts
            return None, {
                "provider": initial_cand.provider,
                "model": initial_cand.model,
                "error": str(last_slot_exc or "exhausted backups")[:300],
                "exc": last_slot_exc,
            }, slot_attempts

        slot_results = await asyncio.gather(*(_run_slot(c) for c in selected))
        succeeded: list[dict[str, Any]] = []
        panel_errors: list[dict[str, Any]] = []
        all_attempts: list[dict[str, Any]] = []
        last_exc: Exception | None = None
        for receipt, err, slot_attempts in slot_results:
            all_attempts.extend(slot_attempts)
            if receipt is not None:
                succeeded.append(receipt)
            elif err is not None:
                if err.get("exc") is not None:
                    last_exc = err["exc"]
                panel_errors.append({k: v for k, v in err.items() if k != "exc"})

        if not succeeded:
            raise WorkerFailure(f"all panel candidates for role {role!r} failed: {last_exc}") from last_exc
        if len(succeeded) == 1 and not panel_errors:
            succeeded[0]["attempts"] = all_attempts
            return succeeded[0]

        reject_count = sum(1 for r in succeeded if _review_requests_changes(r.get("result", "")))
        approve_count = len(succeeded) - reject_count
        if reject_count > 0:
            verdict_line = "VERDICT: REJECT"
            summary_line = f"Panel summary: {approve_count}/{len(selected)} approved, {reject_count} requested changes."
        else:
            verdict_line = "VERDICT: APPROVE"
            summary_line = f"Panel summary: {approve_count}/{len(selected)} reviewers approved."

        panel_vendors = [model_vendor(r.get("worker", "unknown"), r.get("model", "")) for r in succeeded]
        sections = [verdict_line, summary_line]
        for idx, r in enumerate(succeeded, 1):
            v = model_vendor(r.get("worker", "unknown"), r.get("model", ""))
            sections.append(
                f"\n### Reviewer {idx}: {r.get('model')} ({v}, effort: {r.get('effort') or 'default'})\n"
                f"{r.get('result', '').strip()}"
            )
        if panel_errors:
            err_lines = "\n".join(f"- {e['provider']}/{e['model']}: {e['error']}" for e in panel_errors)
            sections.append(f"\n### Unavailable Reviewers\n{err_lines}")

        return {
            "status": "done",
            "worker": "panel",
            "model": " + ".join(str(r.get("model", "")) for r in succeeded),
            "result": "\n".join(sections),
            "effort": "panel",
            "routed_role": role,
            "panel_size": len(succeeded),
            "panel_vendors": panel_vendors,
            "panel": succeeded,
            "panel_errors": panel_errors,
            "attempts": all_attempts,
            "duration_sec": round(time.monotonic() - panel_started, 2),
        }

    async def fork_and_run_parallel(
        self,
        *,
        provider: str,
        model: str,
        base_session_id: str,
        prompts: list[str],
        root: Path,
        write: bool = False,
        context_only: bool = True,
        effort: str | None = None,
        codex_profile: str | None = None,
        timeout_sec: int = DEFAULT_TIMEOUT,
        stall_timeout_sec: float | None = 120.0,
        on_progress: Callable[[str, str], Any] | None = None,
    ) -> dict[str, Any]:
        """Fork one warm session into N parallel branches sharing prefix context."""
        if not prompts:
            raise ValueError("prompts must be a non-empty list")
        resolved_root = Path(root).resolve(strict=True)
        worker = Worker(
            provider,
            model,
            resolved_root,
            timeout=timeout_sec,
            effort=effort,
            write=write,
            context_only=context_only,
            codex_profile=codex_profile,
        )
        pool = self.acp_pool if provider == "agy" else self.codex_pool
        forked_ids = await asyncio.gather(
            *(pool.fork_session(worker, base_session_id) for _ in prompts)
        )
        branches = await asyncio.gather(
            *(
                self.run(
                    worker,
                    prompt,
                    persist=True,
                    session_id=fid,
                    transport="pool",
                    role="fork_branch",
                    task_summary=f"forked branch #{idx + 1}",
                    on_progress=on_progress,
                    stall_timeout_sec=stall_timeout_sec,
                )
                for idx, (fid, prompt) in enumerate(zip(forked_ids, prompts))
            )
        )
        return {
            "status": "done",
            "provider": provider,
            "model": model,
            "base_session_id": base_session_id,
            "branches": branches,
        }

    async def _run_workspace_once(
        self,
        *,
        provider: str,
        model: str,
        task: str,
        root: Path,
        write: bool = False,
        effort: str | None = None,
        codex_profile: str | None = None,
        windows_sandbox: str | None = None,
        auto_worktree: bool = False,
        verify_cmd: list[str] | str | None = None,
        verify_trusted: list[str] | None = None,
        verify_readonly_links: list[str] | None = None,
        verify_repair_exit: int = 1,
        max_repairs: int = 1,
        verify_repair_feedback: bool = True,
        persist_session: bool = False,
        resume: str | None = None,
        timeout_sec: int = DEFAULT_TIMEOUT,
        total_timeout_sec: int = 720,
        transport: str = "auto",
        stall_timeout_sec: float | None = 120.0,
        role: str = "implement",
        task_summary: str = "",
        on_progress: Callable[[str, str], Any] | None = None,
        deadline: float | None = None,
        extra_ledger: CallLedger | None = None,
        created_wt_out: list[ManagedWorktree] | None = None,
    ) -> dict[str, Any]:
        started = time.monotonic()
        if total_timeout_sec < 15:
            raise ValueError("total_timeout_sec must be at least 15 seconds")
        effective_deadline = deadline if deadline is not None else (started + total_timeout_sec)
        resolved_root = Path(root).resolve(strict=True)
        if not resolved_root.is_dir():
            raise ValueError("root must be a directory")
        if (auto_worktree or verify_cmd is not None) and not write:
            raise ValueError("auto_worktree and verify_cmd require write=True")
        if resume and auto_worktree:
            raise ValueError("resume a managed worktree using its existing path as root")
        if verify_cmd is not None:
            raw_cmd = verify_cmd if isinstance(verify_cmd, str) else json.dumps(verify_cmd)
            command = parse_verify_command(raw_cmd)
        else:
            command = None
        trusted = list(verify_trusted or [])
        if bool(command) != bool(trusted):
            raise ValueError("verify_cmd requires verify_trusted paths, and vice versa")
        protected = list(dict.fromkeys(Path(p).as_posix() for p in trusted))
        readonly_links = list(dict.fromkeys(verify_readonly_links or []))
        gate_options = (
            {
                "command": command,
                "protected": protected,
                "repair_exit": verify_repair_exit,
                **({"links": readonly_links} if readonly_links else {}),
            }
            if command
            else None
        )
        session_id = canonical_session(resume)
        if resume and session_id is None:
            raise ValueError("resume requires a retained session UUID")
        persist = bool(persist_session or session_id or command)

        worker = Worker(
            provider,
            model,
            resolved_root,
            timeout=timeout_sec,
            effort=effort,
            write=write,
            context_only=False,
            windows_sandbox=windows_sandbox,
            codex_profile=codex_profile,
        )
        receipt: dict[str, Any] = {
            "total_timeout_sec": total_timeout_sec,
            "worker": worker.provider,
            "model": worker.model,
            "effort": worker.selected_effort,
            "codex_profile": worker.codex_profile,
        }
        if session_id and not session_dir().is_dir():
            raise ValueError("resume requires a session retained by this dispatcher")

        with lock_session(session_id) if session_id else nullcontext():
            managed, recorded_gate = load_session(worker, session_id, gate_options) if session_id else (None, None)
            material = _read_task_material(task, resolved_root, managed)
            retained_id = None
            try:
                if auto_worktree:
                    wt_task = asyncio.create_task(asyncio.to_thread(ManagedWorktree.create, resolved_root, effective_deadline))
                    try:
                        managed = await wt_task
                    except BaseException:
                        with suppress(Exception):
                            managed = await asyncio.shield(wt_task)
                        raise
                    if created_wt_out is not None and managed is not None:
                        created_wt_out.append(managed)
                    worker = replace(worker, root=managed.path)
                if managed:
                    receipt.update(worktree=str(managed.path), base_commit=managed.base)

                record = binding(worker, managed)
                base = None
                if command:
                    top_bytes = await asyncio.to_thread(
                        git, worker.root, "rev-parse", "--show-toplevel", deadline=effective_deadline
                    )
                    top = Path(top_bytes.decode("utf-8").strip()).resolve()
                    if Path(command[0]).is_relative_to(resolved_root) or Path(command[0]).is_relative_to(worker.root):
                        raise ValueError("use an installed verification executable with repository-relative test arguments")
                    if top != worker.root:
                        raise ValueError("verified writes require the Git worktree root")
                    if recorded_gate:
                        base = recorded_gate["base"]
                    elif managed:
                        base = managed.base
                    else:
                        head_bytes = await asyncio.to_thread(
                            git, worker.root, "rev-parse", "--verify", "HEAD", deadline=effective_deadline
                        )
                        base = head_bytes.decode("ascii").strip()
                    await asyncio.to_thread(trusted_paths, worker.root, base, protected, effective_deadline)
                    record["gate"] = {"base": base, "options": gate_options}

                result = await self.run(
                    worker,
                    material,
                    persist=persist,
                    session_id=session_id,
                    transport=transport,
                    role=role,
                    task_summary=task_summary,
                    on_progress=on_progress,
                    deadline=effective_deadline,
                    stall_timeout_sec=stall_timeout_sec,
                    extra_ledger=extra_ledger,
                )
                receipt.update(result)
                if persist:
                    session_id = result["session_id"]
                    if not session_id:
                        raise RuntimeError("worker returned no session ID to retain")
                    retained_id = session_id

                tree = None
                if command:
                    assert base is not None
                    readonly_links = list(dict.fromkeys(verify_readonly_links or []))
                    tree = await asyncio.to_thread(candidate_tree, worker.root, base, protected, effective_deadline)
                    verification = await asyncio.to_thread(
                        verify,
                        worker,
                        command,
                        tree,
                        effective_deadline,
                        source_root=resolved_root,
                        readonly_links=readonly_links,
                        protected=protected,
                    )
                    receipt["verification"] = [verification]
                    repairs_done = 0
                    prev_fp = (
                        error_fingerprint(tree, verification)
                        if (verification["exit_code"] or verification["timed_out"])
                        else None
                    )
                    while verification["exit_code"] or verification["timed_out"]:
                        if verification["timed_out"]:
                            raise RuntimeError("verification timed out")
                        if verification["exit_code"] != verify_repair_exit:
                            raise RuntimeError("verification did not return the configured assertion-failure exit code")
                        if repairs_done >= max(0, int(max_repairs)):
                            raise RuntimeError(f"verification failed after {repairs_done} repair(s)")
                        repairs_done += 1
                        repair_prompt = prepare_repair_prompt(
                            verification,
                            protected,
                            include_feedback=verify_repair_feedback,
                            extra_roots=(worker.root,),
                        )
                        result = await self.run(
                            worker,
                            repair_prompt,
                            persist=True,
                            session_id=session_id,
                            transport=transport,
                            role="repair",
                            task_summary=f"verification repair #{repairs_done}",
                            on_progress=on_progress,
                            deadline=effective_deadline,
                            stall_timeout_sec=stall_timeout_sec,
                            extra_ledger=extra_ledger,
                        )
                        if "initial_usage" not in receipt:
                            receipt["initial_usage"] = receipt.get("usage")
                            receipt["initial_duration_sec"] = receipt.get("duration_sec")
                        receipt.update(result)
                        tree = await asyncio.to_thread(candidate_tree, worker.root, base, protected, effective_deadline)
                        verification = await asyncio.to_thread(
                            verify,
                            worker,
                            command,
                            tree,
                            effective_deadline,
                            source_root=resolved_root,
                            readonly_links=readonly_links,
                            protected=protected,
                        )
                        receipt["verification"].append(verification)
                        if verification["exit_code"] or verification["timed_out"]:
                            curr_fp = error_fingerprint(tree, verification)
                            if curr_fp == prev_fp:
                                raise RuntimeError("verification repair stalled: identical diff and error fingerprint")
                            prev_fp = curr_fp

                if managed:
                    patch_path = await asyncio.to_thread(managed.collect_patch, tree, effective_deadline)
                    receipt["patch"] = str(patch_path)
                    receipt["diff_stat"] = await asyncio.to_thread(diff_stat, managed.path, managed.base, effective_deadline)
            except WorkerFailure as exc:
                if persist and exc.session_id and (session_id is None or session_id == exc.session_id):
                    retained_id = exc.session_id
                raise
            finally:
                if managed and not persist:
                    try:
                        if await asyncio.shield(asyncio.to_thread(managed.remove_if_clean, None)):
                            receipt.pop("worktree", None)
                    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                        receipt["cleanup_warning"] = str(exc)
                if retained_id:
                    save_session(retained_id, record)
                    receipt["resumable"] = True

        receipt["elapsed_sec"] = round(time.monotonic() - started, 2)
        return receipt

    async def run_workspace(
        self,
        *,
        provider: str | None = None,
        model: str | None = None,
        routing_role: str | None = None,
        exclude_vendors: list[str] | set[str] | tuple[str, ...] | None = None,
        task: str,
        root: Path,
        write: bool = False,
        effort: str | None = None,
        codex_profile: str | None = None,
        windows_sandbox: str | None = None,
        auto_worktree: bool = False,
        verify_cmd: list[str] | str | None = None,
        verify_trusted: list[str] | None = None,
        verify_readonly_links: list[str] | None = None,
        verify_repair_exit: int = 1,
        max_repairs: int = 1,
        verify_repair_feedback: bool = True,
        persist_session: bool = False,
        resume: str | None = None,
        timeout_sec: int = DEFAULT_TIMEOUT,
        total_timeout_sec: int = 720,
        transport: str = "auto",
        stall_timeout_sec: float | None = 120.0,
        role: str = "implement",
        task_summary: str = "",
        on_progress: Callable[[str, str], Any] | None = None,
        deadline: float | None = None,
        extra_ledger: CallLedger | None = None,
    ) -> dict[str, Any]:
        if (provider is None) != (model is None):
            raise ValueError("provider and model must both be supplied together, or omit both and pass routing_role")
        if provider is None and not routing_role:
            raise ValueError("either (provider, model) or routing_role is required")
        if provider is not None and model is not None:
            return await self._run_workspace_once(
                provider=provider,
                model=model,
                task=task,
                root=root,
                write=write,
                effort=effort,
                codex_profile=codex_profile,
                windows_sandbox=windows_sandbox,
                auto_worktree=auto_worktree,
                verify_cmd=verify_cmd,
                verify_trusted=verify_trusted,
                verify_readonly_links=verify_readonly_links,
                verify_repair_exit=verify_repair_exit,
                max_repairs=max_repairs,
                verify_repair_feedback=verify_repair_feedback,
                persist_session=persist_session,
                resume=resume,
                timeout_sec=timeout_sec,
                total_timeout_sec=total_timeout_sec,
                transport=transport,
                stall_timeout_sec=stall_timeout_sec,
                role=role,
                task_summary=task_summary,
                on_progress=on_progress,
                deadline=deadline,
                extra_ledger=extra_ledger,
            )

        assert routing_role is not None
        if resume:
            raise ValueError("resume requires explicit provider and model")
        resolved_root = Path(root).resolve(strict=True)
        effective_deadline = deadline if deadline is not None else (time.monotonic() + total_timeout_sec)
        candidates = self.router.resolve_chain(routing_role, exclude_vendors=exclude_vendors)
        attempts: list[dict[str, Any]] = []
        last_exc: Exception | None = None

        for cand in candidates:
            rem = remaining(effective_deadline, timeout_sec)
            created_wts: list[ManagedWorktree] = []
            try:
                receipt = await self._run_workspace_once(
                    provider=cand.provider,
                    model=cand.model,
                    task=task,
                    root=resolved_root,
                    write=write,
                    effort=effort or cand.effort,
                    codex_profile=codex_profile or cand.codex_profile,
                    windows_sandbox=windows_sandbox,
                    auto_worktree=auto_worktree,
                    verify_cmd=verify_cmd,
                    verify_trusted=verify_trusted,
                    verify_readonly_links=verify_readonly_links,
                    verify_repair_exit=verify_repair_exit,
                    max_repairs=max_repairs,
                    verify_repair_feedback=verify_repair_feedback,
                    persist_session=persist_session,
                    resume=None,
                    timeout_sec=max(15, int(rem)),
                    total_timeout_sec=total_timeout_sec,
                    transport=transport,
                    stall_timeout_sec=stall_timeout_sec,
                    role=role,
                    task_summary=task_summary or f"routed {routing_role}",
                    on_progress=on_progress,
                    deadline=effective_deadline,
                    extra_ledger=extra_ledger,
                    created_wt_out=created_wts,
                )
                self.router.cooldowns.record_success(cand)
                attempts.append({"provider": cand.provider, "model": cand.model, "status": "done"})
                receipt.setdefault("worker", cand.provider)
                receipt["routed_role"] = routing_role
                receipt["attempts"] = attempts
                return receipt
            except Exception as exc:
                last_exc = exc
                attempts.append({
                    "provider": cand.provider,
                    "model": cand.model,
                    "status": "blocked",
                    "error": str(exc)[:300],
                })
                if not is_retryable_upstream_error(exc):
                    raise
                self.router.cooldowns.record_failure(cand, str(exc))
                if auto_worktree:
                    for wt in created_wts:
                        if wt.path.exists():
                            try:
                                await asyncio.to_thread(remove_worktree, resolved_root, wt.path, True)
                            except Exception as clean_exc:
                                raise RuntimeError(
                                    f"failed to clean failed worktree {wt.path} before failover: {clean_exc}"
                                ) from exc
                    continue
                if write:
                    raise
        raise WorkerFailure(f"all route candidates for workspace role {routing_role!r} failed: {last_exc}") from last_exc

    async def run_verified_pipeline(
        self,
        *,
        coder_provider: str | None = None,
        coder_model: str | None = None,
        reviewer_provider: str | None = None,
        reviewer_model: str | None = None,
        coder_role: str | None = None,
        reviewer_role: str | None = None,
        reviewer_count: int | None = None,
        task: str,
        root: Path,
        coder_effort: str | None = None,
        reviewer_effort: str | None = None,
        coder_profile: str | None = None,
        reviewer_profile: str | None = None,
        verify_cmd: list[str] | str | None = None,
        verify_trusted: list[str] | None = None,
        verify_readonly_links: list[str] | None = None,
        verify_repair_exit: int = 1,
        max_repairs: int = 2,
        allow_same_vendor: bool = False,
        auto_fix_on_review: bool = False,
        timeout_sec: int = DEFAULT_TIMEOUT,
        total_timeout_sec: int = 900,
        transport: str = "auto",
        stall_timeout_sec: float | None = 120.0,
        on_progress: Callable[[str, str], Any] | None = None,
        extra_ledger: CallLedger | None = None,
    ) -> dict[str, Any]:
        started = time.monotonic()
        if total_timeout_sec < 15:
            raise ValueError("total_timeout_sec must be at least 15 seconds")
        if (coder_provider is None) != (coder_model is None):
            raise ValueError("coder_provider and coder_model must both be supplied, or omit both and pass coder_role")
        if coder_provider is None and not coder_role:
            raise ValueError("either (coder_provider, coder_model) or coder_role is required")
        if (reviewer_provider is None) != (reviewer_model is None):
            raise ValueError("reviewer_provider and reviewer_model must both be supplied, or omit both for role routing")

        pipeline_deadline = started + total_timeout_sec
        pipeline_ledger = extra_ledger or CallLedger()

        if coder_provider is not None and reviewer_provider is not None:
            cv = model_vendor(coder_provider, coder_model or "")
            rv = model_vendor(reviewer_provider, reviewer_model or "")
            if not allow_same_vendor and cv != "unknown" and cv == rv:
                raise ValueError(
                    f"cross-vendor review required: coder ({coder_model}) and reviewer ({reviewer_model}) "
                    f"both belong to vendor {cv!r}"
                )

        coder_receipt = await self.run_workspace(
            provider=coder_provider,
            model=coder_model,
            routing_role=coder_role if coder_provider is None else None,
            task=task,
            root=root,
            write=True,
            effort=coder_effort,
            codex_profile=coder_profile,
            auto_worktree=True,
            verify_cmd=verify_cmd,
            verify_trusted=verify_trusted,
            verify_readonly_links=verify_readonly_links,
            verify_repair_exit=verify_repair_exit,
            max_repairs=max_repairs,
            verify_repair_feedback=True,
            persist_session=True,
            timeout_sec=timeout_sec,
            total_timeout_sec=total_timeout_sec,
            transport=transport,
            stall_timeout_sec=stall_timeout_sec,
            role="implement",
            task_summary="pipeline implementation",
            on_progress=on_progress,
            deadline=pipeline_deadline,
            extra_ledger=pipeline_ledger,
        )

        actual_coder_provider = coder_receipt["worker"]
        actual_coder_model = coder_receipt["model"]
        actual_coder_effort = coder_receipt.get("effort")
        actual_coder_profile = coder_receipt.get("codex_profile")
        coder_vendor = model_vendor(actual_coder_provider, actual_coder_model)

        patch_path = Path(coder_receipt["patch"])
        patch_text = patch_path.read_text(encoding="utf-8", errors="replace")
        truncated_note = ""
        if len(patch_text) > MAX_PATCH_REVIEW_CHARS:
            patch_text = patch_text[:MAX_PATCH_REVIEW_CHARS]
            truncated_note = f"\n\n[Truncated patch at {MAX_PATCH_REVIEW_CHARS} chars]"

        review_budget = remaining(pipeline_deadline, timeout_sec)
        review_material = (
            f"{WORKER}\n"
            "You are the independent cross-vendor code reviewer. Inspect ONLY the supplied task, verification summary, "
            "diff stat, and patch. Identify correctness, security, concurrency, or edge-case defects.\n"
            "Start your result with `VERDICT: APPROVE` or `VERDICT: REJECT` on the first line, followed by concise findings.\n\n"
            f"## Original Task\n{task.strip()[:8000]}\n\n"
            f"## Diff Stat\n```\n{coder_receipt.get('diff_stat', '(empty)')}\n```\n\n"
            f"## Verification Evidence\n```json\n{json.dumps(coder_receipt.get('verification', []), ensure_ascii=False)}\n```\n\n"
            f"## Patch\n```diff\n{patch_text}\n```{truncated_note}"
        )

        if reviewer_provider is not None and reviewer_model is not None:
            reviewer_vendor = model_vendor(reviewer_provider, reviewer_model)
            if not allow_same_vendor and coder_vendor != "unknown" and coder_vendor == reviewer_vendor:
                raise ValueError(
                    f"cross-vendor review required: coder ({actual_coder_model}) and reviewer ({reviewer_model}) "
                    f"both belong to vendor {coder_vendor!r}"
                )
            with tempfile.TemporaryDirectory(prefix="agent-review-", ignore_cleanup_errors=True) as temp_dir:
                reviewer = Worker(
                    reviewer_provider,
                    reviewer_model,
                    Path(temp_dir),
                    timeout=max(15, int(review_budget)),
                    effort=reviewer_effort,
                    write=False,
                    context_only=True,
                    codex_profile=reviewer_profile,
                )
                review_receipt = await self.run(
                    reviewer,
                    review_material,
                    persist=False,
                    transport=transport,
                    role="review",
                    task_summary=f"cross-vendor review ({reviewer_vendor} reviewing {coder_vendor})",
                    on_progress=on_progress,
                    deadline=pipeline_deadline,
                    stall_timeout_sec=stall_timeout_sec,
                    extra_ledger=pipeline_ledger,
                )
        else:
            resolved_rev_role = reviewer_role or "code_review"
            excluded = None if (allow_same_vendor or coder_vendor == "unknown") else {coder_vendor}
            review_receipt = await self.run_by_role(
                resolved_rev_role,
                review_material,
                exclude_vendors=excluded,
                panel_size=reviewer_count,
                persist=False,
                transport=transport,
                timeout_sec=max(15, int(review_budget)),
                stall_timeout_sec=stall_timeout_sec,
                task_summary=f"routed cross-vendor review ({resolved_rev_role} reviewing {coder_vendor})",
                on_progress=on_progress,
                deadline=pipeline_deadline,
                extra_ledger=pipeline_ledger,
            )
            panel_vendors = review_receipt.get("panel_vendors")
            if isinstance(panel_vendors, list) and panel_vendors:
                reviewer_vendor = ",".join(str(v) for v in panel_vendors)
            else:
                reviewer_vendor = model_vendor(
                    review_receipt.get("worker", "unknown"),
                    review_receipt.get("model", ""),
                )

        repaired_after_review = None
        if auto_fix_on_review and _review_requests_changes(review_receipt.get("result", "")):
            repair_budget = remaining(pipeline_deadline, timeout_sec)
            repaired_after_review = await self.run_workspace(
                provider=actual_coder_provider,
                model=actual_coder_model,
                task=(
                    f"{WORKER}\nAddress the blocking findings from the independent code review below and keep all "
                    f"trusted tests passing:\n\n{review_receipt['result'][:8000]}"
                ),
                root=Path(coder_receipt["worktree"]),
                write=True,
                effort=actual_coder_effort,
                codex_profile=actual_coder_profile,
                auto_worktree=False,
                verify_cmd=verify_cmd,
                verify_trusted=verify_trusted,
                verify_readonly_links=verify_readonly_links,
                verify_repair_exit=verify_repair_exit,
                max_repairs=max_repairs,
                verify_repair_feedback=True,
                persist_session=True,
                resume=coder_receipt["session_id"],
                timeout_sec=max(15, int(repair_budget)),
                total_timeout_sec=total_timeout_sec,
                transport=transport,
                stall_timeout_sec=stall_timeout_sec,
                role="repair",
                task_summary="post-review repair",
                on_progress=on_progress,
                deadline=pipeline_deadline,
                extra_ledger=pipeline_ledger,
            )

        final_coder = repaired_after_review or coder_receipt
        return {
            "status": "done",
            "coder_vendor": coder_vendor,
            "reviewer_vendor": reviewer_vendor,
            "worktree": final_coder.get("worktree"),
            "base_commit": final_coder.get("base_commit"),
            "patch": final_coder.get("patch"),
            "diff_stat": final_coder.get("diff_stat"),
            "verification": final_coder.get("verification"),
            "coder": coder_receipt,
            "review": review_receipt,
            "post_review_repair": repaired_after_review,
            "elapsed_sec": round(time.monotonic() - started, 2),
            "division_markdown": pipeline_ledger.format_division_markdown(),
        }

    async def merge_and_verify(
        self,
        *,
        source_repo: Path,
        patch_paths: list[str | Path],
        verify_cmd: list[str] | str | None = None,
        verify_trusted: list[str] | None = None,
        verify_readonly_links: list[str] | None = None,
        resolve_conflicts: bool = False,
        resolver_role: str = "architecture",
        resolver_provider: str | None = None,
        resolver_model: str | None = None,
        resolver_effort: str | None = None,
        resolver_profile: str | None = None,
        timeout_sec: int = DEFAULT_TIMEOUT,
        total_timeout_sec: int = 720,
        transport: str = "auto",
        stall_timeout_sec: float | None = 120.0,
        on_progress: Callable[[str, str], Any] | None = None,
    ) -> dict[str, Any]:
        """Merge multiple patches in an isolated worktree, optionally resolve conflicts, and verify."""
        started = time.monotonic()
        if total_timeout_sec < 15:
            raise ValueError("total_timeout_sec must be at least 15 seconds")
        if (resolver_provider is None) != (resolver_model is None):
            raise ValueError("resolver_provider and resolver_model must both be supplied or both omitted")
        deadline = time.monotonic() + total_timeout_sec
        resolved_root = Path(source_repo).resolve(strict=True)
        command = (
            parse_verify_command(verify_cmd if isinstance(verify_cmd, str) else json.dumps(verify_cmd))
            if verify_cmd is not None
            else None
        )
        trusted = list(verify_trusted or [])
        if bool(command) != bool(trusted):
            raise ValueError("verify_cmd requires verify_trusted paths, and vice versa")
        protected = list(dict.fromkeys(Path(p).as_posix() for p in trusted))
        readonly_links = list(dict.fromkeys(verify_readonly_links or []))

        merge_task = asyncio.create_task(
            asyncio.to_thread(
                merge_patches_to_worktree,
                resolved_root,
                patch_paths,
                keep_on_conflict=resolve_conflicts,
                deadline=deadline,
            )
        )
        try:
            merge_res = await merge_task
        except BaseException:
            with suppress(Exception):
                aborted_merge = await asyncio.shield(merge_task)
                aborted_wt = aborted_merge.get("worktree") if isinstance(aborted_merge, dict) else None
                if aborted_wt:
                    await asyncio.shield(asyncio.to_thread(remove_worktree, resolved_root, aborted_wt, True))
            raise

        if not merge_res["ok"] and not resolve_conflicts:
            return {
                "status": "conflict",
                "ok": False,
                "failed_patch": merge_res.get("failed_patch"),
                "conflict_files": merge_res.get("conflict_files", []),
                "merge_results": merge_res.get("results", []),
                "elapsed_sec": round(time.monotonic() - started, 2),
            }

        wt_path = Path(merge_res["worktree"])
        base_commit = merge_res["base_commit"]
        keep_worktree_for_caller = False
        try:
            conflict_resolution = None
            if not merge_res["ok"] and resolve_conflicts:
                patch_snippets = []
                for p_str in merge_res.get("remaining_patches", []):
                    p_text = Path(p_str).read_text(encoding="utf-8", errors="replace")[:20000]
                    patch_snippets.append(f"### Remaining patch: {Path(p_str).name}\n```diff\n{p_text}\n```")
                protected_note = (
                    f"Do NOT modify trusted verification paths: {', '.join(protected)}." if protected else ""
                )
                conflict_task = (
                    f"{WORKER}\nA multi-patch merge hit a conflict in this worktree.\n"
                    f"Failed patch: {merge_res.get('failed_patch')}\n"
                    f"Unmerged conflict files: {', '.join(merge_res.get('conflict_files', []))}\n"
                    f"{protected_note}\n"
                    "Inspect the repository files and remaining patches below, resolve all conflict markers cleanly, "
                    "integrate the remaining patch changes, and stage/clear any unmerged index state (`git status` clean of UU).\n\n"
                    + "\n\n".join(patch_snippets)
                )
                conflict_resolution = await self.run_workspace(
                    provider=resolver_provider,
                    model=resolver_model,
                    routing_role=resolver_role if resolver_provider is None else None,
                    task=conflict_task,
                    root=wt_path,
                    write=True,
                    effort=resolver_effort,
                    codex_profile=resolver_profile,
                    auto_worktree=False,
                    persist_session=False,
                    timeout_sec=timeout_sec,
                    total_timeout_sec=max(15, int(remaining(deadline, total_timeout_sec))),
                    transport=transport,
                    stall_timeout_sec=stall_timeout_sec,
                    role="merge_resolve",
                    task_summary="multi-patch conflict resolution",
                    on_progress=on_progress,
                    deadline=deadline,
                )
                unmerged = await asyncio.to_thread(
                    git, wt_path, "diff", "--name-only", "--diff-filter=U", deadline=deadline
                )
                if unmerged.strip():
                    raise RuntimeError(
                        f"unresolved merge conflict files remain: {unmerged.decode('utf-8', errors='replace').strip()}"
                    )

            verification = None
            tree = None
            if command:
                await asyncio.to_thread(trusted_paths, wt_path, base_commit, protected, deadline)
                tree = await asyncio.to_thread(candidate_tree, wt_path, base_commit, protected, deadline)
                dummy_worker = Worker("codex", "verifier", wt_path, timeout=timeout_sec, write=True)
                verification = await asyncio.to_thread(
                    verify,
                    dummy_worker,
                    command,
                    tree,
                    deadline,
                    source_root=resolved_root,
                    readonly_links=readonly_links,
                    protected=protected,
                )
                if verification["exit_code"] or verification["timed_out"]:
                    return {
                        "status": "failed",
                        "ok": False,
                        "worktree": None,
                        "base_commit": base_commit,
                        "merge_results": merge_res.get("results", []),
                        "conflict_resolution": conflict_resolution,
                        "verification": verification,
                        "elapsed_sec": round(time.monotonic() - started, 2),
                    }

            managed = ManagedWorktree(resolved_root, wt_path, base_commit)
            combined_patch = merge_res.get("combined_patch")
            if conflict_resolution is not None or tree is not None:
                combined_patch = str(await asyncio.to_thread(managed.collect_patch, tree, deadline))
            stat = await asyncio.to_thread(diff_stat, wt_path, base_commit, deadline)
            keep_worktree_for_caller = True
            return {
                "status": "done",
                "ok": True,
                "worktree": str(wt_path),
                "base_commit": base_commit,
                "combined_patch": combined_patch,
                "diff_stat": stat,
                "merge_results": merge_res.get("results", []),
                "conflict_resolution": conflict_resolution,
                "verification": verification,
                "elapsed_sec": round(time.monotonic() - started, 2),
            }
        finally:
            if not keep_worktree_for_caller and wt_path.exists():
                with suppress(Exception):
                    await asyncio.shield(asyncio.to_thread(remove_worktree, resolved_root, wt_path, True))
