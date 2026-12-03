"""Git-backed snapshot store: one bare repository per experiment (runs/<exp>/snapshots.git).

Every snapshot is a parentless commit with fixed identity, dates and message, so its sha is a pure function
of the tree. That keeps anchor snapshots, and therefore episode ids, stable across restarts.

Trees are walked in Python (not ``git add``) so an agent's own .gitignore cannot hide files from a snapshot.
"""

from __future__ import annotations

import os
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .util import HarnessError, is_source_path, iter_tree, matches_any, run_git

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
MAX_FILE_BYTES = 20 * 1024 * 1024

_init_lock = threading.Lock()


@dataclass
class StoredTree:
    sha: str
    skipped: list[str] = field(default_factory=list)   # files left out (too large, unrepresentable names)


@dataclass
class FileChange:
    path: str
    status: str          # A | M | D | T
    added: int
    deleted: int
    binary: bool


@dataclass
class DiffResult:
    files: list[FileChange]
    patch: str


class SnapshotStore:
    def __init__(self, git_dir: Path):
        self.git_dir = Path(git_dir).resolve()
        with _init_lock:
            if not (self.git_dir / "HEAD").exists():
                self.git_dir.mkdir(parents=True, exist_ok=True)
                run_git(["init", "--bare", "-q", "--template=", str(self.git_dir)])
            # Make the empty tree a real object so diffs against "nothing" always resolve.
            self._git(["hash-object", "-t", "tree", "-w", "--stdin"], input_bytes=b"")

    def _git(self, args: list[str], **kw):
        return run_git(["--git-dir", str(self.git_dir), *args], **kw)

    # ------------------------------------------------------------------ write

    def store_tree(self, root: Path, ref: str | None = None) -> StoredTree:
        root = Path(root)
        if not root.is_dir():
            raise HarnessError(f"cannot snapshot {root}: not a directory")
        regular: list[tuple[str, Path, str]] = []
        links: list[tuple[str, bytes]] = []
        skipped: list[str] = []
        for rel, path in iter_tree(root):
            if "\n" in rel or "\0" in rel:
                skipped.append(rel)
                continue
            if path.is_symlink():
                links.append((rel, os.fsencode(os.readlink(path))))
                continue
            if not path.is_file():
                continue
            st = path.stat()
            if st.st_size > MAX_FILE_BYTES:
                skipped.append(rel)
                continue
            mode = "100755" if st.st_mode & 0o111 else "100644"
            regular.append((rel, path, mode))

        entries: list[tuple[str, str, str]] = []
        if regular:
            proc = self._git(["hash-object", "-w", "--no-filters", "--stdin-paths"],
                             input_bytes="".join(f"{p}\n" for _, p, _ in regular).encode())
            shas = proc.stdout.decode().split()
            if len(shas) != len(regular):
                raise HarnessError("git hash-object returned an unexpected number of objects")
            entries += [(mode, sha, rel) for (rel, _, mode), sha in zip(regular, shas)]
        for rel, target in links:
            sha = self._git(["hash-object", "-w", "--stdin"], input_bytes=target).stdout.decode().strip()
            entries.append(("120000", sha, rel))

        with tempfile.TemporaryDirectory(prefix="cdb-index-") as tmp:
            env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            if entries:
                payload = b"".join(f"{mode} {sha}\t{rel}".encode() + b"\0" for mode, sha, rel in entries)
                self._git(["update-index", "-z", "--index-info"], input_bytes=payload, env_extra=env)
            tree = self._git(["write-tree"], env_extra=env).stdout.decode().strip()
        commit = self._git(["commit-tree", tree, "-m", "cdbench snapshot"]).stdout.decode().strip()
        if ref:
            self.set_ref(ref, commit)
        return StoredTree(sha=commit, skipped=skipped)

    def set_ref(self, ref: str, sha: str) -> None:
        """Keep a snapshot reachable under refs/cdb/<ref>."""
        safe = "".join(c if c.isalnum() or c in "-_./" else "_" for c in ref).strip("/")
        self._git(["update-ref", f"refs/cdb/{safe}", sha])

    def has(self, sha: str) -> bool:
        return self._git(["cat-file", "-e", f"{sha}^{{commit}}"], check=False).returncode == 0

    # ------------------------------------------------------------------ read

    def materialise(self, sha: str | None, dest: Path) -> None:
        """Write the snapshot's files into dest (created if needed). None means the empty tree."""
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        if sha is None:
            return
        if not self.has(sha):
            raise HarnessError(f"snapshot {sha} is not in {self.git_dir}")
        with tempfile.TemporaryDirectory(prefix="cdb-index-") as tmp:
            env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            self._git(["--work-tree", str(dest), "read-tree", sha], env_extra=env)
            self._git(["--work-tree", str(dest), "checkout-index", "-a", "-f"], env_extra=env)

    def list_files(self, sha: str | None) -> list[str]:
        if sha is None:
            return []
        out = self._git(["ls-tree", "-r", "-z", "--name-only", sha]).stdout.decode(errors="replace")
        return [p for p in out.split("\0") if p]

    # ------------------------------------------------------------------ diff

    def diff(self, a: str | None, b: str) -> DiffResult:
        left = a or EMPTY_TREE
        base = ["diff", "--no-renames", "--no-ext-diff", "--no-color"]
        numstat = self._git([*base, "--numstat", "-z", left, b]).stdout.decode(errors="replace")
        status = self._git([*base, "--name-status", "-z", left, b]).stdout.decode(errors="replace")
        patch = self._git([*base, "--full-index", left, b]).stdout.decode(errors="replace")

        statuses: dict[str, str] = {}
        parts = [p for p in status.split("\0")]
        i = 0
        while i + 1 < len(parts):
            if not parts[i]:
                i += 1
                continue
            statuses[parts[i + 1]] = parts[i][0]
            i += 2
        files: list[FileChange] = []
        for record in numstat.split("\0"):
            if not record:
                continue
            fields = record.split("\t", 2)
            if len(fields) != 3:
                continue
            added, deleted, path = fields
            binary = added == "-"
            files.append(FileChange(
                path=path, status=statuses.get(path, "M"),
                added=0 if binary else int(added), deleted=0 if binary else int(deleted), binary=binary,
            ))
        return DiffResult(files=files, patch=patch)

    def patch(self, a: str | None, b: str, paths: list[str]) -> str:
        """A binary-safe patch from a to b restricted to the given paths (applies with ``git apply --binary``)."""
        if not paths:
            return ""
        out = []
        for i in range(0, len(paths), 500):        # keep the command line bounded
            chunk = paths[i:i + 500]
            out.append(self._git(["diff", "--no-renames", "--no-ext-diff", "--no-color", "--binary", "--full-index",
                                  a or EMPTY_TREE, b, "--", *[f":(literal){p}" for p in chunk]]).stdout
                       .decode("utf-8", errors="surrogateescape"))
        return "".join(out)


