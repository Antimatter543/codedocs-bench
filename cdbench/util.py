"""Small shared helpers: repository paths, canonical hashing, atomic writes, harness-side git."""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

PACKAGE_DIR = Path(__file__).resolve().parent

# Directory and file names never treated as part of a repository tree.
IGNORED_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
IGNORED_SUFFIXES = (".pyc", ".pyo")

# Files with these extensions count as source code for line counts and change statistics.
SOURCE_EXTENSIONS = frozenset({
    ".py", ".pyi", ".pyx", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt",
    ".c", ".h", ".cc", ".cpp", ".hpp", ".rb", ".php", ".sh", ".bash", ".sql", ".lua", ".swift", ".scala", ".cs",
})


class HarnessError(Exception):
    """A failure of the harness itself (not of the agent under test)."""


def repo_root() -> Path:
    """The codedocs-bench checkout: $CDB_ROOT, else the directory above the package, else the cwd."""
    env = os.environ.get("CDB_ROOT")
    if env:
        return Path(env).resolve()
    candidate = PACKAGE_DIR.parent
    if (candidate / "pyproject.toml").exists() or (candidate / "DESIGN.md").exists():
        return candidate
    return Path.cwd().resolve()


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def episode_id_for(key: dict) -> str:
    """First 16 hex chars of SHA-256 of the canonical JSON of the key (RECORD_SCHEMA.md)."""
    return sha256_text(canonical_json(key))[:16]


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def approx_tokens(text: str) -> int:
    """Approximate token count: characters / 4, rounded up."""
    return (len(text) + 3) // 4


def atomic_write_text(path: Path, text: str) -> None:
    """Write via a temporary file and rename, so readers never see a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, obj: Any) -> None:
    atomic_write_text(path, json.dumps(obj, indent=2, sort_keys=False, ensure_ascii=False) + "\n")


def is_ignored(rel_parts: tuple[str, ...]) -> bool:
    if any(part in IGNORED_DIRS for part in rel_parts):
        return True
    return bool(rel_parts) and rel_parts[-1].endswith(IGNORED_SUFFIXES)


def iter_tree(root: Path):
    """Yield (relative posix path, absolute Path) for every file or symlink under root, skipping ignored ones.

    Symlinks are yielded, never followed, so a link cannot pull files from outside the tree.
    """
    root = Path(root)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = Path(dirpath).relative_to(root)
        kept = []
        for name in sorted(dirnames):
            full = Path(dirpath) / name
            if name in IGNORED_DIRS:
                continue
            if full.is_symlink():
                rel = (rel_dir / name).as_posix()
                yield rel, full
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in sorted(filenames):
            rel_parts = (rel_dir / name).parts
            if is_ignored(rel_parts):
                continue
            yield (rel_dir / name).as_posix(), Path(dirpath) / name


def read_tree_text(root: Path, max_bytes: int = 2_000_000) -> dict[str, str]:
    """Map relative path -> decoded text for regular files under root (binary-ish files decoded with replacement)."""
    out: dict[str, str] = {}
    for rel, path in iter_tree(root):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            if path.stat().st_size > max_bytes:
                continue
            out[rel] = path.read_bytes().decode("utf-8", errors="replace")
        except OSError:
            continue
    return out


def git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for harness git calls: isolated from user/system config, fixed identity and dates."""
    env = dict(os.environ)
    env.update({
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "cdbench",
        "GIT_AUTHOR_EMAIL": "cdbench@localhost",
        "GIT_COMMITTER_NAME": "cdbench",
        "GIT_COMMITTER_EMAIL": "cdbench@localhost",
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+0000",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+0000",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    })
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
        env.pop(var, None)
    if extra:
        env.update(extra)
    return env


def run_git(args: list[str], *, cwd: Path | None = None, input_bytes: bytes | None = None,
            env_extra: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "commit.gpgsign=false", *args],
        cwd=cwd, input=input_bytes, capture_output=True, env=git_env(env_extra),
    )
    if check and proc.returncode != 0:
        raise HarnessError(f"git {' '.join(args[:3])} failed ({proc.returncode}): "
                           f"{proc.stderr.decode(errors='replace').strip()[:500]}")
    return proc


_GLOB_CACHE: dict[str, re.Pattern[str]] = {}


def glob_match(path: str, pattern: str) -> bool:
    """Match a repo-relative posix path against a glob anchored at the repo root.

    ``*`` and ``?`` stay within one path segment; ``**`` spans segments (``**/x`` also matches ``x``).
    """
    compiled = _GLOB_CACHE.get(pattern)
    if compiled is None:
        out, i = [], 0
        while i < len(pattern):
            if pattern.startswith("**/", i):
                out.append("(?:.*/)?")
                i += 3
            elif pattern.startswith("**", i):
                out.append(".*")
                i += 2
            elif pattern[i] == "*":
                out.append("[^/]*")
                i += 1
            elif pattern[i] == "?":
                out.append("[^/]")
                i += 1
            else:
                out.append(re.escape(pattern[i]))
                i += 1
        compiled = re.compile("".join(out) + r"\Z")
        _GLOB_CACHE[pattern] = compiled
    return compiled.match(path) is not None


def matches_any(path: str, patterns) -> bool:
    return any(glob_match(path, p) for p in patterns)


def is_source_path(path: str) -> bool:
    return Path(path).suffix.lower() in SOURCE_EXTENSIONS


def path_is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False
