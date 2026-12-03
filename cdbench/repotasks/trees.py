"""Exporting a repository tree at a commit from an image to the host, and measuring its size.

The tree is checked out inside a throwaway container (``read-tree`` + ``checkout-index`` into a scratch
directory with a private index, so ``.gitattributes export-ignore`` does not drop files the way ``git archive``
would) and streamed out as a tar, which is unpacked on the host as the current user with tarfile's ``data``
filter. Exports are cached per (repository, commit) and never change, so the snapshot of a base tree is the same
in every experiment.
"""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import uuid
from pathlib import Path

from ..metrics import code_files, loc
from ..util import atomic_write_json, iter_tree, read_tree_text
from . import RepoTaskError, cache_root
from .container import LABEL, safe_extract

# Directories whose files are not counted as the project's own source (vendored or generated code).
VENDOR_DIRS = frozenset({"vendor", "_vendor", "vendored", "third_party", "thirdparty", "node_modules", "build", "dist",
                         "site-packages", ".venv", "venv", "generated"})


def tree_dir(repository: str, commit: str) -> Path:
    return cache_root() / "trees" / repository / commit


def _export_script(repo_path: str, commit: str) -> str:
    c = shlex.quote(commit)
    return (f"set -e; export GIT_INDEX_FILE=/tmp/cdb-export-index; mkdir -p /tmp/cdb-tree; cd {shlex.quote(repo_path)}; "
            f"git -c safe.directory='*' read-tree {c}; "
            f"git -c safe.directory='*' --work-tree=/tmp/cdb-tree checkout-index -a -f; "
            f"echo CDBDATE $(git -c safe.directory='*' show -s --format=%cI {c}) >&2; "
            f"tar -C /tmp/cdb-tree -cf - .")


def export_tree(image: str, repo_path: str, repository: str, commit: str) -> Path:
    """The repository tree at ``commit`` on the host (cached). Raises RepoTaskError if the commit is missing."""
    dest = tree_dir(repository, commit)
    if (dest / ".cdb-tree.json").is_file():
        return dest / "tree"
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{commit[:12]}-", dir=dest.parent))
    name = f"cdb-export-{uuid.uuid4().hex[:10]}"
    argv = ["docker", "run", "--rm", "--name", name, "--label", f"{LABEL}=export", "--network", "none",
            "--entrypoint", "bash", image, "-c", _export_script(repo_path, commit)]
    try:
        with tempfile.TemporaryFile() as err:
            proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=err)
            try:
                with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
                    skipped = safe_extract(tar, staging / "tree")
            except tarfile.ReadError as exc:
                proc.kill()
                proc.wait()
                err.seek(0)
                raise RepoTaskError(f"exporting {commit[:12]} from {image} failed: "
                                    f"{err.read().decode(errors='replace')[-400:] or exc}") from exc
            code = proc.wait(timeout=600)
            err.seek(0)
            stderr = err.read().decode(errors="replace")
        if code != 0:
            raise RepoTaskError(f"exporting {commit[:12]} from {image} failed ({code}): {stderr[-400:]}")
        date = next((line.split(" ", 1)[1].strip() for line in stderr.splitlines() if line.startswith("CDBDATE ")), "")
        atomic_write_json(staging / ".cdb-tree.json", {"commit": commit, "commit_date": date, "image": image,
                                                         "skipped": skipped, **measure(staging / "tree")})
        if dest.exists():          # another worker won the race
            shutil.rmtree(staging, ignore_errors=True)
        else:
            staging.rename(dest)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        raise
    return dest / "tree"


def tree_meta(repository: str, commit: str) -> dict | None:
    path = tree_dir(repository, commit) / ".cdb-tree.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def is_vendored(rel: str) -> bool:
    return any(part in VENDOR_DIRS for part in rel.split("/")[:-1])


def source_files(files: dict[str, str], doc_globs=(), exclude=()) -> dict[str, str]:
    """Text source files that count as the project's own code: source extension, not docs, not vendored."""
    return {p: t for p, t in code_files(files, doc_globs, exclude).items() if not is_vendored(p)}


def measure(root: Path) -> dict:
    files = read_tree_text(root)
    code = code_files(files)
    own = source_files(files)
    return {"files": sum(1 for _ in iter_tree(root)), "code_files": len(code), "loc": loc(code),
            "source_bytes": sum(len(t.encode("utf-8", errors="replace")) for t in own.values())}
