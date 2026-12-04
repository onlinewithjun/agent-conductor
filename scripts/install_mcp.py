"""Bootstrap installer and environment diagnostics for agent-conductor MCP."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any

try:
    import tomllib
except ImportError:  # Python 3.10 fallback
    tomllib = None

sys.dont_write_bytecode = True
_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from catalog import load_codex_catalog, resolve_codex_home
from routing import default_routes_path, load_routes

SERVER_TARGETS = {
    "orchestrator": {
        "codex_key": "agent_conductor",
        "agy_key": "agent-conductor",
        "script": "orchestrator_server.py",
        "needs_venv": True,
    },
    "consult": {
        "codex_key": "agent_conductor_consult",
        "agy_key": "agent-conductor-consult",
        "script": "consult_server.py",
        "needs_venv": False,
    },
}


def skill_root() -> Path:
    return Path(__file__).resolve().parents[1]


def venv_python(root: Path | None = None) -> Path:
    base = root or skill_root()
    if os.name == "nt":
        return base / ".venv" / "Scripts" / "python.exe"
    return base / ".venv" / "bin" / "python"


def _toml_str(value: str) -> str:
    has_control = any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
    if "'" not in value and not has_control:
        return f"'{value}'"
    out: list[str] = ['"']
    for ch in value:
        code = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\r":
            out.append("\\r")
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _format_codex_block(key: str, command: str, args: list[str], timeout_sec: int) -> str:
    args_toml = ", ".join(_toml_str(a) for a in args)
    return "\n".join([
        f"[mcp_servers.{key}]",
        f"command = {_toml_str(command)}",
        f"args = [{args_toml}]",
        f"tool_timeout_sec = {int(timeout_sec)}",
    ])


def _parse_toml_header(line: str) -> list[str] | None:
    stripped = line.lstrip()
    if not stripped.startswith("[") or stripped.startswith("[["):
        return None
    if tomllib is None:
        match = re.match(r"^\[\s*([^\]]+?)\s*\]\s*(?:#.*)?$", stripped)
        if not match:
            return None
        return [p.strip().strip("\"'") for p in match.group(1).split(".") if p.strip()]
    try:
        parsed = tomllib.loads(stripped)
    except ValueError:
        return None
    parts: list[str] = []
    cur: Any = parsed
    while isinstance(cur, dict) and len(cur) == 1:
        k, v = next(iter(cur.items()))
        parts.append(k)
        cur = v
    return parts if parts else None


def _scan_toml_sections(lines: list[str], key: str) -> list[tuple[int, int]]:
    """Find [start, end) line spans for [mcp_servers.<key>] skipping multiline strings and preserving trailing comments."""
    target_path = ["mcp_servers", key]
    spans: list[tuple[int, int]] = []
    in_triple: str | None = None
    in_target = False
    target_start = -1

    def _update_multiline_state(line_text: str) -> None:
        nonlocal in_triple
        i = 0
        n = len(line_text)
        while i < n:
            if in_triple is not None:
                if line_text.startswith(in_triple, i):
                    in_triple = None
                    i += 3
                elif in_triple == '"""' and line_text[i] == "\\":
                    i += 2
                else:
                    i += 1
                continue
            ch = line_text[i]
            if ch == "#":
                break
            if line_text.startswith('"""', i) or line_text.startswith("'''", i):
                in_triple = line_text[i : i + 3]
                i += 3
                continue
            if ch in ('"', "'"):
                quote = ch
                i += 1
                while i < n:
                    if quote == '"' and line_text[i] == "\\":
                        i += 2
                        continue
                    if line_text[i] == quote:
                        i += 1
                        break
                    i += 1
                continue
            i += 1

    for idx, line in enumerate(lines):
        if in_triple is not None:
            _update_multiline_state(line)
            continue
        header_parts = _parse_toml_header(line)
        if header_parts is not None:
            is_subtable = len(header_parts) > 2 and header_parts[:2] == target_path
            if header_parts == target_path:
                if not in_target:
                    in_target = True
                    target_start = idx
            elif in_target and not is_subtable:
                # Rewind past standalone comments/blank lines belonging to the next section.
                end = idx
                while end > target_start + 1 and (
                    not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")
                ):
                    end -= 1
                spans.append((target_start, end))
                in_target = False
                target_start = -1
        _update_multiline_state(line)

    if in_target:
        spans.append((target_start, len(lines)))
    return spans


