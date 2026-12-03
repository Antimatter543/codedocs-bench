"""A repository's validated tasks seen through the interface the episode pipeline already uses for ladders.

``RepoLadder`` duck-types ``cdbench.ladder.Ladder`` so episodes, protocols, snapshots, schemes and records work
unchanged: its id is ``<source>:<repository>`` (``key.ladder``), checkpoint k is the task with index k in that
repository (``key.checkpoint``), the anchor ``base`` at k is the task's base tree, and the spec is its problem
statement. Grading and the workspace container are the two places the pipeline asks ``ladder.is_repo``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import shutil
import subprocess
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from ..ladder import Checkpoint, DepsReport
from ..util import atomic_write_json, iter_tree, matches_any
from . import RepoTask, RepoTaskError, cache_root, get_source, split_ladder_id, tasks_for
from .container import docker_ok, image_info
from .env import EnvInfo, require_env
from .trees import export_tree, tree_meta
from .validate import Validation, load_validation, validation_dir

ANCHOR = "base"

# Context files developers leave for coding agents. Removed in every arm except `dev` (AGENTbench removed
# AGENTS.md and CLAUDE.md everywhere and the whole .github directory; we remove only the agent-facing files).
CONTEXT_FILE_GLOBS = ("**/AGENTS.md", "**/CLAUDE.md", "**/GEMINI.md", "**/.cursorrules", "**/.windsurfrules",
                      ".github/copilot-instructions.md", ".github/instructions/**", ".cursor/**", ".claude/**",
                      ".codex/**", "**/AGENTS.override.md")

# Never part of the graded patch: documentation is not code (AGENTbench grades .py changes only; we keep every
# other code or config change and drop documentation, the scheme's artifacts and context files).
NON_CODE_GLOBS = ("**/*.md", "**/*.mdx", "**/*.rst", "docs/**", "doc/**")

ENVIRONMENT_PROMPT = """## Environment

- The project's dependencies are installed in a container, not on this machine. Run tests, Python and anything else that needs them with `cdb-exec`, which runs a command inside the container in the same directory you are in and sees your edits immediately: for example `cdb-exec python -m pytest {test_hint} -q`, or a whole shell line in quotes, `cdb-exec 'cd src && python -c "import sys; print(sys.version)"'`.
- The container has no network access. Reading and editing files works directly on this machine.
- Your change will be checked by tests you cannot see, and the project's existing tests must keep passing."""


def is_context_file(path: str) -> bool:
    return matches_any(path, CONTEXT_FILE_GLOBS)


@dataclass(frozen=True)
class RepoCheckpoint(Checkpoint):
    task_id: str = ""


