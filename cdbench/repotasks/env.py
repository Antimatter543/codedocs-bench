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

import fcntl
import hashlib
import json
import shlex
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from ..util import atomic_write_json, utc_now
from . import RepoTask, RepoTaskError, cache_root
from .container import DockerBox, docker, image_info, pull

PIP_EXTRA_INDEX = "https://download.pytorch.org/whl/cpu"
# Setups install unpinned packages, so building an environment today can get versions newer than the ones the
# source's results were produced with. Where that breaks a repository's own suite, pin it here (pip constraints,
# applied through PIP_CONSTRAINT to every setup command). Each entry says what it fixes.
BUILD_CONSTRAINTS: dict[str, list[str]] = {
    # pytest 9 makes a parametrize over itertools.product a collection error in ansible's own unit tests
    # (test/units/module_utils/basic/test_set_mode_if_different.py), which aborts the whole repository suite.
    "ansible_ansible": ["pytest<9"],
}
SETUP_TIMEOUT_S = 3600
# Runs after the setup commands, in the same way the containers pick their python (PATH_PROBE below).
RUNNER_DEPS = ("py=python; python -c 'import pytest' >/dev/null 2>&1 || for d in ./*/bin ./.*/bin; do "
               "[ -x \"$d/python\" ] && \"$d/python\" -c 'import pytest' >/dev/null 2>&1 && { py=\"$d/python\"; break; }; "
               "done; $py -c 'import pytest_jsonreport' >/dev/null 2>&1 || $py -m pip install -q pytest-json-report")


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
    artifacts: list | None = None     # [[dir name, volume], ...]: env_artifacts()
    path_prefix: str | None = None    # "" when none is needed: env_path_prefix()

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
    parts = [base_image_id, task.id, task.base_commit, list(task.setup_commands), PIP_EXTRA_INDEX]
    if BUILD_CONSTRAINTS.get(task.repository):
        parts.append(BUILD_CONSTRAINTS[task.repository])
    payload = json.dumps(parts)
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
        pip_env = f"export PIP_EXTRA_INDEX_URL={PIP_EXTRA_INDEX}; "
        constraints = BUILD_CONSTRAINTS.get(task.repository, [])
        if constraints:
            wrote = box.exec("printf '%s\\n' " + " ".join(shlex.quote(c) for c in constraints)
                             + " > /tmp/cdb-constraints.txt", timeout=60)
            if not wrote.ok:
                raise RepoTaskError(f"could not write pip constraints: {wrote.output[-300:]}")
            pip_env += "export PIP_CONSTRAINT=/tmp/cdb-constraints.txt; "
            steps.append({"command": "[harness] pip constraints: " + ", ".join(constraints), "returncode": 0,
                          "seconds": 0.0, "output_tail": ""})
            log(f"  [harness] pip constraints: {', '.join(constraints)}")
        for command in task.setup_commands:
            res = box.exec(pip_env + command, timeout=SETUP_TIMEOUT_S)
            steps.append({"command": command, "returncode": res.returncode, "seconds": res.seconds,
                          "output_tail": res.output[-1500:]})
            log(f"  [{res.returncode}] {res.seconds:7.1f}s  {command}")
        # The task runners call pytest with --json-report; some setups (ansible's) never install the plugin.
        # Install it into the python the containers will use (see env_path_prefix), only if it is missing.
        runner = box.exec(pip_env + RUNNER_DEPS, timeout=SETUP_TIMEOUT_S)
        steps.append({"command": "[harness] " + RUNNER_DEPS, "returncode": runner.returncode,
                      "seconds": runner.seconds, "output_tail": runner.output[-1500:]})
        log(f"  [{runner.returncode}] {runner.seconds:7.1f}s  [harness] runner dependencies")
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


