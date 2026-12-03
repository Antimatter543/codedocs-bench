"""Running a task's tests in a fresh container, and validating tasks before they enter an experiment.

``run_task_tests`` is the one place tests run, for validation and for grading an agent's change alike:
check out the base commit, apply a patch (or none), write and run the repository's suite, then write and run the
hidden tests. Each run uses a fresh container from the environment image, as root, with no network.

A task is **valid** when, in our environment:

1. the reference patch applies;
2. with the reference patch the hidden tests all pass, twice (a task whose hidden tests disagree with
   themselves is rejected as flaky);
3. with no patch the hidden tests run and at least one fails;
4. the repository suite runs (its results file appears) in all three runs.

The tests that must keep passing (``must_keep``) are those the source lists as passing after the reference
change *and* that pass in our environment at the base commit and in both reference runs. Tests the source
expects to pass but that fail or vanish here are dropped and counted, so a difference between their environment
and ours shows up instead of turning into phantom regressions.
"""

from __future__ import annotations

import json
import shlex
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..util import atomic_write_json, utc_now
from . import RepoTask, RepoTaskError, TestSpec, cache_root
from .container import Box, DockerBox

TEST_TIMEOUT_S = 2400
PATCH_NAME = ".cdb-graded.patch"


class PatchError(RepoTaskError):
    pass


@dataclass
class SuiteRun:
    results: dict[str, bool] | None      # None: the results file never appeared (could not run)
    log: str
    seconds: float


@dataclass
class TaskRun:
    applied: bool
    hidden: SuiteRun | None
    regression: SuiteRun | None
    apply_log: str = ""

    def hidden_all_pass(self) -> bool:
        r = self.hidden.results if self.hidden else None
        return bool(r) and all(r.values())


def _run_suite(box: Box, spec: TestSpec, timeout: float) -> SuiteRun:
    start = time.monotonic()
    logs = []
    box.exec(f"rm -f {shlex.quote(spec.results_path)}", timeout=60)
    box.put_files(spec.files)
    for command in spec.commands:
        res = box.exec(command, timeout=timeout)
        logs.append(f"$ {command}\n[exit {res.returncode}, {res.seconds}s]\n{res.output[-20000:]}")
    raw = box.read_file(spec.results_path)
    results = None
    if raw is not None:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                results = {str(k): bool(v) for k, v in data.items() if v is not None}
        except json.JSONDecodeError:
            logs.append(f"[results file {spec.results_path} is not JSON: {raw[:200]!r}]")
    else:
        logs.append(f"[results file {spec.results_path} was not written]")
    return SuiteRun(results=results, log="\n".join(logs), seconds=round(time.monotonic() - start, 1))


PROTECT_SETUP_DIRS = ("git status --porcelain --untracked-files=normal | sed -n 's|^?? \\([^/]*\\)/$|/\\1/|p' "
                      ">> \"$(git rev-parse --git-dir)/info/exclude\"")


def run_task_tests(box: Box, task: RepoTask, patch: str | None, *, timeout: float = TEST_TIMEOUT_S,
                   regression: bool = True) -> TaskRun:
    """Base commit + patch, then the repository suite, then the hidden tests (AGENTbench's order)."""
    if not getattr(box, "_cdb_protected", False):
        # The setup may have left untracked (not ignored) directories in the repository: ansible's conda env is
        # /testbed/.ansible-venv. Mark the ones present when the box is first used as ignored, so the
        # `git clean` below (which removes untracked but never ignored files) leaves the environment alone.
        prot = box.exec(PROTECT_SETUP_DIRS, timeout=120)
        if not prot.ok:
            raise RepoTaskError(f"could not protect the setup's directories: {prot.output[-300:]}")
        box._cdb_protected = True
    reset = box.exec(f"git checkout -q -f {shlex.quote(task.base_commit)} && git clean -fdq", timeout=600)
    if not reset.ok:
        raise RepoTaskError(f"could not check out {task.base_commit[:12]}: {reset.output[-400:]}")
    apply_log = ""
    if patch and patch.strip():
        box.put_files({PATCH_NAME: patch if patch.endswith("\n") else patch + "\n"})
        res = box.exec(f"git apply --whitespace=nowarn --binary {PATCH_NAME}; rc=$?; rm -f {PATCH_NAME}; exit $rc",
                       timeout=600)
        apply_log = res.output[-4000:]
        if not res.ok:
            return TaskRun(applied=False, hidden=None, regression=None, apply_log=apply_log)
    reg = _run_suite(box, task.regression, timeout) if regression else None
    hidden = _run_suite(box, task.hidden, timeout)
    return TaskRun(applied=True, hidden=hidden, regression=reg, apply_log=apply_log)


BoxFactory = Callable[[], Box]


def docker_box_factory(env_tag: str, repo_path: str, role: str = "grade", path_prefix: str | None = None) -> BoxFactory:
    def make() -> Box:
        return DockerBox(env_tag, role=role, repo_path=repo_path, network=False, lifetime_s=TEST_TIMEOUT_S * 4,
                         path_prefix=path_prefix).start()
    return make


def fresh_run(factory: BoxFactory, task: RepoTask, patch: str | None, **kw) -> TaskRun:
    box = factory()
    try:
        return run_task_tests(box, task, patch, **kw)
    finally:
        box.close()


# ---------------------------------------------------------------------- validation

@dataclass
class Validation:
    task_id: str
    valid: bool
    reasons: list[str]
    env_image_id: str
    task_digest: str
    must_keep: list[str] = field(default_factory=list)
    base_hidden: dict[str, bool] = field(default_factory=dict)
    base_regression_passing: int = 0
    dropped: dict[str, int] = field(default_factory=dict)
    seconds: dict[str, float] = field(default_factory=dict)
    validated_at: str = ""

    def to_json(self) -> dict:
        return dict(self.__dict__)


