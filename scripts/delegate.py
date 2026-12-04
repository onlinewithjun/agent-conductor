"""Dispatch one worker and validate its result. Python 3.10+."""
import argparse
from contextlib import contextmanager, nullcontext
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True

from agent_process import run_process
from workers import DEFAULT_TIMEOUT, WORKER, Worker, WorkerFailure, canonical_session, ensure_parent, run_worker
from worktree import ManagedWorktree, checkout_snapshot, git, remaining, snapshot_tree


def parse_verify_command(raw):
    command = json.loads(raw)
    if (not isinstance(command, list) or not command
            or any(not isinstance(arg, str) or "\x00" in arg for arg in command)
            or not command[0].strip()):
        raise ValueError('--verify-cmd must be a JSON argv array such as ["py","-m","unittest"]')
    executable = shutil.which(command[0])
    if not executable:
        raise ValueError(f"verification executable unavailable: {command[0]}")
    if os.name == "nt" and Path(executable).suffix.lower() in {".cmd", ".bat"}:
        raise ValueError("use a native executable for verification, such as py.exe or node.exe")
    return [str(Path(executable).resolve()), *command[1:]]


def session_dir():
    return Path.home() / ".agent-conductor" / "sessions"


def binding(worker, managed):
    return {
        "provider": worker.provider, "model": worker.model, "root": str(worker.root),
        "write": worker.write, "context_only": worker.context_only, "effort": worker.selected_effort,
        "windows_sandbox": worker.windows_sandbox,
        "codex_profile": worker.codex_profile,
        "managed": {"source": str(managed.source), "base": managed.base} if managed else None,
    }


def save_session(session_id, record):
    if not session_id:
        raise RuntimeError("worker returned no session ID to retain")
    directory = session_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{session_id}.json"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(record, stream)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def lock_session(session_id):
    lock = session_dir() / f"{session_id}.lock"
    with lock.open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f"could not lock session {session_id}: {exc}") from exc
        # Closing the handle or exiting the process releases the OS lock.
        yield


def load_session(worker, session_id, gate_options):
    path = session_dir() / f"{session_id}.json"
    if not path.is_file():
        raise ValueError("resume requires a session retained by this dispatcher")
    record = json.loads(path.read_text(encoding="utf-8"))
    record.setdefault("codex_profile", None)
    recorded_gate = record.pop("gate", None)
    if recorded_gate and recorded_gate["options"] != gate_options:
        raise ValueError("resume must repeat the retained verification command and trusted paths")
    managed = record["managed"]
    if managed:
        managed = ManagedWorktree(Path(managed["source"]), worker.root, managed["base"])
    if record != binding(worker, managed):
        raise ValueError("resume must use the same root, provider, model, mode, effort, Codex profile, and Windows sandbox option")
    return managed, recorded_gate


def _is_reparse_or_symlink(path):
    try:
        if path.is_symlink():
            return True
        st = os.lstat(path)
        return bool(os.name == "nt" and (getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))
    except OSError:
        return False


def _assert_no_reparse_ancestors(base_dir, target_rel):
    cur = base_dir
    for part in target_rel.parts[:-1]:
        cur = cur / part
        if cur.exists() and _is_reparse_or_symlink(cur):
            raise RuntimeError(f"checkout ancestor is unexpectedly a symlink/reparse point: {cur}")


def _attach_readonly_links(source_root, checkout, links, protected):
    if not links:
        return []
    src_root = Path(source_root).resolve(strict=True)
    git_dir = None
    try:
        raw_gd = git(src_root, "rev-parse", "--git-dir").decode("utf-8", errors="replace").strip()
        if raw_gd:
            gd = Path(raw_gd)
            git_dir = (gd if gd.is_absolute() else (src_root / gd)).resolve()
    except Exception:
        git_dir = (src_root / ".git").resolve()

    protected_paths = [Path(p) for p in (protected or ())]
    created = []
    try:
        for raw in links:
            rel = Path(raw)
            if rel.anchor or ".." in rel.parts or not rel.parts or any(p.lower() == ".git" for p in rel.parts):
                raise ValueError(f"--verify-link requires a safe repository-relative path: {raw}")
            for prot in protected_paths:
                if rel == prot or prot in rel.parents or rel in prot.parents:
                    raise ValueError(f"--verify-link cannot overlap --verify-trusted path: {raw}")
            # Reject symlinks/reparse points in source_root path components.
            cur_src = src_root
            for part in rel.parts:
                cur_src = cur_src / part
                if _is_reparse_or_symlink(cur_src):
                    raise ValueError(f"--verify-link source path cannot traverse symlinks: {raw}")
            src = cur_src.resolve(strict=True)
            if not src.is_relative_to(src_root):
                raise ValueError(f"--verify-link target must stay inside repository root: {raw}")
            if git_dir is not None and (src == git_dir or src.is_relative_to(git_dir) or git_dir.is_relative_to(src)):
                raise ValueError(f"--verify-link cannot expose Git metadata: {raw}")

            _assert_no_reparse_ancestors(checkout, rel)
            dst = checkout / rel
            if dst.exists() or _is_reparse_or_symlink(dst):
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            is_junction = False
            if os.name == "nt" and src.is_dir():
                import _winapi

                _winapi.CreateJunction(str(src), str(dst))
                is_junction = True
            else:
                os.symlink(src, dst, target_is_directory=src.is_dir())
            st = os.lstat(dst)
            created.append((checkout, rel, dst, is_junction, st.st_dev, st.st_ino))
    except BaseException:
        _detach_readonly_links(created)
        raise
    return created


