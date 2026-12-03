"""Remove prose documentation from a tree: every .md, .mdx and .rst file, and top-level docs/ and doc/.

Used by the ``thin`` scheme. Prints what it removed as JSON on stdout. Never follows symlinks out of the tree.

    python -m cdbench.tools.thin <repo>
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

SUFFIXES = (".md", ".mdx", ".rst")
TOP_DIRS = ("docs", "doc")


def thin(repo: Path) -> dict:
    repo = Path(repo)
    removed_files, removed_dirs = [], []
    for name in TOP_DIRS:
        path = repo / name
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
            removed_dirs.append(name)
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in filenames:
            if name.lower().endswith(SUFFIXES):
                full = Path(dirpath) / name
                full.unlink()
                removed_files.append(full.relative_to(repo).as_posix())
    return {"removed_dirs": removed_dirs, "removed_files": len(removed_files), "examples": sorted(removed_files)[:20]}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or not Path(argv[0]).is_dir():
        print("usage: python -m cdbench.tools.thin <repo>", file=sys.stderr)
        return 2
    print(json.dumps(thin(Path(argv[0]))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
