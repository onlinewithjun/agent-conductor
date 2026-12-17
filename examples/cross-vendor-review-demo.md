# Cross-Vendor PR Review Demo

Run the full `run_verified_pipeline` MCP workflow on a disposable Git repository. Codex fixes a small pagination bug in a detached worktree. A protected test suite runs before an Antigravity-hosted Claude model reviews the patch. The demo leaves the original fixture repository clean and retains the candidate worktree and patch for inspection.

这个演示用临时仓库复现完整流程。Codex 修复分页参数，测试门禁通过后由 Antigravity 中的 Claude 独立审查。脚本会输出验证结果、审查结论及补丁路径。

## Run It

Use Git, an authenticated Codex CLI and Antigravity CLI, and the project virtual environment with the MCP and ACP dependencies installed. Follow the [README quick start](../README.md#quick-start) for setup. The script launches its own local stdio MCP server and makes real model requests with your CLI accounts. It exercises review on a local candidate diff.

**Windows (PowerShell)**

```powershell
.\.venv\Scripts\python.exe examples/cross-vendor-review-demo.py
```

**macOS / Linux**

```bash
./.venv/bin/python examples/cross-vendor-review-demo.py
```

The [runner](cross-vendor-review-demo.py) uses `gpt-6.2-sol` at `low` effort and `claude-sonnet-5-5-medium` at `medium` effort. If the exact models are unavailable, change the explicit model and effort values in the runner to models available in your host catalogs. Choose a reviewer from a different vendor.

## What to Look For

1. The fixture starts with `clamp_page_size` capping values above 100 and returning values below 1 unchanged. The baseline has one expected test failure.
2. The pipeline protects `test_pagination.py` with `verify_trusted` and runs the tests in an isolated snapshot. The reviewer gets the task, diff statistics, patch excerpt and verification record.
3. The script prints the vendor and transport for both turns, the test gate result and the review text. It independently reruns the three tests in the retained worktree and checks the fixture repository and protected test file. A rejected review makes the demo exit unsuccessfully and leaves the patch available.

## Captured Output

This excerpt is from a live Windows run on 2026-12-09. Local paths and the longer review explanation are omitted. Model responses and elapsed times can vary.

```text
Baseline: 3 tests, 1 expected failure (lower bound)
Coder: gpt-6.2-sol (openai, codex-app-server)
Reviewer: claude-sonnet-5-5-medium (anthropic, acp)
Verification: exit_code=0, timed_out=False
VERDICT: APPROVE
pagination.py | 2 +-
 1 file changed, 1 insertion(+), 1 deletion(-)
test_clamps_above_maximum (test_pagination.PageSizeTests.test_clamps_above_maximum) ... ok
test_clamps_below_minimum (test_pagination.PageSizeTests.test_clamps_below_minimum) ... ok
test_keeps_valid_size (test_pagination.PageSizeTests.test_keeps_valid_size) ... ok
Ran 3 tests in 0.000s
OK
```

The accepted change was one line.

```diff
-    return min(size, 100)
+    return max(1, min(size, 100))
```

Each run creates a new fixture and prints its repository, worktree, and patch paths. When you finish inspecting the artifacts, use `git -C "<fixture-repo>" worktree remove --force "<demo-worktree>"` with the two printed demo paths, then remove the disposable fixture and patch if you no longer need them.
