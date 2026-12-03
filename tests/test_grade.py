import pytest

from cdbench import grade
from cdbench.grade import GradeError, Grader, GradeRun, grade_block, parse_junit
from cdbench.ladder import load_ladder

JUNIT = """<?xml version="1.0"?><testsuites><testsuite name="pytest">
<testcase classname="test_checkpoint_1" name="test_a" file="test_checkpoint_1.py"/>
<testcase classname="test_checkpoint_1.TestGroup" name="test_b[x-1]" file="test_checkpoint_1.py"><failure message="no"/></testcase>
<testcase classname="test_checkpoint_2" name="test_c" file="test_checkpoint_2.py"><error message="boom"/></testcase>
<testcase classname="test_checkpoint_2" name="test_d" file="test_checkpoint_2.py"><skipped message="later"/></testcase>
</testsuite></testsuites>"""


def test_parse_junit_ids():
    assert parse_junit(JUNIT) == {
        "tests/test_checkpoint_1.py::test_a": True,
        "tests/test_checkpoint_1.py::TestGroup::test_b[x-1]": False,
        "tests/test_checkpoint_2.py::test_c": False,
    }


def test_grade_block_rules():
    entry = GradeRun(2, [], {"tests/test_checkpoint_1.py::a": True, "tests/test_checkpoint_1.py::b": False}, "local")
    exit_run = GradeRun(2, [], {"tests/test_checkpoint_1.py::a": False, "tests/test_checkpoint_1.py::b": False,
                                "tests/test_checkpoint_2.py::c": True}, "local")
    block = grade_block(entry, exit_run, 2)
    assert block["solved"] and block["regressions"] == 1 and not block["clean"]   # b failed on entry too
    assert block["entry"]["passing"] is False and block["stage_pass_frac"] == 1.0
    assert block["failed_tests"] == ["tests/test_checkpoint_1.py::a", "tests/test_checkpoint_1.py::b"]
    first = grade_block(None, GradeRun(1, [], {"tests/test_checkpoint_1.py::a": True}, "local"), 1)
    assert first["entry"] is None and first["clean"]


def test_docker_absent_is_a_clear_error(mini, monkeypatch):
    monkeypatch.setattr(grade.shutil, "which", lambda name: None)
    with pytest.raises(GradeError, match="--sandbox local"):
        Grader(mini, "docker").preflight()


def test_cache_and_manifest(mini, tmp_path):
    tree = tmp_path / "t"
    mini.export_tree(mini.anchor_tree("clean", 1), tree)
    grader = Grader(mini, "local", cache_dir=tmp_path / "cache")
    try:
        first = grader.grade(tree, "sha-1", 1)
        second = grader.grade(tree, "sha-1", 1)
        assert not first.cached and second.cached and first.results == second.results
        assert len(list((tmp_path / "cache").iterdir())) == 1
        # Tampering with the staged tests (what an escaped agent could reach) stops grading.
        staged = grader._staged_tests() / "test_checkpoint_1.py"
        staged.write_text(staged.read_text() + "\n# tampered\n")
        with pytest.raises(GradeError, match="manifest"):
            grader.grade(tree, "sha-2", 1)
    finally:
        grader.cleanup()


def test_collection_error_is_a_harness_error(mini_copy, tmp_path):
    (mini_copy / "tests" / "test_checkpoint_2.py").write_text("import nonexistent_module_xyz\n")
    ladder = load_ladder(mini_copy)
    tree = tmp_path / "t"
    ladder.export_tree(ladder.anchor_tree("clean", 2), tree)
    grader = Grader(ladder, "local")
    try:
        with pytest.raises(GradeError, match="pytest exited"):
            grader.grade(tree, None, 2)
    finally:
        grader.cleanup()


def test_include_prior_tests_false_grades_only_current(mini_copy, tmp_path):
    config = mini_copy / "config.yaml"
    config.write_text(config.read_text().replace("order: 2, state: Core Tests}",
                                                 "order: 2, state: Core Tests, include_prior_tests: false}"))
    ladder = load_ladder(mini_copy)
    tree = tmp_path / "t"
    ladder.export_tree(ladder.anchor_tree("clean", 2), tree)
    grader = Grader(ladder, "local")
    try:
        run = grader.grade(tree, None, 2)
    finally:
        grader.cleanup()
    assert set(run.by_checkpoint()) == {"2"}
