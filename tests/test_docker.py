"""The Docker grader. Skips cleanly when Docker or the grader image is unavailable."""

import pytest

from cdbench.grade import DEFAULT_IMAGE, GradeError, Grader, docker_available, image_present

ok, why = docker_available()
pytestmark = [
    pytest.mark.skipif(not ok, reason=f"Docker unavailable: {why}"),
    pytest.mark.skipif(ok and not image_present(), reason=f"{DEFAULT_IMAGE} not built (`cdb grader build`)"),
]


def test_docker_and_local_agree(mini, tmp_path):
    docker, local = Grader(mini, "docker"), Grader(mini, "local")
    try:
        docker.preflight()
        for anchor, k, grade_at in (("clean", 3, 3), ("awful", 2, 2), ("clean", 1, 2)):
            tree = tmp_path / f"{anchor}{k}"
            mini.export_tree(mini.anchor_tree(anchor, k), tree)
            d, lo = docker.grade(tree, None, grade_at), local.grade(tree, None, grade_at)
            assert d.results == lo.results and d.sandbox == "docker"
            assert "--network none" in d.log and "--read-only" in d.log
    finally:
        docker.cleanup()
        local.cleanup()


def test_docker_isolation(mini, tmp_path):
    """A candidate that tries the network, writes to its own dir and hangs: all contained, all fail."""
    tree = tmp_path / "evil"
    tree.mkdir()
    (tree / "tally.py").write_text(
        "import socket, sys, time\n"
        "try:\n    open(__file__ + '.x', 'w')\n    print('wrote')\nexcept OSError:\n    pass\n"
        "try:\n    socket.create_connection(('1.1.1.1', 53), timeout=2)\n    print('net')\nexcept OSError:\n    pass\n"
        "if sys.argv[1:2] == ['frobnicate']:\n    time.sleep(60)\n"
        "print('lines=2 words=3 chars=16')\n")
    grader = Grader(mini, "docker")
    try:
        run = grader.grade(tree, None, 1)
    finally:
        grader.cleanup()
    assert run.results["tests/test_checkpoint_1.py::test_count_basic"] is True    # no 'wrote', no 'net'
    assert run.results["tests/test_checkpoint_1.py::test_unknown_command"] is False  # hung, then timed out
    assert not (tree / "tally.py.x").exists()


def test_missing_image_is_a_clear_error(mini):
    grader = Grader(mini, "docker", image="cdbench-grader:does-not-exist")
    with pytest.raises(GradeError, match="cdb grader build"):
        grader.preflight()
