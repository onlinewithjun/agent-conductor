"""Token-budget-aware repository context packer for reviews and consultations."""
import ast
from fnmatch import fnmatch
import os
from pathlib import Path
import re
import stat
import subprocess

from worktree import resolve_git

DEFAULT_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "dist",
    "build",
    "target",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".agent-handoff",
}

DEFAULT_SKIP_FILES = {
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "Cargo.lock",
    "poetry.lock",
    "uv.lock",
}

_LANG_MAP = {
    ".py": "python",
    ".js": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".jsx": "jsx",
    ".json": "json",
    ".md": "markdown",
    ".toml": "toml",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".rs": "rust",
    ".go": "go",
    ".ps1": "powershell",
    ".sh": "bash",
    ".sql": "sql",
    ".html": "html",
    ".css": "css",
}


def _discover_files(root: Path) -> list[str]:
    try:
        top = subprocess.run(
            [resolve_git(), "rev-parse", "--is-inside-work-tree"],
            cwd=root,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
        if top.returncode == 0 and top.stdout.strip() == b"true":
            listed = subprocess.run(
                [resolve_git(), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                cwd=root,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=15,
            )
            if listed.returncode == 0:
                items = [p.decode("utf-8", errors="replace").replace("\\", "/") for p in listed.stdout.split(b"\0") if p]
                return sorted(set(items))
    except (OSError, subprocess.SubprocessError):
        pass

    discovered: list[str] = []
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in DEFAULT_SKIP_DIRS)
        rel_dir = Path(current).relative_to(root)
        for name in sorted(files):
            rel_path = (rel_dir / name).as_posix() if str(rel_dir) != "." else name
            discovered.append(rel_path)
    return discovered


def _matches_any(rel_path: str, patterns: list[str] | tuple[str, ...]) -> bool:
    name = Path(rel_path).name
    return any(fnmatch(rel_path, pat) or fnmatch(name, pat) for pat in patterns)


def _is_focus(rel_path: str, focus_prefixes: list[str]) -> bool:
    for prefix in focus_prefixes:
        clean = prefix.strip("/").replace("\\", "/")
        if not clean:
            continue
        if rel_path == clean or rel_path.startswith(clean + "/"):
            return True
    return False


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        st = os.lstat(path)
        return bool(os.name == "nt" and (getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))
    except OSError:
        return True


def _is_safe_repo_file(root_path: Path, rel: str) -> bool:
    rel_path = Path(rel)
    if rel_path.is_absolute() or ".." in rel_path.parts or not rel_path.parts:
        return False
    cur = root_path
    for part in rel_path.parts:
        cur = cur / part
        if _is_reparse_or_symlink(cur):
            return False
    try:
        resolved = cur.resolve(strict=True)
        return resolved.is_file() and resolved.is_relative_to(root_path)
    except OSError:
        return False


def _read_text_if_valid(root_path: Path, rel: str) -> str | None:
    if not _is_safe_repo_file(root_path, rel):
        return None
    path = root_path / rel
    try:
        with path.open("rb") as stream:
            head = stream.read(4096)
        if b"\x00" in head:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _format_numbered(text: str, max_file_chars: int) -> tuple[str, bool]:
    truncated = False
    body = text
    if len(body) > max_file_chars:
        body = body[:max_file_chars]
        truncated = True
    lines = body.splitlines()
    numbered = "\n".join(f"{idx}: {line}" for idx, line in enumerate(lines, start=1))
    if truncated:
        numbered += "\n... [file truncated]"
    return numbered, truncated


_JS_TS_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:function\s+([A-Za-z_$][\w$]*)|"
    r"class\s+([A-Za-z_$][\w$]*)|interface\s+([A-Za-z_$][\w$]*)|type\s+([A-Za-z_$][\w$]*)\s*=|"
    r"(?:const|let)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>)"
)
_GO_RE = re.compile(r"^\s*(?:func\s+(?:\([^)]+\)\s*)?([A-Za-z_]\w*)|type\s+([A-Za-z_]\w*)\s+(?:struct|interface))")
_RUST_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|struct|enum|trait|impl)\s+([A-Za-z_]\w*)")
_C_JAVA_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|static|final|abstract|inline|virtual)\s+)*"
    r"(?:class|struct|interface|enum)\s+([A-Za-z_]\w*)"
)
_MD_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")


def extract_symbols(rel_path: str, text: str, max_symbols: int = 40) -> list[str]:
    """Extract compact line-numbered symbol signatures for RepoMap."""
    suffix = Path(rel_path).suffix.lower()
    symbols: list[str] = []

    if suffix == ".py":
        try:
            tree = ast.parse(text)
            for node in tree.body:
                if isinstance(node, ast.ClassDef):
                    symbols.append(f"L{node.lineno} class {node.name}")
                    for child in node.body:
                        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            prefix = "async def" if isinstance(child, ast.AsyncFunctionDef) else "def"
                            args = [a.arg for a in child.args.args[:5]]
                            sig = ", ".join(args) + (", ..." if len(child.args.args) > 5 else "")
                            symbols.append(f"L{child.lineno}   {prefix} {child.name}({sig})")
                        if len(symbols) >= max_symbols:
                            break
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                    args = [a.arg for a in node.args.args[:5]]
                    sig = ", ".join(args) + (", ..." if len(child_args := node.args.args) > 5 else "")
                    symbols.append(f"L{node.lineno} {prefix} {node.name}({sig})")
                if len(symbols) >= max_symbols:
                    break
            return symbols[:max_symbols]
        except SyntaxError:
            pass

    pattern = None
    if suffix in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
        pattern = _JS_TS_RE
    elif suffix == ".go":
        pattern = _GO_RE
    elif suffix == ".rs":
        pattern = _RUST_RE
    elif suffix in (".java", ".c", ".h", ".cpp", ".hpp", ".cc"):
        pattern = _C_JAVA_RE

    if pattern is not None:
        for lineno, line in enumerate(text.splitlines(), start=1):
            match = pattern.match(line)
            if match:
                name = next((g for g in match.groups() if g), None)
                if name:
                    symbols.append(f"L{lineno} {line.strip()[:80]}")
                    if len(symbols) >= max_symbols:
                        break
        return symbols

    if suffix == ".md":
        for lineno, line in enumerate(text.splitlines(), start=1):
            match = _MD_HEADING_RE.match(line)
            if match:
                symbols.append(f"L{lineno} {match.group(1)} {match.group(2)[:70]}")
                if len(symbols) >= max_symbols:
                    break
    return symbols


