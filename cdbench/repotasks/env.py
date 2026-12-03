"""Environment images: the published image plus the project's dependencies.

AGENTbench's images hold only the repository clone on ``python:3.11-slim`` (checked by pulling one: ``pip list``
shows pip, setuptools and wheel). Their harness installs the dependencies at the start of every run, with the
host network. We do that once per repository instead and ``docker commit`` the result to a local image
``cdbench-env/<repository>:<fingerprint>``; every agent and grading container then runs from it with no network.

One environment per repository, built from one task's ``setup_commands`` at that task's base commit (default:
the task with the latest base date, whose dependency list is the most likely to cover the others). Each task is
then validated against it (``validate.py``), so a task whose code needs something the shared environment lacks
fails validation instead of failing silently. ``--per-task`` is not offered: some repositories install several
GB of dependencies, and twelve copies would not fit on a normal disk.

Each setup command runs in its own ``bash -lc`` at the repository root as root, exactly as their harness runs
it, so ``source .venv/bin/activate`` on its own line has no effect on later lines there either. Failing commands
are recorded and the build continues, as theirs does. ``PIP_EXTRA_INDEX_URL`` points pip at PyTorch's CPU wheels
during the build only, so a repository that pulls in torch gets the CPU build (about 0.2 GB instead of several
GB of CUDA libraries); the tests do not use a GPU.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import time
from dataclasses import dataclass
from pathlib import Path

from ..util import atomic_write_json, utc_now
from . import RepoTask, RepoTaskError, cache_root
from .container import DockerBox, image_info, pull

PIP_EXTRA_INDEX = "https://download.pytorch.org/whl/cpu"
SETUP_TIMEOUT_S = 3600


@dataclass
class EnvInfo:
    repository: str
    tag: str
    image_id: str
    env_task: str
    base_image: str
    base_image_id: str
    base_commit: str
    steps: list[dict]
    built_at: str
    size: int = 0

    def to_json(self) -> dict:
        return dict(self.__dict__)


def env_record_path(repository: str) -> Path:
    return cache_root() / "envs" / f"{repository}.json"


def load_env(repository: str) -> EnvInfo | None:
    path = env_record_path(repository)
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    info = EnvInfo(**data)
    present = image_info(info.tag)
    if present is None or present["id"] != info.image_id:
        return None
    return info


def choose_env_task(tasks: list[RepoTask]) -> RepoTask:
    if not tasks:
        raise RepoTaskError("no tasks to build an environment from")
    return max(tasks, key=lambda t: (t.date, t.id))


def fingerprint(task: RepoTask, base_image_id: str) -> str:
    payload = json.dumps([base_image_id, task.id, task.base_commit, list(task.setup_commands), PIP_EXTRA_INDEX])
    return hashlib.sha256(payload.encode()).hexdigest()[:12]


def ensure_base_image(task: RepoTask, *, allow_pull: bool, log=print) -> dict:
    info = image_info(task.image)
    if info is None:
        if not allow_pull:
            raise RepoTaskError(f"image {task.image} is not present; pull it with `cdb repotask pull {task.repository}`")
        log(f"pulling {task.image}")
        pull(task.image)
        info = image_info(task.image)
        if info is None:
            raise RepoTaskError(f"{task.image} still missing after pull")
    return info


def build_env(tasks: list[RepoTask], *, env_task: RepoTask | None = None, rebuild: bool = False,
              log=print) -> EnvInfo:
    """Build (or reuse) the repository's environment image. Needs the base image present and the network."""
    task = env_task or choose_env_task(tasks)
    existing = load_env(task.repository)
    base = ensure_base_image(task, allow_pull=False)
    fp = fingerprint(task, base["id"])
    tag = f"cdbench-env/{task.repository.lower()}:{fp}"
    if existing and existing.tag == tag and not rebuild:
        return existing
    log(f"building environment {tag} from {task.id} (base {task.base_commit[:10]}); this needs the network")
    steps: list[dict] = []
    box = DockerBox(task.image, role="envbuild", network=True, lifetime_s=SETUP_TIMEOUT_S * 4, memory="16g")
    try:
        box.start()
        checkout = box.exec(f"git checkout -q -f {shlex.quote(task.base_commit)} && git reset -q --hard",
                            timeout=600)
        if not checkout.ok:
            raise RepoTaskError(f"base commit {task.base_commit} not in {task.image}: {checkout.output[-400:]}")
        for command in task.setup_commands:
            res = box.exec(f"export PIP_EXTRA_INDEX_URL={PIP_EXTRA_INDEX}; {command}", timeout=SETUP_TIMEOUT_S)
            steps.append({"command": command, "returncode": res.returncode, "seconds": res.seconds,
                          "output_tail": res.output[-1500:]})
            log(f"  [{res.returncode}] {res.seconds:7.1f}s  {command}")
        image_id = box.commit(tag)
    finally:
        box.close()
    present = image_info(tag) or {"id": image_id, "size": 0}
    info = EnvInfo(repository=task.repository, tag=tag, image_id=present["id"], env_task=task.id,
                   base_image=task.image, base_image_id=base["id"], base_commit=task.base_commit, steps=steps,
                   built_at=utc_now(), size=present["size"])
    atomic_write_json(env_record_path(task.repository), info.to_json())
    return info


def require_env(repository: str) -> EnvInfo:
    info = load_env(repository)
    if info is None:
        raise RepoTaskError(f"no environment image for {repository}; run `cdb repotask pull {repository}` "
                            "(pulls the image and installs the dependencies once, with network)")
    return info


def wait_s(start: float) -> float:
    return round(time.monotonic() - start, 1)
