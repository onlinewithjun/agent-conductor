"""Detached Git worktrees and patch collection for managed write tasks."""
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time


def resolve_git():
    found = shutil.which("git")
    if found:
        return found
    if os.name == "nt":
        for candidate in (
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git/cmd/git.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Git/cmd/git.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/Git/cmd/git.exe",
        ):
            if candidate.is_file():
                return str(candidate)
    return "git"


_GIT_REPO_ENV_VARS = frozenset({
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
})


def _clean_git_env(env=None):
    base = {k: v for k, v in (env if env is not None else os.environ).items() if k not in _GIT_REPO_ENV_VARS}
    if env is not None:
        for key in _GIT_REPO_ENV_VARS:
            if key in env:
                base[key] = env[key]
    return base


def git(root, *args, env=None, deadline=None):
    timeout = remaining(deadline, 60)
    result = subprocess.run(
        [resolve_git(), *args],
        cwd=root,
        env=_clean_git_env(env),
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=timeout,
    )
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()[-700:]
        raise RuntimeError(f"git {args[0]} failed: {detail}")
    return result.stdout


@dataclass(frozen=True)
class ManagedWorktree:
    source: Path
    path: Path
    base: str

    @classmethod
    def create(cls, root, deadline=None):
        top = Path(git(root, "rev-parse", "--show-toplevel", deadline=deadline).decode("utf-8").strip()).resolve()
        if top != root:
            raise ValueError("--auto-worktree requires --root to be the repository root")
        base = git(root, "rev-parse", "--verify", "HEAD", deadline=deadline).decode("ascii").strip()
        parent = Path(tempfile.mkdtemp(prefix="agent-worktree-")).resolve()
        path = parent / "workspace"
        hooks = parent / "hooks"
        try:
            # An empty hooks directory avoids project checkout hooks while provisioning.
            hooks.mkdir()
            git(root, "-c", f"core.hooksPath={hooks}", "worktree", "add", "--detach", str(path), base, deadline=deadline)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            if path.exists():
                try:
                    git(root, "worktree", "remove", "--force", str(path), deadline=deadline)
                except Exception:
                    pass
            raise RuntimeError(f"could not provision worktree {path}: {exc}") from exc
        finally:
            if hooks.is_dir():
                hooks.rmdir()
            if not path.exists():
                try:
                    parent.rmdir()
                except OSError:
                    pass
        return cls(root, path, base)

    def collect_patch(self, tree=None, deadline=None):
        tree = tree or snapshot_tree(self.path, self.base, deadline)
        patch = git(
            self.path, "diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-color",
            "--src-prefix=a/", "--dst-prefix=b/", self.base, tree, "--", deadline=deadline,
        )
        with tempfile.NamedTemporaryFile(prefix="changes-", suffix=".patch", dir=self.path.parent, delete=False) as stream:
            stream.write(patch)
        return Path(stream.name)

    def remove_if_clean(self, deadline=None):
        if (not git(self.path, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching", deadline=deadline)
                and git(self.path, "rev-parse", "HEAD", deadline=deadline).decode("ascii").strip() == self.base):
            git(self.source, "worktree", "remove", str(self.path), deadline=deadline)
            try:
                self.path.parent.rmdir()
            except OSError:
                pass
            return True
        return False


def remaining(deadline, limit):
    if deadline is None:
        return limit
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise RuntimeError("overall dispatch budget exhausted")
    return min(seconds, limit)


def snapshot_tree(root, base, deadline=None):
    """Capture the candidate without altering either working index."""
    with tempfile.TemporaryDirectory(prefix="agent-index-") as directory:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(directory) / "index"))
        git(root, "read-tree", base, env=env, deadline=deadline)
        git(root, "add", "-A", "--", ".", env=env, deadline=deadline)
        return git(root, "write-tree", env=env, deadline=deadline).decode("ascii").strip()


def checkout_snapshot(root, tree, destination, deadline):
    with tempfile.TemporaryDirectory(prefix="agent-index-") as directory:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(directory) / "index"))
        git(root, "read-tree", tree, env=env, deadline=deadline)
        git(root, "checkout-index", "--all", "--prefix=" + destination.as_posix() + "/",
            env=env, deadline=deadline)


def diff_stat(worktree_path, base_commit, deadline=None):
    """Return `git diff --stat` from base_commit against a snapshot of the worktree."""
    path = Path(worktree_path).resolve(strict=True)
    tree = snapshot_tree(path, base_commit, deadline)
    return git(path, "diff", "--stat", base_commit, tree, "--", deadline=deadline).decode("utf-8", errors="replace").strip()


def apply_check(source_repo, patch_path, deadline=None):
    """Check whether a patch applies cleanly against source_repo HEAD without mutating files."""
    repo = Path(source_repo).resolve(strict=True)
    patch = Path(patch_path).resolve(strict=True)
    timeout = remaining(deadline, 60)
    result = subprocess.run(
        [resolve_git(), "apply", "--check", "--3way", str(patch)],
        cwd=repo, env=_clean_git_env(), capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout,
    )
    detail = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()[-1000:]
    return {"ok": result.returncode == 0, "exit_code": result.returncode, "detail": detail}