def _detach_readonly_links(created):
    for checkout, rel, dst, is_junction, exp_dev, exp_ino in reversed(created):
        try:
            _assert_no_reparse_ancestors(checkout, rel)
            st = os.lstat(dst)
            if not _is_reparse_or_symlink(dst):
                continue
            if (st.st_dev, st.st_ino) != (exp_dev, exp_ino):
                continue
            if is_junction:
                os.rmdir(dst)
            else:
                dst.unlink(missing_ok=True)
        except (OSError, RuntimeError):
            pass


def error_fingerprint(tree_sha, verification):
    payload = "\n".join([
        str(tree_sha or ""),
        str(verification.get("exit_code", "")),
        str(bool(verification.get("timed_out", False))),
        sanitize_verify_tail(verification.get("output_tail", ""), max_chars=2000),
    ])
    return hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()


def verify(worker, command, tree, deadline, *, source_root=None, readonly_links=None, protected=()):
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="agent-verify-", ignore_cleanup_errors=True) as directory:
        state = Path(directory)
        home = state / "home"
        scratch = state / "tmp"
        checkout = state / "candidate"
        for path in (home, scratch, checkout):
            path.mkdir()
        checkout_snapshot(worker.root, tree, checkout, deadline)
        links_created = []
        try:
            if readonly_links:
                links_created = _attach_readonly_links(source_root or worker.root, checkout, readonly_links, protected)
            env = {
                key: value for key, value in os.environ.items()
                if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "PATHEXT", "LANG", "LC_ALL"}
            }
            env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
                       TMP=str(scratch), TEMP=str(scratch), TMPDIR=str(scratch), PYTHONUTF8="1",
                       PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
            result = run_process(command, checkout, remaining(deadline, worker.timeout), env=env, capture_limit=4000)
        finally:
            _detach_readonly_links(links_created)
    summary = {
        "exit_code": result.returncode, "timed_out": result.timed_out,
        "duration_sec": round(time.monotonic() - started, 2),
    }
    if result.returncode or result.timed_out:
        summary["output_tail"] = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part.strip())
    return summary


def sanitize_verify_tail(text, extra_roots=(), max_chars=1500):
    if not text:
        return ""
    cleaned = text
    for root in extra_roots:
        if root:
            cleaned = cleaned.replace(str(root), "<workspace>")
    lines = [line for line in cleaned.splitlines() if "agent-verify-" not in line]
    joined = "\n".join(lines).strip() or cleaned.strip()
    if len(joined) > max_chars:
        joined = "...\n" + joined[-max_chars:]
    return joined


def prepare_repair_prompt(verification, protected, *, include_feedback=False, extra_roots=()):
    prompt = (
        f"The trusted verification reported an assertion failure (exit {verification['exit_code']}). "
        f"Inspect the verification files {', '.join(protected)} and correct the implementation. "
        "Keep the trusted verification files intact. The parent will rerun the gate."
    )
    if include_feedback and verification.get("output_tail"):
        tail = sanitize_verify_tail(verification["output_tail"], extra_roots=extra_roots)
        if tail:
            prompt += f"\n\nSanitized verification output tail:\n```\n{tail}\n```"
    return prompt


def trusted_paths(root, base, supplied, deadline):
    for value in supplied:
        path = Path(value)
        if path.anchor or ".." in path.parts or not path.parts or ".git" in path.parts:
            raise ValueError("--verify-trusted requires a repository-relative file or directory")
        data = git(root, "--literal-pathspecs", "ls-tree", "-r", "-z", base, "--", path.as_posix(), deadline=deadline)
        entries = [entry for entry in data.split(b"\0") if entry]
        if not entries or any(entry.split(b" ", 1)[0] not in (b"100644", b"100755") for entry in entries):
            raise ValueError(f"trusted verification path must contain regular files in the Git baseline: {value}")


