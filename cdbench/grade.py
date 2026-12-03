"""Grade a snapshot against a ladder's hidden tests.

Default sandbox is Docker (image ``cdbench-grader:py3.13`` from sandbox/Dockerfile): no network, read-only
root, tmpfs /tmp, all capabilities dropped, no-new-privileges, 256 pids, 1 GiB memory, the snapshot mounted
read-only at /work and the tests read-only at /tests, per-test timeout from config.yaml.

``local`` runs pytest on the host. It exists for machines without Docker, is recorded as such, and is weaker:
the candidate runs as the current user with ``python -S`` (no site-packages, so non-stdlib imports fail as
they would in the container) but with no other isolation.

Before every run the staged test files are re-hashed and compared with the experiment's manifest, so a test
edited after the experiment started (by anyone, including an agent) stops grading instead of being trusted.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from .ladder import Ladder
from .util import HarnessError, atomic_write_json, iter_tree, repo_root, sha256_file

DEFAULT_IMAGE = "cdbench-grader:py3.13"
SANDBOXES = ("docker", "local")
CHECKPOINT_RE = re.compile(r"test_checkpoint_(\d+)\.py")


class GradeError(HarnessError):
    pass


@dataclass
class GradeRun:
    checkpoint: int
    test_files: list[str]
    results: dict[str, bool]                 # test id -> passed (skipped tests are left out)
    sandbox: str
    cached: bool = False
    log: str = ""
    junit_xml: str = ""

    def by_checkpoint(self) -> dict[str, dict]:
        out: dict[int, dict] = {}
        for test_id, passed in self.results.items():
            match = CHECKPOINT_RE.search(test_id.split("::", 1)[0])
            if not match:
                continue
            slot = out.setdefault(int(match.group(1)), {"passed": 0, "failed": 0, "total": 0})
            slot["passed" if passed else "failed"] += 1
            slot["total"] += 1
        return {str(k): out[k] for k in sorted(out)}

    def to_json(self) -> dict:
        return {"checkpoint": self.checkpoint, "test_files": self.test_files, "results": self.results,
                "sandbox": self.sandbox, "log": self.log[-20000:], "junit_xml": self.junit_xml}


def docker_available() -> tuple[bool, str]:
    if shutil.which("docker") is None:
        return False, "docker is not installed"
    try:
        proc = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True,
                              text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"docker info failed: {exc}"
    if proc.returncode != 0:
        return False, f"docker daemon unavailable: {proc.stderr.strip()[:300]}"
    return True, proc.stdout.strip()


def image_present(image: str = DEFAULT_IMAGE) -> bool:
    try:
        return subprocess.run(["docker", "image", "inspect", image], capture_output=True,
                              timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def build_image(image: str = DEFAULT_IMAGE, context: Path | None = None) -> subprocess.CompletedProcess:
    context = context or repo_root() / "sandbox"
    if not (context / "Dockerfile").is_file():
        raise GradeError(f"no Dockerfile in {context}")
    return subprocess.run(["docker", "build", "-t", image, str(context)], text=True)


def parse_junit(xml_text: str) -> dict[str, bool]:
    results: dict[str, bool] = {}
    root = ET.fromstring(xml_text)
    for case in root.iter("testcase"):
        classname = case.get("classname") or ""
        file_attr = case.get("file")
        module_parts = classname.split(".") if classname else []
        if file_attr:
            stem = Path(file_attr).stem
        else:
            stem = next((p for p in module_parts if p.startswith("test_")), module_parts[-1] if module_parts else "")
        classes = module_parts[module_parts.index(stem) + 1:] if stem in module_parts else []
        test_id = "::".join([f"tests/{stem}.py", *classes, case.get("name") or "?"])
        if any(child.tag == "skipped" for child in case):
            continue
        results[test_id] = not any(child.tag in ("failure", "error") for child in case)
    return results


class Grader:
    def __init__(self, ladder: Ladder, sandbox: str = "docker", cache_dir: Path | None = None,
                 image: str = DEFAULT_IMAGE, manifest: dict[str, str] | None = None):
        if sandbox not in SANDBOXES:
            raise GradeError(f"sandbox must be one of {SANDBOXES}")
        self.ladder = ladder
        self.sandbox = sandbox
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.image = image
        self.manifest = manifest if manifest is not None else ladder.manifest()
        self._staged: Path | None = None
        self._stage_lock = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}
        self._key_locks_guard = threading.Lock()

    # ------------------------------------------------------------------ setup

    def preflight(self) -> None:
        if self.sandbox == "docker":
            ok, detail = docker_available()
            if not ok:
                raise GradeError(f"Docker grader unavailable ({detail}). Start Docker, or pass --sandbox local "
                                 "to grade on the host (weaker isolation, recorded in every record).")
            if not image_present(self.image):
                raise GradeError(f"grader image {self.image} not found; build it with `cdb grader build`")
        else:
            if importlib.util.find_spec("pytest") is None:
                raise GradeError("local sandbox needs pytest installed in this Python")

    def _staged_tests(self) -> Path:
        """Copy tests/ (+ static assets under tests/assets/<key>) to a private dir, verified against the manifest."""
        with self._stage_lock:
            if self._staged is not None and self._staged.exists():
                return self._staged
            staged = Path(tempfile.mkdtemp(prefix=f"cdb-tests-{self.ladder.id}-")) / "tests"
            shutil.copytree(self.ladder.tests_dir, staged, symlinks=False,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"))
            for key, src in self.ladder.static_assets.items():
                dest = staged / "assets" / key
                if src.is_dir():
                    shutil.copytree(src, dest, symlinks=False, dirs_exist_ok=True)
                elif src.is_file():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dest)
            self._staged = staged
            return staged

    def _staged_map(self) -> dict[str, str]:
        """staged relative path -> ladder-relative path in the manifest."""
        mapping = {}
        staged = self._staged_tests()
        for rel, path in iter_tree(staged):
            parts = rel.split("/")
            if parts[0] == "assets" and len(parts) > 1 and parts[1] in self.ladder.static_assets \
                    and not (self.ladder.tests_dir / rel).exists():
                src = self.ladder.static_assets[parts[1]]
                ladder_rel = (src.relative_to(self.ladder.path) / "/".join(parts[2:])).as_posix() \
                    if len(parts) > 2 else src.relative_to(self.ladder.path).as_posix()
            else:
                ladder_rel = f"tests/{rel}"
            mapping[rel] = ladder_rel
        return mapping

    def verify(self) -> str:
        """Check staged tests against the manifest; return a digest of the test set."""
        staged = self._staged_tests()
        digest = hashlib.sha256()
        problems = []
        mapping = self._staged_map()
        expected = {p for p in self.manifest if p.startswith("tests/")}
        for rel, ladder_rel in sorted(mapping.items()):
            actual = sha256_file(staged / rel)
            want = self.manifest.get(ladder_rel)
            if want is None:
                problems.append(f"{ladder_rel} is not in the manifest")
            elif want != actual:
                problems.append(f"{ladder_rel} changed since the manifest was taken")
            digest.update(f"{rel}\0{actual}\n".encode())
        staged_from_tests = {v for v in mapping.values() if v.startswith("tests/")}
        missing = expected - staged_from_tests
        if missing:
            problems.append(f"{len(missing)} manifest test files are missing, e.g. {sorted(missing)[0]}")
        if problems:
            raise GradeError("test files failed manifest verification: " + "; ".join(problems[:5]))
        return digest.hexdigest()

    def cleanup(self) -> None:
        if self._staged is not None:
            shutil.rmtree(self._staged.parent, ignore_errors=True)
            self._staged = None

    # ------------------------------------------------------------------ grading

    def grade(self, tree: Path, snapshot_sha: str | None, k: int) -> GradeRun:
        test_files = self.ladder.test_files_for(k)
        digest = self.verify()
        key_src = json.dumps([snapshot_sha, k, test_files, self.sandbox, self.image if self.sandbox == "docker"
                              else sys.version, digest])
        key = hashlib.sha256(key_src.encode()).hexdigest()[:24]
        with self._key_locks_guard:
            lock = self._key_locks.setdefault(key, threading.Lock())
        with lock:
            cache_file = self.cache_dir / f"{key}.json" if (self.cache_dir and snapshot_sha) else None
            if cache_file and cache_file.exists():
                try:
                    data = json.loads(cache_file.read_text())
                    return GradeRun(checkpoint=k, test_files=test_files, results=data["results"],
                                    sandbox=data["sandbox"], cached=True, log=data.get("log", ""),
                                    junit_xml=data.get("junit_xml", ""))
                except (json.JSONDecodeError, KeyError, OSError):
                    pass   # unreadable cache entry: grade again
            run = self._run(Path(tree), k, test_files)
            if cache_file:
                atomic_write_json(cache_file, run.to_json())
            return run

    def _overall_timeout(self, test_files: list[str]) -> int:
        staged = self._staged_tests()
        n = sum((staged / f).read_text(errors="replace").count("def test_") for f in test_files)
        return max(300, self.ladder.timeout * (3 * n + 20))

    def _run(self, tree: Path, k: int, test_files: list[str]) -> GradeRun:
        staged = self._staged_tests()
        entry = self.ladder.entry_py
        with tempfile.TemporaryDirectory(prefix="cdb-grade-") as tmp:
            out = Path(tmp) / "out"
            out.mkdir()
            common = ["-q", "-p", "no:cacheprovider", "--no-header", "-o", "junit_family=xunit1",
                      "-o", "addopts=", "-rN"]
            timeout = self._overall_timeout(test_files)
            if self.sandbox == "docker":
                name = f"cdb-grade-{uuid.uuid4().hex[:12]}"
                argv = [
                    "docker", "run", "--rm", "--name", name, "--network", "none", "--read-only",
                    "--tmpfs", "/tmp:rw,exec,nosuid,size=512m", "--cap-drop", "ALL",
                    "--security-opt", "no-new-privileges", "--pids-limit", "256", "--memory", "1g",
                    "--user", f"{os.getuid()}:{os.getgid()}", "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "HOME=/tmp",
                    "-v", f"{tree.resolve()}:/work:ro", "-v", f"{staged.resolve()}:/tests:ro",
                    "-v", f"{out.resolve()}:/out", "-w", "/tmp", self.image,
                    "python", "-m", "pytest", *[f"/tests/{f}" for f in test_files],
                    "--entrypoint", f"python3 /work/{entry}", "--checkpoint", f"checkpoint_{k}",
                    *common, "--rootdir=/tests", "--basetemp=/tmp/pytest", f"--timeout={self.ladder.timeout}",
                    "--junitxml=/out/junit.xml",
                ]
                env = None
            else:
                entry_cmd = f"{shlex.quote(sys.executable)} -S {shlex.quote(str(tree.resolve() / entry))}"
                argv = [sys.executable, "-m", "pytest", *[str(staged / f) for f in test_files],
                        "--entrypoint", entry_cmd, "--checkpoint", f"checkpoint_{k}", *common,
                        f"--rootdir={staged}", f"--basetemp={Path(tmp) / 'pytest'}",
                        f"--junitxml={out / 'junit.xml'}"]
                if importlib.util.find_spec("pytest_timeout") is not None:
                    argv.append(f"--timeout={self.ladder.timeout}")
                env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONDONTWRITEBYTECODE": "1",
                       "HOME": tmp, "LANG": "C.UTF-8"}
            try:
                proc = subprocess.run(argv, cwd=tmp, env=env, capture_output=True, text=True, timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                if self.sandbox == "docker":
                    subprocess.run(["docker", "kill", name], capture_output=True)
                raise GradeError(f"grader exceeded its overall timeout of {timeout}s") from exc
            log = f"$ {shlex.join(argv)}\n[exit {proc.returncode}]\n{proc.stdout}\n{proc.stderr}"
            junit = out / "junit.xml"
            if proc.returncode not in (0, 1) or not junit.exists():
                raise GradeError(f"pytest exited {proc.returncode} (0/1 expected) for checkpoint {k}: "
                                 f"{(proc.stdout + proc.stderr).strip()[-600:]}")
            xml_text = junit.read_text(encoding="utf-8", errors="replace")
        try:
            results = parse_junit(xml_text)
        except ET.ParseError as exc:
            raise GradeError(f"unreadable junit XML: {exc}") from exc
        run = GradeRun(checkpoint=k, test_files=test_files, results=results, sandbox=self.sandbox, log=log,
                       junit_xml=xml_text)
        if str(k) not in run.by_checkpoint():
            raise GradeError(f"no test results for checkpoint {k}; the test file may not have been collected")
        return run


def grade_block(entry: GradeRun | None, exit_run: GradeRun, k: int) -> dict:
    """The record's ``grade`` block from the entry and exit runs (RECORD_SCHEMA.md).

    regressions = tests that passed on entry and fail on exit. For authors and probes the entry run covers
    checkpoints 1..K-1, so these are earlier-stage tests; for scribes it covers 1..K.
    """
    exit_by = exit_run.by_checkpoint()
    current = exit_by.get(str(k), {"passed": 0, "failed": 0, "total": 0})
    stage_ids = [t for t in exit_run.results if CHECKPOINT_RE.search(t.split("::", 1)[0])
                 and int(CHECKPOINT_RE.search(t.split("::", 1)[0]).group(1)) == k]
    solved = bool(stage_ids) and all(exit_run.results[t] for t in stage_ids)
    regressions = 0
    if entry is not None:
        for test_id, passed_before in entry.results.items():
            if passed_before and exit_run.results.get(test_id) is False:
                regressions += 1
    failed = sorted(t for t, ok in exit_run.results.items() if not ok)
    return {
        "entry": None if entry is None else {
            "passing": all(entry.results.values()) if entry.results else True,
            "by_checkpoint": entry.by_checkpoint(),
        },
        "exit": {"by_checkpoint": exit_by},
        "stage_pass_frac": round(current["passed"] / current["total"], 4) if current["total"] else 0.0,
        "solved": solved,
        "regressions": regressions,
        "clean": solved and regressions == 0,
        "failed_tests": failed,
    }
