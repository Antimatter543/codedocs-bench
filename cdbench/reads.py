"""How much of the codebase an agent read: the read fraction (HYPOTHESES.md, H5).

``bytes_read`` is the number of bytes of the start tree's own source files (``trees.source_files``: source
extension, not a doc, not vendored or generated) that the transcript shows the agent reading, with every line
counted once however often it was read. ``read_fraction = bytes_read / source_bytes``.

What counts as a read, as far as a transcript allows:

- a Read tool call (Claude Code): the whole file, or lines ``offset .. offset+limit-1``;
- ``cat``, ``nl``, ``less``, ``more``, ``bat`` on files: whole files;
- ``head [-n N | -N] FILE``: the first N lines (10 by default); ``tail [-n N] FILE``: the last N, ``-n +N`` from
  line N; ``head -c`` / ``tail -c`` count as the whole file (rare; an over-count);
- ``sed -n 'A,Bp' FILE`` (also ``Ap``, ``A,$p``, several ranges joined by ``;``, or given with ``-e``): those lines;
  any other ``sed -n`` script (``/re/p``) is a search, not a read;
- a pipe from ``cat``/``nl`` of one file into ``sed -n RANGE``, ``head`` or ``tail``: that range of the file;
- the same commands run through ``cdb-exec`` (``cdb-exec cat f`` or ``cdb-exec 'nl -ba f | sed -n 1,80p'``) and
  inside Codex's ``bash -lc '...'`` wrapper.

Not counted: ``grep``/``rg``/``git grep`` output (a search shows matching lines, not the file), ``awk``, Python or
other programs that print files, paths built from variables or globs, and reads after a ``cd`` (paths are
resolved against the workspace root, or the container's repository path). The figure is therefore a lower bound
for agents that read through scripts, and close to exact for agents that read with the commands above.
"""

from __future__ import annotations

import re
import shlex
from collections import defaultdict
from pathlib import PurePosixPath

WHOLE_COMMANDS = {"cat", "nl", "less", "more", "bat"}
RANGE_COMMANDS = {"head", "tail", "sed"}
WRAPPERS = {"cdb-exec"}
_SHELL_WRAPPER = re.compile(r"^\s*(?:\S*/)?(?:ba|z|da)?sh\s+-l?c\s+(.+)$", re.S)
_SED_RANGE = re.compile(r"^\s*(\d+)\s*(?:,\s*(\d+|\$)\s*)?p\s*$")

Range = tuple[int, int | None]      # 1-based inclusive; (-N, None) = last N lines; end None = to the end


def _tokens(command: str) -> list[str]:
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        return list(lexer)
    except ValueError:
        return []


def _pipelines(command: str) -> list[list[list[str]]]:
    """[[stage argv, ...] per pipeline]; pipelines split on ; && || & and newlines, stages on |."""
    out: list[list[list[str]]] = []
    stages: list[list[str]] = []
    current: list[str] = []
    for tok in _tokens(command) + [";"]:
        if tok and set(tok) <= set(";&|()<>\n"):
            if tok in ("<", ">", ">>", "2>", "&>"):
                current.append(tok)
                continue
            if current:
                stages.append(current)
            current = []
            if tok != "|":
                if stages:
                    out.append(stages)
                stages = []
        else:
            current.append(tok)
    return out


def _unwrap(argv: list[str]) -> list[str] | str:
    """Strip cdb-exec / bash -c wrappers. Returns argv, or a string to be parsed as a shell line."""
    while argv and PurePosixPath(argv[0]).name in WRAPPERS:
        argv = argv[1:]
        if len(argv) == 1:
            return argv[0]
    if len(argv) >= 3 and PurePosixPath(argv[0]).name in ("bash", "sh", "zsh") and argv[1] in ("-c", "-lc", "-l"):
        return argv[-1]
    return argv


def _files(args: list[str], value_opts: set[str]) -> list[str]:
    out, skip = [], False
    for a in args:
        if skip:
            skip = False
            continue
        if a in value_opts:
            skip = True
            continue
        if a.startswith("-") or a in ("<", ">", ">>"):
            continue
        if any(c in a for c in "*?[$`~"):
            continue
        out.append(a)
    return out


def _count_opt(args: list[str], default: int = 10) -> tuple[Range | None, bool, bool]:
    """Parse head/tail line options: (range spec, from_start for tail +N, bytes mode)."""
    n: str | None = None
    by_bytes = False
    for i, a in enumerate(args):
        if a in ("-n", "--lines") and i + 1 < len(args):
            n = args[i + 1]
        elif a.startswith("--lines="):
            n = a.split("=", 1)[1]
        elif a.startswith("-n") and len(a) > 2:
            n = a[2:]
        elif re.fullmatch(r"-\d+", a):
            n = a[1:]
        elif a in ("-c", "--bytes") or a.startswith(("-c", "--bytes=")):
            by_bytes = True
    plus = n is not None and n.startswith("+")
    try:
        value = int(n.lstrip("+")) if n is not None else default
    except ValueError:
        value = default
    return (value, None), plus, by_bytes


def _head_tail(name: str, args: list[str]) -> Range | None:
    (value, _), plus, by_bytes = _count_opt(args)
    if by_bytes:
        return (1, None)
    if name == "head":
        return (1, max(value, 0))
    return (max(value, 1), None) if plus else (-max(value, 0), None)


