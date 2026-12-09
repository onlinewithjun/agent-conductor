import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from catalog import CallLedger, load_codex_catalog, model_vendor, validate_effort_against_catalog
from delegate import prepare_repair_prompt, run_delegate
from workers import Worker, WorkerFailure
from worktree import ManagedWorktree, apply_check, diff_stat, gc_stale_sessions, git, remove_worktree

HAS_ACP = importlib.util.find_spec("acp") is not None
HAS_MCP = importlib.util.find_spec("mcp") is not None


class CatalogAndLedgerTests(unittest.TestCase):
    def test_catalog_validates_supported_efforts_and_vendors(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / "cc-switch-model-catalog.json").write_text(
                json.dumps({
                    "models": [
                        {
                            "slug": "gw/qwen4-max",
                            "supported_reasoning_levels": [{"effort": "none"}, {"effort": "low"}, {"effort": "high"}, {"effort": "xhigh"}],
                        },
                        {
                            "slug": "gw/moonshot/kimi-k3.1-pro",
                            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}, {"effort": "max"}],
                        },
                    ]
                }),
                encoding="utf-8",
            )
            catalog = load_codex_catalog(codex_home=home)
            self.assertEqual(catalog["gw/qwen4-max"], {"none", "low", "high", "xhigh"})
            validate_effort_against_catalog("codex", "gw/qwen4-max", "high", catalog=catalog)
            with self.assertRaisesRegex(ValueError, "does not support effort 'medium'"):
                validate_effort_against_catalog("codex", "gw/qwen4-max", "medium", catalog=catalog)

        self.assertEqual(model_vendor("agy", "claude-opus-5-5-high"), "anthropic")
        self.assertEqual(model_vendor("agy", "gemini-4-carbon-high"), "google")
        self.assertEqual(model_vendor("codex", "gpt-6.2-sol"), "openai")
        self.assertEqual(model_vendor("codex", "gw/zhipu/glm-5.4"), "zhipu")
        self.assertEqual(model_vendor("codex", "gw/upstream-a/deepseek-v4.1-flash"), "deepseek")
        self.assertEqual(model_vendor("codex", "gw/dashscope/kimi-k3.1-pro"), "moonshot")

    def test_call_ledger_records_and_formats_division(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger_file = Path(directory) / "calls.jsonl"
            ledger = CallLedger(ledger_file)
            ledger.record(
                provider="codex",
                transport="codex-app-server",
                model="gpt-6.2-sol",
                effort="medium",
                codex_profile="direct",
                role="review",
                status="done",
                duration_sec=3.45,
                usage={"input_tokens": 120, "output_tokens": 45},
                session_id="thread-1",
                task_summary="cross-vendor review",
            )
            md = ledger.format_division_markdown()
            self.assertIn("gpt-6.2-sol（codex/codex-app-server@direct，推理档位：medium） — cross-vendor review", md)
            lines = ledger_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["session_id"], "thread-1")


