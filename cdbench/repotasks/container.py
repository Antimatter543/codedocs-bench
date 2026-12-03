"""The container layer: a thin wrapper around the docker CLI, and a host-directory stand-in for tests.

A ``Box`` is one running container holding a repository at ``repo_path``. Everything the grader and the
environment builder do goes through ``exec`` (one ``bash -lc`` per command, as AGENTbench's harness does),
``put_files`` and ``read_file``, so tests can substitute ``LocalBox``, which runs the same commands on the host
in a scratch directory.

Every container started here carries the label ``cdbench=<role>`` and is killed in ``close()``; ``cdb repotask
cleanup`` removes any left behind by a harness that was killed with SIGKILL.
"""

from __future__ import annotations

import io
import json
import os
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from ..agents.base import ABORT, Aborted
from . import RepoTaskError

LABEL = "cdbench"
DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


@dataclass
class ExecResult:
    returncode: int | None       # None: timed out
    output: str
    seconds: float

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def docker(args: list[str], *, timeout: float = 120, input_bytes: bytes | None = None,
           check: bool = False) -> subprocess.CompletedProcess:
    if shutil.which("docker") is None:
        raise RepoTaskError("docker is not installed")
    try:
        proc = subprocess.run(["docker", *args], input=input_bytes, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RepoTaskError(f"docker {args[0]} timed out after {timeout:g}s") from exc
    if check and proc.returncode != 0:
        raise RepoTaskError(f"docker {' '.join(args[:2])} failed: {proc.stderr.decode(errors='replace').strip()[-500:]}")
    return proc


def docker_ok() -> tuple[bool, str]:
    if shutil.which("docker") is None:
        return False, "docker is not installed"
    try:
        proc = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True,
                              timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    return (proc.returncode == 0), (proc.stdout.strip() or proc.stderr.strip()[:300])


def image_info(image: str) -> dict | None:
    """{"id", "size"} of a local image, or None if it is not present."""
    try:
        proc = docker(["image", "inspect", image, "--format", "{{json .Id}} {{json .Size}}"], timeout=60)
    except RepoTaskError:
        return None
    if proc.returncode != 0:
        return None
    ident, size = proc.stdout.decode().split()
    return {"id": json.loads(ident), "size": int(json.loads(size))}


def pull(image: str, timeout: float = 3600) -> None:
    proc = docker(["pull", "-q", image], timeout=timeout)
    if proc.returncode != 0:
        raise RepoTaskError(f"could not pull {image}: {proc.stderr.decode(errors='replace').strip()[-400:]}")


def remove_labelled(role: str | None = None) -> list[str]:
    """Kill and remove containers this harness started (all roles, or one). Returns their names."""
    selector = f"label={LABEL}" + (f"={role}" if role else "")
    proc = docker(["ps", "-a", "--filter", selector, "--format", "{{.Names}}"], timeout=60)
    names = [n for n in proc.stdout.decode().split() if n]
    if names:
        docker(["rm", "-f", *names], timeout=120)
    return names


class Box:
    repo_path: str = "/testbed"

    def exec(self, command: str, *, timeout: float, workdir: str | None = None) -> ExecResult:
        raise NotImplementedError

    def put_files(self, files: dict[str, bytes | str]) -> None:
        raise NotImplementedError

    def read_file(self, rel: str) -> str | None:
        raise NotImplementedError

    def alive(self) -> bool:
        return True

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _wait(proc: subprocess.Popen, timeout: float) -> tuple[int | None, bytes, float]:
    """Wait for a process with an overall timeout, honouring the runner's abort flag."""
    start = time.monotonic()
    out_chunks: list[bytes] = []
    deadline = start + timeout
    while True:
        if ABORT.is_set():
            proc.kill()
            proc.wait()
            raise Aborted()
        try:
            out, _ = proc.communicate(timeout=min(1.0, max(deadline - time.monotonic(), 0.01)))
            out_chunks.append(out or b"")
            return proc.returncode, b"".join(out_chunks), time.monotonic() - start
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline:
                proc.kill()
                out, _ = proc.communicate()
                return None, out or b"", time.monotonic() - start


class DockerBox(Box):
    """A long-lived container: ``docker run -d ... sleep <lifetime>``; commands via ``docker exec``."""

    def __init__(self, image: str, *, role: str, repo_path: str = "/testbed", network: bool = False,
                 user: str | None = None, mounts: list[tuple[str, str]] | None = None,
                 volumes: list[tuple[str, str]] | None = None, path_prefix: str | None = None,
                 env: dict[str, str] | None = None, lifetime_s: float = 7200, memory: str = "8g",
                 name: str | None = None):
        self.image = image
        self.role = role
        self.repo_path = repo_path
        self.network = network
        self.user = user
        self.mounts = mounts or []
        self.volumes = volumes or []         # (named volume, path): mounted read-only
        self.path_prefix = path_prefix       # put first on PATH, also for login shells (env.env_path_prefix)
        self.env = env or {}
        self.lifetime_s = int(lifetime_s)
        self.memory = memory
        self.name = name or f"cdb-{role}-{uuid.uuid4().hex[:12]}"
        self.started = False

    def run_argv(self) -> list[str]:
        argv = ["run", "-d", "--rm", "--init", "--name", self.name, "--label", f"{LABEL}={self.role}",
                "--memory", self.memory, "--pids-limit", "4096", "-w", self.repo_path]
        if not self.network:
            argv += ["--network", "none"]
        if self.user:
            argv += ["--user", self.user]
        for host, inside in self.mounts:
            argv += ["-v", f"{host}:{inside}:rw"]
        for volume, inside in self.volumes:
            argv += ["--mount", f"type=volume,src={volume},dst={inside},readonly"]
        for key, value in self.env.items():
            argv += ["-e", f"{key}={value}"]
        if self.path_prefix:
            argv += ["-e", f"PATH={self.path_prefix}:{DEFAULT_PATH}"]
        return argv + ["--entrypoint", "sleep", self.image, str(self.lifetime_s)]

    def start(self) -> "DockerBox":
        self.started = True          # even a failed start may leave a container: close() kills by name
        proc = docker(self.run_argv(), timeout=300)
        if proc.returncode != 0:
            raise RepoTaskError(f"could not start a container from {self.image}: "
                                f"{proc.stderr.decode(errors='replace').strip()[-500:]}")
        if self.path_prefix:   # `bash -lc` resets PATH from /etc/profile, which then reads /etc/profile.d
            script = f'export PATH="{self.path_prefix}:$PATH"\n'
            prof = subprocess.run(["docker", "exec", "-i", "-u", "0", self.name, "sh", "-c",
                                   "cat > /etc/profile.d/00-cdbench-path.sh"], input=script.encode(),
                                  capture_output=True, timeout=60)
            if prof.returncode != 0:
                raise RepoTaskError(f"could not set PATH in {self.name}: {prof.stderr.decode(errors='replace')[-300:]}")
        return self

    def exec(self, command: str, *, timeout: float, workdir: str | None = None) -> ExecResult:
        argv = ["docker", "exec", "-w", workdir or self.repo_path, self.name,
                "timeout", "-k", "10", str(int(max(timeout, 1))), "bash", "-lc", command]
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        code, out, secs = _wait(proc, timeout + 30)
        if code == 124:
            code = None
        return ExecResult(code, out.decode("utf-8", errors="replace"), round(secs, 2))

    def put_files(self, files: dict[str, bytes | str]) -> None:
        """Write files (paths relative to the repository) by streaming a tar into the container."""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for rel, data in files.items():
                raw = data.encode("utf-8", "surrogateescape") if isinstance(data, str) else data
                info = tarfile.TarInfo(rel)
                info.size = len(raw)
                info.mode = 0o644
                info.mtime = int(time.time())
                tar.addfile(info, io.BytesIO(raw))
        proc = docker(["cp", "-", f"{self.name}:{self.repo_path}"], input_bytes=buf.getvalue(), timeout=300)
        if proc.returncode != 0:
            raise RepoTaskError(f"could not write files into {self.name}: {proc.stderr.decode(errors='replace')[-300:]}")

    def read_file(self, rel: str) -> str | None:
        res = self.exec(f"cat {shlex.quote(rel)}", timeout=60)
        return res.output if res.ok else None

    def alive(self) -> bool:
        try:
            proc = docker(["container", "inspect", "-f", "{{.State.Running}}", self.name], timeout=30)
        except RepoTaskError:
            return False
        return proc.returncode == 0 and proc.stdout.decode().strip() == "true"

    def commit(self, tag: str) -> str:
        proc = docker(["commit", self.name, tag], timeout=1800, check=True)
        return proc.stdout.decode().strip()

    def close(self) -> None:
        if not self.started:
            return
        try:
            docker(["rm", "-f", self.name], timeout=120)
        except RepoTaskError:
            pass
        self.started = False


class LocalBox(Box):
    """Runs the same commands on the host in a directory standing in for the container's repository.

    For tests only: no isolation at all.
    """

    def __init__(self, repo_dir: Path):
        self.dir = Path(repo_dir)
        self.repo_path = str(self.dir)

    def exec(self, command: str, *, timeout: float, workdir: str | None = None) -> ExecResult:
        start = time.monotonic()
        try:
            proc = subprocess.run(["bash", "-c", command], cwd=workdir or self.dir, capture_output=True,
                                  timeout=timeout, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        except subprocess.TimeoutExpired as exc:
            return ExecResult(None, (exc.stdout or b"").decode(errors="replace"), time.monotonic() - start)
        return ExecResult(proc.returncode, (proc.stdout + proc.stderr).decode(errors="replace"),
                          round(time.monotonic() - start, 2))

    def put_files(self, files: dict[str, bytes | str]) -> None:
        for rel, data in files.items():
            path = self.dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(data, str):
                path.write_bytes(data.encode("utf-8", "surrogateescape"))
            else:
                path.write_bytes(data)

    def read_file(self, rel: str) -> str | None:
        path = self.dir / rel
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else None


def safe_extract(tar: tarfile.TarFile, dest: Path) -> list[str]:
    """Extract with tarfile's 'data' filter; members it refuses (links out of the tree...) are skipped."""
    skipped: list[str] = []
    for member in tar:
        try:
            tar.extract(member, dest, filter="data")
        except (tarfile.FilterError, OSError) as exc:
            skipped.append(f"{member.name}: {type(exc).__name__}")
    return skipped
