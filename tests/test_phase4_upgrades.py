import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from catalog import CallLedger, model_vendor
from context_packer import extract_symbols, pack_repository
from install_mcp import _agy_config_path, remove_codex_toml, run_doctor, run_install, run_uninstall, upsert_codex_toml
from routing import CooldownTracker, RoleRouter, RouteCandidate, default_routes_path, load_role_panels, load_routes
from worktree import git, merge_patches_to_worktree, remove_worktree

HAS_ACP = importlib.util.find_spec("acp") is not None
HAS_MCP = importlib.util.find_spec("mcp") is not None


class Phase4RoutesAndInstallerTests(unittest.TestCase):
    def test_load_routes_project_and_user_override_and_validation(self):
        # Project routes.json and routes.example.json load cleanly
        default_loaded = load_routes(default_routes_path())
        self.assertGreaterEqual(len(default_loaded), 14)
        self.assertIn("backend_impl", default_loaded)
        self.assertIn("code_review", default_loaded)
        example_loaded = load_routes(Path(__file__).resolve().parents[1] / "routes.example.json")
        self.assertIn("backend_impl", example_loaded)

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            override = home / "user_routes.json"
            override.write_text(
                json.dumps({
                    "roles": {
                        "backend_impl": [
                            {"provider": "codex", "model": "custom-backend", "effort": "high", "codex_profile": None}
                        ]
                    }
                }),
                encoding="utf-8",
            )
            with patch("routing.user_routes_path", return_value=override):
                merged = load_routes()
            self.assertEqual(merged["backend_impl"][0].model, "custom-backend")
            self.assertIn("ui_design", merged)

            with patch.dict(os.environ, {"AGENT_CONDUCTOR_ROUTES_PATH": str(override)}, clear=False):
                env_loaded = load_routes()
            self.assertEqual(env_loaded["backend_impl"][0].model, "custom-backend")

            with patch.dict(os.environ, {"COORD_ROUTES_PATH": str(override)}, clear=False):
                os.environ.pop("AGENT_CONDUCTOR_ROUTES_PATH", None)
                legacy_env_loaded = load_routes()
            self.assertEqual(legacy_env_loaded["backend_impl"][0].model, "custom-backend")

            bad = home / "bad_routes.json"
            bad.write_text(json.dumps({"roles": {"x": [{"provider": "unknown", "model": "m"}]}}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "invalid provider"):
                load_routes(bad)

            self.assertEqual(model_vendor("codex", "gw/qwen4-max"), "alibaba")
            self.assertEqual(model_vendor("codex", "gw/qwen3.8-flash"), "alibaba")

    def test_install_mcp_preserves_toml_comments_creates_backup_and_uninstalls(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            skill = root / "skill"
            (skill / "scripts").mkdir(parents=True)
            (skill / "scripts" / "orchestrator_server.py").write_text("# server\n", encoding="utf-8")
            (skill / ".venv" / "Scripts").mkdir(parents=True)
            vp = skill / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            vp.parent.mkdir(parents=True, exist_ok=True)
            vp.write_text("", encoding="utf-8")

            codex_home = root / "codex_home"
            codex_home.mkdir()
            codex_cfg = codex_home / "config.toml"
            codex_cfg.write_text(
                '# User header comment\nmodel = "gpt-6.2-sol"\n\n[mcp_servers.other]\ncommand = "node"\n',
                encoding="utf-8",
            )
            gemini_home = root / "gemini_home"
            gemini_home.mkdir()
            agy_cfg = gemini_home / "mcp_config.json"
            agy_cfg.write_text(json.dumps({"mcpServers": {"keep": {"command": "echo"}}}), encoding="utf-8")

            with patch("install_mcp.venv_python", return_value=vp):
                dry = run_install(
                    target="all", scope="global", server="orchestrator", dry_run=True,
                    root=skill, codex_home=codex_home, gemini_home=gemini_home,
                )
                self.assertEqual(len(dry["changes"]), 2)
                self.assertFalse((codex_home / "config.toml.bak").exists())

                res = run_install(
                    target="all", scope="global", server="orchestrator", dry_run=False,
                    root=skill, codex_home=codex_home, gemini_home=gemini_home,
                )
                self.assertEqual(res["status"], "ok")
                self.assertTrue((codex_home / "config.toml.bak").is_file())
                self.assertTrue((gemini_home / "mcp_config.json.bak").is_file())

                toml_text = codex_cfg.read_text(encoding="utf-8")
                self.assertIn("# User header comment", toml_text)
                self.assertIn("[mcp_servers.other]", toml_text)
                self.assertIn("[mcp_servers.agent_conductor]", toml_text)

                agy_data = json.loads(agy_cfg.read_text(encoding="utf-8"))
                self.assertIn("keep", agy_data["mcpServers"])
                self.assertIn("agent-conductor", agy_data["mcpServers"])

                # Idempotent re-install does not duplicate section
                run_install(
                    target="codex", scope="global", server="orchestrator", dry_run=False,
                    root=skill, codex_home=codex_home, gemini_home=gemini_home,
                )
                self.assertEqual(codex_cfg.read_text(encoding="utf-8").count("[mcp_servers.agent_conductor]"), 1)

                # Uninstall removes only managed block
                un = run_uninstall(
                    target="all", scope="global", server="orchestrator",
                    codex_home=codex_home, gemini_home=gemini_home,
                )
                self.assertTrue(all(c["removed"] for c in un["changes"]))
                self.assertNotIn("[mcp_servers.agent_conductor]", codex_cfg.read_text(encoding="utf-8"))
                self.assertIn("[mcp_servers.other]", codex_cfg.read_text(encoding="utf-8"))
                self.assertNotIn("agent-conductor", json.loads(agy_cfg.read_text(encoding="utf-8"))["mcpServers"])

    def test_toml_multiline_strings_and_trailing_comments_preserved(self):
        sample = (
            'banner = """\n'
            '[mcp_servers.agent_conductor]\n'
            '"""\n\n'
            '[mcp_servers.agent_conductor]\n'
            "command = 'old'\n"
            "args = ['old.py']\n\n"
            '# Comment belonging to next section\n'
            '[mcp_servers.keep_me]\n'
            "command = 'node'\n"
        )
        updated = upsert_codex_toml(sample, "agent_conductor", "new_py", ["new.py"], 420)
        self.assertIn('[mcp_servers.agent_conductor]\n"""', updated)
        self.assertIn("# Comment belonging to next section\n[mcp_servers.keep_me]", updated)
        self.assertIn("command = 'new_py'", updated)
        removed, ok = remove_codex_toml(updated, "agent_conductor")
        self.assertTrue(ok)
        self.assertIn("# Comment belonging to next section\n[mcp_servers.keep_me]", removed)

    def test_doctor_reports_routes_and_cli_tools(self):
        report = run_doctor()
        self.assertTrue(report["routes_valid"])
        self.assertIn("git", report["cli_tools"])

    def test_agy_config_path_prefers_config_dir(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            legacy = home / ".gemini" / "antigravity"
            modern = home / ".gemini" / "config"
            legacy.mkdir(parents=True)
            (legacy / "mcp_config.json").write_text("{}", encoding="utf-8")
            with patch("install_mcp.Path.home", return_value=home):
                self.assertEqual(_agy_config_path("global", None), legacy / "mcp_config.json")
                modern.mkdir(parents=True)
                (modern / "mcp_config.json").write_text("{}", encoding="utf-8")
                self.assertEqual(_agy_config_path("global", None), modern / "mcp_config.json")


class Phase4RepoMapAndMergeTests(unittest.TestCase):
    def test_repomap_extracts_python_and_js_symbols_within_budget(self):
        py_syms = extract_symbols("mod.py", "class Demo:\n    def run(self, x):\n        return x\ndef helper(a, b):\n    pass\n")
        self.assertTrue(any("class Demo" in s for s in py_syms))
        self.assertTrue(any("def run(self, x)" in s for s in py_syms))
        self.assertTrue(any("def helper(a, b)" in s for s in py_syms))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "app.py").write_text("class App:\n    def start(self):\n        pass\n", encoding="utf-8")
            (root / "ui.ts").write_text("export async function renderPanel(id: string) {\n  return id;\n}\n", encoding="utf-8")
            packed = pack_repository(root, max_chars=4000, include_repomap=True)
            self.assertIn("class App", packed["repomap"])
            self.assertIn("renderPanel", packed["repomap"])
            self.assertIn("## Symbol RepoMap", packed["content"])

    @unittest.skipUnless(HAS_ACP and HAS_MCP, "mcp and acp packages required")
    def test_role_based_workspace_pipeline_and_merge_and_verify(self):
        from pool_router import WorkerPoolManager

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            repo = root / "repo"
            repo.mkdir()
            git(repo, "init", "-q")
            (repo / "a.py").write_text("def fa():\n    return 0\n", encoding="utf-8")
            (repo / "b.py").write_text("def fb():\n    return 0\n", encoding="utf-8")
            (repo / "test_all.py").write_text(
                "import unittest\nfrom a import fa\nfrom b import fb\n"
                "class T(unittest.TestCase):\n"
                "    def test_ab(self):\n"
                "        self.assertEqual(fa() + fb(), 3)\n"
                "if __name__ == '__main__': unittest.main()\n",
                encoding="utf-8",
            )
            git(repo, "add", ".")
            git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "init")

            # Clean merge_patches_to_worktree + merge_and_verify
            (repo / "a.py").write_text("def fa():\n    return 1\n", encoding="utf-8")
            p1 = root / "p1.patch"
            p1.write_bytes(git(repo, "diff", "--binary", "HEAD", "--", "a.py"))
            (repo / "a.py").write_text("def fa():\n    return 0\n", encoding="utf-8")

            (repo / "b.py").write_text("def fb():\n    return 2\n", encoding="utf-8")
            p2 = root / "p2.patch"
            p2.write_bytes(git(repo, "diff", "--binary", "HEAD", "--", "b.py"))
            (repo / "b.py").write_text("def fb():\n    return 0\n", encoding="utf-8")

            # Conflicting p3 on a.py
            (repo / "a.py").write_text("def fa():\n    return 99\n", encoding="utf-8")
            p3 = root / "p3.patch"
            p3.write_bytes(git(repo, "diff", "--binary", "HEAD", "--", "a.py"))
            (repo / "a.py").write_text("def fa():\n    return 0\n", encoding="utf-8")

            router = RoleRouter(
                cooldowns=CooldownTracker(root / "cd.json"),
                routes={
                    "backend_impl": [
                        RouteCandidate("codex", "gw/upstream-b/deepseek-v4.1-flash", "medium"),
                        RouteCandidate("codex", "gw/upstream-a/deepseek-v4.1-flash", "medium"),
                    ],
                    "code_review": [
                        RouteCandidate("codex", "gw/upstream-a/deepseek-v4.1-flash", "high"),  # excluded: same vendor as coder
                        RouteCandidate("agy", "claude-sonnet-5-5-medium", "medium"),
                    ],
                    "architecture": [
                        RouteCandidate("agy", "gemini-4-carbon-high", "high"),
                    ],
                },
            )
            mgr = WorkerPoolManager(ledger=CallLedger(), router=router)

            async def run_scenarios():
                # 1. Clean merge_and_verify passes test gate
                mv_ok = await mgr.merge_and_verify(
                    source_repo=repo,
                    patch_paths=[p1, p2],
                    verify_cmd=[sys.executable, "test_all.py"],
                    verify_trusted=["test_all.py"],
                )
                self.assertTrue(mv_ok["ok"])
                self.assertEqual(mv_ok["verification"]["exit_code"], 0)
                self.assertTrue(Path(mv_ok["combined_patch"]).is_file())
                remove_worktree(repo, mv_ok["worktree"], force=True)

                # 2. Conflict without resolve_conflicts returns status=conflict cleanly
                mv_conflict = await mgr.merge_and_verify(source_repo=repo, patch_paths=[p1, p3], resolve_conflicts=False)
                self.assertEqual(mv_conflict["status"], "conflict")
                self.assertFalse(mv_conflict["ok"])

                # 3. Conflict WITH resolve_conflicts invokes resolver and passes verification
                async def fake_resolve(worker, material, **kwargs):
                    (worker.root / "a.py").write_text("def fa():\n    return 1\n", encoding="utf-8")
                    (worker.root / "b.py").write_text("def fb():\n    return 2\n", encoding="utf-8")
                    git(worker.root, "add", "a.py", "b.py")
                    return {
                        "status": "done", "model": worker.model, "result": "resolved",
                        "effort": worker.selected_effort, "session_id": "res-1", "usage": None, "duration_sec": 0.1,
                        "transport": "acp",
                    }

                with patch.object(mgr, "run", side_effect=fake_resolve):
                    mv_resolved = await mgr.merge_and_verify(
                        source_repo=repo,
                        patch_paths=[p1, p3],
                        verify_cmd=[sys.executable, "test_all.py"],
                        verify_trusted=["test_all.py"],
                        resolve_conflicts=True,
                    )
                self.assertTrue(mv_resolved["ok"])
                self.assertEqual(mv_resolved["verification"]["exit_code"], 0)
                remove_worktree(repo, mv_resolved["worktree"], force=True)

                # 4. Role-based run_verified_pipeline: coder fails over 429 on upstream-b -> upstream-a succeeds -> cross-vendor agy reviews
                async def fake_pipeline_run(worker, material, **kwargs):
                    if worker.provider == "codex" and "upstream-b/" in worker.model:
                        raise RuntimeError("HTTP 429 rate limit")
                    if worker.provider == "codex":
                        (worker.root / "a.py").write_text("def fa():\n    return 1\n", encoding="utf-8")
                        (worker.root / "b.py").write_text("def fb():\n    return 2\n", encoding="utf-8")
                        return {
                            "status": "done", "worker": "codex", "model": worker.model, "result": "coded",
                            "effort": worker.selected_effort, "session_id": "33333333-3333-3333-3333-333333333333",
                            "usage": None, "duration_sec": 0.1, "transport": "codex-app-server",
                        }
                    return {
                        "status": "done", "worker": "agy", "model": worker.model, "result": "VERDICT: APPROVE\nClean.",
                        "effort": worker.selected_effort, "session_id": "44444444-4444-4444-4444-444444444444",
                        "usage": None, "duration_sec": 0.1, "transport": "acp",
                    }

                with patch.object(mgr, "run", side_effect=fake_pipeline_run), \
                        patch("pool_router.session_dir", return_value=root / "sessions"):
                    pipe = await mgr.run_verified_pipeline(
                        coder_role="backend_impl",
                        task="Make fa()+fb()==3",
                        root=repo,
                        verify_cmd=[sys.executable, "test_all.py"],
                        verify_trusted=["test_all.py"],
                    )
                self.assertEqual(pipe["coder"]["model"], "gw/upstream-a/deepseek-v4.1-flash")
                self.assertEqual(pipe["coder_vendor"], "deepseek")
                self.assertEqual(pipe["reviewer_vendor"], "anthropic")
                self.assertEqual(pipe["coder"]["attempts"][0]["status"], "blocked")
                remove_worktree(repo, pipe["worktree"], force=True)

            asyncio.run(run_scenarios())

    @unittest.skipUnless(HAS_ACP and HAS_MCP, "mcp and acp packages required")
    def test_three_model_parallel_code_review_panel(self):
        from pool_router import WorkerPoolManager, _review_requests_changes

        panels = load_role_panels(default_routes_path())
        self.assertEqual(panels.get("code_review"), 3)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            panel_routes = {
                "code_review": [
                    RouteCandidate("codex", "gpt-6.3-astra", "high"),
                    RouteCandidate("agy", "gemini-4-carbon-high", "high"),
                    RouteCandidate("agy", "claude-opus-5-5-high", "high"),
                    RouteCandidate("codex", "gw/moonshot/kimi-k3.1-pro", "high"),
                ]
            }

            async def run_panel_cases():
                # 1. All 3 distinct vendors run concurrently and approve
                router1 = RoleRouter(cooldowns=CooldownTracker(root / "cd1.json"), routes=panel_routes)
                mgr1 = WorkerPoolManager(ledger=CallLedger(), router=router1)
                seen1 = []

                async def fake_all_approve(worker, material, **kwargs):
                    seen1.append((worker.provider, worker.model))
                    return {
                        "status": "done", "worker": worker.provider, "model": worker.model,
                        "result": f"VERDICT: APPROVE\nLooks good from {worker.model}.",
                        "effort": worker.selected_effort, "session_id": f"s-{worker.model}",
                        "usage": None, "duration_sec": 0.1, "transport": "pool",
                    }

                with patch.object(mgr1, "run", side_effect=fake_all_approve):
                    res1 = await mgr1.run_by_role("code_review", "Review diff")
                self.assertEqual(res1["worker"], "panel")
                self.assertEqual(res1["panel_size"], 3)
                self.assertEqual(res1["panel_vendors"], ["openai", "google", "anthropic"])
                self.assertEqual(len(seen1), 3)
                self.assertTrue(res1["result"].startswith("VERDICT: APPROVE\n"))
                self.assertFalse(_review_requests_changes(res1["result"]))

                # 2. One of 3 rejects -> overall VERDICT: REJECT
                async def fake_one_reject(worker, material, **kwargs):
                    verdict = "REJECT\nRace condition." if "claude" in worker.model else "APPROVE\nFine."
                    return {
                        "status": "done", "worker": worker.provider, "model": worker.model,
                        "result": f"VERDICT: {verdict}",
                        "effort": worker.selected_effort, "session_id": f"r-{worker.model}",
                        "usage": None, "duration_sec": 0.1, "transport": "pool",
                    }

                with patch.object(mgr1, "run", side_effect=fake_one_reject):
                    res2 = await mgr1.run_by_role("code_review", "Review diff")
                self.assertTrue(res2["result"].startswith("VERDICT: REJECT\n"))
                self.assertTrue(_review_requests_changes(res2["result"]))

                # 3. One slot hits 429 -> fails over to 4th candidate (moonshot) while others finish
                router3 = RoleRouter(cooldowns=CooldownTracker(root / "cd3.json"), routes=panel_routes)
                mgr3 = WorkerPoolManager(ledger=CallLedger(), router=router3)

                async def fake_with_429(worker, material, **kwargs):
                    if worker.model == "gpt-6.3-astra":
                        raise RuntimeError("HTTP 429 rate limit")
                    return {
                        "status": "done", "worker": worker.provider, "model": worker.model,
                        "result": "VERDICT: APPROVE\nChecked.",
                        "effort": worker.selected_effort, "session_id": f"f-{worker.model}",
                        "usage": None, "duration_sec": 0.1, "transport": "pool",
                    }

                with patch.object(mgr3, "run", side_effect=fake_with_429):
                    res3 = await mgr3.run_by_role("code_review", "Review diff")
                self.assertEqual(res3["panel_size"], 3)
                self.assertEqual(set(res3["panel_vendors"]), {"google", "anthropic", "moonshot"})

                # 4. Explicit panel_size=1 runs single-model path
                with patch.object(mgr3, "run", side_effect=fake_all_approve):
                    res4 = await mgr3.run_by_role("code_review", "Review diff", panel_size=1)
                self.assertNotIn("panel", res4)

            asyncio.run(run_panel_cases())