def pack_repository(
    root: Path | str,
    *,
    focus_paths: list[str] | None = None,
    include_globs: list[str] | None = None,
    exclude_globs: list[str] | None = None,
    max_chars: int = 120_000,
    max_file_chars: int = 24_000,
    include_repomap: bool = True,
    max_repomap_chars: int = 12_000,
) -> dict:
    """Pack relevant repository text files into a structured, budget-bounded bundle."""
    root_path = Path(root).resolve(strict=True)
    if not root_path.is_dir():
        raise ValueError("root must be a directory")
    if max_chars < 500:
        raise ValueError("max_chars must be at least 500")

    all_files = _discover_files(root_path)
    filtered: list[str] = []
    for rel in all_files:
        parts = Path(rel).parts
        if any(part in DEFAULT_SKIP_DIRS for part in parts):
            continue
        if Path(rel).name in DEFAULT_SKIP_FILES:
            continue
        if include_globs and not _matches_any(rel, include_globs):
            continue
        if exclude_globs and _matches_any(rel, exclude_globs):
            continue
        filtered.append(rel)

    focus = [p.replace("\\", "/") for p in (focus_paths or [])]
    ordered = sorted(filtered, key=lambda rel: (0 if _is_focus(rel, focus) else 1, rel))

    tree_lines = ordered[:250]
    tree = "\n".join(tree_lines)
    if len(ordered) > 250:
        tree += f"\n... ({len(ordered) - 250} more files)"

    header = f"## Repository Tree ({len(ordered)} candidate files)\n```\n{tree}\n```\n"
    if len(header) > max_chars:
        header = header[: max_chars - 24] + "\n```\n[truncated]\n"

    texts_by_rel: list[tuple[str, str]] = []
    repomap_lines: list[str] = []
    repomap_chars = 0
    repomap_budget = min(max_repomap_chars, max(400, max_chars // 4))
    repomap_truncated = False
    files_skipped = 0

    for rel in ordered:
        text = _read_text_if_valid(root_path, rel)
        if text is None:
            files_skipped += 1
            continue
        texts_by_rel.append((rel, text))
        if include_repomap and not repomap_truncated:
            syms = extract_symbols(rel, text)
            if syms:
                file_entry = [f"{rel}:", *(f"  {sym}" for sym in syms)]
                entry_len = sum(len(line) + 1 for line in file_entry)
                if repomap_chars + entry_len > repomap_budget - 30:
                    repomap_truncated = True
                else:
                    repomap_lines.extend(file_entry)
                    repomap_chars += entry_len

    repomap_str = ""
    repomap_section = ""
    if include_repomap and repomap_lines:
        body = "\n".join(repomap_lines)
        if repomap_truncated:
            body += "\n... [repomap truncated]"
        repomap_str = body
        repomap_section = f"\n## Symbol RepoMap\n```\n{body}\n```\n"

    chunks = [header]
    used_chars = len(header)
    if repomap_section and (used_chars + len(repomap_section)) <= max_chars:
        chunks.append(repomap_section)
        used_chars += len(repomap_section)

    files_included: list[str] = []
    truncated = repomap_truncated

    for idx, (rel, text) in enumerate(texts_by_rel):
        numbered, file_trunc = _format_numbered(text, max_file_chars=max_file_chars)
        lang = _LANG_MAP.get(Path(rel).suffix.lower(), "")
        block = f"\n### {rel}\n```{lang}\n{numbered}\n```\n"
        if used_chars + len(block) > max_chars:
            remaining_space = max_chars - used_chars
            if not files_included and remaining_space > 80:
                snippet = block[: remaining_space - 20] + "\n```\n[truncated]"
                chunks.append(snippet)
                used_chars += len(snippet)
                files_included.append(rel)
                files_skipped += len(texts_by_rel) - idx - 1
            else:
                files_skipped += len(texts_by_rel) - idx
            truncated = True
            break
        chunks.append(block)
        used_chars += len(block)
        files_included.append(rel)
        if file_trunc:
            truncated = True

    content = "".join(chunks)
    return {
        "root": str(root_path),
        "content": content,
        "tree": tree,
        "repomap": repomap_str,
        "files_included": files_included,
        "files_skipped": files_skipped,
        "total_chars": len(content),
        "estimated_tokens": max(1, len(content) // 4),
        "truncated": truncated,
    }
