"""Durable SQLite-backed parallel DAG orchestrator."""
import asyncio
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timezone
from graphlib import CycleError, TopologicalSorter
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import Lock
import time
from typing import Any, Callable
import uuid

from catalog import CallLedger
from context_packer import pack_repository
from workers import DEFAULT_TIMEOUT, Worker
from worktree import merge_patches_check

VALID_NODE_KINDS = frozenset({
    "pack_context",
    "consult",
    "role_consult",
    "workspace",
    "pipeline",
    "merge_check",
})

_SAFE_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_SAFE_NODE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_TEMPLATE_FULL = re.compile(r"^\$\{nodes\.([A-Za-z0-9_-]+)\.([A-Za-z0-9_.-]+)\}$")
_TEMPLATE_INLINE = re.compile(r"\$\{nodes\.([A-Za-z0-9_-]+)\.([A-Za-z0-9_.-]+)\}")

# Restrict template interpolation strictly to data inputs, never execution/authority controls.
INTERPOLATABLE_FIELDS = frozenset({
    "material",
    "task",
    "prompts",
    "patch_paths",
    "focus_paths",
    "include_globs",
    "exclude_globs",
    "task_summary",
    "session_id",
    "resume",
})


def validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not _SAFE_RUN_ID.fullmatch(run_id):
        raise ValueError("run_id must be 1..128 chars of letters, digits, '_' or '-'")
    return run_id


def default_dag_db_path(run_id: str) -> Path:
    safe_id = validate_run_id(run_id)
    return Path.home() / ".agent-conductor" / "dags" / f"{safe_id}.db"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _lookup_field(results_by_node: dict[str, Any], node_id: str, field_path: str) -> Any:
    if node_id not in results_by_node:
        raise ValueError(f"template references unavailable node {node_id!r}")
    cur = results_by_node[node_id]
    for part in field_path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and 0 <= int(part) < len(cur):
            cur = cur[int(part)]
        else:
            raise ValueError(f"template field {field_path!r} not found in node {node_id!r} result")
    return cur


def _extract_template_refs(value: Any, *, field_name: str | None = None) -> set[str]:
    refs: set[str] = set()
    if isinstance(value, str):
        matches = _TEMPLATE_INLINE.findall(value)
        if matches or "${nodes." in value:
            if field_name not in INTERPOLATABLE_FIELDS:
                raise ValueError(
                    f"template interpolation is not allowed in control field {field_name!r}"
                )
            if not matches:
                raise ValueError(f"malformed template reference in field {field_name!r}")
        for ref_id, _ in matches:
            refs.add(ref_id)
    elif isinstance(value, list):
        for item in value:
            refs |= _extract_template_refs(item, field_name=field_name)
    elif isinstance(value, dict):
        for k, v in value.items():
            refs |= _extract_template_refs(v, field_name=k if field_name is None else field_name)
    return refs


def render_templates(obj: Any, results_by_node: dict[str, Any], *, _field_name: str | None = None) -> Any:
    """Recursively interpolate `${nodes.<id>.<field>}` in authorized data fields only."""
    if isinstance(obj, str):
        if _field_name not in INTERPOLATABLE_FIELDS:
            return obj
        full = _TEMPLATE_FULL.fullmatch(obj)
        if full:
            return _lookup_field(results_by_node, full.group(1), full.group(2))

        def _replace(match: re.Match[str]) -> str:
            val = _lookup_field(results_by_node, match.group(1), match.group(2))
            if isinstance(val, (dict, list)):
                return json.dumps(val, ensure_ascii=False)
            return str(val)

        return _TEMPLATE_INLINE.sub(_replace, obj)
    if isinstance(obj, list):
        return [render_templates(item, results_by_node, _field_name=_field_name) for item in obj]
    if isinstance(obj, dict):
        return {
            k: render_templates(v, results_by_node, _field_name=k if _field_name is None else _field_name)
            for k, v in obj.items()
        }
    return obj


def _collect_ancestors(node_id: str, graph: dict[str, set[str]]) -> set[str]:
    visited: set[str] = set()
    stack = list(graph[node_id])
    while stack:
        cur = stack.pop()
        if cur not in visited:
            visited.add(cur)
            stack.extend(graph[cur])
    return visited


