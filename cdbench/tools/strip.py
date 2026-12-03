"""Remove comments and docstrings from Python files without changing behaviour (the ``bare`` scheme).

Comments go via ``tokenize``; docstrings via ``ast`` (a body left empty gets ``pass``). The shebang and the
encoding cookie are kept, because they affect how the file runs or decodes.

Every rewrite is verified: the stripped file must parse to the same AST as the original with docstrings
removed, or the file is left untouched and reported. A file that reads ``__doc__`` keeps its docstrings
(stripping them would change, say, argparse help text) and loses only its comments.

    python3 -m cdbench.tools.strip <dir> [--out <dir>]      # in place unless --out is given
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import re
import shutil
import sys
import tokenize
from dataclasses import dataclass, field
from pathlib import Path

CODING_RE = re.compile(r"^[ \t\f]*#.*?coding[:=][ \t]*[-\w.]+")
DOC_OWNERS = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass
class StripReport:
    files: int = 0
    stripped: int = 0
    kept_docstrings: list[str] = field(default_factory=list)   # files that use __doc__
    skipped: list[str] = field(default_factory=list)           # files left untouched (unparsable / unsafe)


def _docstring_nodes(tree: ast.AST) -> list[tuple[ast.Expr, bool]]:
    """(docstring Expr node, is it the only statement of its body)."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, DOC_OWNERS) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) \
                    and isinstance(first.value.value, str):
                found.append((first, len(node.body) == 1))
    return found


def _uses_doc(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "__doc__":
            return True
        if isinstance(node, ast.Attribute) and node.attr == "__doc__":
            return True
    return False


def _without_docstrings(tree: ast.AST) -> ast.AST:
    for node in ast.walk(tree):
        if isinstance(node, DOC_OWNERS) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) \
                    and isinstance(first.value.value, str):
                node.body = node.body[1:] or ([] if isinstance(node, ast.Module) else [ast.Pass()])
    return tree


def strip_source(source: str, keep_docstrings: bool = False) -> str:
    """Return source without comments (and docstrings unless kept). Raises SyntaxError on bad input.

    A comment or docstring that fills its lines takes the whole lines with it; one that shares a line with
    code is cut out alone. No other line is touched, so string literals are never altered.
    """
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    starts, pos = [], 0
    for line in lines:
        starts.append(pos)
        pos += len(line)
    starts.append(pos)

    def char_offset(lineno: int, byte_col: int) -> int:
        line = lines[lineno - 1]
        return starts[lineno - 1] + len(line.encode("utf-8")[:byte_col].decode("utf-8", errors="replace"))

    def span(first: int, last: int, start: int, end: int, replacement: str) -> tuple[int, int, str]:
        """Widen to whole lines when the cut leaves only whitespace on them."""
        line_start, line_end = starts[first - 1], starts[last]
        if not source[line_start:start].strip() and not source[end:line_end].strip():
            if replacement:
                indent = source[line_start:start]
                newline = "\n" if source[line_end - 1:line_end] == "\n" else ""
                return line_start, line_end, indent + replacement + newline
            return line_start, line_end, ""
        # Shares its line with code: also drop the whitespace just before a trailing comment.
        while not replacement and start > line_start and source[start - 1] in " \t":
            start -= 1
        return start, end, replacement

    edits: list[tuple[int, int, str]] = []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type != tokenize.COMMENT:
            continue
        row, col = tok.start
        if row == 1 and tok.string.startswith("#!"):
            continue
        if row <= 2 and CODING_RE.match(lines[row - 1]):
            continue
        start = starts[row - 1] + col
        edits.append(span(row, row, start, start + len(tok.string), ""))
    if not keep_docstrings:
        for node, only in _docstring_nodes(tree):
            start = char_offset(node.lineno, node.col_offset)
            end = char_offset(node.end_lineno, node.end_col_offset)
            replacement = "pass" if only and not _is_module_doc(tree, node) else ""
            edits.append(span(node.lineno, node.end_lineno, start, end, replacement))

    edits.sort()
    out, cursor = [], 0
    for start, end, replacement in edits:
        if start < cursor:
            continue
        out.append(source[cursor:start])
        out.append(replacement)
        cursor = end
    out.append(source[cursor:])
    return "".join(out)


def _is_module_doc(tree: ast.AST, node: ast.AST) -> bool:
    return isinstance(tree, ast.Module) and bool(tree.body) and tree.body[0] is node


def same_behaviour(original: str, stripped: str, docstrings_removed: bool) -> bool:
    try:
        before = ast.parse(original)
        after = ast.parse(stripped)
    except SyntaxError:
        return False
    if docstrings_removed:
        before = _without_docstrings(before)
    return ast.dump(before) == ast.dump(after)


def strip_file(path: Path, dest: Path, report: StripReport, rel: str) -> None:
    report.files += 1
    try:
        raw = path.read_bytes()
        source = raw.decode("utf-8")
        tree = ast.parse(source)
    except (UnicodeDecodeError, SyntaxError, ValueError):
        report.skipped.append(rel)
        if dest != path:
            shutil.copy2(path, dest)
        return
    keep = _uses_doc(tree)
    if keep:
        report.kept_docstrings.append(rel)
    try:
        stripped = strip_source(source, keep_docstrings=keep)
    except (SyntaxError, tokenize.TokenError, ValueError):
        stripped = None
    if stripped is None or not same_behaviour(source, stripped, docstrings_removed=not keep):
        report.skipped.append(rel)
        if dest != path:
            shutil.copy2(path, dest)
        return
    dest.write_text(stripped, encoding="utf-8")
    shutil.copymode(path, dest)
    report.stripped += 1


def strip_tree(src: Path, out: Path | None = None) -> StripReport:
    from ..util import iter_tree

    src = Path(src)
    report = StripReport()
    if out is not None:
        out = Path(out)
        out.mkdir(parents=True, exist_ok=True)
    for rel, path in iter_tree(src):
        dest = (out / rel) if out is not None else path
        if out is not None:
            dest.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink() or not path.is_file():
            if out is not None and path.is_symlink():
                dest.symlink_to(path.readlink())
            continue
        if path.suffix == ".py":
            strip_file(path, dest, report, rel)
        elif out is not None:
            shutil.copy2(path, dest)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Strip comments and docstrings from a Python tree.")
    parser.add_argument("src", type=Path)
    parser.add_argument("--out", type=Path, help="write here instead of editing in place")
    args = parser.parse_args(argv)
    if not args.src.is_dir():
        print(f"error: {args.src} is not a directory", file=sys.stderr)
        return 2
    report = strip_tree(args.src, args.out)
    print(json.dumps(report.__dict__))
    return 0


if __name__ == "__main__":
    sys.exit(main())
