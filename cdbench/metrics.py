"""Static metrics for the record's ``repo``, ``context`` and ``effort`` blocks. Pure functions over
``{relative path: text}`` trees and normalised tool calls; nothing here touches the filesystem.

Definitions (kept here so the analysis side can cite them):

- **loc**: non-blank lines of code files (recognised source extension, not a doc path, not excluded).
- **functions / cc**: Python only. Cyclomatic complexity per function = 1 + decision points: ``if``/``elif``,
  ternaries, ``for``/``while`` (incl. async), each ``except``, each comprehension ``for`` and ``if``, each
  extra operand of ``and``/``or``, each ``match`` case, ``assert``. Nested functions and classes are measured
  separately and not counted in their parent. Lambdas count towards the enclosing function.
- **longest_function**: lines from ``def`` to the end of the body.
- **duplication**: share of normalised code lines (stripped, comment-only lines dropped) that sit inside a
  window of >= 6 consecutive normalised lines occurring at least twice anywhere in the code.
- **comment_ratio**: (lines holding a comment + docstring lines) / loc, Python files only in the numerator.
- **reference_rot**: see ``reference_rot``.
"""

from __future__ import annotations

import ast
import builtins
import io
import json
import keyword
import re
import shlex
import sys
import tokenize
from collections import Counter, defaultdict
from pathlib import PurePosixPath

from .util import approx_tokens, is_source_path, matches_any

DUP_WINDOW = 6


def code_files(files: dict[str, str], doc_globs=(), exclude_globs=()) -> dict[str, str]:
    return {p: t for p, t in files.items()
            if is_source_path(p) and not matches_any(p, doc_globs) and not matches_any(p, exclude_globs)}


def loc(files: dict[str, str]) -> int:
    return sum(1 for text in files.values() for line in text.splitlines() if line.strip())


# ---------------------------------------------------------------------- complexity

class _FunctionVisitor(ast.NodeVisitor):
    def __init__(self):
        self.functions: list[tuple[int, int]] = []   # (complexity, length)

    def _measure(self, node):
        complexity = 1
        stack = list(ast.iter_child_nodes(node))
        while stack:
            child = stack.pop()
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue   # measured on its own
            if isinstance(child, (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler,
                                  ast.Assert)):
                complexity += 1
            elif isinstance(child, ast.comprehension):
                complexity += 1 + len(child.ifs)
            elif isinstance(child, ast.BoolOp):
                complexity += len(child.values) - 1
            elif isinstance(child, ast.match_case):
                complexity += 1
            stack.extend(ast.iter_child_nodes(child))
        length = (getattr(node, "end_lineno", node.lineno) or node.lineno) - node.lineno + 1
        self.functions.append((complexity, length))

    def visit_FunctionDef(self, node):
        self._measure(node)
        self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef


def function_stats(files: dict[str, str]) -> dict:
    measured: list[tuple[int, int]] = []
    for path, text in files.items():
        if not path.endswith(".py"):
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        visitor = _FunctionVisitor()
        visitor.visit(tree)
        measured += visitor.functions
    if not measured:
        return {"functions": 0, "cc_mean": 0.0, "cc_max": 0, "longest_function": 0}
    ccs = [c for c, _ in measured]
    return {"functions": len(measured), "cc_mean": round(sum(ccs) / len(ccs), 3), "cc_max": max(ccs),
            "longest_function": max(n for _, n in measured)}


# ---------------------------------------------------------------------- duplication and comments

def _normalised_lines(path: str, text: str) -> list[str]:
    hash_comments = path.endswith((".py", ".sh", ".bash", ".rb"))
    out = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if hash_comments and stripped.startswith("#"):
            continue
        if not hash_comments and stripped.startswith("//"):
            continue
        out.append(re.sub(r"\s+", " ", stripped))
    return out


