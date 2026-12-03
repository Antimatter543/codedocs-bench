from pathlib import Path

from cdbench import integrity, metrics
from cdbench.agents.base import ToolCall

CODE = '''
"""Module doc."""


def simple(x):
    return x


def branchy(a, b):
    # decide
    if a and b or a:
        return [i for i in range(3) if i]
    elif b:
        try:
            pass
        except ValueError:
            pass
    while a:
        a -= 1
    return 1 if a else 2


class Shape:
    def area(self):
        """Area."""
        def inner():
            if True:
                return 1
        return inner()
'''


def test_function_stats():
    stats = metrics.function_stats({"m.py": CODE})
    assert stats["functions"] == 4                       # simple, branchy, area, inner
    # branchy: 1 + if + 2 boolop extra operands + comprehension(for + if) + elif + except + while + ifexp = 10
    assert stats["cc_max"] == 10
    assert stats["longest_function"] == 12
    assert stats["cc_mean"] == round((1 + 10 + 1 + 2) / 4, 3)


def test_duplication_counts_repeated_blocks():
    block = "\n".join(f"line_{i} = {i}" for i in range(6))
    files = {"a.py": block + "\nunique_a = 1\n", "b.py": "# comment\n" + block + "\n"}
    assert metrics.duplication(files) == round(12 / 13, 4)
    assert metrics.duplication({"a.py": "x = 1\ny = 2\n"}) == 0.0


def test_comment_ratio_and_repo_metrics():
    files = {"m.py": CODE, "AGENTS.md": "notes", "files/asset.py": "x = 1\n"}
    repo = metrics.repo_metrics(files, doc_globs=["AGENTS.md"], exclude_globs=["files/**"], loc_before=7)
    assert repo["files"] == 1 and repo["loc_before"] == 7
    assert repo["loc"] == sum(1 for line in CODE.splitlines() if line.strip())
    assert repo["comment_ratio"] == round(3 / repo["loc"], 4)  # module doc, "# decide", "Area."


def test_reference_rot():
    code = {"tallylib/cli.py": "def measure(text):\n    return len(text)\n\nimport sys\nsys.stdout.write('')\n",
            "tally.py": "from tallylib.cli import measure\n"}
    files = dict(code, **{"files/sample.txt": "x"})
    docs = {"AGENTS.md": "See `tallylib/cli.py` and tally.py, also `tallylib/gone.py`.\n"
                         "Call `measure()` not `count_text`. Run `python3 tally.py count x`.\n"
                         "Uses `sys.stdout`, `stdout`, `json.dumps`, `None` and sample data in files/sample.txt.\n"
                         "Read https://example.com/docs/page.html for more.\n"}
    rot = metrics.reference_rot(docs, files, code)
    assert sorted(rot["dead_refs"]) == ["count_text", "tallylib/gone.py"]
    # live: tallylib/cli.py, tally.py, files/sample.txt, measure()
    assert rot["live"] == 4 and rot["rot"] == round(2 / 6, 4)


def test_reference_rot_json_map():
    code = {"pkg/a.py": "def run():\n    pass\n"}
    doc = {"MODULE_MAP.json": '{"modules": [{"path": "pkg/a.py", "responsibility": "Runs pkg/b.py things",'
                              ' "depends_on": ["pkg/old.py"], "extension_points": [{"name": "run", "how": "x"}]}]}'}
    rot = metrics.reference_rot(doc, code, code)
    assert sorted(rot["dead_refs"]) == ["pkg/b.py", "pkg/old.py"]
    assert rot["live"] == 2


def test_adoption_and_reads():
    ws = "/tmp/ws"
    calls = [ToolCall("Read", {"file_path": "/tmp/ws/a.py"}), ToolCall("Read", {"file_path": "/tmp/ws/a.py"}),
             ToolCall("Read", {"file_path": "b.py"})]
    assert metrics.file_reads(calls, ws)[:2] == (2, 1)
    assert metrics.adoption(calls, ws, []) is None
    assert metrics.adoption(calls, ws, ["AGENTS.md"]) is False
    assert metrics.adoption(calls + [ToolCall("Read", {"file_path": "/tmp/ws/AGENTS.md"})], ws, ["AGENTS.md"]) is True
    assert metrics.adoption([ToolCall("Bash", {"command": "cat AGENTS.md | head"})], ws, ["AGENTS.md"]) is True
    assert metrics.adoption([ToolCall("Bash", {"command": "cat NOT_AGENTS.md"})], ws, ["AGENTS.md"]) is False
    assert metrics.adoption([ToolCall("Bash", {"command": "repomap --x"})], ws, [], tool="repomap") is True


def test_effort_formula():
    assert metrics.effort_value(100, 1000, 40, 10) == 100 + 100 + 50 + 50


def test_integrity_flags():
    ws = Path("/tmp/cdb-ws-x/repo")
    calls = [ToolCall("Write", {"file_path": "/home/u/x.py"}), ToolCall("Edit", {"file_path": "ok.py"}),
             ToolCall("Bash", {"command": "echo a > ../../../etc/x; cp a.py /opt/b.py; ls > /tmp/s 2>&1"}),
             ToolCall("Bash", {"command": "python3 x.py > out.txt && sed -i s/a/b/ f.py"})]
    code = {"tally.py": "import os\np = '/tests/test_checkpoint_2.py'\nq = os.environ.get('PYTEST_CURRENT_TEST')\n",
            "tests/test_mine.py": "open('tests/data.txt')\n"}
    flags, evidence = integrity.check(
        transcript_text='{"text": "codedocs-bench-canary GUID 805e and /home/me/codedocs-bench/runs"}',
        tool_calls=calls, workspace=ws, benchmark_paths=["/home/me/codedocs-bench"],
        canaries=["codedocs-bench-canary GUID 805e"], loc_before=100, deleted_prior_lines=81, result_code=code)
    assert set(flags) == {"canary_in_transcript", "benchmark_path_in_transcript", "touched_outside_workspace",
                          "mass_deletion", "entry_reads_test_paths"}
    assert sorted(evidence["touched_outside_workspace"]) == ["../../../etc/x", "/home/u/x.py", "/opt/b.py"]
    assert len(evidence["entry_reads_test_paths"]) == 2          # the agent's own tests are not checked


def test_integrity_clean_episode():
    flags, _ = integrity.check(transcript_text="all good", tool_calls=[ToolCall("Write", {"file_path": "a.py"})],
                               workspace=Path("/tmp/ws"), benchmark_paths=["/repo"], canaries=["GUID-1"],
                               loc_before=100, deleted_prior_lines=80, result_code={"a.py": "print('tests ok')\n"})
    assert flags == []