class RepoLadder:
    is_repo = True
    source_kind = "repotask"

    def __init__(self, ladder_id: str):
        source_name, repository = split_ladder_id(ladder_id)
        self.source = get_source(source_name)
        self.repository = repository
        self.id = ladder_id
        self.tasks = sorted(tasks_for(self.source, repository), key=lambda t: t.index)
        self.env: EnvInfo = require_env(repository)
        self.path = validation_dir(self.source.name, self.source.revision)   # where hidden-test logs live
        self.entry_py = ""
        self.workspace_assets: dict[str, Path] = {}
        self.canaries: list[str] = []
        self.timeout = 0
        self.deps = DepsReport(needs_deps=False)
        self.checkpoints = [RepoCheckpoint(name=t.id, index=t.index, include_prior_tests=False, kind="repo-task",
                                           axis=None, summary=t.extra.get("title"), spec_path=Path(), task_id=t.id)
                            for t in self.tasks]

    # ---------------------------------------------------------------- ladder interface
    @property
    def n_checkpoints(self) -> int:
        return len(self.tasks)

    def checkpoint(self, k: int) -> RepoCheckpoint:
        if not 1 <= k <= len(self.tasks):
            raise RepoTaskError(f"{self.id}: no task {k} (has 1..{len(self.tasks)})")
        return self.checkpoints[k - 1]

    def task(self, k: int) -> RepoTask:
        self.checkpoint(k)
        return self.tasks[k - 1]

    def task_id(self, k: int) -> str:
        return self.task(k).id

    def render_spec(self, k: int) -> str:
        return self.task(k).problem_statement.strip() + "\n"

    def environment_prompt(self) -> str:
        return ENVIRONMENT_PROMPT.format(test_hint="tests/test_example.py")

    def validation(self, k: int) -> Validation | None:
        return load_validation(self.task(k), self.source.revision, self.env.image_id)

    def valid_indices(self) -> list[int]:
        return [t.index for t in self.tasks if (v := self.validation(t.index)) is not None and v.valid]

    def has_anchor(self, anchor: str, k: int) -> bool:
        return anchor == ANCHOR and 1 <= k <= len(self.tasks)

    def anchors_available(self) -> list[str]:
        return [ANCHOR]

    def anchor_tree(self, anchor: str, k: int) -> Path:
        if anchor != ANCHOR:
            raise RepoTaskError(f"{self.id}: the only anchor is {ANCHOR!r}")
        task = self.task(k)
        return export_tree(self.env.tag, task.repo_path, self.repository, task.base_commit)

    def export_tree(self, src: Path, dest: Path) -> None:
        shutil.copytree(src, dest, symlinks=True, dirs_exist_ok=True)

    def manifest(self) -> dict[str, str]:
        """What the experiment trusts: each task's content and its validation, in this environment."""
        out = {"environment": self.env.image_id, "dataset": f"{self.source.name}@{self.source.revision}"}
        for task in self.tasks:
            v = self.validation(task.index)
            verdict = "unvalidated" if v is None else hashlib.sha256(
                json.dumps([v.valid, v.must_keep, v.base_hidden], sort_keys=True).encode()).hexdigest()[:16]
            out[task.id] = f"{task.digest()}:{verdict}"
        return out

    def preflight(self) -> None:
        ok, detail = docker_ok()
        if not ok:
            raise RepoTaskError(f"repository tasks need Docker ({detail})")
        if image_info(self.env.tag) is None:
            raise RepoTaskError(f"environment image {self.env.tag} is missing; run `cdb repotask pull {self.repository}`")

    def describe(self) -> dict:
        return {"id": self.id, "source": self.source.name, "revision": self.source.revision,
                "environment": self.env.tag, "tasks": len(self.tasks), "valid": self.valid_indices()}

    # ---------------------------------------------------------------- start tree and staleness
    def prepare_start(self, ws: Path, scheme) -> list[str]:
        """Remove the developers' agent context files unless the scheme keeps them (``dev``)."""
        if getattr(scheme, "repo_context", "remove") == "keep":
            return []
        removed = []
        for rel, path in list(iter_tree(ws)):
            if is_context_file(rel):
                path.unlink()
                removed.append(rel)
        return removed

    def commit_date(self, k: int) -> str:
        meta = tree_meta(self.repository, self.task(k).base_commit)
        return (meta or {}).get("commit_date", "")

    def staleness(self, docs_k: int, k: int) -> dict:
        """How far docs written at task docs_k's base lag task k's base: commits and days."""
        a, b = self.task(docs_k).base_commit, self.task(k).base_commit
        days = None
        try:
            da = dt.datetime.fromisoformat(self.commit_date(docs_k))
            db = dt.datetime.fromisoformat(self.commit_date(k))
            days = round((db - da).total_seconds() / 86400, 2)
        except ValueError:
            pass
        return {"stale_by_commits": self.commit_distance(a, b), "stale_by_days": days}

    def commit_distance(self, a: str, b: str) -> int | None:
        if a == b:
            return 0
        cache = cache_root() / "distances" / f"{self.repository}.json"
        data = json.loads(cache.read_text()) if cache.is_file() else {}
        key = f"{a}..{b}"
        if key not in data:
            proc = subprocess.run(["docker", "run", "--rm", "--network", "none", "--entrypoint", "git", self.env.tag,
                                   "-c", "safe.directory=*", "-C", self.task(1).repo_path, "rev-list", "--count",
                                   key], capture_output=True, text=True, timeout=300)
            if proc.returncode != 0:
                return None
            data[key] = int(proc.stdout.strip())
            atomic_write_json(cache, data)
        return data[key]

    @cached_property
    def default_reference(self) -> int:
        valid = self.valid_indices()
        if not valid:
            raise RepoTaskError(f"{self.id}: no validated tasks; run `cdb repotask validate --repo {self.repository}`")
        return min(valid, key=lambda k: (self.commit_date(k) or self.task(k).date, k))


def graded_paths(paths: list[str], doc_globs) -> tuple[list[str], list[str]]:
    """Split changed paths into (graded, excluded): docs, scheme artifacts and context files are not graded."""
    keep, drop = [], []
    for path in paths:
        if matches_any(path, doc_globs) or is_context_file(path) or matches_any(path, NON_CODE_GLOBS):
            drop.append(path)
        else:
            keep.append(path)
    return keep, drop


def load_repo_ladder(ladder_id: str) -> RepoLadder:
    return RepoLadder(ladder_id)

