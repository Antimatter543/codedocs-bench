"""Read-fraction parsing (cdbench/reads.py) and the repository-task helpers that need no Docker."""

from __future__ import annotations

import json

from cdbench.agents.base import ToolCall
from cdbench.reads import read_volume, shell_read_ranges
from cdbench.repotasks.ladder import graded_paths, is_context_file
from cdbench.tools.thin import thin


def test_whole_and_partial_reads():
    assert shell_read_ranges("cat a.py b.py") == [("a.py", (1, None)), ("b.py", (1, None))]
    assert shell_read_ranges("head -n 20 a.py") == [("a.py", (1, 20))]
    assert shell_read_ranges("head a.py") == [("a.py", (1, 10))]
    assert shell_read_ranges("tail -n 5 a.py") == [("a.py", (-5, None))]
    assert shell_read_ranges("tail -n +30 a.py") == [("a.py", (30, None))]
    assert shell_read_ranges("sed -n '10,20p' a.py") == [("a.py", (10, 20))]
    assert shell_read_ranges("sed -n '5p;30,$p' a.py") == [("a.py", (5, 5)), ("a.py", (30, None))]
    assert shell_read_ranges("sed -n '/def x/p' a.py") == []          # a search, not a read
    assert shell_read_ranges("sed -i 's/a/b/' a.py") == []
    assert shell_read_ranges("nl -ba a.py | sed -n '100,140p'") == [("a.py", (100, 140))]
    assert shell_read_ranges("cat a.py | head -n 3") == [("a.py", (1, 3))]


def test_searches_and_wrappers():
    assert shell_read_ranges("rg -n foo src") == []
    assert shell_read_ranges("grep -rn foo .") == []
    assert shell_read_ranges("/bin/bash -lc 'sed -n 1,50p src/x.py'") == [("src/x.py", (1, 50))]
    assert shell_read_ranges("cdb-exec cat src/x.py") == [("src/x.py", (1, None))]
    assert shell_read_ranges("cdb-exec 'nl -ba src/x.py | sed -n 1,9p'") == [("src/x.py", (1, 9))]
    assert shell_read_ranges("ls && cat a.py; rg x") == [("a.py", (1, None))]
    assert shell_read_ranges("cat *.py") == []


def test_read_volume_counts_each_line_once():
    files = {"src/a.py": "".join(f"line{i}\n" for i in range(1, 101)), "README.md": "x\n" * 50}
    calls = [ToolCall("Bash", {"command": "sed -n '1,10p' src/a.py"}),
             ToolCall("Bash", {"command": "sed -n '5,20p' /ws/repo/src/a.py"}),
             ToolCall("Read", {"file_path": "/ws/repo/README.md"}),
             ToolCall("Bash", {"command": "cdb-exec cat /testbed/src/a.py | head -n 1"})]
    vol = read_volume(calls[:3], ["/ws/repo", "/testbed"], files, ["src/a.py"])
    per_line = len("line1\n")
    assert vol["bytes_read"] == sum(len(f"line{i}\n") for i in range(1, 21))
    assert vol["files_read_source"] == 1
    assert vol["per_file"]["README.md"] == 100           # read, but not source: left out of bytes_read
    assert per_line == 6
    whole = read_volume(calls, ["/ws/repo", "/testbed"], files, ["src/a.py"])
    assert whole["bytes_read"] >= vol["bytes_read"]


def test_graded_paths_and_context_files():
    keep, drop = graded_paths(["src/a.py", "AGENTS.md", "pkg/CLAUDE.md", "docs/x.py", "README.md", "NOTES.json",
                               "pyproject.toml"], ["NOTES.json"])
    assert keep == ["src/a.py", "pyproject.toml"]
    assert set(drop) == {"AGENTS.md", "pkg/CLAUDE.md", "docs/x.py", "README.md", "NOTES.json"}
    assert is_context_file(".github/copilot-instructions.md") and is_context_file(".claude/settings.json")
    assert not is_context_file(".github/workflows/ci.yml")


def test_thin_removes_prose_only(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "conf.py").write_text("x = 1\n")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "README.md").write_text("hi\n")
    (tmp_path / "pkg" / "mod.py").write_text('"""Docstrings stay."""\n')
    (tmp_path / "guide.rst").write_text("g\n")
    out = thin(tmp_path)
    assert out["removed_dirs"] == ["docs"] and out["removed_files"] == 2
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()) == ["pkg/mod.py"]
    json.dumps(out)
