"""Tasks on real repositories (docs/REPOTASKS.md).

A ``RepoTask`` is one change to a real repository: a base commit inside a Docker image, a problem statement,
hidden tests that must pass after the change, and a set of the repository's own tests that must keep passing.
A *source* turns some published dataset into RepoTasks. AGENTbench is the only source so far; the interface is
small so that SWE-bench Pro (per-instance images, repository at ``/app``) can be added as a second one.

Nothing here talks to a model. The container layer (``container.py``) is a thin wrapper around the docker CLI
so that tests can replace it.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol

from ..util import HarnessError


class RepoTaskError(HarnessError):
    pass


@dataclass(frozen=True)
class TestSpec:
    """How to run one group of tests inside the task's container and where the results land.

    ``files`` are written into the repository (relative paths) before ``commands`` run, each command in its own
    ``bash -lc`` at the repository root. The commands must leave ``results_path`` holding a JSON object
    ``{test id: bool}``. A missing or unreadable results file means the tests could not run at all.
    """
    files: dict[str, str]
    commands: tuple[str, ...]
    results_path: str


@dataclass(frozen=True)
class RepoTask:
    id: str                         # e.g. "huggingface_smolagents-1914"
    source: str                     # "agentbench"
    repository: str                 # e.g. "huggingface_smolagents"
    index: int                      # stable 1-based index within the repository (by date, then id)
    image: str                      # the published image the source supplies
    repo_path: str                  # where the repository lives inside the image, e.g. "/testbed"
    base_commit: str
    problem_statement: str
    hidden: TestSpec                # must pass after the change (all of them)
    regression: TestSpec            # the repository's own tests
    keep_passing: dict[str, bool]   # the source's expected regression results after the reference change
    gold_patch: str
    setup_commands: tuple[str, ...]
    date: str                       # when the reference change was merged (ISO 8601)
    url: str = ""
    extra: dict = field(default_factory=dict, compare=False, hash=False)

    def digest(self) -> str:
        data = asdict(self)
        data.pop("extra", None)
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]

    @property
    def ladder_id(self) -> str:
        return f"{self.source}:{self.repository}"


class TaskSource(Protocol):
    name: str
    revision: str

    def tasks(self) -> list[RepoTask]: ...

    def licence_note(self) -> str: ...


def cache_root() -> Path:
    """Where fetched datasets, exported trees and validation manifests live (gitignored, outside the repo)."""
    root = Path(os.environ.get("CDB_CACHE", Path.home() / ".cache" / "cdbench")) / "repotasks"
    root.mkdir(parents=True, exist_ok=True)
    return root


SOURCES = ("agentbench",)


def get_source(name: str = "agentbench") -> TaskSource:
    if name == "agentbench":
        from .agentbench import AgentBenchSource
        return AgentBenchSource()
    raise RepoTaskError(f"unknown task source {name!r}; known: {', '.join(SOURCES)}")


def split_ladder_id(ladder_id: str) -> tuple[str, str]:
    source, _, repo = ladder_id.partition(":")
    if source not in SOURCES or not repo:
        raise RepoTaskError(f"{ladder_id!r} is not a repository task set (expected <source>:<repository>)")
    return source, repo


def is_repo_ladder_id(name: str) -> bool:
    return isinstance(name, str) and name.split(":", 1)[0] in SOURCES and ":" in name


def tasks_for(source: TaskSource, repository: str | None = None) -> list[RepoTask]:
    tasks = source.tasks()
    if repository:
        tasks = [t for t in tasks if t.repository == repository]
        if not tasks:
            known = sorted({t.repository for t in source.tasks()})
            raise RepoTaskError(f"no tasks for repository {repository!r}; known: {', '.join(known)}")
    return tasks


def find_task(source: TaskSource, task_id: str) -> RepoTask:
    for task in source.tasks():
        if task.id == task_id:
            return task
    raise RepoTaskError(f"no task {task_id!r} in {source.name}@{source.revision[:12]}")