def candidate_tree(root, base, protected, deadline):
    tree = snapshot_tree(root, base, deadline)
    changed = git(root, "--literal-pathspecs", "diff", "--name-only", "-z", base, tree, "--",
                  *protected, deadline=deadline)
    if changed:
        raise RuntimeError("worker changed trusted verification paths; verification withheld")
    return tree


def run_delegate(args, receipt):
    if args.total_timeout < 15:
        raise ValueError("--total-timeout must be at least 15 seconds")
    deadline = time.monotonic() + args.total_timeout
    root = args.root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("--root must be a directory")
    if (args.auto_worktree or args.verify_cmd is not None) and not args.write:
        raise ValueError("--auto-worktree and --verify-cmd require --write")
    if args.resume and args.auto_worktree:
        raise ValueError("resume a managed worktree using its existing path as --root")
    if args.context_only and (args.persist_session or args.resume):
        raise ValueError("context-only dispatches use an isolated temporary root and cannot be resumed here")
    session_id = canonical_session(args.resume)
    if args.resume and session_id is None:
        raise ValueError("--resume requires a retained session UUID")
    command = parse_verify_command(args.verify_cmd) if args.verify_cmd is not None else None
    if args.write and args.context_only:
        raise ValueError("context-only workers cannot write")
    if bool(command) != bool(args.verify_trusted):
        raise ValueError("--verify-cmd requires --verify-trusted paths, and vice versa")
    protected = list(dict.fromkeys(Path(path).as_posix() for path in args.verify_trusted))
    verify_links = list(dict.fromkeys(getattr(args, "verify_link", []) or []))
    gate_options = (
        {
            "command": command,
            "protected": protected,
            "repair_exit": args.verify_repair_exit,
            **({"links": verify_links} if verify_links else {}),
        }
        if command
        else None
    )
    persist = bool(args.persist_session or session_id or command)
    receipt["total_timeout_sec"] = args.total_timeout
    worker = Worker(
        args.worker, args.model, root, timeout=args.timeout, effort=args.effort, write=args.write,
        context_only=args.context_only, windows_sandbox=args.windows_sandbox, progress=args.progress,
        codex_profile=args.codex_profile,
    )
    receipt.update(worker=worker.provider, model=worker.model, effort=worker.selected_effort,
                   codex_profile=worker.codex_profile)
    if session_id and not session_dir().is_dir():
        raise ValueError("resume requires a session retained by this dispatcher")
    with lock_session(session_id) if session_id else nullcontext():
        managed, recorded_gate = load_session(worker, session_id, gate_options) if session_id else (None, None)
        task = (root / args.task).resolve(strict=True)
        if not task.is_relative_to(root) and not (managed and task.is_relative_to(managed.source)):
            raise ValueError("task file must be inside the worker root or the managed worktree's source")
        material = task.read_text(encoding="utf-8-sig")
        header, _, body = material.partition("\n")
        if header.rstrip() != WORKER or not body.strip():
            raise ValueError("task file must start with the worker marker on its own line and have a body")
        if args.context_only:
            with tempfile.TemporaryDirectory(prefix="agent-context-", ignore_cleanup_errors=True) as temp:
                receipt.update(run_worker(replace(worker, root=Path(temp)), material, deadline=deadline))
            return

        if args.auto_worktree:
            managed = ManagedWorktree.create(root, deadline)
            worker = replace(worker, root=managed.path)
        if managed:
            receipt.update(worktree=str(managed.path), base_commit=managed.base)
        retained_id = None
        try:
            record = binding(worker, managed)
            if command:
                top = Path(git(worker.root, "rev-parse", "--show-toplevel", deadline=deadline).decode("utf-8").strip()).resolve()
                if Path(command[0]).is_relative_to(root) or Path(command[0]).is_relative_to(worker.root):
                    raise ValueError("use an installed verification executable with repository-relative test arguments")
                if top != worker.root:
                    raise ValueError("verified writes require the Git worktree root")
                base = (recorded_gate["base"] if recorded_gate else managed.base if managed else
                        git(worker.root, "rev-parse", "--verify", "HEAD", deadline=deadline).decode("ascii").strip())
                trusted_paths(worker.root, base, protected, deadline)
                record["gate"] = {"base": base, "options": gate_options}
            result = run_worker(worker, material, persist=persist, session_id=session_id, deadline=deadline)
            receipt.update(result)
            if persist:
                session_id = result["session_id"]
                if not session_id:
                    raise RuntimeError("worker returned no session ID to retain")
                retained_id = session_id
            tree = None
            if command:
                verify_links = list(dict.fromkeys(getattr(args, "verify_link", []) or []))
                verify_src_root = managed.source if managed else worker.root
                tree = candidate_tree(worker.root, base, protected, deadline)
                if verify_links:
                    verification = verify(
                        worker, command, tree, deadline,
                        source_root=verify_src_root, readonly_links=verify_links, protected=protected,
                    )
                else:
                    verification = verify(worker, command, tree, deadline)
                receipt["verification"] = [verification]
                max_repairs = max(0, int(getattr(args, "max_repairs", 1)))
                include_feedback = bool(getattr(args, "verify_repair_feedback", False))
                repairs_done = 0
                prev_fp = error_fingerprint(tree, verification) if (verification["exit_code"] or verification["timed_out"]) else None
                while verification["exit_code"] or verification["timed_out"]:
                    if verification["timed_out"]:
                        raise RuntimeError("verification timed out")
                    if verification["exit_code"] != args.verify_repair_exit:
                        raise RuntimeError("verification did not return the configured assertion-failure exit code")
                    if repairs_done >= max_repairs:
                        raise RuntimeError(f"verification failed after {repairs_done} repair(s)")
                    repairs_done += 1
                    repair = prepare_repair_prompt(
                        verification, protected, include_feedback=include_feedback, extra_roots=(worker.root,)
                    )
                    result = run_worker(worker, repair, persist=True, session_id=session_id, deadline=deadline)
                    if "initial_usage" not in receipt:
                        receipt["initial_usage"] = receipt["usage"]
                        receipt["initial_duration_sec"] = receipt["duration_sec"]
                    receipt.update(result)
                    tree = candidate_tree(worker.root, base, protected, deadline)
                    if verify_links:
                        verification = verify(
                            worker, command, tree, deadline,
                            source_root=verify_src_root, readonly_links=verify_links, protected=protected,
                        )
                    else:
                        verification = verify(worker, command, tree, deadline)
                    receipt["verification"].append(verification)
                    if verification["exit_code"] or verification["timed_out"]:
                        curr_fp = error_fingerprint(tree, verification)
                        if curr_fp == prev_fp:
                            raise RuntimeError("verification repair stalled: identical diff and error fingerprint")
                        prev_fp = curr_fp
            if managed:
                receipt["patch"] = str(managed.collect_patch(tree, deadline))
        except WorkerFailure as exc:
            if persist and exc.session_id and (session_id is None or session_id == exc.session_id):
                retained_id = exc.session_id
            raise
        finally:
            if managed and not persist:
                try:
                    if managed.remove_if_clean(deadline):
                        receipt.pop("worktree", None)
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    receipt["cleanup_warning"] = str(exc)
            # Publish a new handle only after verification and any repair finish.
            if retained_id:
                save_session(retained_id, record)
                receipt["resumable"] = True


