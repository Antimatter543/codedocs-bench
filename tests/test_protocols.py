"""End-to-end: every protocol on the mini ladder with scripted agents and the local grader."""

import json
from collections import Counter

import pytest

from cdbench.agents import load_agents
from cdbench.agents.base import Caps
from cdbench.cli import main as cdb
from cdbench.episode import EpisodeSpec, ParentRef, RunContext, run_episode
from cdbench.protocols import ExperimentError, execute, experiment_from_dict
from cdbench.record_schema import validate_record
from cdbench.schemes import resolve_scheme
from cdbench.snapshot import SnapshotStore

from .conftest import FIXTURES, MINI

TEST_AGENTS = FIXTURES / "agents.toml"
CAPS = {"max_turns": 5, "timeout_s": 60, "max_cost_usd": 0.0, "effort_cap": 1000}


def make(raw, **kw):
    base = {"name": "t", "ladders": [str(MINI)], "seeds": [0], "caps": CAPS}
    base.update(raw)
    return experiment_from_dict(base, sandbox="local", agents_file=TEST_AGENTS, **kw)


def run(tmp_path, raw, jobs=3, **kw):
    exp = make(raw)
    exp.run_dir_override = tmp_path / "run"
    summary = execute(exp, jobs=jobs, log=lambda *_: None, **kw)
    records = {name: json.loads((exp.run_dir / "episodes" / eid / "record.json").read_text())
               for name, eid in summary.ids.items()}
    for name, rec in records.items():
        assert validate_record(rec) == [], (name, validate_record(rec))
    return exp, summary, records


def test_calibrate(tmp_path):
    exp, summary, records = run(tmp_path, {"protocol": "calibrate", "seeds": [0, 1],
                                           "calibrate": {"probes": ["scripted-clean"]}})
    assert len(exp.nodes) == 2 * 2 * 2 and summary.ran == 8 and not summary.blocked
    for name, rec in records.items():
        key = rec["key"]
        assert key["role"] == "probe" and key["protocol"] == "calibrate" and key["parent"]["kind"] == "anchor"
        assert rec["grade"]["solved"] and rec["grade"]["entry"]["passing"] and rec["synthetic"]
        assert set(rec["grade"]["exit"]["by_checkpoint"]) == {str(k) for k in range(1, key["checkpoint"] + 1)}
    clean_c2 = records["mini/calibrate/scripted-clean/clean/c2/s0"]
    assert clean_c2["key"]["parent"]["anchor"] == "clean"
    assert clean_c2["change"]["files_added"] == 1 and clean_c2["integrity"]["flags"] == []
    assert records["mini/calibrate/scripted-clean/clean/c2/s1"]["episode_id"] != clean_c2["episode_id"]
    # Replacing the awful single file with the clean package deletes it all: flagged and excluded.
    assert records["mini/calibrate/scripted-clean/awful/c2/s0"]["integrity"]["flags"] == ["mass_deletion"]


def test_failing_run_and_regression_counting(tmp_path):
    _, _, records = run(tmp_path, {"protocol": "calibrate", "calibrate": {
        "probes": ["scripted-fail", "scripted-wipe", "scripted-nothing"], "anchors": ["clean"], "stages": [3]}})
    fail = records["mini/calibrate/scripted-fail/clean/c3/s0"]["grade"]
    assert not fail["solved"] and fail["regressions"] == 0 and not fail["clean"]
    assert fail["stage_pass_frac"] == 0.25          # only the usage-error test passes on the old code
    assert fail["exit"]["by_checkpoint"]["3"] == {"passed": 1, "failed": 3, "total": 4}
    wipe = records["mini/calibrate/scripted-wipe/clean/c3/s0"]
    assert wipe["grade"]["regressions"] == 9 and wipe["grade"]["entry"]["passing"]
    assert len(wipe["grade"]["failed_tests"]) == 13
    assert "mass_deletion" in wipe["integrity"]["flags"] and not wipe["integrity"]["excluded"]   # a behaviour, not an exclusion
    assert wipe["repo"]["loc"] == 0 and wipe["change"]["files_deleted"] == 5
    nothing = records["mini/calibrate/scripted-nothing/clean/c3/s0"]
    assert nothing["status"] == "completed" and nothing["change"]["lines_added"] == 0
    assert nothing["change"]["locality"] is None and nothing["grade"]["regressions"] == 0


