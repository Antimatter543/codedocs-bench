"""Generate a symbol map of a Python repository from its AST (the ``repomap`` scheme's tool).

Lists every source file; for Python files, its first docstring line, classes, functions and methods with
their signatures and first docstring lines. If the map exceeds the token budget (characters / 4), detail is
shed in order: docstring summaries, then methods, then the remaining functions per file (replaced by a
count), until it fits; as a last resort the file list itself is cut with a note.

    python3 -m cdbench.tools.repomap <repo> [--out FILE] [--max-tokens N] [--json]
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

from ..util import approx_tokens, is_source_path, iter_tree

HEADER = "# Repository map\n\nGenerated from the code's syntax tree. Signatures are exact; summaries are each docstring's first line.\n"


@dataclass
class Symbol:
    kind: str                  # class | def
    name: str
    signature: str
    summary: str
    lineno: int
    children: list["Symbol"] = field(default_factory=list)


@dataclass
class ModuleInfo:
    path: str
    summary: str = ""
    symbols: list[Symbol] = field(default_factory=list)
    local_imports: list[str] = field(default_factory=list)
    parse_error: bool = False


def _summary(node) -> str:
    doc = ast.get_docstring(node, clean=True) if isinstance(
        node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) else None
    return doc.strip().splitlines()[0].strip() if doc and doc.strip() else ""


def _signature(node) -> str:
    if isinstance(node, ast.ClassDef):
        bases = [ast.unparse(b) for b in node.bases] + [ast.unparse(k) for k in node.keywords]
        return f"class {node.name}({', '.join(bases)})" if bases else f"class {node.name}"
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    returns = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    return f"{prefix} {node.name}({ast.unparse(node.args)}){returns}"


def _symbols(body) -> list[Symbol]:
    out = []
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.append(Symbol("def", node.name, _signature(node), _summary(node), node.lineno))
        elif isinstance(node, ast.ClassDef):
            sym = Symbol("class", node.name, _signature(node), _summary(node), node.lineno)
            sym.children = [s for s in _symbols(node.body) if s.kind == "def"]
            out.append(sym)
    return out


def _module_index(paths: list[str]) -> dict[str, str]:
    index = {}
    for path in paths:
        if not path.endswith(".py"):
            continue
        parts = path[:-3].split("/")
        if parts[-1] == "__init__":
            parts = parts[:-1]
        if parts:
            index[".".join(parts)] = path
    return index


def _local_imports(tree: ast.Module, path: str, index: dict[str, str]) -> list[str]:
    package = path.split("/")[:-1]
    found: set[str] = set()
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - (node.level - 1)] if node.level > 1 else package
                stem = ".".join(base + ([node.module] if node.module else []))
            else:
                stem = node.module or ""
            names = [stem] + [f"{stem}.{a.name}" if stem else a.name for a in node.names]
        for name in names:
            while name:
                if name in index and index[name] != path:
                    found.add(index[name])
                    break
                name = name.rpartition(".")[0]
    return sorted(found)


def build_map(root: Path, exclude=lambda rel: False) -> list[ModuleInfo]:
    root = Path(root)
    files = [(rel, p) for rel, p in iter_tree(root)
             if is_source_path(rel) and p.is_file() and not p.is_symlink() and not exclude(rel)]
    index = _module_index([rel for rel, _ in files])
    modules = []
    for rel, path in files:
        info = ModuleInfo(path=rel)
        if rel.endswith(".py"):
            try:
                tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
                info.summary = _summary(tree)
                info.symbols = _symbols(tree.body)
                info.local_imports = _local_imports(tree, rel, index)
            except (SyntaxError, ValueError):
                info.parse_error = True
        modules.append(info)
    return modules


def render_markdown(modules: list[ModuleInfo], max_tokens: int = 4000) -> str:
    for level in (3, 2, 1, 0):
        text = _render(modules, level)
        if approx_tokens(text) <= max_tokens:
            return text
    # Even bare file names do not fit: cut the list.
    lines = HEADER.splitlines(keepends=True)
    budget = max_tokens * 4
    shown = 0
    for info in modules:
        line = f"{info.path}\n"
        if sum(len(x) for x in lines) + len(line) + 60 > budget:
            break
        lines.append(line)
        shown += 1
    lines.append(f"... {len(modules) - shown} more files not shown (token budget)\n")
    return "".join(lines)


def _render(modules: list[ModuleInfo], level: int) -> str:
    """level 3: everything; 2: no summaries on symbols; 1: no methods; 0: file names and counts only."""
    out = [HEADER, ""]
    for info in modules:
        head = info.path
        if info.summary and level >= 1:
            head += f" — {info.summary}"
        if info.parse_error:
            head += " (does not parse)"
        out.append(head)
        if level == 0:
            if info.symbols:
                out.append(f"  ({len(info.symbols)} top-level definitions)")
            continue
        for sym in info.symbols:
            line = f"  {sym.signature}"
            if level >= 3 and sym.summary:
                line += f"  # {sym.summary}"
            out.append(line)
            if level >= 2:
                for child in sym.children:
                    cline = f"    {child.signature}"
                    if level >= 3 and child.summary:
                        cline += f"  # {child.summary}"
                    out.append(cline)
            elif sym.children:
                out.append(f"    ({len(sym.children)} methods)")
    return "\n".join(out).rstrip() + "\n"


def module_map_json(modules: list[ModuleInfo]) -> dict:
    """A mechanical instance of the map-json schema (used by the scripted scribe)."""
    return {
        "schema": 1,
        "modules": [
            {
                "path": m.path,
                "responsibility": m.summary or "",
                "depends_on": m.local_imports,
                "extension_points": [],
                "invariants": [],
            }
            for m in modules
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write a symbol map of a repository.")
    parser.add_argument("repo", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--max-tokens", type=int, default=4000)
    parser.add_argument("--json", action="store_true", help="emit the module map JSON instead")
    args = parser.parse_args(argv)
    if not args.repo.is_dir():
        print(f"error: {args.repo} is not a directory", file=sys.stderr)
        return 2
    out_rel = None
    if args.out is not None:
        try:
            out_rel = args.out.resolve().relative_to(args.repo.resolve()).as_posix()
        except ValueError:
            out_rel = None
    modules = build_map(args.repo, exclude=lambda rel: rel == out_rel)
    text = json.dumps(module_map_json(modules), indent=2) + "\n" if args.json \
        else render_markdown(modules, args.max_tokens)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
