"""A tiny repository task for tests: a git repo with a bug, a reference fix, hidden tests and a small suite.

The runners mimic AGENTbench's: run_tests.py writes test_results.json, run_pr_tests.py writes
pr_test_results.json, both as {test id: bool}.
"""

from __future__ import annotations

import json
from pathlib import Path

from cdbench.repotasks import RepoTask, TestSpec
from cdbench.util import run_git

CALC = "def add(a, b):\n    return a - b\n\n\ndef mul(a, b):\n    return a * b\n"
FIXED = "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n"

REPO_RUNNER = '''import json, subprocess, sys
results = {}
for name, expr in [("tests/test_mul.py::test_mul", "calc.mul(2, 3) == 6"),
                   ("tests/test_mul.py::test_mul_zero", "calc.mul(0, 3) == 0")]:
    ok = subprocess.run([sys.executable, "-c", "import calc, sys; sys.exit(0 if " + expr + " else 1)"]).returncode == 0
    results[name] = ok
open("test_results.json", "w").write(json.dumps(results))
'''

HIDDEN_RUNNER = '''import json, os, subprocess, sys
ok = subprocess.run([sys.executable, "tests/test_add_hidden.py"], env={**os.environ, "PYTHONPATH": "."}).returncode == 0
open("pr_test_results.json", "w").write(json.dumps({"tests/test_add_hidden.py::test_add": ok}))
'''

HIDDEN_TEST = "import calc, sys\nsys.exit(0 if calc.add(2, 3) == 5 else 1)\n"


def gold_patch() -> str:
    return ("diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n@@ -1,5 +1,5 @@\n def add(a, b):\n"
            "-    return a - b\n+    return a + b\n \n \n def mul(a, b):\n")


def make_repo(root: Path) -> tuple[Path, str]:
    repo = root / "testbed"
    repo.mkdir(parents=True)
    (repo / "calc.py").write_text(CALC)
    (repo / "AGENTS.md").write_text("# Notes\nRun tests with `python run_tests.py`.\n")
    (repo / "README.md").write_text("# calc\nAdds and multiplies. See `calc.py`.\n")
    (repo / "docs").mkdir()
    (repo / "docs" / "guide.rst").write_text("Guide\n=====\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "__init__.py").write_text("")
    run_git(["init", "-q", "-b", "main"], cwd=repo)
    run_git(["add", "-A"], cwd=repo)
    run_git(["commit", "-q", "-m", "base"], cwd=repo)
    sha = run_git(["rev-parse", "HEAD"], cwd=repo).stdout.decode().strip()
    return repo, sha


def make_task(base_commit: str, *, index: int = 1, task_id: str = "toy_calc-1", hidden_runner: str = HIDDEN_RUNNER,
              repo_path: str = "/testbed") -> RepoTask:
    return RepoTask(
        id=task_id, source="agentbench", repository="toy_calc", index=index, image="cdbench-test/toy:latest",
        repo_path=repo_path, base_commit=base_commit, problem_statement="add() subtracts. Make it add.",
        hidden=TestSpec(files={"tests/test_add_hidden.py": HIDDEN_TEST, "run_pr_tests.py": hidden_runner},
                        commands=("python3 run_pr_tests.py",), results_path="pr_test_results.json"),
        regression=TestSpec(files={"run_tests.py": REPO_RUNNER}, commands=("python3 run_tests.py",),
                            results_path="test_results.json"),
        keep_passing={"tests/test_mul.py::test_mul": True, "tests/test_mul.py::test_mul_zero": True,
                      "tests/test_mul.py::test_gone": True},
        gold_patch=gold_patch(), setup_commands=(), date="2025-10-01T00:00:00Z")


def row(task_id: str, repo: str, merged: str, **kw) -> dict:
    base = {"instance_id": task_id, "repo": repo, "docker_image": f"img/{repo}:latest", "base_sha": "a" * 40,
            "problem_description": "fix it", "test_file_names": ["t/test_x.py"], "test_file_contents": ["pass\n"],
            "test_file_runner": "print(1)", "test_commands": ["python run_pr_tests.py"],
            "repo_test_runner": "print(2)", "repo_test_commands": ["python run_tests.py"],
            "repo_test_after_pr_patch": json.dumps({"t::a": True, "t::b": False}), "clean_pr_patch": "",
            "setup_commands": ["pip install -e ."], "merged_at": merged, "url": "u"}
    base.update(kw)
    return base
