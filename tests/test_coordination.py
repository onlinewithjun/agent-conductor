import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from agent_process import run_process
from consult_server import Server, consult
from delegate import binding, candidate_tree, load_session, lock_session, run_delegate, save_session, verify
from worktree import ManagedWorktree, git, remaining
from agent_process import ProcessResult
from workers import Worker, agy_args, codex_args, parse_result, parse_worker


class WorkerTests(unittest.TestCase):
    def test_codex_selects_effort_and_ephemeral_mode(self):
        worker = Worker("codex", "model", Path.cwd(), context_only=True)
        args = codex_args(worker, Path("schema.json"), Path("result.json"), None, False)
        self.assertIn("model_reasoning_effort=low", args)
        self.assertIn("--ephemeral", args)
        self.assertIn("shell_tool", args)
        self.assertIn("--output-schema", args)

    def test_codex_profiles_select_distinct_routes_and_reject_missing_profiles(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, CODEX_HOME=directory):
            root = Path(directory)
            for name in ("direct", "gateway"):
                (root / f"{name}.config.toml").touch()
                worker = Worker("codex", "same-model", root, context_only=True, codex_profile=name)
                args = codex_args(worker, root / "schema.json", root / "result.json", None, False)
                self.assertEqual(args[args.index("--profile") + 1], name)
            with self.assertRaisesRegex(ValueError, "profile not found"):
                Worker("codex", "same-model", root, codex_profile="missing")
            with self.assertRaisesRegex(ValueError, "requires Codex"):
                Worker("agy", "same-model", root, codex_profile="direct")

    def test_retained_session_cannot_change_profile_and_legacy_record_still_loads(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, CODEX_HOME=directory):
            root = Path(directory)
            with patch("delegate.session_dir", return_value=root):
                default = Worker("codex", "model", root)
                old_record = binding(default, None)
                del old_record["codex_profile"]
                save_session("legacy", old_record)
                self.assertEqual(load_session(default, "legacy", None), (None, None))
                (root / "direct.config.toml").touch()
                direct = Worker("codex", "model", root, codex_profile="direct")
                save_session("bound", binding(direct, None))
                self.assertEqual(load_session(direct, "bound", None), (None, None))
                with self.assertRaisesRegex(ValueError, "Codex profile"):
                    load_session(default, "bound", None)

    def test_agy_stdin_mode_and_effort(self):
        worker = Worker("agy", "model-high", Path.cwd(), context_only=True)
        args = agy_args(worker, Path("schema.json"), None)
        self.assertEqual(args[args.index("--input-format") + 1], "stream-json")
        self.assertIn("read_file(*)", json.loads(args[args.index("--settings") + 1])["permissions"]["deny"])
        self.assertEqual(worker.selected_effort, "high")
        with self.assertRaises(ValueError):
            Worker("agy", "model-high", Path.cwd(), effort="low")

    def test_agy_print_timeout_tracks_the_available_dispatch_budget(self):
        for timeout in (15, 44, 45, 90):
            with self.subTest(timeout=timeout):
                worker = Worker("agy", "model-high", Path.cwd(), timeout=timeout)
                args = agy_args(worker, Path("schema.json"), None)
                self.assertEqual(args[args.index("--print-timeout") + 1], f"{timeout - 5}s")

        args = agy_args(worker, Path("schema.json"), None, timeout=22.7)
        self.assertEqual(args[args.index("--print-timeout") + 1], "17s")

    def test_result_validates_structured_delivery(self):
        fence = chr(96) * 3
        self.assertEqual(parse_result(f'{fence}json\n{{"status":"done","result":"ok"}}\n{fence}'), "ok")
        for invalid in ({"status": "done", "result": " "}, {"status": "done", "result": "yes", "extra": "x"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse_result(invalid)
        with self.assertRaisesRegex(RuntimeError, "worker blocked"):
            parse_result({"status": "blocked", "result": "missing artifact"})

    def test_agy_print_timeout_and_checkpoint_step_handling(self):
        worker = Worker("agy", "gemini-4-carbon-medium", Path.cwd(), context_only=True)
        timeout_events = [{
            "event": "result",
            "result": {"status": "SUCCESS", "response": "", "finished_reason": "print_timeout"},
        }]
        with self.assertRaisesRegex(RuntimeError, "print timeout"):
            parse_worker(worker, ProcessResult(0, "", ""), Path("unused"), timeout_events)

        ok_events = [
            {"event": "step_update", "step_update": {"step_type": "user_input"}},
            {"event": "step_update", "step_update": {"step_type": "agent_response"}},
            {"event": "step_update", "step_update": {"step_type": "checkpoint"}},
            {"event": "result", "result": {
                "status": "SUCCESS",
                "structured_output": {"status": "done", "result": "ok"},
                "usage": {"input_tokens": 10},
            }},
        ]
        result, usage = parse_worker(worker, ProcessResult(0, "", ""), Path("unused"), ok_events)
        self.assertEqual(result, "ok")
        self.assertEqual(usage, {"input_tokens": 10})

        bad_events = [
            {"event": "step_update", "step_update": {"step_type": "tool"}},
            ok_events[-1],
        ]
        with self.assertRaisesRegex(RuntimeError, "attempted a tool action: tool"):
            parse_worker(worker, ProcessResult(0, "", ""), Path("unused"), bad_events)

    def test_worker_environment_blocks_both_entry_points(self):
        env = dict(os.environ, AGENT_ROLE="worker")
        for script in ("delegate.py", "consult_server.py"):
            with self.subTest(script=script):
                proc = subprocess.run([sys.executable, str(SCRIPTS / script)], capture_output=True, env=env, timeout=10)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(b"delegated workers cannot dispatch", proc.stdout + proc.stderr)

    def test_context_only_cannot_skip_the_write_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task = root / "task.md"
            task.write_text("[ROLE: DELEGATED_WORKER]\nSynthetic task", encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(SCRIPTS / "delegate.py"), "codex", "model", str(task), "--root", str(root),
                 "--context-only", "--write", "--verify-cmd", json.dumps([sys.executable, "-V"])],
                capture_output=True, timeout=10, check=False,
            )
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "blocked")
        self.assertIn("context-only workers cannot write", report["error"])

    def test_subprocess_timeout_is_bounded(self):
        result = run_process([sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(30)"],
                             Path.cwd(), 1)
        self.assertTrue(result.timed_out)
        self.assertIn("ready", result.stdout)

    def test_retained_session_has_an_exclusive_reusable_lock(self):
        with tempfile.TemporaryDirectory() as directory, patch("delegate.session_dir", return_value=Path(directory)):
            with lock_session("same-session"):
                with self.assertRaisesRegex(RuntimeError, "could not lock session"), lock_session("same-session"):
                    self.fail("a second dispatch acquired the same session lock")
            with lock_session("same-session"):
                self.assertTrue((Path(directory) / "same-session.lock").exists())


class ConsultTests(unittest.TestCase):
    def test_consult_uses_requested_codex_profile(self):
        args = {"model": "model", "material": "synthetic prompt", "codex_profile": "gateway"}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, CODEX_HOME=directory):
            (Path(directory) / "gateway.config.toml").touch()
            with patch("consult_server.run_worker", return_value={"status": "done"}) as run:
                reply = consult({"name": "consult", "arguments": args}, 360, Event())
                self.assertFalse(reply.get("isError"))
                self.assertEqual(run.call_args.args[0].codex_profile, "gateway")
                reply = consult({"name": "consult_antigravity", "arguments": args}, 360, Event())
                self.assertTrue(reply["isError"])
                self.assertEqual(run.call_count, 1)

    def test_invalid_utf8_does_not_close_stdio(self):
        ping = b'{"jsonrpc":"2.0","id":7,"method":"ping"}\n'
        process = subprocess.run(
            [sys.executable, str(SCRIPTS / "consult_server.py")],
            input=b"\xff\n" + ping, capture_output=True, timeout=8, check=True,
        )
        error, reply = map(json.loads, process.stdout.splitlines())
        self.assertEqual(error["error"]["code"], -32700)
        self.assertEqual(reply["id"], 7)

    def test_slow_request_does_not_block_ping_or_other_calls(self):
        entered = Event()
        fast_reply = Event()
        cancelled = Event()
        responses = {}

        def consult(params, timeout, stop):
            if params["name"] == "consult":
                entered.set()
                if stop.wait(timeout=3):
                    cancelled.set()
                return {"slow": True}
            return {"fast": True}

        def send(request_id, **values):
            responses[request_id] = values
            if request_id == 2:
                fast_reply.set()

        def message(method, request_id, params):
            return {"jsonrpc": "2.0", "method": method, "id": request_id, "params": params}

        with ThreadPoolExecutor(max_workers=2) as pool, patch("consult_server.consult", consult):
            server = Server(360, pool)
            with patch.object(server, "send", send):
                try:
                    server.handle(message("tools/call", 1, {"name": "consult"}))
                    self.assertTrue(entered.wait(2))
                    server.handle(message("tools/call", 2, {"name": "consult_antigravity"}))
                    server.handle(message("ping", 3, {}))
                    self.assertEqual(responses[3]["result"], {})
                    self.assertTrue(fast_reply.wait(2))
                    self.assertEqual(responses[2]["result"], {"fast": True})
                    server.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
                    self.assertTrue(cancelled.wait(2))
                finally:
                    server.cancel_all()
                    pool.shutdown(wait=True)
        self.assertNotIn(1, responses)


class ManagedWorktreeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.root = self.directory / "origin"
        self.root.mkdir()
        git(self.root, "init", "-q")
        (self.root / "a.txt").write_text("head\n", encoding="utf-8")
        (self.root / "verify.py").write_text(
            'import os\nfrom pathlib import Path\n'
            'assert os.environ.get("COORD_TEST_SECRET") is None\n'
            'Path("generated.txt").touch()\n',
            encoding="utf-8",
        )
        (self.root / ".gitignore").write_text("*.cache\n", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
        make_temp = tempfile.mkdtemp
        with patch("worktree.tempfile.mkdtemp", side_effect=lambda **options: make_temp(dir=self.directory, **options)):
            self.worktree = ManagedWorktree.create(self.root)

    def test_patch_includes_new_file_without_changing_either_index(self):
        (self.root / "a.txt").write_text("source edits\n", encoding="utf-8")
        (self.worktree.path / "a.txt").write_text("worker edits\n", encoding="utf-8")
        (self.worktree.path / "new.txt").write_text("added\n", encoding="utf-8")
        status = git(self.worktree.path, "status", "--porcelain")
        patch_text = self.worktree.collect_patch().read_text(encoding="utf-8")
        self.assertIn("+worker edits", patch_text)
        self.assertIn("+added", patch_text)
        self.assertNotIn("source edits", patch_text)
        self.assertEqual(git(self.worktree.path, "status", "--porcelain"), status)
        self.assertEqual((self.root / "a.txt").read_text().strip(), "source edits")

    def test_trusted_gate_rejects_test_edits(self):
        (self.worktree.path / "verify.py").write_text("pass", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "changed trusted verification paths"):
            candidate_tree(self.worktree.path, self.worktree.base, ["verify.py"], None)

    def test_initial_session_is_published_after_verification_and_repair(self):
        task = self.root / "task.md"
        task.write_text("[ROLE: DELEGATED_WORKER]\nSynthetic task", encoding="utf-8")
        handle = "da470b20-9d38-47ec-aa1d-a8ef02e548c2"
        args = argparse.Namespace(
            root=self.root, task=task, worker="codex", model="model", timeout=30, total_timeout=60,
            effort=None, write=True, context_only=False, windows_sandbox=None, progress=False,
            persist_session=False, resume=None, verify_cmd=json.dumps([sys.executable, "verify.py"]),
            verify_trusted=["verify.py"], verify_repair_exit=1, auto_worktree=False, codex_profile=None,
        )
        verifications = []
        session_path = self.directory / f"{handle}.json"

        def verify_candidate(*unused):
            self.assertFalse(session_path.exists())
            exit_code = 0 if verifications else 1
            verifications.append(exit_code)
            return {"exit_code": exit_code, "timed_out": False}

        result = {"status": "done", "session_id": handle, "usage": {}, "duration_sec": 0}
        receipt = {}
        with patch("delegate.session_dir", return_value=self.directory), \
                patch("delegate.run_worker", return_value=result) as run, \
                patch("delegate.verify", side_effect=verify_candidate):
            run_delegate(args, receipt)
            self.assertEqual(verifications, [1, 0])
            self.assertEqual(run.call_args.kwargs["session_id"], handle)
            self.assertTrue(receipt["resumable"])
            self.assertTrue(session_path.is_file())

    def test_verify_uses_snapshot_clean_environment_and_distinct_patch(self):
        (self.worktree.path / "a.txt").write_text("first", encoding="utf-8")
        first_tree = candidate_tree(self.worktree.path, self.worktree.base, ["verify.py"], None)
        worker = Worker("codex", "model", self.worktree.path, write=True)
        os.environ['COORD_TEST_SECRET'] = 'synthetic'
        try:
            verification = verify(worker, [sys.executable, "verify.py"], first_tree, None)
        finally:
            del os.environ["COORD_TEST_SECRET"]
        self.assertEqual(verification["exit_code"], 0, verification)
        self.assertFalse((self.worktree.path / "generated.txt").exists())
        first = self.worktree.collect_patch(first_tree)
        original = first.read_bytes()
        self.assertNotIn(b"generated.txt", original)
        (self.worktree.path / "a.txt").write_text("next", encoding="utf-8")
        second = self.worktree.collect_patch()
        self.assertNotEqual(first, second)
        self.assertEqual(first.read_bytes(), original)

    def test_expired_budget_prevents_further_git_commands(self):
        with self.assertRaisesRegex(RuntimeError, "overall dispatch budget exhausted"):
            remaining(0, 60)

    def test_cleanup_preserves_ignored_outputs(self):
        output = self.worktree.path / "test.cache"
        output.touch()
        self.assertFalse(self.worktree.remove_if_clean())
        self.assertTrue(output.exists())
        output.unlink()
        self.assertTrue(self.worktree.remove_if_clean())
        self.assertFalse(self.worktree.path.exists())