def judge(task: RepoTask, gold1: TaskRun, gold2: TaskRun, empty: TaskRun, env_image_id: str) -> Validation:
    reasons: list[str] = []
    if not gold1.applied or not gold2.applied:
        reasons.append("reference patch does not apply: " + (gold1.apply_log or gold2.apply_log)[-200:])
    for name, run in (("reference run 1", gold1), ("reference run 2", gold2), ("no-patch run", empty)):
        if run.applied and (run.hidden is None or run.hidden.results is None):
            reasons.append(f"{name}: hidden tests could not run (no results file)")
        if run.applied and (run.regression is None or run.regression.results is None):
            reasons.append(f"{name}: repository suite could not run (no results file)")
        if run.applied and run.hidden and run.hidden.results == {}:
            reasons.append(f"{name}: hidden test results are empty")
    ok_runs = not reasons
    if ok_runs:
        g1, g2 = gold1.hidden.results, gold2.hidden.results
        if g1 != g2:
            reasons.append("flaky: the two reference runs disagree on the hidden tests "
                           f"({sum(g1.values())}/{len(g1)} vs {sum(g2.values())}/{len(g2)} passing)")
        elif not all(g1.values()):
            failing = [t for t, ok in g1.items() if not ok]
            reasons.append(f"reference patch fails {len(failing)} hidden tests, e.g. {failing[0]}")
        if empty.hidden_all_pass():
            reasons.append("hidden tests already pass without any change")
    must_keep: list[str] = []
    dropped: dict[str, int] = {}
    if ok_runs:
        r1, r2, base = gold1.regression.results, gold2.regression.results, empty.regression.results
        expected = sorted(t for t, ok in task.keep_passing.items() if ok)
        dropped = {"expected_passing": len(expected), "absent_here": 0, "fail_with_reference_here": 0,
                   "flaky_here": 0, "fail_at_base_here": 0}
        for test in expected:
            a, b, c = r1.get(test), r2.get(test), base.get(test)
            if a is None or b is None or c is None:
                dropped["absent_here"] += 1
            elif a != b:
                dropped["flaky_here"] += 1
            elif not a:
                dropped["fail_with_reference_here"] += 1
            elif not c:
                dropped["fail_at_base_here"] += 1
            else:
                must_keep.append(test)
        if expected and not must_keep:
            reasons.append(f"none of the {len(expected)} repository tests the source expects to pass pass here")
    secs = {name: round((run.hidden.seconds if run.hidden else 0) + (run.regression.seconds if run.regression else 0), 1)
            for name, run in (("gold1", gold1), ("gold2", gold2), ("empty", empty))}
    return Validation(
        task_id=task.id, valid=not reasons, reasons=reasons, env_image_id=env_image_id, task_digest=task.digest(),
        must_keep=must_keep, base_hidden=dict(empty.hidden.results or {}) if empty.hidden else {},
        base_regression_passing=sum(1 for v in ((empty.regression.results or {}) if empty.regression else {}).values() if v),
        dropped=dropped, seconds=secs, validated_at=utc_now())


def validation_dir(source: str, revision: str) -> Path:
    return cache_root() / "validation" / f"{source}@{revision[:12]}"


def load_validation(task: RepoTask, revision: str, env_image_id: str) -> Validation | None:
    path = validation_dir(task.source, revision) / f"{task.id}.json"
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("env_image_id") != env_image_id or data.get("task_digest") != task.digest():
        return None
    return Validation(**data)


def validate_task(task: RepoTask, revision: str, env_image_id: str, factory: BoxFactory, *,
                  force: bool = False, log=print, logs_dir: Path | None = None) -> Validation:
    if not force:
        cached = load_validation(task, revision, env_image_id)
        if cached is not None:
            return cached
    runs = {}
    for name, patch in (("gold1", task.gold_patch), ("gold2", task.gold_patch), ("empty", None)):
        runs[name] = fresh_run(factory, task, patch)
        log(f"  {task.id} {name}: applied={runs[name].applied} "
            f"hidden={_summ(runs[name].hidden)} repo={_summ(runs[name].regression)}")
    verdict = judge(task, runs["gold1"], runs["gold2"], runs["empty"], env_image_id)
    out_dir = validation_dir(task.source, revision)
    atomic_write_json(out_dir / f"{task.id}.json", verdict.to_json())
    logs = out_dir / "logs" / task.id
    logs.mkdir(parents=True, exist_ok=True)
    for name, run in runs.items():
        text = (f"apply:\n{run.apply_log}\n\n== repository suite\n{run.regression.log if run.regression else '-'}\n\n"
                f"== hidden tests\n{run.hidden.log if run.hidden else '-'}\n")
        (logs / f"{name}.log").write_text(text, encoding="utf-8")
    return verdict


def _summ(run: SuiteRun | None) -> str:
    if run is None:
        return "-"
    if run.results is None:
        return "NO RESULTS"
    return f"{sum(run.results.values())}/{len(run.results)}"


def validate_many(tasks: list[RepoTask], revision: str, env_image_id: str, factory: BoxFactory, *, jobs: int = 2,
                  force: bool = False, log=print) -> list[Validation]:
    def one(task):
        try:
            return validate_task(task, revision, env_image_id, factory, force=force, log=log)
        except RepoTaskError as exc:
            return Validation(task_id=task.id, valid=False, reasons=[f"harness error: {exc}"],
                              env_image_id=env_image_id, task_digest=task.digest(), validated_at=utc_now())
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        return list(pool.map(one, tasks))