def change_block(diff: DiffResult, loc_before: int, doc_globs, exclude_globs=()) -> dict:
    """The record's ``change`` block. Code = source-extension files not matching doc or excluded globs."""
    out = {
        "files_touched": 0, "files_added": 0, "files_deleted": 0,
        "lines_added": 0, "lines_deleted": 0, "lines_added_new_files": 0,
        "legacy_touch": 0.0, "locality": None, "doc_lines_added": 0, "doc_lines_deleted": 0,
    }
    legacy_lines = 0
    for change in diff.files:
        if matches_any(change.path, doc_globs):
            out["doc_lines_added"] += change.added
            out["doc_lines_deleted"] += change.deleted
            continue
        if matches_any(change.path, exclude_globs) or not is_source_path(change.path):
            continue
        out["files_touched"] += 1
        if change.status == "A":
            out["files_added"] += 1
            out["lines_added_new_files"] += change.added
        elif change.status == "D":
            out["files_deleted"] += 1
        if change.status in ("M", "D", "T"):
            legacy_lines += change.deleted
        out["lines_added"] += change.added
        out["lines_deleted"] += change.deleted
    out["legacy_touch"] = round(legacy_lines / loc_before, 4) if loc_before else 0.0
    out["locality"] = round(out["lines_added_new_files"] / out["lines_added"], 4) if out["lines_added"] else None
    return out
