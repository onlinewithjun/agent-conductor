import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from catalog import CallLedger
from context_packer import pack_repository
from dag_engine import render_templates, run_dag, validate_dag_spec
from delegate import error_fingerprint, verify
from routing import CooldownTracker, RoleRouter, RouteCandidate, is_retryable_upstream_error
from workers import Worker, WorkerFailure
from worktree import git, merge_patches_check, snapshot_tree

HAS_ACP = importlib.util.find_spec("acp") is not None
HAS_MCP = importlib.util.find_spec("mcp") is not None


class Phase3RoutingAndLedgerTests(unittest.TestCase):
    def test_role_router_filters_vendors_profiles_and_handles_cooldown_backoff(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            cd_path = home / "cooldowns.json"
            tracker = CooldownTracker(cd_path)
            routes = {
                "backend_impl": [
                    RouteCandidate("codex", "gw/upstream-a/deepseek-v4.1-flash", "high"),
                    RouteCandidate("codex", "gw/upstream-b/deepseek-v4.1-flash", "high"),
                    RouteCandidate("codex", "gw/qwen4-max", "medium"),  # invalid effort if catalog rejects medium
                    RouteCandidate("codex", "gpt-6.2-sol", "medium", codex_profile="missing_profile"),
                ]
            }
            catalog = {"gw/qwen4-max": {"none", "low", "high", "xhigh"}}
            router = RoleRouter(cooldowns=tracker, routes=routes)

            chain = router.resolve_chain("backend_impl", codex_catalog=catalog, codex_home=home)
            self.assertEqual([c.model for c in chain], [
                "gw/upstream-a/deepseek-v4.1-flash",
                "gw/upstream-b/deepseek-v4.1-flash",
            ])

            # Cooldown first candidate -> second moves to head
            dur = tracker.record_failure(chain[0], "HTTP 429 rate limit")
            self.assertEqual(dur, 60.0)
            chain2 = router.resolve_chain("backend_impl", codex_catalog=catalog, codex_home=home)
            self.assertEqual(chain2[0].model, "gw/upstream-b/deepseek-v4.1-flash")

            # Exclude deepseek vendor -> empty valid set raises
            with self.assertRaisesRegex(ValueError, "no eligible route candidates"):
                router.resolve_chain("backend_impl", exclude_vendors={"deepseek"}, codex_catalog=catalog, codex_home=home)

            # Retryable classification check
            self.assertTrue(is_retryable_upstream_error(RuntimeError("upstream 429 Too Many Requests")))
            self.assertFalse(is_retryable_upstream_error(WorkerFailure("attempted a tool action")))
            self.assertFalse(is_retryable_upstream_error(ValueError("does not support effort 'medium'")))

            # CooldownTracker sanitizes reason text to error_code
            tracker.record_failure(chain[1], "Authorization: Bearer secret-token 429 rate limit")
            saved = cd_path.read_text(encoding="utf-8")
            self.assertNotIn("secret-token", saved)
            self.assertIn("rate_limit_429", saved)

    def test_call_ledger_summary_computes_cache_hit_ratio(self):
        ledger = CallLedger()
        ledger.record(
            provider="codex", transport="codex-app-server", model="gpt-6.2-sol",
            effort="medium", codex_profile=None, role="review", status="done",
            duration_sec=2.0, usage={"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 100},
        )
        ledger.record(
            provider="agy", transport="acp", model="gemini-4-neon-low",
            effort="low", codex_profile=None, role="consult", status="blocked",
            duration_sec=1.5, usage=None,
        )
        summary = ledger.summary()
        self.assertEqual(summary["total_calls"], 2)
        self.assertEqual(summary["done_calls"], 1)
        self.assertEqual(summary["blocked_calls"], 1)
        self.assertEqual(summary["cache_hit_ratio"], 0.8)


class Phase3VerifyLinksAndFingerprintTests(unittest.TestCase):
    def test_verify_readonly_links_preserves_target_contents_and_rejects_overlap(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory).resolve() / "repo"
            repo.mkdir()
            git(repo, "init", "-q")
            (repo / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
            (repo / "test_app.py").write_text(
                "from pathlib import Path\n"
                "assert Path('deps/token.txt').read_text(encoding='utf-8').strip() == 'ok'\n",
                encoding="utf-8",
            )
            git(repo, "add", ".")
            git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "init")

            # Untracked heavy dependency directory (not in git baseline)
            deps = repo / "deps"
            deps.mkdir()
            token_file = deps / "token.txt"
            token_file.write_text("ok\n", encoding="utf-8")

            tree = snapshot_tree(repo, "HEAD")
            worker = Worker("codex", "model", repo, write=True)
            res = verify(
                worker,
                [sys.executable, "test_app.py"],
                tree,
                None,
                source_root=repo,
                readonly_links=["deps"],
                protected=["test_app.py"],
            )
            self.assertEqual(res["exit_code"], 0, res)
            # CRITICAL: target directory & file in source repo must remain intact after temp verify cleanup!
            self.assertTrue(token_file.is_file())
            self.assertEqual(token_file.read_text(encoding="utf-8").strip(), "ok")

            with self.assertRaisesRegex(ValueError, "cannot overlap"):
                verify(
                    worker,
                    [sys.executable, "test_app.py"],
                    tree,
                    None,
                    source_root=repo,
                    readonly_links=["test_app.py"],
                    protected=["test_app.py"],
                )
            with self.assertRaisesRegex(ValueError, "safe repository-relative path"):
                verify(
                    worker,
                    [sys.executable, "test_app.py"],
                    tree,
                    None,
                    source_root=repo,
                    readonly_links=[".GIT/config"],
                    protected=["test_app.py"],
                )

    def test_error_fingerprint_detects_identical_failures(self):
        v1 = {"exit_code": 1, "timed_out": False, "output_tail": "AssertionError: 1 != 2"}
        v2 = {"exit_code": 1, "timed_out": False, "output_tail": "AssertionError: 1 != 2"}
        v3 = {"exit_code": 1, "timed_out": False, "output_tail": "AssertionError: 3 != 4"}
        self.assertEqual(error_fingerprint("abc", v1), error_fingerprint("abc", v2))
        self.assertNotEqual(error_fingerprint("abc", v1), error_fingerprint("def", v2))
        self.assertNotEqual(error_fingerprint("abc", v1), error_fingerprint("abc", v3))


class Phase3ContextPackerAndMergeCheckTests(unittest.TestCase):
    def test_pack_repository_respects_focus_globs_binary_skip_and_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "src").mkdir()
            (root / "src" / "main.py").write_text("def main():\n    return 1\n", encoding="utf-8")
            (root / "README.md").write_text("# Demo\n", encoding="utf-8")
            (root / "package-lock.json").write_text('{"huge": true}\n', encoding="utf-8")
            (root / "blob.bin").write_bytes(b"\x00\x01\x02\x03")

            packed = pack_repository(root, focus_paths=["src"], max_chars=2000)
            self.assertEqual(packed["files_included"][0], "src/main.py")
            self.assertIn("README.md", packed["files_included"])
            self.assertNotIn("package-lock.json", packed["files_included"])
            self.assertNotIn("blob.bin", packed["files_included"])
            self.assertIn("1: def main():", packed["content"])

            # Symlinks escaping repo must be skipped safely
            outside = Path(directory) / "outside_secret.txt"
            outside.write_text("TOP_SECRET", encoding="utf-8")
            try:
                os.symlink(outside, root / "escape.txt")
            except OSError:
                pass
            else:
                packed2 = pack_repository(root, max_chars=2000)
                self.assertNotIn("escape.txt", packed2["files_included"])
                self.assertNotIn("TOP_SECRET", packed2["content"])

    def test_merge_patches_check_detects_clean_and_conflicting_patches(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            repo = root / "repo"
            repo.mkdir()
            git(repo, "init", "-q")
            (repo / "a.txt").write_text("a1\n", encoding="utf-8")
            (repo / "b.txt").write_text("b1\n", encoding="utf-8")
            git(repo, "add", ".")
            git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "init")

            # Patch 1 changes a.txt; Patch 2 changes b.txt; Patch 3 conflicts with Patch 1 on a.txt
            (repo / "a.txt").write_text("a_one\n", encoding="utf-8")
            p1 = root / "p1.patch"
            p1.write_bytes(git(repo, "diff", "--binary", "HEAD", "--", "a.txt"))
            (repo / "a.txt").write_text("a1\n", encoding="utf-8")

            (repo / "b.txt").write_text("b_two\n", encoding="utf-8")
            p2 = root / "p2.patch"
            p2.write_bytes(git(repo, "diff", "--binary", "HEAD", "--", "b.txt"))
            (repo / "b.txt").write_text("b1\n", encoding="utf-8")

            (repo / "a.txt").write_text("a_conflict\n", encoding="utf-8")
            p3 = root / "p3.patch"
            p3.write_bytes(git(repo, "diff", "--binary", "HEAD", "--", "a.txt"))
            (repo / "a.txt").write_text("a1\n", encoding="utf-8")

            ok_res = merge_patches_check(repo, [p1, p2])
            self.assertTrue(ok_res["ok"])
            self.assertIn("a.txt", ok_res["diff_stat"])
            self.assertIn("b.txt", ok_res["diff_stat"])

            bad_res = merge_patches_check(repo, [p1, p3])
            self.assertFalse(bad_res["ok"])
            self.assertFalse(bad_res["results"][1]["ok"])


class Phase3WatchdogForkSteerAndDagTests(unittest.TestCase):
    def test_codex_stall_watchdog_fork_and_mid_turn_steer(self):
        from codex_pool import CodexAppServerPool

        mock_server_code = textwrap.dedent(
            """
            import json, os, sys, time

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
                elif method == "thread/start":
                    print(json.dumps({"id": req_id, "result": {"thread": {"id": "th-base"}}}), flush=True)
                elif method == "thread/fork":
                    print(json.dumps({"id": req_id, "result": {"thread": {"id": "th-forked"}}}), flush=True)
                elif method == "thread/resume":
                    print(json.dumps({"id": req_id, "result": {"thread": {"id": params["threadId"]}}}), flush=True)
                elif method == "turn/start":
                    tid = params["threadId"]
                    prompt_text = params["input"][0]["text"]
                    turn_id = "turn-active"
                    print(json.dumps({"id": req_id, "result": {"turn": {"id": turn_id}}}), flush=True)
                    print(json.dumps({"method": "turn/started", "params": {"threadId": tid, "turn": {"id": turn_id}}}), flush=True)
                    if "HANG_SILENT" in prompt_text:
                        # Do not complete; wait for interrupt
                        continue
                    if "WAIT_FOR_STEER" in prompt_text:
                        continue
                    payload = json.dumps({"status": "done", "result": f"done:{tid}"})
                    print(json.dumps({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed", "items": [{"type": "agentMessage", "id": "m1", "text": payload}]}}}), flush=True)
                elif method == "turn/steer":
                    tid = params["threadId"]
                    expected = params["expectedTurnId"]
                    steer_text = params["input"][0]["text"]
                    print(json.dumps({"id": req_id, "result": {"turnId": expected}}), flush=True)
                    payload = json.dumps({"status": "done", "result": f"steered:{steer_text}"})
                    print(json.dumps({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": expected, "status": "completed", "items": [{"type": "agentMessage", "id": "m2", "text": payload}]}}}), flush=True)
                elif method == "turn/interrupt":
                    tid = params["threadId"]
                    turn_id = params["turnId"]
                    print(json.dumps({"id": req_id, "result": {}}), flush=True)
                    print(json.dumps({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "interrupted"}}}), flush=True)
            """
        )

        async def run_scenario():
            with tempfile.TemporaryDirectory() as directory:
                script = Path(directory) / "mock_steer.py"
                script.write_text(mock_server_code, encoding="utf-8")
                pool = CodexAppServerPool()
                with patch.object(pool, "_build_command", return_value=[sys.executable, str(script)]):
                    w = Worker("codex", "gpt-6.2-sol", Path(directory), effort="low", context_only=True)
                    # 1. Stall watchdog fires fast
                    with self.assertRaisesRegex(WorkerFailure, "stalled with no activity"):
                        await pool.run_turn(w, "HANG_SILENT", stall_timeout_sec=0.25)

                    # 2. Thread fork
                    forked_id = await pool.fork_session(w, "th-base")
                    self.assertEqual(forked_id, "th-forked")
                    res_fork = await pool.run_turn(w, "Normal", persist=True, session_id=forked_id)
                    self.assertEqual(res_fork["result"], "done:th-forked")

                    # 3. Mid-turn steer
                    turn_task = asyncio.create_task(pool.run_turn(w, "WAIT_FOR_STEER", persist=True, session_id="th-base"))
                    await asyncio.sleep(0.15)
                    steer_res = await pool.steer_turn("th-base", "FOCUS_ON_TESTS")
                    self.assertEqual(steer_res["status"], "steered")
                    final = await turn_task
                    self.assertEqual(final["result"], "steered:FOCUS_ON_TESTS")
                await pool.close()

        asyncio.run(run_scenario())

    @unittest.skipUnless(HAS_ACP and HAS_MCP, "mcp and acp packages required")
    def test_durable_sqlite_dag_parallel_execution_and_resume(self):
        from pool_router import WorkerPoolManager

        # Cycle validation & security guards
        with self.assertRaisesRegex(ValueError, "cycle"):
            validate_dag_spec([
                {"id": "a", "kind": "pack_context", "deps": ["b"], "config": {}},
                {"id": "b", "kind": "pack_context", "deps": ["a"], "config": {}},
            ])
        with self.assertRaisesRegex(ValueError, "non-predecessor"):
            validate_dag_spec([
                {"id": "a", "kind": "consult", "config": {"provider": "codex", "model": "m", "material": "${nodes.b.result}"}},
                {"id": "b", "kind": "pack_context", "config": {"root": "."}},
            ])
        with self.assertRaisesRegex(ValueError, "control field"):
            validate_dag_spec([
                {"id": "a", "kind": "pack_context", "config": {"root": "."}},
                {"id": "b", "kind": "workspace", "deps": ["a"], "config": {"provider": "codex", "model": "m", "task": "t", "root": ".", "write": "${nodes.a.tree}"}},
            ])
        from dag_engine import validate_run_id
        with self.assertRaisesRegex(ValueError, "run_id"):
            validate_run_id("../escape")

        self.assertEqual(
            render_templates(["${nodes.p.files_included}", "Tree: ${nodes.p.tree}"], {"p": {"files_included": ["a.py"], "tree": "a.py"}}, _field_name="material"),
            [["a.py"], "Tree: a.py"],
        )

        async def run_dag_scenario():
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repo = root / "repo"
                repo.mkdir()
                (repo / "main.py").write_text("print('hi')\n", encoding="utf-8")
                db_path = root / "dag.db"

                mgr = WorkerPoolManager(ledger=CallLedger())
                calls: list[str] = []
                fail_once = {"flag": True}

                async def fake_run(worker, material, **kwargs):
                    role = kwargs.get("role", "")
                    calls.append(role)
                    if role == "dag:branch_b" and fail_once["flag"]:
                        fail_once["flag"] = False
                        raise RuntimeError("transient branch_b error")
                    return {
                        "status": "done",
                        "model": worker.model,
                        "result": f"ok:{role}",
                        "worker": worker.provider,
                        "codex_profile": None,
                        "effort": "low",
                        "session_id": f"sid-{role}",
                        "usage": {"input_tokens": 10, "cached_input_tokens": 5, "output_tokens": 4},
                        "duration_sec": 0.05,
                        "transport": "codex-app-server",
                    }

                nodes = [
                    {"id": "pack", "kind": "pack_context", "config": {"root": str(repo)}},
                    {
                        "id": "branch_a",
                        "kind": "consult",
                        "deps": ["pack"],
                        "config": {"provider": "codex", "model": "gpt-6.2-sol", "material": "Check ${nodes.pack.tree}"},
                    },
                    {
                        "id": "branch_b",
                        "kind": "consult",
                        "deps": ["pack"],
                        "config": {"provider": "codex", "model": "gpt-6.2-sol", "material": "Audit ${nodes.pack.total_chars}"},
                    },
                    {
                        "id": "synth",
                        "kind": "consult",
                        "deps": ["branch_a", "branch_b"],
                        "config": {
                            "provider": "agy",
                            "model": "gemini-4-neon-low",
                            "material": "A=${nodes.branch_a.result}; B=${nodes.branch_b.result}",
                        },
                    },
                ]

                with patch.object(mgr, "run", side_effect=fake_run):
                    first = await run_dag(mgr, nodes, run_id="demo-dag", db_path=db_path, max_parallel=2, fail_fast=False)
                    self.assertEqual(first["status"], "failed")
                    self.assertEqual(first["nodes"]["pack"]["status"], "done")
                    self.assertEqual(first["nodes"]["branch_a"]["status"], "done")
                    self.assertEqual(first["nodes"]["branch_b"]["status"], "failed")

                    # Resume from SQLite checkpoint: pack and branch_a must NOT be re-run!
                    calls.clear()
                    resumed = await run_dag(mgr, None, run_id="demo-dag", db_path=db_path, max_parallel=2)
                    self.assertEqual(resumed["status"], "done")
                    self.assertEqual(set(resumed["resumed_skipped_nodes"]), {"pack", "branch_a"})
                    self.assertEqual(calls, ["dag:branch_b", "dag:synth"])
                    self.assertEqual(resumed["nodes"]["synth"]["result"]["result"], "ok:dag:synth")

        asyncio.run(run_dag_scenario())

    @unittest.skipUnless(HAS_ACP and HAS_MCP, "mcp and acp packages required")
    def test_role_failover_execution_in_pool_router(self):
        from pool_router import WorkerPoolManager

        async def run_failover():
            with tempfile.TemporaryDirectory() as directory:
                router = RoleRouter(
                    cooldowns=CooldownTracker(Path(directory) / "cd.json"),
                    routes={
                        "unit_test": [
                            RouteCandidate("codex", "gw/upstream-b/deepseek-v4.1-flash", "medium"),
                            RouteCandidate("codex", "gw/upstream-a/deepseek-v4.1-flash", "medium"),
                        ]
                    },
                )
                mgr = WorkerPoolManager(ledger=CallLedger(), router=router)

                async def fake_run(worker, material, **kwargs):
                    if "upstream-b/" in worker.model:
                        raise RuntimeError("HTTP 429 rate limit exceeded")
                    return {
                        "status": "done", "model": worker.model, "result": "failover-ok",
                        "effort": "medium", "session_id": "s2", "usage": None, "duration_sec": 0.1,
                        "transport": "codex-app-server",
                    }

                with patch.object(mgr, "run", side_effect=fake_run):
                    res = await mgr.run_by_role("unit_test", "Write unit tests")
                self.assertEqual(res["result"], "failover-ok")
                self.assertEqual(res["routed_role"], "unit_test")
                self.assertEqual(len(res["attempts"]), 2)
                self.assertEqual(len(mgr.status()["active_cooldowns"]), 1)

        asyncio.run(run_failover())