def _sed_ranges(args: list[str]) -> tuple[list[Range], list[str]] | None:
    """(ranges, files) for ``sed -n`` print scripts; None if it is not a plain line-range read."""
    if not any(a in ("-n", "--quiet", "--silent") or (a.startswith("-") and not a.startswith("--") and "n" in a[1:]
                                                     and "i" not in a[1:]) for a in args):
        return None
    scripts, rest, i = [], [], 0
    while i < len(args):
        a = args[i]
        if a in ("-e", "--expression") and i + 1 < len(args):
            scripts.append(args[i + 1])
            i += 2
            continue
        if not a.startswith("-"):
            rest.append(a)
        i += 1
    if not scripts and rest:
        scripts, rest = [rest[0]], rest[1:]
    ranges: list[Range] = []
    for script in scripts:
        for part in script.split(";"):
            if not part.strip():
                continue
            m = _SED_RANGE.match(part)
            if not m:
                return None
            start = int(m.group(1))
            end = m.group(2)
            ranges.append((start, None if end == "$" else (int(end) if end else start)))
    files = [f for f in rest if not any(c in f for c in "*?[$`~")]
    return ranges, files


def _stage_reads(argv: list[str]) -> list[tuple[str, Range]] | None:
    """Reads of one pipeline stage that names its own files; [] when it reads none; None if not a reader."""
    if not argv:
        return None
    name = PurePosixPath(argv[0]).name
    args = argv[1:]
    if name in WHOLE_COMMANDS:
        return [(f, (1, None)) for f in _files(args, {"-b", "-s", "-v", "-w", "-n"} if name == "nl" else set())]
    if name in ("head", "tail"):
        rng = _head_tail(name, args)
        return [(f, rng) for f in _files(args, {"-n", "-c", "--lines", "--bytes"})]
    if name == "sed":
        parsed = _sed_ranges(args)
        if parsed is None:
            return None
        ranges, files = parsed
        return [(f, r) for f in files for r in ranges]
    return None


def _filter_range(argv: list[str]) -> list[Range] | None:
    """When a stage reads stdin (no files of its own), the line ranges it passes on."""
    if not argv:
        return None
    name = PurePosixPath(argv[0]).name
    if name in ("head", "tail"):
        if _files(argv[1:], {"-n", "-c", "--lines", "--bytes"}):
            return None
        return [_head_tail(name, argv[1:])]
    if name == "sed":
        parsed = _sed_ranges(argv[1:])
        if parsed is None or parsed[1]:
            return None
        return parsed[0]
    return None


def shell_read_ranges(command: str, depth: int = 0) -> list[tuple[str, Range]]:
    """(path, line range) pairs a shell command reads. See the module docstring for what counts."""
    if depth > 3:
        return []
    m = _SHELL_WRAPPER.match(command)
    if m:
        inner = _tokens(m.group(1))
        if len(inner) == 1:
            return shell_read_ranges(inner[0], depth + 1)
    out: list[tuple[str, Range]] = []
    for stages in _pipelines(command):
        first = _unwrap(stages[0])
        if isinstance(first, str):
            out += shell_read_ranges(first, depth + 1)
            continue
        reads = _stage_reads(first)
        if not reads:
            continue
        if len(stages) > 1 and len(reads) == 1 and PurePosixPath(first[0]).name in ("cat", "nl"):
            narrowed = _filter_range(stages[1])
            if narrowed is not None:
                out += [(reads[0][0], r) for r in narrowed]
                continue
        out += reads
    return out


def _lines_covered(ranges: list[Range], n_lines: int) -> set[int]:
    covered: set[int] = set()
    for start, end in ranges:
        if start < 0:
            lo, hi = max(n_lines + start + 1, 1), n_lines
        else:
            lo, hi = max(start, 1), n_lines if end is None else min(end, n_lines)
        covered.update(range(lo, hi + 1))
    return covered


def _rel(path: str, prefixes: list[str]) -> str:
    for prefix in prefixes:
        prefix = prefix.rstrip("/")
        if prefix and path.startswith(prefix + "/"):
            return path[len(prefix) + 1:]
    return path[2:] if path.startswith("./") else path


def read_volume(tool_calls, prefixes: list[str], files: dict[str, str], source_paths) -> dict:
    """bytes_read (own source files), files_read_source, and per-file covered bytes, from tool calls."""
    ranges: dict[str, list[Range]] = defaultdict(list)
    for call in tool_calls:
        inp = call.input or {}
        if call.name == "Read" and inp.get("file_path"):
            offset = inp.get("offset")
            limit = inp.get("limit")
            try:
                start = int(offset) if offset else 1
                end = start + int(limit) - 1 if limit else None
            except (TypeError, ValueError):
                start, end = 1, None
            ranges[_rel(str(inp["file_path"]), prefixes)].append((start, end))
        elif call.name == "Bash" and inp.get("command"):
            for path, rng in shell_read_ranges(str(inp["command"])):
                ranges[_rel(path, prefixes)].append(rng)
    source_paths = set(source_paths)
    per_file: dict[str, int] = {}
    for path, rs in ranges.items():
        text = files.get(path)
        if text is None:
            continue
        lines = text.splitlines(keepends=True)
        covered = _lines_covered(rs, len(lines))
        per_file[path] = sum(len(lines[i - 1].encode("utf-8", errors="replace")) for i in covered)
    own = {p: b for p, b in per_file.items() if p in source_paths}
    return {"bytes_read": sum(own.values()), "files_read_source": sum(1 for b in own.values() if b),
            "per_file": per_file}
