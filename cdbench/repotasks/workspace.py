"""The container-backed workspace for one episode.

The agent runs on the host (the Codex and Claude Code CLIs are logged in there) and edits a host directory.
The project's dependencies live in the environment image. So for each episode one container is started from
that image with the workspace bind-mounted over the repository path, as the host user's uid:gid (nothing
root-owned can land in the workspace) and with no network. A wrapper command, ``cdb-exec``, in a directory
outside the workspace that is put first on the agent's PATH, runs a command inside the container at the same
relative directory as the caller's current directory.

    host                                           container cdb-workspace-<id> (from cdbench-env/<repo>)
    ┌───────────────────────────────┐              ┌──────────────────────────────────────────┐
    │ agent CLI (codex exec ...)    │  cdb-exec    │ --network none, --user <host uid:gid>     │
    │  cwd: <ws_root>/repo ─────────┼──────────────┼─▶ /testbed  (bind mount, read-write)      │
    │  PATH: <ws_root>/bin:...      │ docker exec  │ dependencies in /usr/local (from setup)   │
    └───────────────────────────────┘              └──────────────────────────────────────────┘

The container is removed in ``close()``, which the episode calls on every exit path (finished, timeout,
harness error, Ctrl-C). If the harness is killed outright, the container's ``sleep`` ends shortly after the
episode's wall-clock cap and ``--rm`` removes it; ``cdb repotask cleanup`` removes stragglers by label.

Bytecode is not written (PYTHONDONTWRITEBYTECODE), pytest's cache provider is off, and the snapshot store
ignores ``__pycache__``, ``.pytest_cache``, ``.mypy_cache`` and ``.ruff_cache`` anyway.
"""

from __future__ import annotations

import os
import shlex
import stat
from pathlib import Path

from .container import DockerBox

WRAPPER = "cdb-exec"
COMMAND_TIMEOUT_S = 900


def wrapper_script(container: str, workspace: Path, repo_path: str) -> str:
    ws = shlex.quote(str(Path(os.path.realpath(workspace))))
    return f"""#!/usr/bin/env bash
# {WRAPPER}: run a command inside this task's project container (dependencies installed, no network),
# in the same directory relative to the repository as the current one. One argument is run as a shell line.
ws={ws}
root={shlex.quote(repo_path)}
box={shlex.quote(container)}
here="$(pwd -P)"
case "$here" in
  "$ws") rel="" ;;
  "$ws"/*) rel="${{here#"$ws"}}" ;;
  *) rel="" ;;
esac
if [ "$#" -eq 0 ]; then
  echo "usage: {WRAPPER} <command> [args...]   or   {WRAPPER} '<shell line>'" >&2
  exit 2
fi
if [ "$#" -eq 1 ]; then
  set -- bash -lc "$1"
fi
if [ -t 0 ]; then stdin_flag=""; else stdin_flag="-i"; fi
exec docker exec $stdin_flag -w "$root$rel" "$box" timeout -k 5 {COMMAND_TIMEOUT_S} "$@"
"""


class RepoWorkspace:
    def __init__(self, env_tag: str, repo_path: str, workspace: Path, bin_dir: Path, lifetime_s: float,
                 name: str | None = None, artifacts=(), path_prefix: str | None = None):
        self.workspace = Path(workspace)
        self.bin_dir = Path(bin_dir)
        self.artifacts = [tuple(a) for a in artifacts]      # (dir name, volume): env.env_artifacts()
        self.box = DockerBox(
            env_tag, role="workspace", repo_path=repo_path, network=False, user=f"{os.getuid()}:{os.getgid()}",
            mounts=[(str(Path(os.path.realpath(workspace))), repo_path)], lifetime_s=lifetime_s, name=name,
            volumes=[(vol, f"{repo_path}/{dirname}") for dirname, vol in self.artifacts], path_prefix=path_prefix,
            env={"HOME": "/tmp", "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_ADDOPTS": "-p no:cacheprovider"})

    @property
    def name(self) -> str:
        return self.box.name

    def start(self) -> "RepoWorkspace":
        for dirname, _ in self.artifacts:     # mount points for the setup-output volumes, owned by the host user
            (self.workspace / dirname).mkdir(exist_ok=True)
        self.box.start()
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        path = self.bin_dir / WRAPPER
        path.write_text(wrapper_script(self.box.name, self.workspace, self.box.repo_path), encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return self

    def alive(self) -> bool:
        return self.box.alive()

    def close(self) -> None:
        self.box.close()

    def foreign_owned(self, limit: int = 20) -> list[str]:
        """Paths in the workspace not owned by the current user (there should be none)."""
        uid = os.getuid()
        out = []
        for dirpath, dirnames, filenames in os.walk(self.workspace):
            for name in dirnames + filenames:
                full = os.path.join(dirpath, name)
                try:
                    if os.lstat(full).st_uid != uid:
                        out.append(os.path.relpath(full, self.workspace))
                except OSError:
                    continue
                if len(out) >= limit:
                    return out
        return out