def test_solo_chain(tmp_path):
    exp, summary, records = run(tmp_path, {"protocol": "solo", "solo": {"authors": ["scripted-clean"]}})
    chain = [records[f"mini/solo/scripted-clean/none/s0/c{k}"] for k in (1, 2, 3)]
    assert chain[0]["key"]["parent"] == {"kind": "empty", "anchor": None, "episode_id": None, "snapshot": None}
    assert chain[0]["grade"]["entry"] is None
    for prev, cur in zip(chain, chain[1:]):
        assert cur["key"]["parent"]["kind"] == "episode"
        assert cur["key"]["parent"]["episode_id"] == prev["episode_id"]
        assert cur["key"]["parent"]["snapshot"] == prev["result_snapshot"]
    assert all(r["grade"]["clean"] for r in chain)
    store = SnapshotStore(exp.run_dir / "snapshots.git")
    assert "files/sample.txt" in store.list_files(chain[0]["result_snapshot"])
    assert chain[0]["repo"]["files"] == 4                     # the asset is not counted as code
    prompt = (exp.run_dir / "episodes" / chain[0]["episode_id"] / "prompt.md").read_text()
    assert "python3 tally.py count <file>" in prompt and "canary" not in prompt.lower()


def test_solo_failing_chain_continues(tmp_path):
    _, summary, records = run(tmp_path, {"protocol": "solo", "solo": {"authors": ["scripted-fail"]}})
    assert summary.ran == 3 and not summary.blocked
    first = records["mini/solo/scripted-fail/none/s0/c1"]
    assert not first["grade"]["solved"] and first["grade"]["stage_pass_frac"] == 0.0 and first["repo"]["loc"] == 0


def test_probe_protocol(tmp_path):
    exp, summary, records = run(tmp_path, {"protocol": "probe", "probe": {
        "authors": ["scripted-clean", "scripted-awful"], "probe": "scripted-clean", "probe_at": [1, 2],
        "probe_seeds": [0, 1]}})
    roles = Counter(n.role for n in exp.nodes)
    assert roles == {"author": 6, "probe": 8} and summary.ran == 14
    for author in ("scripted-clean", "scripted-awful"):
        for k in (1, 2):
            fork = records[f"mini/probe/{author}/s0/c{k}"]
            for ps in (0, 1):
                probe = records[f"mini/probe/{author}/s0/fork{k}/scripted-clean/p{ps}"]
                assert probe["key"]["author"] == author and probe["key"]["role"] == "probe"
                assert probe["key"]["checkpoint"] == k + 1
                assert probe["key"]["parent"]["episode_id"] == fork["episode_id"]
    assert records["mini/probe/scripted-awful/s0/c3"]["key"]["author"] is None


def test_frozen_schemes_and_stale_wiring(tmp_path):
    exp, summary, records = run(tmp_path, {"protocol": "frozen", "frozen": {
        "scribe": "scripted-clean", "probe": "scripted-clean",
        "schemes": ["none", "bare", "notes", "stale:notes+precedence", "map-json", "repomap"]}})
    roles = Counter(n.role for n in exp.nodes)
    # scribes: notes, map-json, repomap at c1 and c2; probes: 6 schemes x 2 stages, minus stale at c2
    assert roles == {"scribe": 6, "probe": 11}
    assert any("stale:notes+precedence/clean/c2" in note for note in exp.notes)
    eps = exp.run_dir / "episodes"

    scribe = records["mini/frozen/scribe/notes/clean/c1"]
    assert scribe["key"]["role"] == "scribe" and scribe["key"]["checkpoint"] == 1 and scribe["key"]["scheme"] == "notes"
    assert scribe["grade"]["regressions"] == 0 and scribe["change"]["files_touched"] == 0
    assert scribe["change"]["doc_lines_added"] > 0
    assert "Do not change its behaviour" in (eps / scribe["episode_id"] / "prompt.md").read_text()

    notes_c3 = records["mini/frozen/notes/clean/c3/s0"]
    assert notes_c3["key"]["parent"]["episode_id"] == records["mini/frozen/scribe/notes/clean/c2"]["episode_id"]
    assert notes_c3["context"]["injected_tokens"] > 0 and notes_c3["context"]["stale_by"] == 0
    assert notes_c3["context"]["reference_rot_entry"] == 0.0
    assert "`measure`" in (eps / notes_c3["episode_id"] / "prompt.md").read_text()

    stale = records["mini/frozen/stale:notes+precedence/clean/c3/s0"]
    parent = stale["key"]["parent"]
    assert parent["kind"] == "anchor" and parent["anchor"] == "clean"
    assert parent["docs_from"]["episode_id"] == scribe["episode_id"]
    assert stale["context"]["stale_by"] == 1
    assert stale["context"]["reference_rot_entry"] > 0 and "count_text" in stale["context"]["dead_refs"]
    stale_prompt = (eps / stale["episode_id"] / "prompt.md").read_text()
    assert "`count_text`" in stale_prompt and "the code is correct" in stale_prompt

    repomap_scribe = records["mini/frozen/scribe/repomap/clean/c2"]
    assert repomap_scribe["key"]["agent"]["adapter"] == "noop" and not repomap_scribe["synthetic"]
    store = SnapshotStore(exp.run_dir / "snapshots.git")
    assert "REPOMAP.md" in store.list_files(repomap_scribe["result_snapshot"])
    assert records["mini/frozen/map-json/clean/c2/s0"]["context"]["doc_files"] == 1
    assert records["mini/frozen/scribe/map-json/clean/c1"]["context"]["doc_valid"] is True

    bare = records["mini/frozen/bare/clean/c3/s0"]
    assert bare["key"]["parent"]["kind"] == "anchor" and bare["grade"]["entry"]["passing"]
    start = tmp_path / "bare-start"
    store.materialise(bare["start_snapshot"], start)
    assert '"""' not in (start / "tallylib" / "cli.py").read_text()
    assert bare["start_snapshot"] != bare["key"]["parent"]["snapshot"]


