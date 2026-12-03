import os

from cdbench.snapshot import SnapshotStore, change_block
from cdbench.util import glob_match


def make_tree(root, files):
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def test_roundtrip_modes_links_and_ignores(tmp_path):
    store = SnapshotStore(tmp_path / "s.git")
    src = make_tree(tmp_path / "src", {"a.py": "x = 1\n", "pkg/b.py": "y = 2\n", ".gitignore": "*.py\n",
                                       "__pycache__/a.cpython-313.pyc": "junk", "pkg/c.pyc": "junk",
                                       ".pytest_cache/v": "junk", ".git/HEAD": "ref"})
    os.chmod(src / "a.py", 0o755)
    (src / "link").symlink_to("a.py")
    stored = store.store_tree(src)
    assert store.list_files(stored.sha) == [".gitignore", "a.py", "link", "pkg/b.py"]   # .gitignore not honoured
    out = tmp_path / "out"
    store.materialise(stored.sha, out)
    assert (out / "a.py").read_text() == "x = 1\n"
    assert os.access(out / "a.py", os.X_OK) and not os.access(out / "pkg" / "b.py", os.X_OK)
    assert (out / "link").is_symlink() and os.readlink(out / "link") == "a.py"


def test_snapshot_sha_is_deterministic(tmp_path):
    files = {"m.py": "print(1)\n", "d/n.py": "pass\n"}
    a = SnapshotStore(tmp_path / "a.git").store_tree(make_tree(tmp_path / "t1", files)).sha
    b = SnapshotStore(tmp_path / "b.git").store_tree(make_tree(tmp_path / "t2", files)).sha
    assert a == b


def test_empty_tree_and_materialise_none(tmp_path):
    store = SnapshotStore(tmp_path / "s.git")
    (tmp_path / "empty").mkdir()
    sha = store.store_tree(tmp_path / "empty").sha
    assert store.list_files(sha) == []
    store.materialise(None, tmp_path / "nothing")
    assert list((tmp_path / "nothing").iterdir()) == []


def test_change_block_separates_docs(tmp_path):
    store = SnapshotStore(tmp_path / "s.git")
    before = make_tree(tmp_path / "before", {
        "app.py": "a\nb\nc\nd\n", "old.py": "x\ny\n", "AGENTS.md": "one\n", "data.json": "{}\n"})
    after = make_tree(tmp_path / "after", {
        "app.py": "a\nB\nc\nd\ne\n", "new.py": "n1\nn2\nn3\n", "AGENTS.md": "one\ntwo\nthree\n",
        "data.json": "{\"k\": 1}\n", "files/asset.py": "z\n"})
    sa, sb = store.store_tree(before).sha, store.store_tree(after).sha
    diff = store.diff(sa, sb)
    block = change_block(diff, loc_before=6, doc_globs=["AGENTS.md"], exclude_globs=["files/**"])
    assert block["files_touched"] == 3          # app.py, new.py, old.py (deleted); not docs/json/assets
    assert block["files_added"] == 1 and block["files_deleted"] == 1
    assert block["lines_added"] == 2 + 3        # app.py: B and e; new.py: 3
    assert block["lines_deleted"] == 1 + 2      # app.py: b; old.py: 2
    assert block["lines_added_new_files"] == 3
    assert block["legacy_touch"] == round(3 / 6, 4)
    assert block["locality"] == round(3 / 5, 4)
    assert block["doc_lines_added"] == 2 and block["doc_lines_deleted"] == 0
    assert "AGENTS.md" in diff.patch


def test_change_block_no_change(tmp_path):
    store = SnapshotStore(tmp_path / "s.git")
    sha = store.store_tree(make_tree(tmp_path / "t", {"a.py": "1\n"})).sha
    block = change_block(store.diff(sha, sha), loc_before=1, doc_globs=[])
    assert block["lines_added"] == 0 and block["locality"] is None and block["legacy_touch"] == 0.0


def test_glob_match():
    assert glob_match("AGENTS.md", "AGENTS.md")
    assert not glob_match("pkg/AGENTS.md", "AGENTS.md")
    assert glob_match("pkg/AGENTS.md", "**/AGENTS.md") and glob_match("AGENTS.md", "**/AGENTS.md")
    assert glob_match("docs/adr/1.md", "docs/**") and not glob_match("docs/adr/1.md", "docs/*.md")