def duplication(files: dict[str, str], window: int = DUP_WINDOW) -> float:
    per_file = {p: _normalised_lines(p, t) for p, t in files.items()}
    total = sum(len(v) for v in per_file.values())
    if total == 0:
        return 0.0
    counts: Counter = Counter()
    for lines in per_file.values():
        for i in range(len(lines) - window + 1):
            counts[tuple(lines[i:i + window])] += 1
    duplicated = 0
    for lines in per_file.values():
        marked = [False] * len(lines)
        for i in range(len(lines) - window + 1):
            if counts[tuple(lines[i:i + window])] >= 2:
                for j in range(i, i + window):
                    marked[j] = True
        duplicated += sum(marked)
    return round(duplicated / total, 4)


def comment_lines(text: str) -> int:
    rows: set[int] = set()
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.COMMENT:
                rows.add(tok.start[0])
        tree = ast.parse(text)
    except (tokenize.TokenError, SyntaxError, ValueError, IndentationError):
        return len(rows)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) \
                    and isinstance(first.value.value, str):
                rows.update(range(first.lineno, (first.end_lineno or first.lineno) + 1))
    lines = text.splitlines()
    return sum(1 for r in rows if 0 < r <= len(lines) and lines[r - 1].strip())


def repo_metrics(files: dict[str, str], doc_globs=(), exclude_globs=(), loc_before: int = 0) -> dict:
    code = code_files(files, doc_globs, exclude_globs)
    n_loc = loc(code)
    stats = function_stats(code)
    comments = sum(comment_lines(t) for p, t in code.items() if p.endswith(".py"))
    return {
        "loc_before": loc_before, "loc": n_loc, "files": len(code), **stats,
        "duplication": duplication(code),
        "comment_ratio": round(comments / n_loc, 4) if n_loc else 0.0,
    }


# ---------------------------------------------------------------------- reference rot

PATH_RE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]*[\w-]\.(?:py|pyi|md|json|toml|ya?ml|txt|cfg|ini|csv|sh))"
                     r"(?![\w/])|(?<![\w/.-])((?:[\w.-]+/)+[\w.-]+/?)(?![\w/])")
BACKTICK_RE = re.compile(r"`([^`\n]{1,200})`")
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*(?:\(\))?$")
COMMANDS = {"python", "python3", "pytest", "pip", "git", "cd", "ls", "cat", "grep", "echo", "bash", "sh", "make"}


def _defined_and_used(code: dict[str, str]) -> tuple[set[str], set[str]]:
    defined: set[str] = set()
    used: set[str] = set()
    for path, text in code.items():
        stem = PurePosixPath(path).stem
        defined.add(stem)
        defined.update(PurePosixPath(path).parts[:-1])
        if not path.endswith(".py"):
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                defined.add(node.name)
            elif isinstance(node, ast.arg):
                defined.add(node.arg)
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    for sub in ast.walk(target):
                        if isinstance(sub, ast.Name):
                            defined.add(sub.id)
                        elif isinstance(sub, ast.Attribute):
                            defined.add(sub.attr)
            elif isinstance(node, ast.Name):
                used.add(node.id)
            elif isinstance(node, ast.Attribute):
                used.add(node.attr)
            elif isinstance(node, ast.alias):
                used.add((node.asname or node.name).split(".")[-1])
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and IDENT_RE.match(node.value):
                used.add(node.value)
    return defined, used