def remove_worktree(source_repo, worktree_path, force=False, deadline=None):
    """Remove a managed worktree (optionally forced) and clean empty wrapper directory."""
    repo = Path(source_repo).resolve(strict=True)
    path = Path(worktree_path).resolve()
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(str(path))
    git(repo, *args, deadline=deadline)
    try:
        path.parent.rmdir()
    except OSError:
        pass
    return not path.exists()


def _try_lock_nonblocking(stream):
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def gc_stale_sessions(session_root, max_age_hours=72):
    """Remove unlocked session JSON/lock files older than max_age_hours."""
    directory = Path(session_root)
    if not directory.is_dir():
        return []
    cutoff = time.time() - max(1.0, float(max_age_hours)) * 3600.0
    removed = []
    for json_file in sorted(directory.glob("*.json")):
        try:
            if json_file.stat().st_mtime >= cutoff:
                continue
        except OSError:
            continue
        lock_file = json_file.with_suffix(".lock")
        try:
            with lock_file.open("a+b") as stream:
                stream.seek(0)
                _try_lock_nonblocking(stream)
                # Re-check age while holding the exclusive lock to avoid deleting refreshed sessions.
                if json_file.is_file() and json_file.stat().st_mtime < cutoff:
                    json_file.unlink(missing_ok=True)
                    removed.append(json_file.stem)
        except OSError:
            continue
    return removed


def merge_patches_check(source_repo, patch_paths, deadline=None):
    """Test applying multiple patches sequentially inside a temporary detached worktree."""
    repo = Path(source_repo).resolve(strict=True)
    patches = [Path(p).resolve(strict=True) for p in (patch_paths or ())]
    if not patches:
        raise ValueError("merge_patches_check requires at least one patch path")
    temp_wt = ManagedWorktree.create(repo, deadline)
    results = []
    all_ok = True
    primary_exc = None
    try:
        for patch in patches:
            timeout = remaining(deadline, 60)
            proc = subprocess.run(
                [resolve_git(), "apply", "--3way", str(patch)],
                cwd=temp_wt.path,
                env=_clean_git_env(),
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
            )
            ok = proc.returncode == 0
            if not ok:
                all_ok = False
            detail = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()[-1000:]
            results.append({"patch": str(patch), "ok": ok, "exit_code": proc.returncode, "detail": detail})
            if not ok:
                break
        diff_summary = ""
        if all_ok:
            diff_summary = diff_stat(temp_wt.path, temp_wt.base, deadline)
        return {"ok": all_ok, "results": results, "diff_stat": diff_summary}
    except Exception as exc:
        primary_exc = exc
        raise
    finally:
        try:
            remove_worktree(repo, temp_wt.path, force=True)
        except Exception:
            if primary_exc is None:
                raise


def merge_patches_to_worktree(source_repo, patch_paths, *, keep_on_conflict=False, deadline=None):
    """Apply patches sequentially into a detached worktree, returning combined patch or conflict state."""
    repo = Path(source_repo).resolve(strict=True)
    patches = [Path(p).resolve(strict=True) for p in (patch_paths or ())]
    if not patches:
        raise ValueError("merge_patches_to_worktree requires at least one patch path")
    temp_wt = ManagedWorktree.create(repo, deadline)
    results = []
    all_ok = True
    failed_patch = None
    conflict_files = []
    primary_exc = None
    should_cleanup = True
    try:
        for idx, patch in enumerate(patches):
            timeout = remaining(deadline, 60)
            proc = subprocess.run(
                [resolve_git(), "apply", "--3way", str(patch)],
                cwd=temp_wt.path,
                env=_clean_git_env(),
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
            )
            ok = proc.returncode == 0
            detail = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()[-1000:]
            results.append({"patch": str(patch), "ok": ok, "exit_code": proc.returncode, "detail": detail})
            if not ok:
                all_ok = False
                failed_patch = str(patch)
                unmerged = git(temp_wt.path, "diff", "--name-only", "--diff-filter=U", deadline=deadline)
                conflict_files = [
                    line.decode("utf-8", errors="replace").strip()
                    for line in unmerged.splitlines()
                    if line.strip()
                ]
                should_cleanup = not keep_on_conflict
                return {
                    "ok": False,
                    "worktree": str(temp_wt.path) if keep_on_conflict else None,
                    "base_commit": temp_wt.base,
                    "failed_patch": failed_patch,
                    "remaining_patches": [str(p) for p in patches[idx:]],
                    "conflict_files": conflict_files,
                    "results": results,
                }
        combined_patch = temp_wt.collect_patch(deadline=deadline)
        stat = diff_stat(temp_wt.path, temp_wt.base, deadline)
        should_cleanup = False
        return {
            "ok": True,
            "worktree": str(temp_wt.path),
            "base_commit": temp_wt.base,
            "combined_patch": str(combined_patch),
            "diff_stat": stat,
            "results": results,
        }
    except Exception as exc:
        primary_exc = exc
        should_cleanup = True
        raise
    finally:
        if should_cleanup:
            try:
                remove_worktree(repo, temp_wt.path, force=True)
            except Exception:
                if primary_exc is None:
                    raise
