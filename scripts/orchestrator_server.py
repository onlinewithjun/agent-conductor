"""Unified MCP Orchestrator Server built on official `mcp` SDK (`MCPServer`)."""
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

sys.dont_write_bytecode = True
_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from mcp.server.mcpserver import Context, MCPServer
from mcp.types import ToolAnnotations

from context_packer import pack_repository
from dag_engine import run_dag as execute_dag
from delegate import session_dir
from pool_router import WorkerPoolManager
from workers import DEFAULT_TIMEOUT, Worker, ensure_parent
from worktree import apply_check, diff_stat, gc_stale_sessions, merge_patches_check, remove_worktree

MAX_CONSULT_MATERIAL = 256_000


def _get_manager(ctx: Context) -> WorkerPoolManager:
    lifespan_ctx = ctx.request_context.lifespan_context
    if isinstance(lifespan_ctx, dict) and isinstance(lifespan_ctx.get("manager"), WorkerPoolManager):
        return lifespan_ctx["manager"]
    raise RuntimeError("orchestrator pool manager is not initialized")


def _make_progress_cb(ctx: Context | None):
    if ctx is None:
        return None
    step = 0
    last_sent = 0.0

    async def _report(stage: str, detail: str) -> None:
        nonlocal step, last_sent
        now = time.monotonic()
        if stage == "delta" and (now - last_sent) < 2.0:
            return
        last_sent = now
        step += 1
        with suppress(Exception):
            await ctx.report_progress(progress=float(step), message=f"{stage}: {detail}")

    return _report


async def _run_consult(
    manager: WorkerPoolManager,
    *,
    provider: str,
    model: str,
    material: str,
    effort: str | None = None,
    codex_profile: str | None = None,
    timeout_sec: int = DEFAULT_TIMEOUT,
    stall_timeout_sec: float | None = 120.0,
    session_id: str | None = None,
    persist_session: bool = False,
    transport: str = "auto",
    on_progress=None,
) -> str:
    ensure_parent()
    if not isinstance(material, str) or not material.strip() or len(material) > MAX_CONSULT_MATERIAL:
        raise ValueError(f"material must be 1..{MAX_CONSULT_MATERIAL} characters")
    if not 30 <= int(timeout_sec) <= 900:
        raise ValueError("timeout_sec must be between 30 and 900")
    persist = bool(persist_session or session_id)
    with tempfile.TemporaryDirectory(prefix="agent-consult-", ignore_cleanup_errors=True) as directory:
        worker = Worker(
            provider,
            model,
            Path(directory),
            timeout=int(timeout_sec),
            effort=effort,
            write=False,
            context_only=True,
            codex_profile=codex_profile,
        )
        receipt = await manager.run(
            worker,
            material,
            persist=persist,
            session_id=session_id,
            transport=transport,
            role="consult",
            task_summary="text consultation",
            on_progress=on_progress,
            stall_timeout_sec=stall_timeout_sec,
        )
    return json.dumps(receipt, ensure_ascii=False)