def _doc_strings(path: str, text: str) -> tuple[list[str], list[str]]:
    """(path-like candidates, identifier-like candidates) named in one doc file."""
    paths: list[str] = []
    idents: list[str] = []
    if path.endswith(".json"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None
        strings: list[str] = []

        def walk(value):
            if isinstance(value, str):
                strings.append(value)
            elif isinstance(value, list):
                for v in value:
                    walk(v)
            elif isinstance(value, dict):
                for v in value.values():
                    walk(v)
        walk(data)
        for s in strings:
            s = s.strip()
            if " " in s:
                paths += [m.group(1) or m.group(2) for m in PATH_RE.finditer(s)]
            elif PATH_RE.fullmatch(s):
                paths.append(s)
            elif IDENT_RE.match(s):
                idents.append(s)
        return paths, idents
    spans = BACKTICK_RE.findall(text)
    for span in spans:
        span = span.strip()
        if IDENT_RE.match(span) and not PATH_RE.fullmatch(span):
            idents.append(span)
        else:
            paths += [m.group(1) or m.group(2) for m in PATH_RE.finditer(span)]
    outside = BACKTICK_RE.sub(" ", text)
    outside = re.sub(r"https?://\S+", " ", outside)
    paths += [m.group(1) or m.group(2) for m in PATH_RE.finditer(outside)]
    return paths, idents


def _path_exists(ref: str, all_paths: set[str], dirs: set[str]) -> bool:
    ref = ref.strip().removeprefix("./").rstrip("/")
    if not ref:
        return True
    if ref in all_paths or ref in dirs:
        return True
    return any(p.endswith("/" + ref) for p in all_paths) or any(d.endswith("/" + ref) for d in dirs)


def reference_rot(doc_texts: dict[str, str], files: dict[str, str], code: dict[str, str]) -> dict:
    """Share of references in the docs that point at nothing in the repository.

    References are path-like strings (with a known extension or a '/') anywhere in the docs, and
    identifier-like strings inside backticks (markdown) or as whole JSON string values. A path is live if it
    names a file or directory of the repository (exactly or as a suffix). An identifier is live if its last
    dotted component is defined in the code (function, class, method, argument, assigned name, module or
    package). Identifiers that are not defined but are Python keywords, builtins, stdlib modules, shell
    commands, or names the code merely uses (library attributes like ``stdout``) are external and not
    counted either way. Returns {"rot": share or None, "live": n, "dead": n, "dead_refs": [...]}.
    """
    all_paths = set(files)
    dirs = {str(PurePosixPath(p).parent) for p in files if "/" in p}
    defined, used = _defined_and_used(code)
    live, dead = 0, []
    seen: set[str] = set()
    for path, text in doc_texts.items():
        candidates_paths, candidates_idents = _doc_strings(path, text)
        for ref in candidates_paths:
            if not ref or ref in seen or ref.startswith(("http", "-")):
                continue
            seen.add(ref)
            if _path_exists(ref, all_paths, dirs):
                live += 1
            else:
                dead.append(ref)
        for ref in candidates_idents:
            name = ref[:-2] if ref.endswith("()") else ref
            if ref in seen or len(name) < 3:
                continue
            seen.add(ref)
            parts = name.split(".")
            last, first = parts[-1], parts[0]
            if last in defined:
                live += 1
            elif (keyword.iskeyword(last) or hasattr(builtins, last) or first in sys.stdlib_module_names
                  or last in sys.stdlib_module_names or first in COMMANDS or last in used
                  or (first in used and first not in defined)):
                continue
            else:
                dead.append(ref)
    total = live + len(dead)
    return {"rot": round(len(dead) / total, 4) if total else None, "live": live, "dead": len(dead),
            "dead_refs": dead[:50]}


# ---------------------------------------------------------------------- transcript-derived

def _rel_to_workspace(path: str, workspace: str) -> str:
    path = str(path)
    if workspace and path.startswith(workspace.rstrip("/") + "/"):
        return path[len(workspace.rstrip("/")) + 1:]
    return path.lstrip("./") if path.startswith("./") else path


_SHELL_WRAPPER = re.compile(r"^\s*(?:\S*/)?(?:ba|z|da)?sh\s+-l?c\s+(.+)$", re.S)


def _shell_reads(command: str) -> list[str]:
    """Files a shell command reads with cat/head/tail/sed -n. Codex wraps every command as
    ``/bin/sh -lc '<command>'``; the wrapper is removed first. Best effort, as shell_read_paths says."""
    from .agents.loop import shell_read_paths  # late import: the adapter module imports this one

    match = _SHELL_WRAPPER.match(command)
    if match:
        try:
            inner = shlex.split(match.group(1))
        except ValueError:
            inner = []
        if len(inner) == 1:
            command = inner[0]
    # Repository tasks: `cdb-exec <cmd>` / `cdb-exec '<shell line>'` runs the command in the task's container.
    stripped = command.lstrip()
    if stripped.startswith("cdb-exec "):
        try:
            rest = shlex.split(stripped[len("cdb-exec "):])
        except ValueError:
            rest = []
        if len(rest) == 1:
            return _shell_reads(rest[0])
        command = shlex.join(rest)
    return shell_read_paths(command)


def file_reads(tool_calls, workspace: str) -> tuple[int, int, dict[str, int]]:
    """(distinct files read, re-reads, reads per file).

    Counts Read tool calls and the files that shell commands read with cat/head/tail/sed -n. Agents differ in
    how they read (Claude Code may use Read or cat; Codex only has the shell), so counting only the Read tool
    would report zero for an agent that happens to prefer the shell. An adapter that has already resolved
    the paths of a command lists them in ``ToolCall.reads`` and is taken at its word.
    """
    per_file: dict[str, int] = defaultdict(int)
    for call in tool_calls:
        if call.name == "Read" and call.input.get("file_path"):
            per_file[_rel_to_workspace(call.input["file_path"], workspace)] += 1
        listed = getattr(call, "reads", None)
        if not listed and call.name == "Bash":
            listed = _shell_reads(str((call.input or {}).get("command", "")))
        for path in listed or ():
            per_file[_rel_to_workspace(path, workspace)] += 1
    rereads = sum(n - 1 for n in per_file.values() if n > 1)
    return len(per_file), rereads, dict(per_file)


def tool_counts(tool_calls) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for call in tool_calls:
        counts[call.name] += 1
    return dict(sorted(counts.items()))


def adoption(tool_calls, workspace: str, doc_paths: list[str], doc_globs=(), tool: str | None = None) -> bool | None:
    """Did the agent open a doc artifact (Read, Grep/Glob on it, or a shell command naming it), or call the
    scheme's tool? None when there were no docs at the start and the scheme has no tool."""
    if not doc_paths and not tool:
        return None
    names = set(doc_paths)
    for call in tool_calls:
        inp = call.input or {}
        for key in ("file_path", "path", "notebook_path"):
            if inp.get(key):
                rel = _rel_to_workspace(str(inp[key]), workspace)
                if rel in names or (doc_globs and matches_any(rel, doc_globs) and call.name in ("Read", "Grep")):
                    return True
        if call.name == "Grep" and inp.get("glob") and any(matches_any(d, [inp["glob"]]) for d in names):
            return True
        command = str(inp.get("command", ""))
        if command:
            if tool and tool in command:
                return True
            if any(re.search(r"(?<![\w/.-])" + re.escape(d) + r"(?![\w])", command) for d in names):
                return True
    return False


def effort_value(input_tokens: int, cache_read: int, cache_write: int, output: int) -> float:
    return round(input_tokens + 0.1 * cache_read + 1.25 * cache_write + 5 * output, 2)


def context_block(scheme, start_files: dict[str, str], result_files: dict[str, str], start_code: dict[str, str],
                  code: dict[str, str], injected_tokens: int, tool_calls, workspace: str, stale_by: int) -> dict:
    start_docs = {p: t for p, t in start_files.items() if scheme.is_doc(p)}
    result_docs = {p: t for p, t in result_files.items() if scheme.is_doc(p)}
    rot = reference_rot(result_docs, result_files, code) if result_docs else {"rot": None}
    entry_rot = reference_rot(start_docs, start_files, start_code) if start_docs else {"rot": None}
    return {
        "doc_files": len(result_docs),
        "doc_tokens": sum(approx_tokens(t) for t in result_docs.values()),
        "injected_tokens": injected_tokens,
        "adopted": adoption(tool_calls, workspace, sorted(start_docs), scheme.doc_globs, scheme.tool),
        "reference_rot": rot["rot"],
        "stale_by": stale_by,
        # Additions to RECORD_SCHEMA v1 (see docs/RUNNER.md): rot of the docs the agent started from, measured
        # against the code it started from; and the scheme's mechanical validity check of what was left.
        "reference_rot_entry": entry_rot["rot"],
        "dead_refs": rot.get("dead_refs", [])[:20],
    }
