"""Run the MCP review pipeline against a disposable pagination bug."""

import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


SERVER = Path(__file__).resolve().parents[1] / "scripts" / "orchestrator_server.py"
BASELINE = "def clamp_page_size(size: int) -> int:\n    return min(size, 100)\n"
TESTS = """\
import unittest

from pagination import clamp_page_size


class PageSizeTests(unittest.TestCase):
    def test_clamps_below_minimum(self):
        self.assertEqual(clamp_page_size(0), 1)
        self.assertEqual(clamp_page_size(-5), 1)

    def test_keeps_valid_size(self):
        self.assertEqual(clamp_page_size(25), 25)

    def test_clamps_above_maximum(self):
        self.assertEqual(clamp_page_size(200), 100)
"""


async def main() -> None:
    # Keep the fixture on disk so the returned worktree and patch can be inspected.
    fixture = Path(tempfile.mkdtemp(prefix="agent-conductor-review-demo-")).resolve()
    hooks = fixture / "hooks"
    hooks.mkdir()
    repo = fixture / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", f"core.hooksPath={hooks}"]
    subprocess.run([*git, "init", "-q", "--template="], check=True)
    (repo / "pagination.py").write_text(BASELINE, encoding="utf-8")
    (repo / "test_pagination.py").write_text(TESTS, encoding="utf-8")
    subprocess.run([*git, "add", "pagination.py", "test_pagination.py"], check=True)
    subprocess.run(
        [*git, "-c", "user.name=Demo", "-c", "user.email=demo@example.invalid",
         "-c", "commit.gpgsign=false", "commit", "-qm", "Add pagination fixture"],
        check=True,
    )
    print(f"Fixture repository: {repo}", flush=True)

    verify_cmd = [sys.executable, "-B", "-m", "unittest", "-v", "test_pagination"]
    baseline = subprocess.run(verify_cmd, cwd=repo, capture_output=True, text=True)
    if baseline.returncode != 1 or "FAILED (failures=1)" not in baseline.stderr:
        raise RuntimeError(f"Expected one baseline test failure:\n{baseline.stderr}")
    print("Baseline: 3 tests, 1 expected failure (lower bound)", flush=True)

    args = {
        "task": (
            "Fix clamp_page_size in pagination.py. Clamp the integer to the inclusive "
            "range 1 through 100 and preserve values in that range. Edit only "
            "pagination.py. Do not commit. The verifier will run the tests."
        ),
        "root": str(repo),
        "coder_provider": "codex",
        "coder_model": "gpt-6.2-sol",
        "coder_effort": "low",
        "reviewer_provider": "agy",
        "reviewer_model": "claude-sonnet-5-5-medium",
        "reviewer_effort": "medium",
        "verify_cmd": verify_cmd,
        "verify_trusted": ["test_pagination.py"],
    }
    params = StdioServerParameters(command=sys.executable, args=[str(SERVER)])
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            await client.initialize()
            result = await client.call_tool("run_verified_pipeline", args)

    reply = result.content[0].text
    if result.is_error:
        raise RuntimeError(reply)
    receipt = json.loads(reply)
    coder, review = receipt["coder"], receipt["review"]
    verification = receipt["verification"][-1]
    print(f"Coder: {coder['model']} ({receipt['coder_vendor']}, {coder['transport']})")
    print(f"Reviewer: {review['model']} ({receipt['reviewer_vendor']}, {review['transport']})")
    print(f"Verification: exit_code={verification['exit_code']}, timed_out={verification['timed_out']}")
    print(review["result"])
    print(receipt["diff_stat"].strip())
    print(f"Worktree: {receipt['worktree']}")
    print(f"Patch: {receipt['patch']}", flush=True)

    worktree = Path(receipt["worktree"])
    if subprocess.check_output([*git, "status", "--porcelain"], text=True).strip():
        raise RuntimeError("The fixture repository should remain clean.")
    if (worktree / "test_pagination.py").read_bytes() != (repo / "test_pagination.py").read_bytes():
        raise RuntimeError("The protected tests changed in the worktree.")
    if receipt["coder_vendor"] == receipt["reviewer_vendor"] or verification["exit_code"] != 0:
        raise RuntimeError("Expected different vendors and a passing verification gate.")
    subprocess.run(verify_cmd, cwd=worktree, check=True)
    if not review["result"].strip().startswith("VERDICT: APPROVE"):
        raise SystemExit("The independent review did not approve this run. Inspect the retained patch.")


if __name__ == "__main__":
    asyncio.run(main())
