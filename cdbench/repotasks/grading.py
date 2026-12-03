"""Grading an agent's change to a repository task, into the record's ``grade`` block.

The change is the diff from the tree the agent started from to the tree it left, restricted to code
(``ladder.graded_paths``: documentation, the scheme's artifacts and developers' context files are left out).
It is applied in a fresh container from the environment image at the task's base commit; then the repository
suite and the hidden tests run, exactly as in validation.

Mapping onto RECORD_SCHEMA's grade block:

- ``solved``: every hidden test passes (AGENTbench's ``instance_test_passed``).
- ``regressions``: tests in the validated ``must_keep`` set (passing at the base commit, expected passing by
  the source, passing twice with the reference change here) that do not pass after the change. A test missing
  from the run counts as not passing (AGENTbench counted it as passing).
- ``entry`` is the base commit's results from validation; ``by_checkpoint`` has the task's checkpoint (the
  hidden tests); ``must_keep`` has the must-keep set's counts at entry and exit.
- A results file that never appears, or a patch that does not apply, raises GradeError: the episode becomes a
  ``harness_error``, never a silent pass or fail. (The patch is taken against the agent's own start tree, whose
  code equals the base commit, so it applies unless the harness is wrong.)

An empty code change is not run: its results are the validated base results. Grades are cached per
(environment, task, patch) under ``runs/<exp>/grades``.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ..grade import GradeError
from ..util import atomic_write_json
from .env import env_path_prefix
from .ladder import RepoLadder, graded_paths
from .validate import BoxFactory, docker_box_factory, fresh_run


def _counts(results: dict[str, bool], keys=None) -> dict:
    keys = list(results) if keys is None else list(keys)
    passed = sum(1 for k in keys if results.get(k) is True)
    return {"passed": passed, "failed": len(keys) - passed, "total": len(keys)}


def grade_change(ladder: RepoLadder, k: int, store, start_sha: str, result_sha: str, doc_globs, staging: Path,
                 cache_dir: Path | None = None, factory: BoxFactory | None = None) -> dict:
    task = ladder.task(k)
    validation = ladder.validation(k)
    if validation is None or not validation.valid:
        raise GradeError(f"{task.id} is not validated in {ladder.env.tag}")
    diff = store.diff(start_sha, result_sha)
    keep, dropped = graded_paths([c.path for c in diff.files], doc_globs)
    patch = store.patch(start_sha, result_sha, keep) if keep else ""
    (staging / "graded.patch").write_text(patch, encoding="utf-8", errors="surrogateescape")
    digest = hashlib.sha256(json.dumps([ladder.env.image_id, task.id, task.digest(), patch]).encode("utf-8", "surrogateescape")).hexdigest()[:24]
    cache = cache_dir / f"repo-{digest}.json" if cache_dir else None
    log = [f"graded files: {len(keep)}; left out (docs/context/artifacts): {dropped[:50]}"]
    if cache and cache.is_file():
        data = json.loads(cache.read_text(encoding="utf-8"))
        hidden, regression = data["hidden"], data["regression"]
        log.append("(cached)")
    elif not patch:
        hidden = dict(validation.base_hidden)
        regression = {t: True for t in validation.must_keep}
        log.append("no code change: base results from validation")
    else:
        run = fresh_run(factory or docker_box_factory(ladder.env.tag, task.repo_path,
                                                     path_prefix=env_path_prefix(ladder.env, task.repo_path)),
                        task, patch)
        if not run.applied:
            raise GradeError(f"the agent's code change did not apply to the base commit: {run.apply_log[-300:]}")
        log += [f"== repository suite ({run.regression.seconds}s)\n{run.regression.log}",
                f"== hidden tests ({run.hidden.seconds}s)\n{run.hidden.log}"]
        if run.hidden.results is None or not run.hidden.results:
            raise GradeError("the hidden tests could not run (no results file)")
        if run.regression.results is None:
            raise GradeError("the repository suite could not run (no results file)")
        hidden, regression = run.hidden.results, run.regression.results
    if cache and not cache.is_file():
        atomic_write_json(cache, {"hidden": hidden, "regression": {t: regression.get(t) for t in validation.must_keep}})
    (staging / "grade.log").write_text("\n\n".join(log), encoding="utf-8")
    (staging / "results.json").write_text(json.dumps({"hidden": hidden, "must_keep": {
        t: regression.get(t) for t in validation.must_keep}}, indent=1), encoding="utf-8")

    regressed = sorted(t for t in validation.must_keep if regression.get(t) is not True)
    solved = bool(hidden) and all(hidden.values())
    current = _counts(hidden)
    return {
        "entry": {"passing": bool(validation.base_hidden) and all(validation.base_hidden.values()),
                  "by_checkpoint": {str(k): _counts(validation.base_hidden)}},
        "exit": {"by_checkpoint": {str(k): current}},
        "stage_pass_frac": round(current["passed"] / current["total"], 4) if current["total"] else 0.0,
        "solved": solved,
        "regressions": len(regressed),
        "clean": solved and not regressed,
        "failed_tests": sorted(t for t, ok in hidden.items() if not ok) + regressed[:200],
        # Additions for repository tasks (docs/RECORD_SCHEMA.md):
        "must_keep": {"entry": _counts({t: True for t in validation.must_keep}),
                      "exit": _counts(regression, validation.must_keep)},
        "graded_files": len(keep),
        "ungraded_files": dropped[:50],
    }