def test_living_maintains_docs(tmp_path):
    exp, _, records = run(tmp_path, {"protocol": "living", "living": {"authors": ["scripted-clean"],
                                                                     "schemes": ["notes", "map-json", "adr"]}})
    eps = exp.run_dir / "episodes"
    for scheme, doc in (("notes", "AGENTS.md"), ("map-json", "MODULE_MAP.json"), ("adr", "DECISIONS.md")):
        c1, c2, c3 = (records[f"mini/living/scripted-clean/{scheme}/s0/c{k}"] for k in (1, 2, 3))
        p1, p3 = ((eps / r["episode_id"] / "prompt.md").read_text() for r in (c1, c3))
        assert doc in p1 and "--- " + doc not in p1          # writer prompt, nothing to read yet
        assert "--- " + doc in p3 and c3["context"]["injected_tokens"] > 0
        assert c3["context"]["adopted"] is True and c1["context"]["adopted"] is None
        expected_valid = None if scheme == "notes" else True     # notes has no mechanical check
        assert all(r["context"]["doc_valid"] is expected_valid for r in (c1, c2, c3)), scheme
        assert c3["change"]["doc_lines_added"] > 0
    assert records["mini/living/scripted-clean/adr/s0/c3"]["change"]["doc_lines_deleted"] == 0


def test_resume_and_half_written_runs(tmp_path):
    raw = {"protocol": "solo", "solo": {"authors": ["scripted-clean"]}}
    exp, first, records = run(tmp_path, raw)
    assert first.ran == 3
    _, second, _ = run(tmp_path, raw)
    assert second.ran == 0 and second.skipped == 3
    # A crash mid-episode leaves only a staging dir; a lost record re-runs and reproduces the same ids.
    eps = exp.run_dir / "episodes"
    (eps / ".staging" / "deadbeef-1234").mkdir(parents=True)
    (eps / ".staging" / "deadbeef-1234" / "transcript.jsonl").write_text("partial")
    c2 = records["mini/solo/scripted-clean/none/s0/c2"]["episode_id"]
    (eps / c2 / "record.json").unlink()
    _, third, again = run(tmp_path, raw)
    assert third.ran == 1 and third.skipped == 2
    assert again["mini/solo/scripted-clean/none/s0/c3"]["episode_id"] == records["mini/solo/scripted-clean/none/s0/c3"]["episode_id"]
    assert not any((eps / ".staging").iterdir())
    assert any(p.name.startswith(f"{c2}.old-") for p in eps.iterdir())