class WorktreeAndDelegateTests(unittest.TestCase):
    def test_worktree_diff_stat_apply_check_remove_and_session_gc(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            origin = root / "repo"
            origin.mkdir()
            git(origin, "init", "-q")
            (origin / "app.py").write_text("x = 1\n", encoding="utf-8")
            git(origin, "add", ".")
            git(origin, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "init")

            make_temp = tempfile.mkdtemp
            with patch("worktree.tempfile.mkdtemp", side_effect=lambda **opts: make_temp(dir=root, **opts)):
                wt = ManagedWorktree.create(origin)
            (wt.path / "app.py").write_text("x = 2\n", encoding="utf-8")
            stat = diff_stat(wt.path, wt.base)
            self.assertIn("app.py", stat)
            patch_file = wt.collect_patch()
            self.assertTrue(apply_check(origin, patch_file)["ok"])

            (origin / "app.py").write_text("x = 999\n", encoding="utf-8")
            conflict = apply_check(origin, patch_file)
            self.assertFalse(conflict["ok"])

            self.assertTrue(remove_worktree(origin, wt.path, force=True))
            self.assertFalse(wt.path.exists())

            sessions = root / "sessions"
            sessions.mkdir()
            old_json = sessions / "old-session.json"
            fresh_json = sessions / "fresh-session.json"
            old_json.write_text("{}", encoding="utf-8")
            fresh_json.write_text("{}", encoding="utf-8")
            stale_ts = time.time() - 100 * 3600
            os.utime(old_json, (stale_ts, stale_ts))
            removed = gc_stale_sessions(sessions, max_age_hours=72)
            self.assertEqual(removed, ["old-session"])
            self.assertFalse(old_json.exists())
            self.assertTrue(fresh_json.exists())

    def test_prepare_repair_prompt_sanitizes_temp_paths_and_runs_multiple_repairs(self):
        prompt = prepare_repair_prompt(
            {"exit_code": 1, "output_tail": "C:\\temp\\agent-verify-xyz\\candidate\nAssertionError: expected 4 got 3"},
            ["tests/test_app.py"],
            include_feedback=True,
            extra_roots=("C:\\temp\\agent-verify-xyz\\candidate",),
        )
        self.assertNotIn("agent-verify-", prompt)
        self.assertIn("AssertionError: expected 4 got 3", prompt)


@unittest.skipUnless(HAS_ACP, "agent-client-protocol package not installed")
class AcpPoolTests(unittest.TestCase):
    def test_acp_pool_runs_turn_configures_model_and_enforces_context_only(self):
        from collections import deque
        from acp.schema import (
            AgentMessageChunk,
            PermissionOption,
            TextContentBlock,
            ToolCallStart,
            UsageUpdate,
        )
        from acp_pool import AcpWorkerPool, _AcpConnEntry, _OrchestratorAcpClient, _policy_key, _split_acp_model_and_effort

        w = Worker("agy", "gemini-4-hydrogen-low", Path.cwd(), context_only=True)
        w_ro = Worker("agy", "gemini-4-hydrogen-low", Path.cwd(), context_only=False, write=False)
        w_wr = Worker("agy", "gemini-4-hydrogen-low", Path.cwd(), context_only=False, write=True)
        self.assertEqual((_policy_key(w), _policy_key(w_ro), _policy_key(w_wr)), ("context_only", "read_only", "write"))
        self.assertEqual(_split_acp_model_and_effort(w, {"gemini-4-hydrogen", "gemini-4-neon"}), ("gemini-4-hydrogen", "low"))

        class FakeProc:
            pid = 9999
            returncode = None

        class FakeResp:
            def __init__(self, **kw):
                for k, v in kw.items():
                    setattr(self, k, v)

        class FakeConn:
            def __init__(self, client):
                self.client = client
                self.calls = []
                self.cancelled = []
                self.closed_sessions = []
                self.mode = "normal"

            async def new_session(self, cwd, mcp_servers):
                self.calls.append(("new_session", cwd))
                return FakeResp(session_id="11111111-1111-1111-1111-111111111111", config_options=[])

            async def resume_session(self, session_id, cwd, mcp_servers):
                self.calls.append(("resume_session", session_id))
                return FakeResp(session_id=session_id, config_options=[])

            async def set_session_mode(self, session_id, mode_id):
                self.calls.append(("mode", mode_id))

            async def set_config_option(self, config_id, session_id, value):
                self.calls.append(("config", config_id, value))

            async def prompt(self, session_id, prompt):
                if self.mode == "tool_violation":
                    await self.client.session_update(
                        session_id,
                        ToolCallStart(toolCallId="t1", title="Read", name="read_file", kind="read"),
                    )
                await self.client.session_update(session_id, UsageUpdate(used=50, size=1000))
                await self.client.session_update(
                    session_id,
                    AgentMessageChunk(content=TextContentBlock(type="text", text='{"status":"done","result":"acp-ok"}')),
                )
                return FakeResp(stop_reason="end_turn")

            async def cancel(self, session_id):
                self.cancelled.append(session_id)

            async def close_session(self, session_id):
                self.closed_sessions.append(session_id)

            async def close(self):
                pass

        async def run_scenario():
            pool = AcpWorkerPool()
            holder = {}

            async def fake_ensure_entry(policy):
                if policy not in holder:
                    client = _OrchestratorAcpClient()
                    conn = FakeConn(client)
                    client.conn = conn
                    holder[policy] = _AcpConnEntry(
                        policy=policy,
                        proc=FakeProc(),
                        conn=conn,
                        client=client,
                        policy_dir=Path.cwd(),
                        stderr_tail=deque(maxlen=40),
                    )
                return holder[policy]

            pool._ensure_entry = fake_ensure_entry  # type: ignore[method-assign]
            receipt = await pool.run_turn(w, "Analyze text")
            entry = holder["context_only"]
            self.assertEqual(receipt["result"], "acp-ok")
            self.assertEqual(receipt["transport"], "acp")
            self.assertEqual(receipt["usage"], {"input_tokens": 50, "context_window": 1000})
            self.assertIn(("config", "model", "gemini-4-hydrogen"), entry.conn.calls)
            self.assertIn(("config", "thought_level", "low"), entry.conn.calls)
            self.assertEqual(len(entry.conn.closed_sessions), 1)

            # Identity-checked unregister does not remove a newer state
            from acp_pool import _AcpTurnState
            s_new = _AcpTurnState(context_only=True, write=False)
            s_old = _AcpTurnState(context_only=True, write=False)
            entry.client.register_turn("sid-1", s_new)
            entry.client.unregister_turn("sid-1", s_old)
            self.assertIs(entry.client._turns.get("sid-1"), s_new)

            resp = await entry.client.request_permission(
                "missing",
                ToolCallStart(toolCallId="t2", title="Edit", name="write_file", kind="edit"),
                [PermissionOption(optionId="allow", name="Allow", kind="allow_once")],
            )
            self.assertEqual(resp.outcome.outcome, "cancelled")

            entry.conn.mode = "tool_violation"
            with self.assertRaisesRegex(WorkerFailure, "attempted a tool action"):
                await pool.run_turn(w, "Analyze text")
            self.assertTrue(entry.conn.cancelled)

        asyncio.run(run_scenario())


class CodexPoolTests(unittest.TestCase):
    def test_codex_app_server_pool_multiturn_resume_usage_and_context_only(self):
        from codex_pool import CodexAppServerPool

        mock_server_code = textwrap.dedent(
            """
            import json, os, sys

            assert os.environ.get("AGENT_ROLE") == "worker"
            threads = {}
            counter = 0

            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                msg = json.loads(line)
                method = msg.get("method")
                req_id = msg.get("id")
                params = msg.get("params") or {}
                if method == "initialize":
                    print(json.dumps({"id": req_id, "result": {"userAgent": "mock"}}), flush=True)
                elif method == "initialized":
                    continue
                elif method == "thread/start":
                    counter += 1
                    tid = f"11111111-1111-1111-1111-11111111111{counter}"
                    threads[tid] = []
                    print(json.dumps({"id": req_id, "result": {"thread": {"id": tid}}}), flush=True)
                elif method == "thread/resume":
                    tid = params["threadId"]
                    print(json.dumps({"id": req_id, "result": {"thread": {"id": tid}}}), flush=True)
                elif method == "turn/start":
                    tid = params["threadId"]
                    prompt_text = params["input"][0]["text"]
                    turn_id = f"turn-{len(threads.get(tid, [])) + 1}"
                    threads.setdefault(tid, []).append(prompt_text)
                    print(json.dumps({"id": req_id, "result": {"turn": {"id": turn_id}}}), flush=True)
                    print(json.dumps({"method": "turn/started", "params": {"threadId": tid, "turn": {"id": turn_id}}}), flush=True)
                    if "TRIGGER_TOOL" in prompt_text:
                        print(json.dumps({"method": "item/started", "params": {"threadId": tid, "turnId": turn_id, "item": {"type": "commandExecution", "id": "i1"}}}), flush=True)
                    payload = json.dumps({"status": "done", "result": f"turns={len(threads[tid])}|effort={params.get('effort')}"})
                    print(json.dumps({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "itemId": "m1", "delta": payload}}), flush=True)
                    print(json.dumps({"method": "thread/tokenUsage/updated", "params": {"threadId": tid, "turnId": turn_id, "tokenUsage": {"last": {"inputTokens": 42, "outputTokens": 11, "totalTokens": 53}, "total": {"inputTokens": 42, "outputTokens": 11, "totalTokens": 53}}}}), flush=True)
                    print(json.dumps({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed", "items": [{"type": "agentMessage", "id": "m1", "text": payload}]}}}), flush=True)
                elif method == "turn/interrupt":
                    print(json.dumps({"id": req_id, "result": {}}), flush=True)
            """
        )

        async def run_scenario():
            with tempfile.TemporaryDirectory() as directory:
                script = Path(directory) / "mock_app_server.py"
                script.write_text(mock_server_code, encoding="utf-8")

                pool = CodexAppServerPool()
                with patch.object(pool, "_build_command", return_value=[sys.executable, str(script)]):
                    w = Worker("codex", "gpt-6.2-sol", Path(directory), effort="medium", context_only=True)
                    r1 = await pool.run_turn(w, "First turn", persist=True)
                    self.assertEqual(r1["result"], "turns=1|effort=medium")
                    self.assertEqual(r1["transport"], "codex-app-server")
                    self.assertEqual(r1["usage"], {"input_tokens": 42, "output_tokens": 11, "total_tokens": 53})

                    # Reuse warm connection and thread session_id
                    r2 = await pool.run_turn(w, "Second turn", persist=True, session_id=r1["session_id"])
                    self.assertEqual(r2["session_id"], r1["session_id"])
                    self.assertEqual(r2["result"], "turns=2|effort=medium")
                    self.assertEqual(pool.status()["total_turns"], 2)

                    with self.assertRaisesRegex(WorkerFailure, "attempted a tool action: commandExecution"):
                        await pool.run_turn(w, "TRIGGER_TOOL")

                await pool.close()
                self.assertEqual(pool.status()["connections"], [])

        asyncio.run(run_scenario())

    def test_codex_server_request_replies_and_stale_turn_rejection(self):
        from codex_pool import _CodexAppServerConn, _CodexTurnState, _server_request_reply

        self.assertEqual(
            _server_request_reply(1, "item/commandExecution/requestApproval"),
            {"jsonrpc": "2.0", "id": 1, "result": {"decision": "decline"}},
        )
        self.assertEqual(
            _server_request_reply(2, "applyPatchApproval"),
            {"jsonrpc": "2.0", "id": 2, "result": {"decision": "denied"}},
        )
        self.assertEqual(
            _server_request_reply(3, "item/tool/call")["error"]["code"],
            -32601,
        )

        conn = _CodexAppServerConn((None, None, True), ["codex"])
        active = _CodexTurnState(thread_id="t1", context_only=True)
        conn.register_turn("t1", active)
        conn.bind_turn_id("t1", "turn-2", active)
        self.assertIsNone(conn._find_turn({"threadId": "t1", "turnId": "turn-1"}))
        self.assertIs(conn._find_turn({"threadId": "t1", "turnId": "turn-2"}), active)


@unittest.skipUnless(HAS_ACP and HAS_MCP, "mcp and agent-client-protocol packages required")
class PoolRouterAndMcpServerTests(unittest.TestCase):
    def test_mcp_stdio_lists_explicit_tool_annotations(self):
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        hint_names = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
        expected = {
            "consult": (False, True, False, True),
            "consult_antigravity": (False, True, False, True),
            "route_consult": (False, True, False, True),
            "dispatch_workspace": (False, True, False, True),
            "run_verified_pipeline": (False, True, False, True),
            "fork_parallel": (False, True, False, True),
            "steer_turn": (False, True, False, True),
            "pack_context": (True, False, True, True),
            "merge_and_verify": (False, True, False, True),
            "run_dag": (False, True, False, True),
            "worktree_manage": (False, True, False, True),
            "pool_status": (False, True, False, False),
            "get_ledger": (True, False, True, False),
        }

        async def run_mcp_stdio():
            params = StdioServerParameters(
                command=sys.executable,
                args=[str(SCRIPTS / "orchestrator_server.py")],
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = (await session.list_tools()).tools
                    self.assertCountEqual([tool.name for tool in tools], expected.keys())
                    for tool in tools:
                        with self.subTest(tool=tool.name):
                            self.assertIsNotNone(tool.annotations)
                            self.assertEqual(
                                tool.annotations.model_dump(by_alias=True, exclude_unset=True),
                                dict(zip(hint_names, expected[tool.name])),
                            )
                    status_res = await session.call_tool("pool_status", {"recycle": False})
                    status_json = json.loads(status_res.content[0].text)
                    self.assertIn("acp", status_json)
                    self.assertIn("codex_app_server", status_json)

        asyncio.run(run_mcp_stdio())

    def test_verified_pipeline_cross_vendor_enforcement_repair(self):
        from pool_router import WorkerPoolManager

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            repo = root / "repo"
            repo.mkdir()
            git(repo, "init", "-q")
            (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
            (repo / "test_calc.py").write_text(
                "import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n"
                "    def test_add(self): self.assertEqual(add(2, 3), 5)\nif __name__ == '__main__': unittest.main()\n",
                encoding="utf-8",
            )
            git(repo, "add", ".")
            git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "init")

            async def run_pipeline_scenario():
                mgr = WorkerPoolManager(ledger=CallLedger())
                mgr.ledger.record(
                    provider="codex", transport="cli", model="prior-unrelated-model",
                    effort="low", codex_profile=None, role="consult", status="done",
                    duration_sec=1.0, task_summary="prior unrelated work",
                )

                # Same-vendor review must be rejected by default
                with self.assertRaisesRegex(ValueError, "cross-vendor review required"):
                    await mgr.run_verified_pipeline(
                        coder_provider="codex",
                        coder_model="gpt-6.2-sol",
                        reviewer_provider="codex",
                        reviewer_model="gpt-6.2-astra",
                        task="Fix add()",
                        root=repo,
                    )

                repair_prompts = []

                async def fake_codex_turn(worker, material, **kwargs):
                    if "Sanitized verification output tail" in material:
                        repair_prompts.append(material)
                        (worker.root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
                        return {
                            "status": "done", "model": worker.model, "result": "repaired",
                            "worker": "codex", "codex_profile": None, "effort": "low",
                            "session_id": "22222222-2222-2222-2222-222222222222",
                            "usage": {"input_tokens": 10}, "usage_scope": "turn",
                            "duration_sec": 0.1, "session_event_sec": 0.05, "transport": "codex-app-server",
                        }
                    # First attempt leaves bug intact so gate fails once and feeds error tail back
                    return {
                        "status": "done", "model": worker.model, "result": "initial",
                        "worker": "codex", "codex_profile": None, "effort": "low",
                        "session_id": "22222222-2222-2222-2222-222222222222",
                        "usage": {"input_tokens": 10}, "usage_scope": "turn",
                        "duration_sec": 0.1, "session_event_sec": 0.05, "transport": "codex-app-server",
                    }

                async def fake_agy_turn(worker, material, **kwargs):
                    self.assertIn("+    return a + b", material)
                    return {
                        "status": "done", "model": worker.model, "result": "VERDICT: APPROVE\nLooks clean.",
                        "worker": "agy", "codex_profile": None, "effort": "medium",
                        "session_id": "33333333-3333-3333-3333-333333333333",
                        "usage": {"input_tokens": 20}, "usage_scope": "session",
                        "duration_sec": 0.1, "session_event_sec": 0.05, "transport": "acp",
                    }

                with patch.object(mgr.codex_pool, "run_turn", side_effect=fake_codex_turn), \
                        patch.object(mgr.acp_pool, "run_turn", side_effect=fake_agy_turn), \
                        patch("pool_router.session_dir", return_value=root / "sessions"):
                    out = await mgr.run_verified_pipeline(
                        coder_provider="codex",
                        coder_model="gw/upstream-a/deepseek-v4.1-flash",
                        reviewer_provider="agy",
                        reviewer_model="claude-sonnet-5-5-medium",
                        task="Fix add() in calc.py",
                        root=repo,
                        verify_cmd=[sys.executable, "test_calc.py"],
                        verify_trusted=["test_calc.py"],
                    )
                    self.assertEqual(out["coder_vendor"], "deepseek")
                    self.assertEqual(out["reviewer_vendor"], "anthropic")
                    self.assertEqual([v["exit_code"] for v in out["verification"]], [1, 0])
                    self.assertEqual(len(repair_prompts), 1)
                    self.assertIn("AssertionError", repair_prompts[0])
                    self.assertIn("VERDICT: APPROVE", out["review"]["result"])
                    self.assertTrue(Path(out["patch"]).is_file())
                    self.assertNotIn("prior-unrelated-model", out["division_markdown"])
                    self.assertIn("deepseek-v4.1-flash", out["division_markdown"])
                    remove_worktree(repo, out["worktree"], force=True)

            asyncio.run(run_pipeline_scenario())

            # Verify orchestrator_server rejects AGENT_ROLE=worker.
            blocked = subprocess.run(
                [sys.executable, str(SCRIPTS / "orchestrator_server.py")],
                capture_output=True,
                env=dict(os.environ, AGENT_ROLE="worker"),
                timeout=10,
            )
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn(b"delegated workers cannot dispatch", blocked.stderr)

    def test_auto_transport_fallback_on_boot_error_only(self):
        from pool_router import WorkerPoolManager

        async def run_fallback():
            mgr = WorkerPoolManager(ledger=CallLedger())
            w = Worker("codex", "gpt-6.2-sol", Path.cwd(), context_only=True)
            with patch.object(mgr.codex_pool, "run_turn", side_effect=RuntimeError("failed to initialize")), \
                    patch("pool_router.run_worker", return_value={"status": "done", "result": "cli-ok", "effort": "low", "session_id": "s1", "usage": None, "duration_sec": 0.2}):
                res = await mgr.run(w, "Check fallback", transport="auto")
                self.assertEqual(res["transport"], "cli-fallback")
                self.assertEqual(res["result"], "cli-ok")

            with patch.object(mgr.codex_pool, "run_turn", side_effect=WorkerFailure("context-only Codex worker attempted a tool action: shell")), \
                    patch("pool_router.run_worker") as cli_run:
                with self.assertRaisesRegex(WorkerFailure, "attempted a tool action"):
                    await mgr.run(w, "Policy error", transport="auto")
                cli_run.assert_not_called()

        asyncio.run(run_fallback())

    def test_cli_cancellation_waits_for_worker_event_before_releasing(self):
        from pool_router import _run_cli_cancellable

        seen = {"cancelled": False, "exited": False}

        def fake_cli(worker, material, *, persist=False, session_id=None, cancel=None, deadline=None):
            assert cancel is not None
            seen["cancelled"] = cancel.wait(timeout=3.0)
            seen["exited"] = True
            raise RuntimeError("cancelled")

        async def run_cancel():
            w = Worker("codex", "gpt-6.2-sol", Path.cwd(), context_only=True)
            with patch("pool_router.run_worker", side_effect=fake_cli):
                task = asyncio.create_task(_run_cli_cancellable(w, "hi", persist=False, session_id=None, deadline=None))
                await asyncio.sleep(0.05)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        asyncio.run(run_cancel())
        self.assertTrue(seen["cancelled"])
        self.assertTrue(seen["exited"])
