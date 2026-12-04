"""Bounded, concurrent stdio MCP server for text-only consultations."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Event, Lock

sys.dont_write_bytecode = True

from workers import AGY_EFFORTS, CODEX_EFFORTS, DEFAULT_CODEX_EFFORT, DEFAULT_TIMEOUT, Worker, ensure_parent, run_worker

PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_MATERIAL = 64000
MAX_CONCURRENT = 4
TOOL_PROVIDERS = {"consult": "codex", "consult_antigravity": "agy"}


def tools(timeout):
    return [
        {
            "name": name,
            "description": f"Run one {provider} worker on supplied text in an isolated temporary directory. Do not send secrets.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "model": {"type": "string"},
                    "material": {"type": "string", "minLength": 1, "maxLength": MAX_MATERIAL},
                    **({"codex_profile": {"type": "string", "description": "Local Codex profile for this route."}}
                       if provider == "codex" else {}),
                    "timeout_sec": {
                        "type": "integer", "minimum": 30, "maximum": 900,
                        "description": f"Per-call worker timeout, default {timeout}s.",
                    },
                    "effort": {
                        "type": "string", "enum": list(CODEX_EFFORTS if provider == "codex" else AGY_EFFORTS),
                        "description": (f"Defaults to {DEFAULT_CODEX_EFFORT}." if provider == "codex"
                                        else "Defaults to the selected Antigravity model's effort."),
                    },
                },
                "required": ["model", "material"],
                "additionalProperties": False,
            },
        }
        for name, provider in TOOL_PROVIDERS.items()
    ]


def tool_error(message):
    return {"isError": True, "content": [{"type": "text", "text": message}]}


def consult(params, default_timeout, cancelled):
    try:
        ensure_parent()
        provider = TOOL_PROVIDERS[params["name"]]
        arguments = params["arguments"]
        allowed = {"model", "material", "effort", "timeout_sec"}
        if provider == "codex":
            allowed.add("codex_profile")
        if not isinstance(arguments, dict) or arguments.keys() - allowed:
            raise ValueError("unexpected consultation arguments")
        model, material = arguments["model"], arguments["material"]
        effort, timeout = arguments.get("effort"), arguments.get("timeout_sec", default_timeout)
        profile = arguments.get("codex_profile")
        if "codex_profile" in arguments and not isinstance(profile, str):
            raise ValueError("codex_profile must be a profile name")
        if (not isinstance(model, str) or not isinstance(material, str) or not material.strip()
                or len(material) > MAX_MATERIAL or type(timeout) is not int or not 30 <= timeout <= 900
                or ("effort" in arguments and not isinstance(effort, str))):
            raise ValueError(f"expected model, 1..{MAX_MATERIAL} characters of material, and timeout_sec in 30..900")
        with tempfile.TemporaryDirectory(prefix="agent-consult-", ignore_cleanup_errors=True) as directory:
            worker = Worker(provider, model, Path(directory), timeout=timeout, effort=effort, context_only=True,
                            codex_profile=profile)
            receipt = run_worker(worker, material, cancel=cancelled)
        return {"content": [{"type": "text", "text": json.dumps(receipt, ensure_ascii=False)}]}
    except (KeyError, TypeError, RuntimeError, OSError, ValueError) as exc:
        return tool_error(str(exc))


def valid_id(value):
    return type(value) in (str, int)


class Server:
    def __init__(self, timeout, pool):
        self.timeout = timeout
        self.pool = pool
        self.pending = {}
        self.lock = Lock()

    @staticmethod
    def send(request_id, *, result=None, error=None):
        payload = {"jsonrpc": "2.0", "id": request_id}
        if error:
            payload["error"] = error
        else:
            payload["result"] = result
        sys.stdout.write(json.dumps(payload) + "\n")
        sys.stdout.flush()

    def respond(self, request_id, *, result=None, code=None, message=None):
        with self.lock:
            self.send(request_id, result=result, error={"code": code, "message": message} if code else None)

    def run_call(self, request_id, params, cancelled):
        try:
            result = consult(params, self.timeout, cancelled)
        except Exception as exc:
            print(f"consultation internal error: {type(exc).__name__}", file=sys.stderr)
            result = tool_error("consultation internal error")
        with self.lock:
            self.pending.pop(request_id, None)
            if not cancelled.is_set():
                self.send(request_id, result=result)

    def handle(self, request):
        request_id = request.get("id") if isinstance(request, dict) else None
        if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
                or not isinstance(request.get("method"), str)
                or ("id" in request and not valid_id(request_id))):
            self.respond(None, code=-32600, message="Invalid request")
            return
        method = request["method"]
        params = request.get("params", {})
        if "id" not in request:
            if method == "notifications/cancelled" and isinstance(params, dict):
                cancel_id = params.get("requestId")
                with self.lock:
                    if valid_id(cancel_id) and cancel_id in self.pending:
                        self.pending[cancel_id].set()
            return
        if not isinstance(params, dict):
            self.respond(request_id, code=-32602, message="Expected object params")
        elif method == "initialize":
            version = params.get("protocolVersion")
            self.respond(request_id, result={
                "protocolVersion": version if version in PROTOCOLS else PROTOCOLS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "project-agent-consult", "version": "1.2.0"},
            })
        elif method == "ping":
            self.respond(request_id, result={})
        elif method == "tools/list":
            self.respond(request_id, result={"tools": tools(self.timeout)})
        elif method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or name not in TOOL_PROVIDERS:
                self.respond(request_id, code=-32602, message="Unknown consultation tool")
                return
            with self.lock:
                if request_id in self.pending:
                    self.send(None, error={"code": -32600, "message": "Duplicate active request ID"})
                elif len(self.pending) >= MAX_CONCURRENT:
                    self.send(request_id, result=tool_error("consultation server busy; retry after an active call finishes"))
                else:
                    cancelled = self.pending[request_id] = Event()
                    self.pool.submit(self.run_call, request_id, params, cancelled)
        else:
            self.respond(request_id, code=-32601, message="Unsupported method")

    def cancel_all(self):
        with self.lock:
            for cancelled in self.pending.values():
                cancelled.set()


def main():
    ensure_parent()
    timeout = int(os.environ.get("AGENT_CONSULT_TIMEOUT_SEC", str(DEFAULT_TIMEOUT)))
    if not 30 <= timeout <= 900:
        raise ValueError("AGENT_CONSULT_TIMEOUT_SEC must be between 30 and 900")
    sys.stdout.reconfigure(encoding="utf-8")
    with ThreadPoolExecutor(max_workers=MAX_CONCURRENT) as pool:
        server = Server(timeout, pool)
        try:
            for line in sys.stdin.buffer:
                try:
                    request = json.loads(line.decode("utf-8"))
                except ValueError:
                    server.respond(None, code=-32700, message="Parse error")
                    continue
                server.handle(request)
        finally:
            server.cancel_all()


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)