def upsert_codex_toml(text: str, key: str, command: str, args: list[str], timeout_sec: int) -> str:
    """Insert or replace [mcp_servers.<key>] while preserving comments, strings, and other sections."""
    if tomllib is not None and text.strip():
        try:
            tomllib.loads(text)
        except ValueError as exc:
            raise ValueError(f"existing Codex TOML is invalid: {exc}") from exc

    block_lines = _format_codex_block(key, command, args, timeout_sec).splitlines()
    lines = text.splitlines()
    spans = _scan_toml_sections(lines, key)

    if spans:
        out: list[str] = []
        cursor = 0
        for idx, (start, end) in enumerate(spans):
            out.extend(lines[cursor:start])
            if idx == 0:
                out.extend(block_lines)
            cursor = end
        out.extend(lines[cursor:])
    else:
        out = list(lines)
        if out and out[-1].strip():
            out.append("")
        out.extend(block_lines)

    rendered = "\n".join(out).rstrip("\n") + "\n"
    if tomllib is not None:
        parsed = tomllib.loads(rendered)
        entry = (parsed.get("mcp_servers") or {}).get(key)
        if not isinstance(entry, dict) or entry.get("command") != command or entry.get("args") != args:
            raise RuntimeError("TOML validation check failed after upsert")
    return rendered


def remove_codex_toml(text: str, key: str) -> tuple[str, bool]:
    if tomllib is not None and text.strip():
        try:
            tomllib.loads(text)
        except ValueError as exc:
            raise ValueError(f"existing Codex TOML is invalid: {exc}") from exc

    lines = text.splitlines()
    spans = _scan_toml_sections(lines, key)
    if not spans:
        rendered = "\n".join(lines).strip("\n")
        return (rendered + "\n" if rendered else ""), False

    out: list[str] = []
    cursor = 0
    for start, end in spans:
        out.extend(lines[cursor:start])
        cursor = end
    out.extend(lines[cursor:])
    rendered = "\n".join(out).strip("\n")
    final_text = rendered + "\n" if rendered else ""
    if tomllib is not None and final_text:
        tomllib.loads(final_text)
    return final_text, True


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for k, v in pairs:
        if k in result:
            raise ValueError(f"duplicate JSON key detected: {k!r}")
        result[k] = v
    return result


def _assert_not_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing to overwrite symlinked config file: {path}")