# Setup outputs inside the repository directory (a venv or conda env made at the repository root, as ansible's
# setup does) would be hidden in the agent's container, where the workspace is bind-mounted over the repository
# path. So each untracked top-level directory the setup left there is copied once into a named Docker volume and
# mounted read-only at the same path on top of the bind mount: paths baked into the env keep working, and no
# episode can change what the next one sees. Docker needs a mount point inside the workspace: the harness makes
# it, empty and owned by the host user, before the container starts; snapshots do not see empty directories.
SKIP_ARTIFACTS = (".egg-info", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache")


_ARTIFACT_LOCK = threading.Lock()


def env_artifacts(env: EnvInfo, repo_path: str, log=print) -> list[tuple[str, str]]:
    """[(directory name, volume)] for the environment's in-repository setup outputs; creates volumes once.

    Serialised across threads and processes (episodes start in parallel): a lock file in the cache."""
    lock_path = cache_root() / "envs" / f".{env.repository}.artifacts.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _ARTIFACT_LOCK, open(lock_path, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            return _env_artifacts(env, repo_path, log)
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _env_artifacts(env: EnvInfo, repo_path: str, log=print) -> list[tuple[str, str]]:
    if env.artifacts is None:              # another process may have finished since this one loaded the record
        fresh = load_env(env.repository)
        if fresh is not None and fresh.image_id == env.image_id and fresh.artifacts is not None:
            env.artifacts = fresh.artifacts
    if env.artifacts is not None:
        if all(docker(["volume", "inspect", vol], timeout=60).returncode == 0 for _, vol in env.artifacts):
            return [tuple(a) for a in env.artifacts]
    proc = docker(["run", "--rm", "--network", "none", "-w", repo_path, "--entrypoint", "git", env.tag,
                   "-c", "safe.directory=*", "status", "--porcelain", "--ignored", "--untracked-files=normal"],
                  timeout=300)
    if proc.returncode != 0:
        raise RepoTaskError(f"could not list setup outputs in {env.tag}: "
                            f"{proc.stderr.decode(errors='replace')[-300:]}")
    names = []
    for line in proc.stdout.decode(errors="replace").splitlines():
        if line[:3] not in ("?? ", "!! "):
            continue
        path = line[3:]
        if path.endswith("/") and path.count("/") == 1 and not path[:-1].endswith(SKIP_ARTIFACTS):
            names.append(path[:-1])
    out = []
    tag = env.image_id.split(":")[-1][:12]
    for name in sorted(set(names)):
        volume = f"cdbench-art-{tag}-{hashlib.sha256(name.encode()).hexdigest()[:8]}"
        # The record lists a volume only after its copy finished, so a volume found here without that (a copy
        # interrupted by a crash) may be partial: start it again.
        docker(["volume", "rm", "-f", volume], timeout=60)
        log(f"  copying {repo_path}/{name} out of {env.tag} into volume {volume} (once per environment)")
        docker(["volume", "create", "--label", "cdbench=artifact", volume], timeout=60)
        cp = docker(["run", "--rm", "--network", "none", "-v", f"{volume}:/dst", "--entrypoint", "cp", env.tag,
                     "-a", f"{repo_path}/{name}/.", "/dst/"], timeout=1800)
        if cp.returncode != 0:
            docker(["volume", "rm", "-f", volume], timeout=60)
            raise RepoTaskError(f"could not copy {name} out of {env.tag}: "
                                f"{cp.stderr.decode(errors='replace')[-300:]}")
        out.append((name, volume))
    env.artifacts = [list(a) for a in out]
    atomic_write_json(env_record_path(env.repository), env.to_json())
    return out


# Setup and test commands each run in their own shell (as in AGENTbench), so a line like `source .venv/bin/activate`
# does nothing. Where the setup installed the dependencies into an environment inside the repository and the
# image's own python cannot import pytest (ansible: a conda env at /testbed/.ansible-venv), that environment's
# bin directory is put first on PATH in every container from this image: grading, validation and the agent's.
PATH_PROBE = r"""python -c 'import pytest' >/dev/null 2>&1 && exit 0
for d in "$1"/*/bin "$1"/.*/bin; do
  [ -x "$d/python" ] && "$d/python" -c 'import pytest' >/dev/null 2>&1 && { echo "$d"; exit 0; }
done
exit 0"""


def env_path_prefix(env: EnvInfo, repo_path: str) -> str | None:
    if env.path_prefix is None:
        proc = docker(["run", "--rm", "--network", "none", "--entrypoint", "bash", env.tag, "-c", PATH_PROBE, "cdb",
                       repo_path], timeout=300)
        if proc.returncode != 0:
            raise RepoTaskError(f"could not probe python in {env.tag}: {proc.stderr.decode(errors='replace')[-300:]}")
        env.path_prefix = proc.stdout.decode().strip()
        atomic_write_json(env_record_path(env.repository), env.to_json())
    return env.path_prefix or None


def wait_s(start: float) -> float:
    return round(time.monotonic() - start, 1)