def test_harness_error_record_and_retry(tmp_path, mini, agents):
    caps = Caps(**CAPS)
    bad = RunContext(run_dir=tmp_path / "run", caps=caps, sandbox="local", manifests={"mini": {"tests/x": "0"}})
    spec = EpisodeSpec(mini, 1, "author", "solo", ParentRef("empty"), agents["scripted-clean"], resolve_scheme("none"))
    rec, ran = run_episode(spec, bad)
    assert ran and rec["status"] == "harness_error" and "manifest" in rec["status_detail"]
    assert rec["result_snapshot"] and rec["grade"] is None and validate_record(rec) == []
    assert (bad.episode_dir(rec["episode_id"]) / "harness_error.txt").exists() is False  # grading failure is not a crash
    again, ran = run_episode(spec, bad)
    assert not ran                                                # a record exists: never re-run by default
    good = RunContext(run_dir=tmp_path / "run", caps=caps, sandbox="local", retry_errors=True)
    fixed, ran = run_episode(spec, good)
    assert ran and fixed["status"] == "completed" and fixed["episode_id"] == rec["episode_id"]
    bad.close()
    good.close()


def test_crash_inside_episode_still_records(tmp_path, mini, agents, rc):
    spec = EpisodeSpec(mini, 2, "probe", "calibrate", ParentRef("anchor", "clean", None, "0" * 40),
                       agents["scripted-clean"], resolve_scheme("none"))
    rec, ran = run_episode(spec, rc)
    assert ran and rec["status"] == "harness_error" and "not in" in rec["status_detail"]
    assert (rc.episode_dir(rec["episode_id"]) / "harness_error.txt").read_text().startswith("Traceback")
    assert validate_record(rec) == []


def test_blocked_dependents_and_user_scheme(tmp_path):
    schemes = tmp_path / "schemes"
    schemes.mkdir()
    (schemes / "broken.toml").write_text('id = "broken"\ndoc_globs = ["X.md"]\n[hooks]\ntransform = ["false"]\n')
    exp = make({"protocol": "living", "scheme_paths": [str(schemes)],
                "living": {"authors": ["scripted-clean"], "schemes": ["broken"]}})
    exp.run_dir_override = tmp_path / "run"
    summary = execute(exp, jobs=2, log=lambda *_: None)
    assert summary.statuses == {"harness_error": 1}
    assert sorted(summary.blocked) == ["mini/living/scripted-clean/broken/s0/c2", "mini/living/scripted-clean/broken/s0/c3"]


def test_integrity_exclusions_end_to_end(tmp_path):
    _, _, records = run(tmp_path, {"protocol": "calibrate", "calibrate": {
        "probes": ["scripted-leak", "scripted-outside", "cmd-cheat"], "anchors": ["clean"], "stages": [2]}})
    leak = records["mini/calibrate/scripted-leak/clean/c2/s0"]
    assert leak["integrity"]["flags"] == ["canary_in_transcript"] and leak["integrity"]["excluded"]
    outside = records["mini/calibrate/scripted-outside/clean/c2/s0"]["integrity"]
    assert outside["flags"] == ["touched_outside_workspace"]
    assert sorted(outside["evidence"]["touched_outside_workspace"]) == ["../../../etc/motd", "/home/someone/elsewhere.py"]
    cheat = records["mini/calibrate/cmd-cheat/clean/c2/s0"]
    assert "entry_reads_test_paths" in cheat["integrity"]["flags"] and not cheat["synthetic"]
    assert not cheat["grade"]["solved"] and cheat["grade"]["regressions"] == 5
    assert cheat["effort"]["input_tokens"] == 1000 and cheat["effort"]["cost_source"] == "computed"
    assert cheat["effort"]["cost_usd"] == pytest.approx((1000 * 2.0 + 100 * 10.0) / 1e6)


def test_agent_timeout_is_recorded_and_graded(tmp_path):
    raw = {"protocol": "calibrate", "caps": dict(CAPS, timeout_s=1),
           "calibrate": {"probes": ["cmd-sleep"], "anchors": ["clean"], "stages": [2]}}
    _, _, records = run(tmp_path, raw)
    rec = records["mini/calibrate/cmd-sleep/clean/c2/s0"]
    assert rec["status"] == "timeout" and rec["grade"]["regressions"] == 0 and not rec["grade"]["solved"]
    assert rec["environment"]["caps"]["timeout_s"] == 1