def _atomic_write_text(path: Path, content: str) -> None:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            tmp_path = Path(stream.name)
            stream.write(content)
        tmp_path.replace(path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _atomic_write_with_backup(path: Path, content: str) -> Path | None:
    _assert_not_symlink(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if path.is_file():
        backup = path.with_name(path.name + ".bak")
        _assert_not_symlink(backup)
        existing_bytes = path.read_bytes()
        tmp_bak: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as stream:
                tmp_bak = Path(stream.name)
                stream.write(existing_bytes)
            tmp_bak.replace(backup)
        finally:
            if tmp_bak is not None:
                tmp_bak.unlink(missing_ok=True)
    _atomic_write_text(path, content)
    return backup


def _codex_config_path(scope: str, project_root: Path | None, codex_home: Path | None = None) -> Path:
    if scope == "project":
        root = (project_root or Path.cwd()).resolve()
        return root / ".codex" / "config.toml"
    return resolve_codex_home(codex_home) / "config.toml"


def _agy_config_path(scope: str, project_root: Path | None, gemini_home: Path | None = None) -> Path:
    if scope == "project":
        root = (project_root or Path.cwd()).resolve()
        return root / ".agents" / "mcp_config.json"
    if gemini_home is not None:
        return gemini_home / "mcp_config.json"
    config_dir = Path.home() / ".gemini" / "config"
    antigravity_dir = Path.home() / ".gemini" / "antigravity"
    if (config_dir / "mcp_config.json").is_file() or (
        config_dir.is_dir() and not (antigravity_dir / "mcp_config.json").is_file()
    ):
        return config_dir / "mcp_config.json"
    return antigravity_dir / "mcp_config.json"


def _resolve_command_and_script(server: str, root: Path, *, dry_run: bool) -> tuple[str, str]:
    meta = SERVER_TARGETS[server]
    script_path = str((root / "scripts" / meta["script"]).resolve())
    if meta["needs_venv"]:
        vp = venv_python(root)
        if vp.is_file():
            return str(vp.resolve()), script_path
        if not dry_run:
            raise FileNotFoundError(
                f"virtual environment Python not found at {vp}; run "
                "`py -m venv .venv && .venv\\Scripts\\python.exe -m pip install -e .` first"
            )
        return str(vp), script_path
    return str(Path(sys.executable).resolve()), script_path


def run_install(
    *,
    target: str = "all",
    scope: str = "global",
    project_root: Path | None = None,
    server: str = "orchestrator",
    timeout_sec: int = 420,
    dry_run: bool = False,
    root: Path | None = None,
    codex_home: Path | None = None,
    gemini_home: Path | None = None,
) -> dict[str, Any]:
    sroot = (root or skill_root()).resolve()
    meta = SERVER_TARGETS[server]
    command, script_path = _resolve_command_and_script(server, sroot, dry_run=dry_run)
    staged: list[tuple[dict[str, Any], Path, str]] = []

    if target in ("all", "codex"):
        cfg_path = _codex_config_path(scope, project_root, codex_home=codex_home)
        _assert_not_symlink(cfg_path)
        existing = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
        updated = upsert_codex_toml(existing, meta["codex_key"], command, [script_path], timeout_sec)
        info = {
            "target": "codex",
            "path": str(cfg_path),
            "key": meta["codex_key"],
            "dry_run": dry_run,
            "backup": None,
            "preview": _format_codex_block(meta["codex_key"], command, [script_path], timeout_sec),
        }
        staged.append((info, cfg_path, updated))

    if target in ("all", "antigravity"):
        cfg_path = _agy_config_path(scope, project_root, gemini_home=gemini_home)
        _assert_not_symlink(cfg_path)
        data: dict[str, Any] = {}
        if cfg_path.is_file():
            raw = cfg_path.read_text(encoding="utf-8").strip()
            if raw:
                loaded = json.loads(raw, object_pairs_hook=_reject_duplicate_json_keys)
                if not isinstance(loaded, dict):
                    raise ValueError(f"expected JSON object in {cfg_path}")
                data = loaded
        servers = data.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError(f"expected 'mcpServers' object in {cfg_path}")
        entry = {"command": command, "args": [script_path], "timeoutSeconds": int(timeout_sec)}
        servers[meta["agy_key"]] = entry
        rendered = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        info = {
            "target": "antigravity",
            "path": str(cfg_path),
            "key": meta["agy_key"],
            "dry_run": dry_run,
            "backup": None,
            "preview": entry,
            "cli_hint": f'agy mcp add {meta["agy_key"]} -- "{command}" "{script_path}"',
        }
        staged.append((info, cfg_path, rendered))

    changes: list[dict[str, Any]] = []
    committed_paths: list[str] = []
    for info, cfg_path, content in staged:
        if not dry_run:
            try:
                backup = _atomic_write_with_backup(cfg_path, content)
                info["backup"] = str(backup) if backup else None
                committed_paths.append(str(cfg_path))
            except Exception as exc:
                raise RuntimeError(
                    f"failed writing {cfg_path} (already committed: {committed_paths}): {exc}"
                ) from exc
        changes.append(info)

    return {"status": "ok", "action": "install", "server": server, "scope": scope, "changes": changes}


def run_uninstall(
    *,
    target: str = "all",
    scope: str = "global",
    project_root: Path | None = None,
    server: str = "orchestrator",
    dry_run: bool = False,
    codex_home: Path | None = None,
    gemini_home: Path | None = None,
) -> dict[str, Any]:
    meta = SERVER_TARGETS[server]
    staged: list[tuple[dict[str, Any], Path | None, str | None]] = []

    if target in ("all", "codex"):
        cfg_path = _codex_config_path(scope, project_root, codex_home=codex_home)
        _assert_not_symlink(cfg_path)
        removed = False
        updated: str | None = None
        if cfg_path.is_file():
            updated, removed = remove_codex_toml(cfg_path.read_text(encoding="utf-8"), meta["codex_key"])
        info = {
            "target": "codex", "path": str(cfg_path), "key": meta["codex_key"],
            "removed": removed, "dry_run": dry_run, "backup": None,
        }
        staged.append((info, cfg_path if removed else None, updated if removed else None))

    if target in ("all", "antigravity"):
        cfg_path = _agy_config_path(scope, project_root, gemini_home=gemini_home)
        _assert_not_symlink(cfg_path)
        removed = False
        rendered: str | None = None
        if cfg_path.is_file():
            raw = cfg_path.read_text(encoding="utf-8").strip()
            if raw:
                data = json.loads(raw, object_pairs_hook=_reject_duplicate_json_keys)
                servers = data.get("mcpServers") if isinstance(data, dict) else None
                if isinstance(servers, dict) and meta["agy_key"] in servers:
                    del servers[meta["agy_key"]]
                    removed = True
                    rendered = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        info = {
            "target": "antigravity", "path": str(cfg_path), "key": meta["agy_key"],
            "removed": removed, "dry_run": dry_run, "backup": None,
        }
        staged.append((info, cfg_path if removed else None, rendered if removed else None))

    changes: list[dict[str, Any]] = []
    committed_paths: list[str] = []
    for info, cfg_path, content in staged:
        if not dry_run and cfg_path is not None and content is not None:
            try:
                backup = _atomic_write_with_backup(cfg_path, content)
                info["backup"] = str(backup) if backup else None
                committed_paths.append(str(cfg_path))
            except Exception as exc:
                raise RuntimeError(
                    f"failed updating {cfg_path} (already committed: {committed_paths}): {exc}"
                ) from exc
        changes.append(info)

    return {"status": "ok", "action": "uninstall", "server": server, "scope": scope, "changes": changes}


def run_doctor(
    *,
    root: Path | None = None,
    codex_home: Path | None = None,
    gemini_home: Path | None = None,
    project_root: Path | None = None,
) -> dict[str, Any]:
    sroot = (root or skill_root()).resolve()
    vp = venv_python(sroot)
    venv_ok = False
    sdk_detail = "venv python not found"
    if vp.is_file():
        try:
            probe = subprocess.run(
                [str(vp), "-c", "import mcp.server.mcpserver, acp; print('OK')"],
                capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=15,
            )
            venv_ok = probe.returncode == 0 and "OK" in probe.stdout
            sdk_detail = "mcp + acp ready" if venv_ok else (probe.stderr.strip()[-200:] or "import failed")
        except (OSError, subprocess.SubprocessError) as exc:
            sdk_detail = str(exc)

    routes_ok = False
    roles_detail = ""
    try:
        loaded = load_routes()
        routes_ok = len(loaded) > 0
        roles_detail = f"{len(loaded)} roles loaded ({default_routes_path().name})"
    except Exception as exc:
        roles_detail = str(exc)

    catalog = load_codex_catalog(codex_home=codex_home)
    codex_global = _codex_config_path("global", project_root, codex_home=codex_home)
    agy_global = _agy_config_path("global", project_root, gemini_home=gemini_home)
    codex_registered = False
    if codex_global.is_file() and tomllib is not None:
        try:
            parsed = tomllib.loads(codex_global.read_text(encoding="utf-8", errors="ignore"))
            codex_registered = "agent_conductor" in (parsed.get("mcp_servers") or {})
        except ValueError:
            codex_registered = False
    agy_registered = False
    if agy_global.is_file():
        try:
            agy_data = json.loads(agy_global.read_text(encoding="utf-8"))
            agy_registered = "agent-conductor" in (agy_data.get("mcpServers") or {})
        except Exception:
            agy_registered = False

    tools = {name: shutil.which(name) for name in ("git", "agy", "codex")}
    healthy = sys.version_info >= (3, 10) and venv_ok and routes_ok and bool(tools["git"])
    return {
        "healthy": healthy,
        "python": sys.version.split()[0],
        "skill_root": str(sroot),
        "venv_python": str(vp),
        "venv_ready": venv_ok,
        "venv_detail": sdk_detail,
        "routes_valid": routes_ok,
        "routes_detail": roles_detail,
        "codex_catalog_models": len(catalog),
        "cli_tools": {k: bool(v) for k, v in tools.items()},
        "registrations": {
            "codex_global": {"path": str(codex_global), "registered": codex_registered},
            "antigravity_global": {"path": str(agy_global), "registered": agy_registered},
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    doc_p = sub.add_parser("doctor", help="Check local runtime, SDKs, catalogs, and MCP registrations")
    doc_p.add_argument("--json", action="store_true", help="Emit machine-readable JSON")

    for name in ("install", "uninstall"):
        p = sub.add_parser(name, help=f"{name.title()} MCP server entry in Codex / Antigravity config")
        p.add_argument("--target", choices=("all", "codex", "antigravity"), default="all")
        p.add_argument("--scope", choices=("global", "project"), default="global")
        p.add_argument("--project-root", type=Path)
        p.add_argument("--server", choices=tuple(SERVER_TARGETS), default="orchestrator")
        if name == "install":
            p.add_argument("--timeout", type=int, default=420)
        p.add_argument("--dry-run", action="store_true")

    args = parser.parse_args()
    if args.cmd == "doctor":
        report = run_doctor()
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(f"Python: {report['python']} | Skill root: {report['skill_root']}")
            print(f"Venv SDKs: {'PASS' if report['venv_ready'] else 'FAIL'} ({report['venv_detail']})")
            print(f"Role routes: {'PASS' if report['routes_valid'] else 'FAIL'} ({report['routes_detail']})")
            print(f"Codex catalog models: {report['codex_catalog_models']}")
            print(f"CLI tools: {report['cli_tools']}")
            print(
                f"Registered (global): codex={report['registrations']['codex_global']['registered']}, "
                f"antigravity={report['registrations']['antigravity_global']['registered']}"
            )
        return 0 if report["healthy"] else 1

    if args.cmd == "install":
        res = run_install(
            target=args.target,
            scope=args.scope,
            project_root=args.project_root,
            server=args.server,
            timeout_sec=args.timeout,
            dry_run=args.dry_run,
        )
    else:
        res = run_uninstall(
            target=args.target,
            scope=args.scope,
            project_root=args.project_root,
            server=args.server,
            dry_run=args.dry_run,
        )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