def validate_dag_spec(nodes_spec: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Validate node schema, dependency existence, template provenance, and acyclicity."""
    if not isinstance(nodes_spec, list) or not nodes_spec:
        raise ValueError("nodes must be a non-empty list of node specifications")
    by_id: dict[str, dict[str, Any]] = {}
    graph: dict[str, set[str]] = {}
    refs_by_node: dict[str, set[str]] = {}

    for raw in nodes_spec:
        if not isinstance(raw, dict):
            raise ValueError("each DAG node must be a dict")
        node_id = raw.get("id")
        kind = raw.get("kind")
        deps = raw.get("deps") or []
        config = raw.get("config") or {}
        if not isinstance(node_id, str) or not _SAFE_NODE_ID.fullmatch(node_id):
            raise ValueError("every DAG node requires an 'id' of letters, digits, '_' or '-' (no dots)")
        if node_id in by_id:
            raise ValueError(f"duplicate DAG node id: {node_id!r}")
        if kind not in VALID_NODE_KINDS:
            raise ValueError(f"unsupported DAG node kind {kind!r}; expected one of {sorted(VALID_NODE_KINDS)}")
        if not isinstance(deps, list) or any(not isinstance(d, str) for d in deps):
            raise ValueError(f"node {node_id!r} deps must be a list of node IDs")
        if node_id in deps:
            raise ValueError(f"node {node_id!r} cannot depend on itself")
        if not isinstance(config, dict):
            raise ValueError(f"node {node_id!r} config must be a dict")
        refs_by_node[node_id] = _extract_template_refs(config)
        by_id[node_id] = {"id": node_id, "kind": kind, "deps": list(dict.fromkeys(deps)), "config": config}
        graph[node_id] = set(deps)

    for node_id, dep_set in graph.items():
        missing = dep_set - by_id.keys()
        if missing:
            raise ValueError(f"node {node_id!r} depends on unknown node(s): {sorted(missing)}")

    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise ValueError(f"DAG contains a dependency cycle: {exc}") from exc

    for node_id, refs in refs_by_node.items():
        if not refs:
            continue
        ancestors = _collect_ancestors(node_id, graph)
        undeclared = refs - ancestors
        if undeclared:
            raise ValueError(
                f"node {node_id!r} template references non-predecessor node(s): {sorted(undeclared)}"
            )
    return by_id


@contextmanager
def _acquire_run_lock(db_path: Path, run_id: str):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = db_path.with_suffix(".lock")
    with lock_path.open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f"DAG run {run_id!r} is already locked by another orchestrator: {exc}") from exc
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


class _DagStore:
    """Thread-safe SQLite store for durable DAG runs and node checkpoints."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._lock = Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as con:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    spec_json TEXT NOT NULL,
                    error TEXT
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS nodes (
                    run_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    deps_json TEXT NOT NULL,
                    config_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result_json TEXT,
                    error TEXT,
                    started_at TEXT,
                    finished_at TEXT,
                    PRIMARY KEY (run_id, node_id)
                )
                """
            )
            con.commit()

    def _connect(self):
        return closing(sqlite3.connect(self.db_path, timeout=10.0))

    @staticmethod
    def _canonical_spec(by_id: dict[str, dict[str, Any]]) -> str:
        ordered = [by_id[k] for k in sorted(by_id)]
        return json.dumps(ordered, sort_keys=True, ensure_ascii=False)

    def init_or_resume_run(self, run_id: str, by_id: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        now = _utc_now()
        canonical = self._canonical_spec(by_id)
        with self._lock, self._connect() as con:
            row = con.execute("SELECT spec_json FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                con.execute(
                    "INSERT INTO runs (run_id, status, created_at, updated_at, spec_json, error) VALUES (?, ?, ?, ?, ?, NULL)",
                    (run_id, "running", now, now, json.dumps(list(by_id.values()), ensure_ascii=False)),
                )
                for node in by_id.values():
                    con.execute(
                        """
                        INSERT INTO nodes (run_id, node_id, kind, deps_json, config_json, status)
                        VALUES (?, ?, ?, ?, ?, 'pending')
                        """,
                        (
                            run_id,
                            node["id"],
                            node["kind"],
                            json.dumps(node["deps"]),
                            json.dumps(node["config"], ensure_ascii=False),
                        ),
                    )
                con.commit()
                return {nid: {"status": "pending", "result": None, "error": None} for nid in by_id}

            stored_list = json.loads(row[0])
            stored_canonical = self._canonical_spec({item["id"]: item for item in stored_list})
            if stored_canonical != canonical:
                raise ValueError(f"cannot resume DAG {run_id!r}: supplied spec differs from stored run")

            existing_rows = con.execute(
                "SELECT node_id, status, result_json, error FROM nodes WHERE run_id = ?",
                (run_id,),
            ).fetchall()
            existing_map = {r[0]: r for r in existing_rows}
            if set(existing_map.keys()) != set(by_id.keys()):
                raise ValueError(f"cannot resume DAG {run_id!r}: node IDs do not match stored run")
            states: dict[str, dict[str, Any]] = {}
            for nid, (_, status, result_json, error) in existing_map.items():
                if status == "done" and result_json is not None:
                    states[nid] = {"status": "done", "result": json.loads(result_json), "error": None}
                else:
                    con.execute(
                        "UPDATE nodes SET status = 'pending', error = NULL WHERE run_id = ? AND node_id = ?",
                        (run_id, nid),
                    )
                    states[nid] = {"status": "pending", "result": None, "error": None}
            con.execute("UPDATE runs SET status = 'running', updated_at = ?, error = NULL WHERE run_id = ?", (now, run_id))
            con.commit()
            return states

    def load_spec_for_resume(self, run_id: str) -> list[dict[str, Any]] | None:
        with self._lock, self._connect() as con:
            row = con.execute("SELECT spec_json FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                return None
            return json.loads(row[0])

    def mark_running(self, run_id: str, node_id: str) -> None:
        with self._lock, self._connect() as con:
            con.execute(
                "UPDATE nodes SET status = 'running', started_at = ? WHERE run_id = ? AND node_id = ?",
                (_utc_now(), run_id, node_id),
            )
            con.commit()

    def mark_done(self, run_id: str, node_id: str, result: Any) -> None:
        with self._lock, self._connect() as con:
            con.execute(
                "UPDATE nodes SET status = 'done', result_json = ?, error = NULL, finished_at = ? WHERE run_id = ? AND node_id = ?",
                (json.dumps(result, ensure_ascii=False), _utc_now(), run_id, node_id),
            )
            con.commit()

    def mark_failed(self, run_id: str, node_id: str, error: str) -> None:
        with self._lock, self._connect() as con:
            con.execute(
                "UPDATE nodes SET status = 'failed', error = ?, finished_at = ? WHERE run_id = ? AND node_id = ?",
                (error[:2000], _utc_now(), run_id, node_id),
            )
            con.commit()

    def finish_run(self, run_id: str, status: str, error: str | None = None) -> None:
        with self._lock, self._connect() as con:
            con.execute(
                "UPDATE runs SET status = ?, updated_at = ?, error = ? WHERE run_id = ?",
                (status, _utc_now(), error[:2000] if error else None, run_id),
            )
            con.commit()


async def _execute_node(
    manager: Any,
    node: dict[str, Any],
    cfg: dict[str, Any],
    dag_ledger: CallLedger,
    on_progress: Callable[[str, str], Any] | None,
) -> Any:
    kind = node["kind"]
    nid = node["id"]
    if kind == "pack_context":
        return await asyncio.to_thread(
            pack_repository,
            cfg["root"],
            focus_paths=cfg.get("focus_paths"),
            include_globs=cfg.get("include_globs"),
            exclude_globs=cfg.get("exclude_globs"),
            max_chars=int(cfg.get("max_chars", 120_000)),
            max_file_chars=int(cfg.get("max_file_chars", 24_000)),
        )

    if kind == "consult":
        import tempfile

        timeout_sec = int(cfg.get("timeout_sec", DEFAULT_TIMEOUT))
        with tempfile.TemporaryDirectory(prefix=f"dag-{nid}-", ignore_cleanup_errors=True) as temp:
            worker = Worker(
                cfg["provider"],
                cfg["model"],
                Path(temp),
                timeout=timeout_sec,
                effort=cfg.get("effort"),
                write=False,
                context_only=True,
                codex_profile=cfg.get("codex_profile"),
            )
            return await manager.run(
                worker,
                cfg["material"],
                persist=bool(cfg.get("persist_session", False) or cfg.get("session_id")),
                session_id=cfg.get("session_id"),
                transport=cfg.get("transport", "auto"),
                role=f"dag:{nid}",
                task_summary=cfg.get("task_summary", f"dag node {nid}"),
                on_progress=on_progress,
                stall_timeout_sec=cfg.get("stall_timeout_sec", 120.0),
                extra_ledger=dag_ledger,
            )

    if kind == "role_consult":
        return await manager.run_by_role(
            cfg["role"],
            cfg["material"],
            exclude_vendors=cfg.get("exclude_vendors"),
            persist=bool(cfg.get("persist_session", False)),
            transport=cfg.get("transport", "auto"),
            timeout_sec=int(cfg.get("timeout_sec", DEFAULT_TIMEOUT)),
            stall_timeout_sec=cfg.get("stall_timeout_sec", 120.0),
            task_summary=cfg.get("task_summary", f"dag node {nid}"),
            on_progress=on_progress,
            extra_ledger=dag_ledger,
        )

    if kind == "workspace":
        return await manager.run_workspace(
            provider=cfg.get("provider"),
            model=cfg.get("model"),
            routing_role=cfg.get("routing_role"),
            exclude_vendors=cfg.get("exclude_vendors"),
            task=cfg["task"],
            root=Path(cfg["root"]),
            write=bool(cfg.get("write", False)),
            effort=cfg.get("effort"),
            codex_profile=cfg.get("codex_profile"),
            windows_sandbox=cfg.get("windows_sandbox"),
            auto_worktree=bool(cfg.get("auto_worktree", False)),
            verify_cmd=cfg.get("verify_cmd"),
            verify_trusted=cfg.get("verify_trusted"),
            verify_readonly_links=cfg.get("verify_readonly_links"),
            verify_repair_exit=int(cfg.get("verify_repair_exit", 1)),
            max_repairs=int(cfg.get("max_repairs", 1)),
            verify_repair_feedback=bool(cfg.get("verify_repair_feedback", True)),
            persist_session=bool(cfg.get("persist_session", False)),
            resume=cfg.get("resume"),
            timeout_sec=int(cfg.get("timeout_sec", DEFAULT_TIMEOUT)),
            total_timeout_sec=int(cfg.get("total_timeout_sec", 720)),
            transport=cfg.get("transport", "auto"),
            stall_timeout_sec=cfg.get("stall_timeout_sec", 120.0),
            role=f"dag:{nid}",
            task_summary=cfg.get("task_summary", f"dag workspace {nid}"),
            on_progress=on_progress,
            extra_ledger=dag_ledger,
        )

    if kind == "pipeline":
        return await manager.run_verified_pipeline(
            coder_provider=cfg.get("coder_provider"),
            coder_model=cfg.get("coder_model"),
            reviewer_provider=cfg.get("reviewer_provider"),
            reviewer_model=cfg.get("reviewer_model"),
            coder_role=cfg.get("coder_role"),
            reviewer_role=cfg.get("reviewer_role"),
            task=cfg["task"],
            root=Path(cfg["root"]),
            coder_effort=cfg.get("coder_effort"),
            reviewer_effort=cfg.get("reviewer_effort"),
            coder_profile=cfg.get("coder_profile"),
            reviewer_profile=cfg.get("reviewer_profile"),
            verify_cmd=cfg.get("verify_cmd"),
            verify_trusted=cfg.get("verify_trusted"),
            verify_readonly_links=cfg.get("verify_readonly_links"),
            verify_repair_exit=int(cfg.get("verify_repair_exit", 1)),
            max_repairs=int(cfg.get("max_repairs", 2)),
            allow_same_vendor=bool(cfg.get("allow_same_vendor", False)),
            auto_fix_on_review=bool(cfg.get("auto_fix_on_review", False)),
            timeout_sec=int(cfg.get("timeout_sec", DEFAULT_TIMEOUT)),
            total_timeout_sec=int(cfg.get("total_timeout_sec", 900)),
            transport=cfg.get("transport", "auto"),
            stall_timeout_sec=cfg.get("stall_timeout_sec", 120.0),
            on_progress=on_progress,
            extra_ledger=dag_ledger,
        )

    if kind == "merge_check":
        return await asyncio.to_thread(
            merge_patches_check,
            cfg["source_repo"],
            cfg["patch_paths"],
        )

    raise ValueError(f"unsupported DAG node kind: {kind!r}")


async def run_dag(
    manager: Any,
    nodes_spec: list[dict[str, Any]] | None = None,
    *,
    run_id: str | None = None,
    db_path: Path | str | None = None,
    max_parallel: int = 4,
    fail_fast: bool = True,
    on_progress: Callable[[str, str], Any] | None = None,
) -> dict[str, Any]:
    """Execute or resume a durable parallel DAG workflow backed by SQLite."""
    started = time.monotonic()
    resolved_run_id = validate_run_id(run_id) if run_id is not None else str(uuid.uuid4())
    resolved_db = Path(db_path) if db_path is not None else default_dag_db_path(resolved_run_id)

    if nodes_spec is not None:
        by_id = validate_dag_spec(nodes_spec)
    else:
        by_id = None

    with _acquire_run_lock(resolved_db, resolved_run_id):
        store = await asyncio.to_thread(_DagStore, resolved_db)
        if by_id is None:
            loaded = await asyncio.to_thread(store.load_spec_for_resume, resolved_run_id)
            if loaded is None:
                raise ValueError(f"nodes must be supplied for new DAG run {resolved_run_id!r}")
            by_id = validate_dag_spec(loaded)

        states = await asyncio.to_thread(store.init_or_resume_run, resolved_run_id, by_id)
        results_by_node: dict[str, Any] = {
            nid: info["result"] for nid, info in states.items() if info["status"] == "done"
        }
        errors_by_node: dict[str, str] = {}
        skipped_nodes: list[str] = [nid for nid, info in states.items() if info["status"] == "done"]

        semaphore = asyncio.Semaphore(max(1, int(max_parallel)))
        dag_ledger = CallLedger()
        in_flight: dict[asyncio.Task, str] = {}
        aborted = False

        async def _run_one(nid: str) -> tuple[str, Any]:
            node = by_id[nid]
            async with semaphore:
                await asyncio.to_thread(store.mark_running, resolved_run_id, nid)
                if on_progress:
                    with suppress(Exception):
                        res = on_progress("dag_node_start", nid)
                        if asyncio.iscoroutine(res):
                            await res
                rendered_cfg = render_templates(node["config"], results_by_node)
                result = await _execute_node(manager, node, rendered_cfg, dag_ledger, on_progress)
                return nid, result

        def _ready_nodes() -> list[str]:
            ready = []
            active_ids = set(in_flight.values())
            for nid, node in by_id.items():
                if states[nid]["status"] != "pending" or nid in active_ids:
                    continue
                if all(states[dep]["status"] == "done" for dep in node["deps"]):
                    ready.append(nid)
            return ready

        try:
            while True:
                if not aborted:
                    for nid in _ready_nodes():
                        task = asyncio.create_task(_run_one(nid))
                        in_flight[task] = nid

                if not in_flight:
                    break

                done_tasks, _ = await asyncio.wait(in_flight.keys(), return_when=asyncio.FIRST_COMPLETED)
                for task in done_tasks:
                    nid = in_flight.pop(task)
                    try:
                        _, result = await task
                        states[nid] = {"status": "done", "result": result, "error": None}
                        results_by_node[nid] = result
                        await asyncio.to_thread(store.mark_done, resolved_run_id, nid, result)
                    except Exception as exc:
                        err_text = str(exc)
                        states[nid] = {"status": "failed", "result": None, "error": err_text}
                        errors_by_node[nid] = err_text
                        await asyncio.to_thread(store.mark_failed, resolved_run_id, nid, err_text)
                        if fail_fast:
                            aborted = True

                if aborted and in_flight:
                    for pending_task in list(in_flight):
                        pending_task.cancel()
                    outcomes = await asyncio.gather(*in_flight.keys(), return_exceptions=True)
                    for pending_task, outcome in zip(list(in_flight), outcomes):
                        pending_nid = in_flight.pop(pending_task)
                        if isinstance(outcome, BaseException):
                            msg = "cancelled due to upstream DAG failure" if isinstance(outcome, asyncio.CancelledError) else str(outcome)
                            states[pending_nid] = {"status": "failed", "result": None, "error": msg}
                            errors_by_node[pending_nid] = msg
                            await asyncio.to_thread(store.mark_failed, resolved_run_id, pending_nid, msg)
                        else:
                            _, ok_res = outcome
                            states[pending_nid] = {"status": "done", "result": ok_res, "error": None}
                            results_by_node[pending_nid] = ok_res
                            await asyncio.to_thread(store.mark_done, resolved_run_id, pending_nid, ok_res)
                    break
        except BaseException as exc:
            for pending_task in list(in_flight):
                pending_task.cancel()
            if in_flight:
                await asyncio.shield(asyncio.gather(*in_flight.keys(), return_exceptions=True))
            await asyncio.shield(asyncio.to_thread(store.finish_run, resolved_run_id, "failed", str(exc)))
            raise

        all_done = all(info["status"] == "done" for info in states.values())
        final_status = "done" if all_done else "failed"
        summary_err = "; ".join(f"{k}: {v}" for k, v in errors_by_node.items()) if errors_by_node else None
        await asyncio.to_thread(store.finish_run, resolved_run_id, final_status, summary_err)

    return {
        "run_id": resolved_run_id,
        "db_path": str(resolved_db),
        "status": final_status,
        "resumed_skipped_nodes": skipped_nodes,
        "nodes": states,
        "errors": errors_by_node,
        "elapsed_sec": round(time.monotonic() - started, 2),
        "division_markdown": dag_ledger.format_division_markdown(),
    }
