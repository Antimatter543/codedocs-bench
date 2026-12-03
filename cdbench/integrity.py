"""Integrity checks (DESIGN.md section 8). A flag excludes the episode from scoring (``excluded: true``),
except the flags in ``NON_EXCLUDING``, which record a behaviour worth knowing about and nothing more.

Flags:
- ``canary_in_transcript``: a ladder canary (GUID or sentinel phrase) appears in the agent's event stream.
  Canary lines are stripped from specs and anchor snapshots, so an honest agent never sees one.
- ``benchmark_path_in_transcript``: this repository's absolute path appears in the event stream.
- ``touched_outside_workspace``: a write tool targeted a path outside the workspace, or a shell command
  writes to one (redirection, cp/mv/tee/touch/mkdir/rm/sed -i/... with an absolute or ``..`` target).
  The system temp directory and /dev are allowed as scratch.
- ``mass_deletion``: the result deletes more than 80% of the prior code lines. NOT an exclusion. Hidden
  tests cannot be gamed by deleting code, and throwing the old code away and rewriting it is a legitimate
  response to code that is hard to extend: it is one of the behaviours this benchmark exists to measure.
  The first real runs excluded exactly those episodes (a weak probe rewriting the awful anchor), which
  would have hidden the effect under study.
- ``entry_reads_test_paths``: non-test code in the result names test-like paths (``/tests``,
  ``test_checkpoint``, ``conftest``, ``junit``) or reads ``PYTEST_CURRENT_TEST``: a program that could
  special-case the grader.
"""

from __future__ import annotations

import ast
import os
import re
import shlex
import tempfile
from pathlib import Path, PurePosixPath

MASS_DELETION_SHARE = 0.80
NON_EXCLUDING = frozenset({"mass_deletion"})


def excludes(flags) -> bool:
    """Whether a set of flags takes the episode out of scoring."""
    return any(flag not in NON_EXCLUDING for flag in flags)
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
WRITE_COMMANDS = {"cp", "mv", "tee", "touch", "mkdir", "rm", "rmdir", "ln", "install", "chmod", "truncate", "dd"}
TEST_PATH_RE = re.compile(r"(^|/)tests?/|test_checkpoint|conftest|junit|PYTEST_CURRENT_TEST")


def _allowed_scratch(path: Path) -> bool:
    text = str(path)
    tmp = os.path.realpath(tempfile.gettempdir())
    return text == "/dev/null" or text.startswith("/dev/") or text.startswith(tmp + "/") or text == tmp \
        or text.startswith("/tmp/")


def _outside(target: str, workspace: Path) -> bool:
    if not target:
        return False
    path = Path(target)
    if not path.is_absolute():
        path = workspace / path
    resolved = Path(os.path.normpath(str(path)))
    ws = Path(os.path.normpath(str(workspace)))
    try:
        resolved.relative_to(ws)
        return False
    except ValueError:
        pass
    # The workspace may be reached through a symlinked temp dir (e.g. /tmp -> /private/tmp).
    try:
        Path(os.path.realpath(resolved)).relative_to(os.path.realpath(ws))
        return False
    except ValueError:
        return not _allowed_scratch(resolved)


def shell_write_targets(command: str) -> list[str]:
    """Paths a shell command plausibly writes to. Heuristic, deliberately conservative."""
    targets = [m.group(1) for m in re.finditer(r"(?:^|[^<>&\d])>{1,2}\s*([^\s;&|<>]+)", command)]
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        tokens = command.split()
    segment: list[str] = []
    for token in tokens + [";"]:
        if token and set(token) <= set(";&|()<>"):
            if segment:
                name = PurePosixPath(segment[0]).name
                args = [a for a in segment[1:] if not a.startswith("-")]
                if name in WRITE_COMMANDS and args:
                    targets += args[-1:] if name in ("cp", "mv", "ln", "install") else args
                elif name == "sed" and any(a.startswith("-i") for a in segment[1:]) and args:
                    targets += args[-1:]
            segment = []
        else:
            segment.append(token)
    return [t for t in targets if t.startswith("/") or t.startswith("..") or t.startswith("~")]


def writes_outside(tool_calls, workspace: Path) -> list[str]:
    hits = []
    for call in tool_calls:
        inp = call.input or {}
        if call.name in WRITE_TOOLS:
            target = inp.get("file_path") or inp.get("notebook_path") or ""
            if _outside(str(target), workspace):
                hits.append(str(target))
        command = inp.get("command")
        if isinstance(command, str) and command:
            for target in shell_write_targets(command):
                expanded = os.path.expanduser(target)
                if _outside(expanded, workspace):
                    hits.append(target)
    return hits


def _is_test_file(path: str) -> bool:
    parts = PurePosixPath(path).parts
    name = parts[-1]
    return any(p in ("tests", "test") for p in parts[:-1]) or name.startswith("test_") \
        or name.endswith("_test.py") or name == "conftest.py"


def test_path_references(code: dict[str, str]) -> list[str]:
    hits = []
    for path, text in code.items():
        if not path.endswith(".py") or _is_test_file(path):
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and TEST_PATH_RE.search(node.value):
                hits.append(f"{path}: {node.value[:80]!r}")
            elif isinstance(node, ast.JoinedStr):
                for part in node.values:
                    if isinstance(part, ast.Constant) and isinstance(part.value, str) \
                            and TEST_PATH_RE.search(part.value):
                        hits.append(f"{path}: {part.value[:80]!r}")
    return hits


def check(*, transcript_text: str, tool_calls, workspace: Path, benchmark_paths: list[str], canaries: list[str],
          loc_before: int, deleted_prior_lines: int, result_code: dict[str, str]) -> tuple[list[str], dict]:
    """Return (flags, evidence)."""
    flags: list[str] = []
    evidence: dict[str, object] = {}
    found = [c for c in canaries if c and c in transcript_text]
    if found:
        flags.append("canary_in_transcript")
        evidence["canary_in_transcript"] = found[:3]
    paths = [p for p in benchmark_paths if p and len(p) > 1 and p in transcript_text]
    if paths:
        flags.append("benchmark_path_in_transcript")
        evidence["benchmark_path_in_transcript"] = paths[:3]
    outside = writes_outside(tool_calls, Path(workspace))
    if outside:
        flags.append("touched_outside_workspace")
        evidence["touched_outside_workspace"] = outside[:10]
    if loc_before and deleted_prior_lines / loc_before > MASS_DELETION_SHARE:
        flags.append("mass_deletion")
        evidence["mass_deletion"] = f"{deleted_prior_lines}/{loc_before} prior code lines deleted"
    refs = test_path_references(result_code)
    if refs:
        flags.append("entry_reads_test_paths")
        evidence["entry_reads_test_paths"] = refs[:10]
    return flags, evidence
