import json

import pytest

from cdbench.analysis import score
from cdbench.analysis.load import load_runs
from synthetic_records import anchor_parent, make_record, write_records


def rec(seed=0, **kw):
    base = dict(ladder="L", checkpoint=2, role="probe", protocol="calibrate", parent=anchor_parent("clean"),
                agent_id="p", seed=seed, effort=1000.0, clean=True)
    base.update(kw)
    return make_record(**base)


def test_synthetic_and_integrity_excluded_records_are_filtered_and_counted(tmp_path):
    recs = [rec(0, synthetic=False), rec(1, synthetic=True), rec(2, synthetic=False, excluded=True,
                                                                  flags=("canary_in_transcript",))]
    write_records(tmp_path, "e", recs)
    lr = load_runs([tmp_path / "e"])
    assert [r.seed for r in lr.records] == [0]
    assert lr.exclusion_counts() == {"integrity_excluded": 1, "synthetic": 1}
    assert lr.excluded["integrity_excluded"][0]["flags"] == ["canary_in_transcript"]
    lr2 = load_runs([tmp_path / "e"], allow_synthetic=True)
    assert sorted(r.seed for r in lr2.records) == [0, 1] and lr2.synthetic_included == 1


def test_harness_errors_excluded_unless_penalised(tmp_path):
    write_records(tmp_path, "e", [rec(0, synthetic=False, status="harness_error", clean=False)])
    assert load_runs([tmp_path]).exclusion_counts() == {"harness_error": 1}
    lr = load_runs([tmp_path], penalise_harness_errors=True)
    assert len(lr.records) == 1
    pen = score.Penaliser(lr.records)
    assert pen.value(lr.records[0]) == 2 * 2_000_000
    assert any("harness_error" in n for n in lr.notes())


def test_bad_files_are_counted_not_fatal(tmp_path):
    exp = write_records(tmp_path, "e", [rec(0, synthetic=False)])
    for name, content in [("bad1", "{not json"), ("bad2", "[1, 2]"),
                          ("bad3", json.dumps({"schema": 2, "key": {}})),
                          ("bad4", json.dumps({"schema": 1, "key": {"ladder": "L"}}))]:
        d = exp / "episodes" / name
        d.mkdir()
        (d / "record.json").write_text(content)
    lr = load_runs([exp, exp])  # the same experiment given twice
    assert len(lr.records) == 1
    # each pass over the directory meets the four broken files; the good record is a duplicate the second time
    assert lr.exclusion_counts() == {"duplicate_episode": 1, "missing_key_fields": 2, "unreadable": 4,
                                     "unsupported_schema": 2}
    assert lr.files_seen == 10


def test_missing_optional_fields_are_tolerated(tmp_path):
    minimal = {"schema": 1, "episode_id": "abc", "key": {"ladder": "L", "checkpoint": 2, "role": "probe",
                                                         "protocol": "calibrate", "agent": {"id": "p"}, "seed": 3},
               "effort": {"input_tokens": 100, "output_tokens": 10, "cost_usd": 0.0, "cost_source": "none"}}
    d = tmp_path / "e" / "episodes" / "abc"
    d.mkdir(parents=True)
    (d / "record.json").write_text(json.dumps(minimal))
    lr = load_runs([tmp_path / "e"])
    (r,) = lr.records
    assert r.clean is False and r.clean_source == "missing_grade"
    assert r.effort == pytest.approx(150.0) and r.effort_source == "tokens"
    assert r.cost_usd is None  # cost_source none: zero means unknown, not free
    assert r.scheme == "none" and r.loc_before is None and r.parent_kind is None
    notes = " ".join(lr.notes())
    assert "no grade" in notes and "token counts" in notes
    # with no cap on the record, a failure costs 2x the largest clean value at the stage, and here there is none
    pen = score.Penaliser(lr.records)
    assert pen.value(r) is None
    assert any("no usable value" in w for w in pen.warnings())


def test_clean_inferred_from_solved_and_regressions(tmp_path):
    r = rec(0, synthetic=False)
    del r["grade"]["clean"]
    r["grade"]["regressions"] = 1
    write_records(tmp_path, "e", [r])
    (x,) = load_runs([tmp_path]).records
    assert x.clean is False and x.clean_source == "solved+regressions"


def test_empty_and_missing_paths(tmp_path):
    (tmp_path / "empty" / "episodes").mkdir(parents=True)
    lr = load_runs([tmp_path / "empty", tmp_path / "nope"])
    assert lr.records == [] and lr.experiments == ["empty"]
    assert any("does not exist" in w for w in lr.warnings)


def test_run_store_with_several_experiments(tmp_path):
    write_records(tmp_path, "a", [rec(0, synthetic=False)])
    write_records(tmp_path, "b", [rec(1, synthetic=False)])
    lr = load_runs([tmp_path])
    assert lr.experiments == ["a", "b"] and len(lr.records) == 2