def create_server(manager: WorkerPoolManager | None = None) -> MCPServer:
    """Create the configured MCPServer instance (accepts an injected manager for testing)."""

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[dict[str, Any]]:
        ensure_parent()
        owned = manager is None
        pool_manager = manager or WorkerPoolManager()
        try:
            yield {"manager": pool_manager}
        finally:
            if owned:
                await pool_manager.close_all()

    server = MCPServer(
        name="agent-conductor",
        version="0.3.0",
        instructions=(
            "Cross-vendor multi-agent orchestrator with persistent Antigravity ACP and "
            "Codex App-Server pools, role-based cooldown routing, managed Git worktrees, "
            "context packing, session forking, steering, and durable SQLite DAG workflows."
        ),
        lifespan=lifespan,
    )

    # A failed interruption can retire the shared worker and stop concurrent turns.
    @server.tool(
        description="Run a context-only Codex text consultation (supports multi-turn session_id reuse and codex_profile).",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    async def consult(
        model: str,
        material: str,
        effort: str | None = None,
        codex_profile: str | None = None,
        timeout_sec: int = DEFAULT_TIMEOUT,
        stall_timeout_sec: float = 120.0,
        session_id: str | None = None,
        persist_session: bool = False,
        transport: str = "auto",
        ctx: Context | None = None,
    ) -> str:
        mgr = _get_manager(ctx) if ctx is not None else (manager or WorkerPoolManager())
        return await _run_consult(
            mgr,
            provider="codex",
            model=model,
            material=material,
            effort=effort,
            codex_profile=codex_profile,
            timeout_sec=timeout_sec,
            stall_timeout_sec=stall_timeout_sec,
            session_id=session_id,
            persist_session=persist_session,
            transport=transport,
            on_progress=_make_progress_cb(ctx),
        )

    # Retiring a shared ACP worker also removes its temporary policy directory.
    @server.tool(
        description="Run a context-only Antigravity text consultation over the persistent ACP pool.",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    async def consult_antigravity(
        model: str,
        material: str,
        effort: str | None = None,
        timeout_sec: int = DEFAULT_TIMEOUT,
        stall_timeout_sec: float = 120.0,
        session_id: str | None = None,
        persist_session: bool = False,
        transport: str = "auto",
        ctx: Context | None = None,
    ) -> str:
        mgr = _get_manager(ctx) if ctx is not None else (manager or WorkerPoolManager())
        return await _run_consult(
            mgr,
            provider="agy",
            model=model,
            material=material,
            effort=effort,
            codex_profile=None,
            timeout_sec=timeout_sec,
            stall_timeout_sec=stall_timeout_sec,
            session_id=session_id,
            persist_session=persist_session,
            transport=transport,
            on_progress=_make_progress_cb(ctx),
        )

    # Inherits both worker retirement paths and updates persistent cooldown state.
    @server.tool(
        description="Dispatch a context-only consultation by SDLC role with automatic 429 cooldown failover.",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    async def route_consult(
        role: str,
        material: str,
        exclude_vendors: list[str] | None = None,
        panel_size: int | None = None,
        timeout_sec: int = DEFAULT_TIMEOUT,
        stall_timeout_sec: float = 120.0,
        transport: str = "auto",
        ctx: Context | None = None,
    ) -> str:
        ensure_parent()
        if not isinstance(material, str) or not material.strip() or len(material) > MAX_CONSULT_MATERIAL:
            raise ValueError(f"material must be 1..{MAX_CONSULT_MATERIAL} characters")
        mgr = _get_manager(ctx) if ctx is not None else (manager or WorkerPoolManager())
        receipt = await mgr.run_by_role(
            role,
            material,
            exclude_vendors=exclude_vendors,
            panel_size=panel_size,
            timeout_sec=timeout_sec,
            stall_timeout_sec=stall_timeout_sec,
            transport=transport,
            on_progress=_make_progress_cb(ctx),
        )
        return json.dumps(receipt, ensure_ascii=False)

    @server.tool(
        description="Dispatch a workspace read/write task with optional routing_role, auto_worktree, verification gate, and session resume.",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    async def dispatch_workspace(
        task: str,
        root: str,
        provider: str | None = None,
        model: str | None = None,
        routing_role: str | None = None,
        exclude_vendors: list[str] | None = None,
        write: bool = False,
        effort: str | None = None,
        codex_profile: str | None = None,
        auto_worktree: bool = False,
        verify_cmd: list[str] | None = None,
        verify_trusted: list[str] | None = None,
        verify_readonly_links: list[str] | None = None,
        verify_repair_exit: int = 1,
        max_repairs: int = 1,
        verify_repair_feedback: bool = True,
        persist_session: bool = False,
        resume: str | None = None,
        timeout_sec: int = DEFAULT_TIMEOUT,
        total_timeout_sec: int = 720,
        stall_timeout_sec: float = 120.0,
        transport: str = "auto",
        ctx: Context | None = None,
    ) -> str:
        ensure_parent()
        mgr = _get_manager(ctx) if ctx is not None else (manager or WorkerPoolManager())
        receipt = await mgr.run_workspace(
            provider=provider,
            model=model,
            routing_role=routing_role,
            exclude_vendors=exclude_vendors,
            task=task,
            root=Path(root),
            write=write,
            effort=effort,
            codex_profile=codex_profile,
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
            stall_timeout_sec=stall_timeout_sec,
            transport=transport,
            on_progress=_make_progress_cb(ctx),
        )
        return json.dumps(receipt, ensure_ascii=False)

    @server.tool(
        description="Execute an end-to-end Coder -> Cross-Vendor Reviewer pipeline (supports explicit models or coder_role/reviewer_role).",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    async def run_verified_pipeline(
        task: str,
        root: str,
        coder_provider: str | None = None,
        coder_model: str | None = None,
        reviewer_provider: str | None = None,
        reviewer_model: str | None = None,
        coder_role: str | None = None,
        reviewer_role: str | None = None,
        reviewer_count: int | None = None,
        coder_effort: str | None = None,
        reviewer_effort: str | None = None,
        coder_profile: str | None = None,
        reviewer_profile: str | None = None,
        verify_cmd: list[str] | None = None,
        verify_trusted: list[str] | None = None,
        verify_readonly_links: list[str] | None = None,
        verify_repair_exit: int = 1,
        max_repairs: int = 2,
        allow_same_vendor: bool = False,
        auto_fix_on_review: bool = False,
        timeout_sec: int = DEFAULT_TIMEOUT,
        total_timeout_sec: int = 900,
        stall_timeout_sec: float = 120.0,
        transport: str = "auto",
        ctx: Context | None = None,
    ) -> str:
        ensure_parent()
        mgr = _get_manager(ctx) if ctx is not None else (manager or WorkerPoolManager())
        receipt = await mgr.run_verified_pipeline(
            coder_provider=coder_provider,
            coder_model=coder_model,
            reviewer_provider=reviewer_provider,
            reviewer_model=reviewer_model,
            coder_role=coder_role,
            reviewer_role=reviewer_role,
            reviewer_count=reviewer_count,
            task=task,
            root=Path(root),
            coder_effort=coder_effort,
            reviewer_effort=reviewer_effort,
            coder_profile=coder_profile,
            reviewer_profile=reviewer_profile,
            verify_cmd=verify_cmd,
            verify_trusted=verify_trusted,
            verify_readonly_links=verify_readonly_links,
            verify_repair_exit=verify_repair_exit,
            max_repairs=max_repairs,
            allow_same_vendor=allow_same_vendor,
            auto_fix_on_review=auto_fix_on_review,
            timeout_sec=timeout_sec,
            total_timeout_sec=total_timeout_sec,
            stall_timeout_sec=stall_timeout_sec,
            transport=transport,
            on_progress=_make_progress_cb(ctx),
        )
        return json.dumps(receipt, ensure_ascii=False)

    @server.tool(
        description="Fork a warm ACP or Codex session into N parallel branches sharing prefix context.",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    async def fork_parallel(
        provider: str,
        model: str,
        base_session_id: str,
        prompts: list[str],
        root: str,
        effort: str | None = None,
        codex_profile: str | None = None,
        write: bool = False,
        context_only: bool = True,
        timeout_sec: int = DEFAULT_TIMEOUT,
        stall_timeout_sec: float = 120.0,
        ctx: Context | None = None,
    ) -> str:
        ensure_parent()
        mgr = _get_manager(ctx) if ctx is not None else (manager or WorkerPoolManager())
        receipt = await mgr.fork_and_run_parallel(
            provider=provider,
            model=model,
            base_session_id=base_session_id,
            prompts=prompts,
            root=Path(root),
            write=write,
            context_only=context_only,
            effort=effort,
            codex_profile=codex_profile,
            timeout_sec=timeout_sec,
            stall_timeout_sec=stall_timeout_sec,
            on_progress=_make_progress_cb(ctx),
        )
        return json.dumps(receipt, ensure_ascii=False)

    # The active turn can be workspace-write; steering inherits its effects.
    @server.tool(
        description="Inject a mid-turn steering instruction into an active Codex App-Server turn.",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    async def steer_turn(
        session_id: str,
        instruction: str,
        timeout_sec: float = 15.0,
        ctx: Context | None = None,
    ) -> str:
        ensure_parent()
        mgr = _get_manager(ctx) if ctx is not None else (manager or WorkerPoolManager())
        res = await mgr.codex_pool.steer_turn(session_id, instruction, timeout_sec=timeout_sec)
        return json.dumps(res, ensure_ascii=False)

    # The caller can supply a network filesystem root, including a Windows UNC share.
    @server.tool(
        description="Pack repository files and symbol RepoMap into a clean token-budgeted bundle.",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
    )
    def pack_context(
        root: str,
        focus_paths: list[str] | None = None,
        include_globs: list[str] | None = None,
        exclude_globs: list[str] | None = None,
        max_chars: int = 120_000,
        max_file_chars: int = 24_000,
        include_repomap: bool = True,
    ) -> str:
        ensure_parent()
        bundle = pack_repository(
            root,
            focus_paths=focus_paths,
            include_globs=include_globs,
            exclude_globs=exclude_globs,
            max_chars=max_chars,
            max_file_chars=max_file_chars,
            include_repomap=include_repomap,
        )
        return json.dumps(bundle, ensure_ascii=False)

    @server.tool(
        description="Merge multiple patches in an isolated worktree, optionally resolve conflicts via an agent, and run verification.",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    async def merge_and_verify(
        source_repo: str,
        patch_paths: list[str],
        verify_cmd: list[str] | None = None,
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
        stall_timeout_sec: float = 120.0,
        transport: str = "auto",
        ctx: Context | None = None,
    ) -> str:
        ensure_parent()
        mgr = _get_manager(ctx) if ctx is not None else (manager or WorkerPoolManager())
        res = await mgr.merge_and_verify(
            source_repo=Path(source_repo),
            patch_paths=patch_paths,
            verify_cmd=verify_cmd,
            verify_trusted=verify_trusted,
            verify_readonly_links=verify_readonly_links,
            resolve_conflicts=resolve_conflicts,
            resolver_role=resolver_role,
            resolver_provider=resolver_provider,
            resolver_model=resolver_model,
            resolver_effort=resolver_effort,
            resolver_profile=resolver_profile,
            timeout_sec=timeout_sec,
            total_timeout_sec=total_timeout_sec,
            transport=transport,
            stall_timeout_sec=stall_timeout_sec,
            on_progress=_make_progress_cb(ctx),
        )
        return json.dumps(res, ensure_ascii=False)

    @server.tool(
        description="Run or resume a durable SQLite-backed parallel DAG workflow across multiple agent nodes.",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    async def run_dag(
        nodes: list[dict[str, Any]] | None = None,
        run_id: str | None = None,
        db_path: str | None = None,
        max_parallel: int = 4,
        fail_fast: bool = True,
        ctx: Context | None = None,
    ) -> str:
        ensure_parent()
        mgr = _get_manager(ctx) if ctx is not None else (manager or WorkerPoolManager())
        res = await execute_dag(
            mgr,
            nodes,
            run_id=run_id,
            db_path=db_path,
            max_parallel=max_parallel,
            fail_fast=fail_fast,
            on_progress=_make_progress_cb(ctx),
        )
        return json.dumps(res, ensure_ascii=False)

    # Git checkout and snapshots can run configured filters or fetch missing objects.
    @server.tool(
        description="Manage worktree lifecycle and patches: diff_stat, apply_check, merge_check, remove, gc.",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    def worktree_manage(
        action: str,
        source_repo: str | None = None,
        worktree_path: str | None = None,
        base_commit: str | None = None,
        patch_path: str | None = None,
        patch_paths: list[str] | None = None,
        force: bool = False,
        max_age_hours: int = 72,
    ) -> str:
        ensure_parent()
        if action == "diff_stat":
            if not worktree_path or not base_commit:
                raise ValueError("diff_stat requires worktree_path and base_commit")
            return json.dumps({"stat": diff_stat(worktree_path, base_commit)}, ensure_ascii=False)
        if action == "apply_check":
            if not source_repo or not patch_path:
                raise ValueError("apply_check requires source_repo and patch_path")
            return json.dumps(apply_check(source_repo, patch_path), ensure_ascii=False)
        if action == "merge_check":
            if not source_repo or not patch_paths:
                raise ValueError("merge_check requires source_repo and patch_paths")
            return json.dumps(merge_patches_check(source_repo, patch_paths), ensure_ascii=False)
        if action == "remove":
            if not source_repo or not worktree_path:
                raise ValueError("remove requires source_repo and worktree_path")
            removed = remove_worktree(source_repo, worktree_path, force=force)
            return json.dumps({"removed": removed, "worktree_path": worktree_path}, ensure_ascii=False)
        if action == "gc":
            removed_sessions = gc_stale_sessions(session_dir(), max_age_hours=max_age_hours)
            return json.dumps({"removed_sessions": removed_sessions}, ensure_ascii=False)
        raise ValueError(f"unsupported worktree_manage action: {action!r}")

    # Status can prune expired cooldowns; recycling can stop active local workers.
    @server.tool(
        description="Inspect warm ACP and Codex App-Server worker pool status and active cooldowns, optionally recycling connections.",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=False,
        ),
    )
    async def pool_status(recycle: bool = False, ctx: Context | None = None) -> str:
        ensure_parent()
        mgr = _get_manager(ctx) if ctx is not None else (manager or WorkerPoolManager())
        if recycle:
            await mgr.close_all()
        return json.dumps(mgr.status(), ensure_ascii=False)

    @server.tool(
        description="Return recorded model calls, token/cache summary, and formatted model-division markdown (`entries`, `markdown`, `summary`, or `both`).",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    def get_ledger(format: str = "both", ctx: Context | None = None) -> str:
        ensure_parent()
        mgr = _get_manager(ctx) if ctx is not None else (manager or WorkerPoolManager())
        if format not in ("entries", "markdown", "summary", "both"):
            raise ValueError("format must be 'entries', 'markdown', 'summary', or 'both'")
        payload: dict[str, Any] = {}
        if format in ("entries", "both"):
            payload["entries"] = mgr.ledger.entries()
        if format in ("markdown", "both"):
            payload["markdown"] = mgr.ledger.format_division_markdown()
        if format in ("summary", "both"):
            payload["summary"] = mgr.ledger.summary()
        return json.dumps(payload, ensure_ascii=False)

    return server


def main() -> None:
    ensure_parent()
    server = create_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
