import ast
import io
import tokenize

import pytest

from cdbench.grade import Grader
from cdbench.tools import repomap, strip


@pytest.mark.parametrize("anchor", ["clean", "awful"])
def test_stripped_anchors_still_pass_their_tests(mini, tmp_path, anchor):
    grader = Grader(mini, "local")
    try:
        for k in (1, 2, 3):
            src = tmp_path / f"{anchor}{k}"
            mini.export_tree(mini.anchor_tree(anchor, k), src)
            report = strip.strip_tree(src)
            assert not report.skipped
            for path in src.rglob("*.py"):
                text = path.read_text()
                comments = [t for t in tokenize.generate_tokens(io.StringIO(text).readline)
                            if t.type == tokenize.COMMENT]
                assert not comments, path
                assert ast.get_docstring(ast.parse(text)) is None, path
            run = grader.grade(src, None, k)
            assert run.results and all(run.results.values()), [t for t, ok in run.results.items() if not ok]
    finally:
        grader.cleanup()


def test_strip_edge_cases():
    source = '''#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Module doc."""
import argparse  # trailing comment


def only_doc():
    """Nothing else here."""


class K:
    """Doc."""
    x = "# not a comment"   # but this is
    y = """keep
    # this line is inside a string
    """


def f(): """inline doc"""
'''
    out = strip.strip_source(source)
    assert out.startswith("#!/usr/bin/env python3\n# -*- coding: utf-8 -*-\n")
    assert "Module doc" not in out and "trailing comment" not in out and "but this is" not in out
    assert '"# not a comment"' in out and "# this line is inside a string" in out
    assert "def only_doc():\n    pass\n" in out
    assert "def f(): pass" in out
    assert strip.same_behaviour(source, out, docstrings_removed=True)


def test_strip_keeps_docstrings_when_doc_is_used(tmp_path):
    (tmp_path / "cli.py").write_text('"""Usage: tool [--x]."""\nimport argparse\n# c\n'
                                     'p = argparse.ArgumentParser(description=__doc__)\n')
    report = strip.strip_tree(tmp_path)
    assert report.kept_docstrings == ["cli.py"]
    text = (tmp_path / "cli.py").read_text()
    assert "Usage: tool" in text and "# c" not in text


def test_strip_leaves_unparsable_files(tmp_path):
    (tmp_path / "bad.py").write_text("def (:\n  # comment\n")
    report = strip.strip_tree(tmp_path)
    assert report.skipped == ["bad.py"]
    assert "# comment" in (tmp_path / "bad.py").read_text()


def test_strip_cli_out_dir(mini, tmp_path):
    src = tmp_path / "src"
    mini.export_tree(mini.anchor_tree("clean", 3), src)
    assert strip.main([str(src), "--out", str(tmp_path / "out")]) == 0
    assert (tmp_path / "out" / "tallylib" / "cli.py").exists()
    assert '"""' in (src / "tallylib" / "cli.py").read_text()      # source untouched


def test_repomap_lists_symbols(mini, tmp_path):
    src = tmp_path / "src"
    mini.export_tree(mini.anchor_tree("clean", 3), src)
    modules = repomap.build_map(src)
    paths = [m.path for m in modules]
    assert paths == ["tally.py", "tallylib/__init__.py", "tallylib/cli.py", "tallylib/counting.py",
                     "tallylib/output.py"]
    cli = next(m for m in modules if m.path == "tallylib/cli.py")
    assert sorted(cli.local_imports) == ["tallylib/counting.py", "tallylib/output.py"]
    text = repomap.render_markdown(modules, max_tokens=4000)
    assert "def top_words(text: str, n: int) -> list[tuple[str, int]]" in text
    assert "class Counts" in text and "def as_dict(self) -> dict" in text
    assert "# The n most frequent lower-cased words" in text


def test_repomap_sheds_detail_under_budget(mini, tmp_path):
    src = tmp_path / "src"
    mini.export_tree(mini.anchor_tree("clean", 3), src)
    modules = repomap.build_map(src)
    full = repomap.render_markdown(modules, 4000)
    small = repomap.render_markdown(modules, 120)
    tiny = repomap.render_markdown(modules, 40)
    assert len(small) < len(full) and "# The n most" not in small
    assert len(tiny) // 4 <= 40 + 1 and "more files not shown" in tiny


def test_repomap_cli_writes_json(mini, tmp_path):
    src = tmp_path / "src"
    mini.export_tree(mini.anchor_tree("clean", 2), src)
    assert repomap.main([str(src), "--json", "--out", str(src / "MODULE_MAP.json")]) == 0
    from cdbench.schemes import check_module_map
    assert check_module_map((src / "MODULE_MAP.json").read_text()) == []