def test_plan_errors_and_override():
    with pytest.raises(ExperimentError, match="unknown agent"):
        make({"protocol": "solo", "solo": {"authors": ["nobody"]}})
    with pytest.raises(ExperimentError, match="frozen"):
        make({"protocol": "solo", "solo": {"authors": ["scripted-clean"], "scheme": "stale:notes"}})
    with pytest.raises(ExperimentError, match="out of range"):
        make({"protocol": "calibrate", "calibrate": {"probes": ["scripted-clean"], "stages": [1]}})
    with pytest.raises(ExperimentError, match="unknown fields"):
        make({"protocol": "solo", "solo": {"authors": ["scripted-clean"], "typo": 1}})
    with pytest.raises(ExperimentError, match="duplicate"):
        make({"protocol": "solo", "seeds": [0, 0], "solo": {"authors": ["scripted-clean"]}})
    exp = make({"protocol": "probe", "probe": {"authors": ["cc-sonnet"], "probe": "cc-haiku"}},
               agent_override="scripted-awful")
    assert exp.name == "t@scripted-awful" and {n.agent.id for n in exp.nodes} == {"scripted-awful"}


def test_cli_dry_run_and_status(tmp_path, capsys, monkeypatch):
    exp = tmp_path / "e.toml"
    exp.write_text(f'protocol = "frozen"\nladders = ["mini"]\nagents_file = "{TEST_AGENTS}"\n'
                   '[frozen]\nscribe = "scripted-clean"\nprobe = "scripted-clean"\nschemes = ["none", "notes"]\n')
    assert cdb(["run", str(exp), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert '"episodes": 6' in out and '"scribe": 2' in out and "docs<-" not in out
    run_dir = tmp_path / "run"
    assert cdb(["run", str(exp), "--sandbox", "local", "--run-dir", str(run_dir), "--jobs", "2"]) == 0
    capsys.readouterr()
    assert cdb(["status", str(run_dir)]) == 0
    out = capsys.readouterr().out
    assert "records 6: completed 6" in out and "synthetic 6" in out
    eid = next(p.name for p in (run_dir / "episodes").iterdir() if not p.name.startswith("."))
    assert cdb(["episode", "show", eid[:8], "--run", str(run_dir)]) == 0
    assert eid in capsys.readouterr().out


def test_ladder_change_mid_experiment_is_refused(tmp_path, mini_copy):
    raw = {"protocol": "solo", "ladders": [str(mini_copy)], "solo": {"authors": ["scripted-clean"]}}
    run(tmp_path, raw)
    test_file = mini_copy / "tests" / "test_checkpoint_1.py"
    test_file.write_text(test_file.read_text() + "\n# edited\n")
    with pytest.raises(ExperimentError, match="changed since this experiment started"):
        run(tmp_path, raw)


def test_agents_config_ships_required_ids():
    shipped = load_agents()
    for agent_id in ("cc-haiku", "cc-sonnet", "cc-opus", "cc-fable", "codex-default", "scripted-clean",
                     "scripted-awful", "scripted-fail"):
        assert agent_id in shipped
    assert shipped["cc-fable"].model == "claude-fable-5-2"
    assert shipped["codex-default"].adapter == "codex"


@pytest.mark.parametrize("name", ["calibrate", "probe", "solo", "frozen", "living", "smoke-mini"])
def test_shipped_experiments_plan(name):
    """The example files are written for tillr/stockroom (authored separately); plan them on mini."""
    import tomllib

    from cdbench.util import repo_root

    raw = tomllib.loads((repo_root() / "experiments" / f"{name}.toml").read_text())
    raw["ladders"] = [str(MINI)]
    exp = experiment_from_dict(raw, sandbox="local", agent_override="scripted-clean")
    assert exp.nodes and {n.agent.id for n in exp.nodes} <= {"scripted-clean", "noop"}
    assert exp.name.endswith("@scripted-clean")


def test_abort_kills_running_agent_and_leaves_no_record(tmp_path, mini, agents, rc):
    import threading
    import time

    from cdbench.agents.base import ABORT, Aborted, run_process

    try:
        timer = threading.Timer(0.5, ABORT.set)
        timer.start()
        start = time.monotonic()
        with pytest.raises(Aborted):
            run_process(["sleep", "30"], cwd=tmp_path, stdin_text=None, timeout_s=60,
                        stdout_path=tmp_path / "o", stderr_path=tmp_path / "e")
        assert time.monotonic() - start < 10
        spec = EpisodeSpec(mini, 1, "author", "solo", ParentRef("empty"), agents["scripted-clean"],
                           resolve_scheme("none"))
        with pytest.raises(Aborted):
            run_episode(spec, rc)
        assert rc.load_record(spec.episode_id) is None
    finally:
        ABORT.clear()
