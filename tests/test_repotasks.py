"""Repository tasks without Docker, network or models: the loader, test running on a host stand-in box,
validation verdicts and the manifest cache."""

from __future__ import annotations

import json

import pytest

from cdbench.repotasks import RepoTaskError, is_repo_ladder_id, split_ladder_id
from cdbench.repotasks.agentbench import AgentBenchSource, index_rows, task_from_row
from cdbench.repotasks.container import LocalBox
from cdbench.repotasks.validate import judge, load_validation, run_task_tests, validate_task

from .repotask_fixtures import HIDDEN_RUNNER, make_repo, make_task, row


@pytest.fixture(autouse=True)
def _cache(tmp_path, monkeypatch):
    monkeypatch.setenv("CDB_CACHE", str(tmp_path / "cache"))


def test_index_is_stable_and_per_repository():
    rows = [row("r_b-2", "r_b", "2025-02-01T00:00:00Z"), row("r_a-9", "r_a", "2025-03-01T00:00:00Z"),
            row("r_a-3", "r_a", "2025-01-01T00:00:00Z"), row("r_a-4", "r_a", "2025-01-01T00:00:00Z")]
    tasks = index_rows(rows)
    assert [(t.id, t.index) for t in tasks] == [("r_a-3", 1), ("r_a-4", 2), ("r_a-9", 3), ("r_b-2", 1)]
    assert index_rows(list(reversed(rows))) == tasks


def test_task_from_row_maps_agentbench_fields():
    t = task_from_row(row("r_a-3", "r_a", "2025-01-01T00:00:00Z"), 1)
    assert t.ladder_id == "agentbench:r_a" and t.repo_path == "/testbed"
    assert list(t.hidden.files) == ["t/test_x.py", "run_pr_tests.py"]
    assert t.hidden.results_path == "pr_test_results.json" and t.regression.results_path == "test_results.json"
    assert t.keep_passing == {"t::a": True, "t::b": False}
    # Some rows store a Python repr instead of JSON.
    t2 = task_from_row(row("r_a-4", "r_a", "x", repo_test_after_pr_patch="{'t::a': True, 't::c': None}"), 1)
    assert t2.keep_passing == {"t::a": True}
    with pytest.raises(RepoTaskError):
        task_from_row(row("r_a-5", "r_a", "x", test_file_contents=[]), 1)


def test_source_reads_converted_jsonl_without_pyarrow(tmp_path):
    src = AgentBenchSource(revision="deadbeef", cache=tmp_path / "ab")
    src.dir.mkdir(parents=True)
    src.jsonl.write_text("\n".join(json.dumps(r) for r in [row("r_a-1", "r_a", "2025")]) + "\n")
    assert [t.id for t in src.tasks()] == ["r_a-1"]


def test_ladder_ids():
    assert is_repo_ladder_id("agentbench:huggingface_smolagents")
    assert not is_repo_ladder_id("tillr")
    assert split_ladder_id("agentbench:x") == ("agentbench", "x")
    with pytest.raises(RepoTaskError):
        split_ladder_id("nosuch:x")


def _box(tmp_path):
    repo, sha = make_repo(tmp_path)
    return LocalBox(repo), make_task(sha, repo_path=str(repo))


def test_run_task_tests_gold_and_empty(tmp_path):
    box, task = _box(tmp_path)
    gold = run_task_tests(box, task, task.gold_patch)
    assert gold.applied and gold.hidden.results == {"tests/test_add_hidden.py::test_add": True}
    assert gold.regression.results == {"tests/test_mul.py::test_mul": True, "tests/test_mul.py::test_mul_zero": True}
    empty = run_task_tests(box, task, None)          # the box is reset to the base commit first
    assert empty.hidden.results == {"tests/test_add_hidden.py::test_add": False}
    assert not empty.hidden_all_pass()


def test_patch_that_does_not_apply(tmp_path):
    box, task = _box(tmp_path)
    run = run_task_tests(box, task, "diff --git a/nope.py b/nope.py\n--- a/nope.py\n+++ b/nope.py\n@@ -1 +1 @@\n-x\n+y\n")
    assert not run.applied and run.hidden is None


def test_missing_results_file_is_not_a_result(tmp_path):
    repo, sha = make_repo(tmp_path)
    task = make_task(sha, repo_path=str(repo), hidden_runner="raise SystemExit(3)\n")
    run = run_task_tests(LocalBox(repo), task, task.gold_patch)
    assert run.hidden.results is None


def test_validation_valid_and_cached(tmp_path):
    box, task = _box(tmp_path)
    v = validate_task(task, "rev", "env1", lambda: box, log=lambda *_: None)
    assert v.valid, v.reasons
    assert v.must_keep == ["tests/test_mul.py::test_mul", "tests/test_mul.py::test_mul_zero"]
    assert v.dropped["absent_here"] == 1             # test_gone: expected by the source, absent here
    assert load_validation(task, "rev", "env1").valid
    assert load_validation(task, "rev", "env2") is None     # a rebuilt environment invalidates the cache


def test_validation_rejects_flaky_and_already_passing(tmp_path):
    box, task = _box(tmp_path)
    gold = run_task_tests(box, task, task.gold_patch)
    empty = run_task_tests(box, task, None)
    flaky = run_task_tests(box, task, None)        # a "reference" run where the hidden test fails
    v = judge(task, gold, flaky, empty, "env")
    assert not v.valid and any("flaky" in r for r in v.reasons)
    v = judge(task, gold, gold, gold, "env")
    assert not v.valid and any("already pass" in r for r in v.reasons)


def test_validation_rejects_unrunnable_hidden_tests(tmp_path):
    repo, sha = make_repo(tmp_path)
    task = make_task(sha, repo_path=str(repo), hidden_runner="raise SystemExit(3)\n")
    v = validate_task(task, "rev", "env", lambda: LocalBox(repo), log=lambda *_: None)
    assert not v.valid and any("could not run" in r for r in v.reasons)
    assert HIDDEN_RUNNER  # the default runner is the one that writes results
