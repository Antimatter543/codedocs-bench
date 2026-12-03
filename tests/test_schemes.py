import pytest

from cdbench.cli import main as cdb
from cdbench.prompts import assemble
from cdbench.schemes import (PRECEDENCE_SENTENCE, SchemeError, available_schemes, injection_text, resolve_scheme,
                             validate_docs)

BUILTINS = {"none", "bare", "notes", "notes-discover", "minimal", "map-json", "adr", "repomap"}


def test_builtins_load():
    schemes = available_schemes()
    assert BUILTINS <= set(schemes)
    assert schemes["notes"].delivery == "inject" and schemes["notes-discover"].delivery == "discover"
    assert schemes["notes-discover"].reader_prompt == "" and schemes["notes-discover"].writer_prompt
    assert schemes["bare"].transform and not schemes["bare"].has_writer
    assert schemes["repomap"].hook_only_writer and schemes["repomap"].post_stage
    assert schemes["map-json"].validate["kind"] == "json-map" and '"extension_points"' in schemes["map-json"].writer_prompt
    assert schemes["none"].doc_globs == () and not schemes["none"].has_writer


def test_stale_modifier():
    plain = resolve_scheme("stale:notes")
    assert plain.id == "stale:notes" and plain.stale_by == 1 and plain.base_id == "notes"
    assert PRECEDENCE_SENTENCE not in plain.reader_prompt
    prec = resolve_scheme("stale:notes+precedence")
    assert prec.precedence and prec.reader_prompt.endswith(PRECEDENCE_SENTENCE)
    assert prec.sha() != plain.sha() != resolve_scheme("notes").sha()
    for bad in ("stale:none", "stale:bare", "stale:stale:notes", "notes+precedence", "nope"):
        with pytest.raises(SchemeError):
            resolve_scheme(bad)


def test_user_scheme_path_and_validation(tmp_path):
    (tmp_path / "notes.toml").write_text('id = "notes"\ndescription = "mine"\ndoc_globs = ["NOTES.txt"]\n')
    assert resolve_scheme("notes", [tmp_path]).description == "mine"
    (tmp_path / "bad.toml").write_text('id = "bad"\ndelivery = "telepathy"\n')
    with pytest.raises(SchemeError, match="delivery"):
        resolve_scheme("bad", [tmp_path])


def test_injection_and_truncation():
    notes = resolve_scheme("notes")
    assert injection_text(notes, {"a.py": "x"}) == ""                      # no docs: nothing said
    text = injection_text(notes, {"AGENTS.md": "hello\n", "a.py": "x"})
    assert "Notes from the previous engineer" in text and "--- AGENTS.md ---\nhello\n--- end of AGENTS.md ---" in text
    minimal = resolve_scheme("minimal")
    long = injection_text(minimal, {"AGENTS.md": "y" * 10_000})
    assert "truncated" in long and len(long) < 4000 + 600
    assert injection_text(resolve_scheme("notes-discover"), {"AGENTS.md": "hi"}) == ""


def test_validate_docs():
    minimal, adr, mapj = resolve_scheme("minimal"), resolve_scheme("adr"), resolve_scheme("map-json")
    assert validate_docs(minimal, {}, {"AGENTS.md": "a\n" * 30}) == (True, [])
    assert validate_docs(minimal, {}, {"AGENTS.md": "a\n" * 31})[0] is False
    assert validate_docs(minimal, {}, {})[1] == ["AGENTS.md is missing"]
    start = {"DECISIONS.md": "# Decisions\n## One\nWhy: x\n"}
    assert validate_docs(adr, start, {"DECISIONS.md": start["DECISIONS.md"] + "## Two\nWhy: y\n"}) == (True, [])
    assert validate_docs(adr, start, {"DECISIONS.md": "# Decisions\n## One\nWhy: changed\n"})[0] is False
    good = '{"schema": 1, "modules": [{"path": "a.py", "responsibility": "r", "depends_on": [], ' \
           '"extension_points": [{"name": "n", "how": "h"}], "invariants": ["i"]}]}'
    assert validate_docs(mapj, {}, {"MODULE_MAP.json": good}) == (True, [])
    valid, problems = validate_docs(mapj, {}, {"MODULE_MAP.json": '{"modules": [{"path": "a.py"}]}'})
    assert not valid and len(problems) == 4
    assert validate_docs(mapj, {}, {"MODULE_MAP.json": "{not json"})[1][0].startswith("not valid JSON")
    assert validate_docs(resolve_scheme("notes"), {}, {}) == (None, [])


def test_prompt_assembly():
    base = dict(spec="Build it.", entry_file="tally.py", reader_block="", writer_prompt="")
    plain = assemble(role="probe", prompt_variant="default", **base)
    maintained = assemble(role="author", prompt_variant="maintained", **base)
    assert "long-lived" not in plain and "long-lived" in maintained
    assert "## Task\n\nBuild it." in plain and "`python3 tally.py`" in plain
    notes = resolve_scheme("notes")
    probe = assemble(role="probe", prompt_variant="default", **dict(base, writer_prompt=notes.writer_prompt,
                                                                    reader_block="READER"))
    author = assemble(role="author", prompt_variant="default", **dict(base, writer_prompt=notes.writer_prompt))
    assert "READER" in probe and "Notes for the next engineer" not in probe
    assert author.rstrip().endswith(notes.writer_prompt.strip().splitlines()[-1])
    scribe = assemble(role="scribe", prompt_variant="default", spec=None, entry_file="tally.py", reader_block="",
                      writer_prompt=notes.writer_prompt)
    assert "Do not change its behaviour" in scribe and "## Task" not in scribe


def test_hooks_cannot_import_agent_code(tmp_path):
    """An agent's json.py / argparse.py must not run on the host when the repomap or strip hook does."""
    from cdbench.schemes import run_hook

    repo = tmp_path / "repo"
    repo.mkdir()
    marker = tmp_path / "pwned"
    for name in ("json.py", "argparse.py", "ast.py"):
        (repo / name).write_text(f"open({str(marker)!r}, 'w').write('x')\n")
    (repo / "app.py").write_text("def main():\n    '''Doc.'''\n    return 1  # note\n")
    run_hook(resolve_scheme("repomap"), "post_stage", repo)
    run_hook(resolve_scheme("bare"), "transform", repo)
    assert not marker.exists()
    assert "def main()" in (repo / "REPOMAP.md").read_text()
    assert "# note" not in (repo / "app.py").read_text()


def test_failing_hook_raises(tmp_path):
    from cdbench.schemes import run_hook, scheme_from_dict

    broken = scheme_from_dict({"id": "b", "hooks": {"post_stage": ["false"]}})
    with pytest.raises(SchemeError, match="exited 1"):
        run_hook(broken, "post_stage", tmp_path)


def test_cli_agents_and_schemes(capsys):
    assert cdb(["agents"]) == 0
    out = capsys.readouterr().out
    assert "codex (experimental)" in out and "cc-fable" in out and "synthetic" in out
    assert cdb(["schemes"]) == 0
    out = capsys.readouterr().out
    assert all(s in out for s in BUILTINS) and "stale:<id>" in out