def main():
    started = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("worker", choices=("agy", "codex"))
    parser.add_argument("model", help="full model ID from the relevant catalog")
    parser.add_argument("task", type=Path, help="UTF-8 task file inside --root")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--effort", help="provider reasoning effort (Codex defaults to low)")
    parser.add_argument("--codex-profile", help="local Codex profile for this invocation")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="seconds per worker or verification run")
    parser.add_argument("--total-timeout", type=int, default=720, help="overall dispatch budget in seconds")
    parser.add_argument("--write", action="store_true", help="worker may edit the isolated write workspace")
    parser.add_argument("--context-only", action="store_true", help="analyze task text in a temporary workspace")
    parser.add_argument("--windows-sandbox", choices=("mxc", "elevated", "unelevated"))
    parser.add_argument("--persist-session", action="store_true", help="retain a workspace worker session for resume")
    parser.add_argument("--resume", help="resume a retained worker session by UUID")
    parser.add_argument("--verify-cmd", help="parent-authorized verification executable and arguments as a JSON array")
    parser.add_argument("--verify-trusted", action="append", default=[], help="protect a baseline test file or directory; repeatable")
    parser.add_argument("--verify-link", action="append", default=[],
                        help="read-only dependency dir/file relative to source root to link during verification; repeatable")
    parser.add_argument("--verify-repair-exit", type=int, choices=range(1, 126), metavar="1..125", default=1,
                        help="verification exit code eligible for one model repair (default: 1)")
    parser.add_argument("--max-repairs", type=int, default=1,
                        help="maximum automated verification repair attempts (default: 1)")
    parser.add_argument("--verify-repair-feedback", action="store_true",
                        help="include sanitized verification failure output in repair prompt")
    parser.add_argument("--auto-worktree", action="store_true", help="create a detached worktree at the source HEAD")
    parser.add_argument("--progress", action="store_true", help="write elapsed worker progress to stderr")
    receipt = {}
    try:
        ensure_parent()
        run_delegate(parser.parse_args(), receipt)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        receipt.update(status="blocked", error=str(exc))
        if isinstance(exc, WorkerFailure) and exc.session_id:
            receipt["session_id"] = exc.session_id
    receipt["elapsed_sec"] = round(time.monotonic() - started, 2)
    print(json.dumps(receipt, ensure_ascii=False))
    return int(receipt["status"] != "done")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())

