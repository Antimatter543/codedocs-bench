"""Planted effects are recovered. All data here is SYNTHETIC (tests/analysis/synthetic_records.py)."""
import math

import pytest

from cdbench.analysis import score
from conftest import as_records, run_calibration
from synthetic_records import SyntheticWorld, anchor_parent, make_record


def one_stage(world, n, **kw):
    cal, recs, pen, st = run_calibration(world.calibrate("probe", seeds=range(n), stages=[2], **kw))
    (s,) = cal.stages
    return s


# ------------------------------------------------------------------------------------ admission


def test_planted_1_3_is_recovered_and_admitted():
    s = one_stage(SyntheticWorld(seed=11, default_ratio=1.3), 40)
    assert s.verdict == "admitted"
    assert s.effort_ratio.lo <= 1.3 <= s.effort_ratio.hi
    assert s.effort_ratio.lo > 1.0 and s.n_pairs == 40
    assert s.clean_rate_clean.k == 40
    # size confound reported beside the cost ratio: the awful anchor is planted 1.2x larger
    assert s.size_ratio.point == pytest.approx(1.2, rel=1e-3)
    assert s.size_adjusted_ratio.point == pytest.approx(s.effort_ratio.point / s.size_ratio.point, rel=1e-6)


def test_planted_1_3_across_replicate_worlds():
    """Calibration of the whole procedure, not one lucky seed: 30 independent worlds."""
    admitted = covered = 0
    for rep in range(30):
        s = one_stage(SyntheticWorld(seed=100 + rep, default_ratio=1.3), 40)
        admitted += s.verdict == "admitted"
        covered += s.effort_ratio.lo <= 1.3 <= s.effort_ratio.hi
    assert admitted >= 28
    assert covered >= 23  # nominal 90%; 23/30 is the lower end of what a correct 90% interval gives


def test_planted_1_0_is_insensitive():
    s = one_stage(SyntheticWorld(seed=12, default_ratio=1.0), 60)
    assert s.verdict == "insensitive"
    assert s.effort_ratio.lo <= 1.0 <= s.effort_ratio.hi
    assert s.effort_ratio.hi < 1.2


def test_planted_1_0_false_admission_rate_is_near_nominal():
    verdicts = [one_stage(SyntheticWorld(seed=200 + rep, default_ratio=1.0), 40).verdict for rep in range(30)]
    # one-sided 5% test: about 1.5 false admissions expected in 30; 5 or more would mean anti-conservative intervals
    assert verdicts.count("admitted") <= 4
    assert verdicts.count("insensitive") >= 24


def test_low_clean_rate_is_too_hard():
    s = one_stage(SyntheticWorld(seed=13, default_ratio=1.5), 40, clean_rate=0.4)
    assert s.verdict == "too_hard"
    assert s.clean_rate_clean.rate < 0.6


def test_small_n_is_underpowered_and_suggests_n():
    s = one_stage(SyntheticWorld(seed=14, default_ratio=1.3), 3)
    assert s.verdict == "underpowered"
    assert "at least" in s.reason
    assert s.n_required_target is not None and s.n_required_target > 3


def test_wide_interval_at_moderate_n_is_underpowered():
    w = SyntheticWorld(seed=15, default_ratio=1.1, noise_sd=0.7)
    s = one_stage(w, 8)
    assert s.verdict == "underpowered"
    assert s.n_required_target > 8
    assert str(s.n_required_target) in s.reason


def test_failures_are_penalised_not_dropped():
    # identical raw effort on both anchors, but half the awful runs fail: the penalty must show
    raws = []
    for s in range(20):
        raws.append(make_record(ladder="L", checkpoint=2, role="probe", protocol="calibrate",
                                parent=anchor_parent("clean"), agent_id="p", seed=s, effort=100_000.0, clean=True))
        raws.append(make_record(ladder="L", checkpoint=2, role="probe", protocol="calibrate",
                                parent=anchor_parent("awful"), agent_id="p", seed=s, effort=100_000.0,
                                clean=s % 2 == 0))
    cal, recs, pen, st = run_calibration(raws)
    (s,) = cal.stages
    assert s.n_runs_awful == 20 and s.n_pairs == 20
    assert s.clean_rate_awful.k == 10
    failed = [r for r in recs if not r.clean]
    assert all(pen.value(r) == 4_000_000 for r in failed)  # 2 x effort_cap
    # geometric mean ratio: half the pairs are 1x, half 40x -> sqrt(40)
    assert s.effort_ratio.point == pytest.approx(math.sqrt(40), rel=1e-9)
    # tool calls have no cap: failures cost 2 x the largest clean value at the stage
    assert all(pen.value(r, "tool_calls") == 2 * 20 for r in failed)


def test_all_runs_failed():
    w = SyntheticWorld(seed=16)
    s = one_stage(w, 20, clean_rate=0.0)
    assert s.verdict == "too_hard"
    assert s.effort_ratio.point == pytest.approx(1.0)  # every run is charged the same cap


def test_zero_effort_records_are_floored_not_fatal():
    raws = [make_record(ladder="L", checkpoint=2, role="probe", protocol="calibrate", parent=anchor_parent(a),
                        agent_id="p", seed=s, effort=0.0 if a == "clean" else 500.0, clean=True)
            for s in range(10) for a in ("clean", "awful")]
    cal, recs, pen, st = run_calibration(raws)
    (s,) = cal.stages
    assert s.effort_ratio.point == pytest.approx(500.0)  # clean floored at 1 effort unit
    assert any("raised to that floor" in w for w in pen.warnings())


def test_unpaired_seeds_are_reported_and_left_out_of_the_ratio():
    w = SyntheticWorld(seed=17)
    raws = [r for r in w.calibrate("probe", seeds=range(15), stages=[2])
            if (r["key"]["parent"]["anchor"] == "clean" and r["key"]["seed"] < 10)
            or (r["key"]["parent"]["anchor"] == "awful" and r["key"]["seed"] >= 5)]
    cal, *_ = run_calibration(raws)
    (s,) = cal.stages
    assert s.n_pairs == 5
    assert s.seeds_clean_only == [0, 1, 2, 3, 4] and s.seeds_awful_only == [10, 11, 12, 13, 14]
    assert s.n_runs_clean == 10 and s.n_runs_awful == 10  # clean rates still use every run


def test_single_seed():
    s = one_stage(SyntheticWorld(seed=18), 1)
    assert s.verdict == "underpowered"
    assert not s.effort_ratio.has_interval and s.sd_log_diff is None
    detected, text = score.judge("x", s.effort_ratio, 1.0, 5)
    assert not detected and "no interval" in text


def test_judge_never_claims_below_min_n():
    e = score.Estimate(2.0, 1.5, 2.5, 3, 0.9, 100, "pairs")
    assert score.judge("x", e, 1.0, 5)[0] is False
    e = score.Estimate(2.0, 1.5, 2.5, 5, 0.9, 100, "pairs")
    assert score.judge("x", e, 1.0, 5)[0] is True
    e = score.Estimate(1.1, 0.9, 1.3, 50, 0.9, 100, "pairs")
    assert score.judge("x", e, 1.0, 5)[0] is False


def test_other_signals_are_reported():
    s = one_stage(SyntheticWorld(seed=19, default_ratio=1.3), 30)
    by = {x.signal: x for x in s.separation}
    assert set(by) == set(score.COST_SIGNALS + score.COUNT_SIGNALS)
    assert by["file_rereads"].detected and by["file_rereads"].effect.point > 0  # planted +4 re-reads
    assert by["regressions"].detected is False


# --------------------------------------------------------------------------------------- XI, ECR


def xi_world(seed=21, ratio=2.0):
    return SyntheticWorld(seed=seed, default_ratio=ratio, n_stages=4)


def xi_for(quality, seed=21, n_traj=40, **kw):
    w = xi_world(seed)
    raws = w.calibrate("probe", seeds=range(40)) + w.author_runs("author", "probe", range(n_traj), quality=quality, **kw)
    recs = as_records(raws)
    st = score.Settings(n_resamples=2000)
    pen = score.Penaliser(recs)
    cal = score.calibrate(recs, pen, st)
    assert len(cal.admitted) == 3
    (c,) = score.candidates(recs, pen, cal, st, {("synth", 2): "additive", ("synth", 3): "reversal",
                                                   ("synth", 4): "additive"})
    return c


def test_xi_is_100_for_clean_like_and_0_for_awful_like():
    good = xi_for(1.0)
    bad = xi_for(0.0, seed=22)
    assert good.xi.lo <= 100 <= good.xi.hi and good.xi.point > 75
    assert bad.xi.lo <= 0 <= bad.xi.hi and bad.xi.point < 25
    assert good.n_admitted_stages == 3 and good.xi.n == 120


def test_xi_planted_midpoint_lands_between():
    mid = xi_for(0.5, seed=23)
    assert 25 < mid.xi.point < 75
    assert mid.xi.lo <= 50 <= mid.xi.hi
    assert set(mid.xi_by_kind) == {"additive", "reversal"}
    assert mid.xi_by_entry["entry_passing"] is not None and mid.xi_by_entry["entry_failing"] is None
    stage = mid.stages[0]
    assert stage.ecr.lo <= math.sqrt(2.0) <= stage.ecr.hi  # planted ECR = ratio ** (1 - quality)


def test_xi_refused_without_admitted_stages():
    w = SyntheticWorld(seed=24, default_ratio=1.0)
    raws = w.calibrate("probe", seeds=range(40)) + w.author_runs("author", "probe", range(10), quality=0.5)
    recs = as_records(raws)
    st = score.Settings(n_resamples=1000)
    pen = score.Penaliser(recs)
    cal = score.calibrate(recs, pen, st)
    assert not cal.admitted
    (c,) = score.candidates(recs, pen, cal, st)
    assert c.xi is None and "refused" in c.xi_note
    assert all(s.xi is None for s in c.stages)
    assert all(s.ecr.point is not None for s in c.stages)  # ECR is still shown, labelled


def test_xi_split_by_entry_passing():
    w = xi_world(25)
    raws = (w.calibrate("probe", seeds=range(40))
            + w.author_runs("author", "probe", range(20), quality=1.0, entry_passing=True)
            + w.author_runs("author", "probe", range(20, 40), quality=0.0, entry_passing=False))
    recs = as_records(raws)
    st = score.Settings(n_resamples=1000)
    pen = score.Penaliser(recs)
    (c,) = score.candidates(recs, pen, score.calibrate(recs, pen, st), st)
    assert c.xi_by_entry["entry_passing"].point > 70
    assert c.xi_by_entry["entry_failing"].point < 30


# ------------------------------------------------------------------------------- gap and growth


def test_solo_probe_gap_normalised_and_raw():
    w = xi_world(26)
    raws = (w.calibrate("probe", seeds=range(30)) + w.calibrate("author", seeds=range(30), agent_shift=0.5)
            + w.author_runs("author", "probe", range(20), quality=1.0, author_shift=0.5))
    recs = as_records(raws)
    st = score.Settings(n_resamples=1000)
    pen = score.Penaliser(recs)
    (g,) = score.solo_probe_gap(recs, pen, score.calibrate(recs, pen, st), st)
    # the author is planted exp(0.5) slower everywhere: raw gap shows it, the normalised gap removes it
    assert g.raw_gap.lo > 1.3
    assert g.normalised_gap.lo <= 1.0 <= g.normalised_gap.hi


def test_growth_recovers_planted_stage_growth():
    w = SyntheticWorld(seed=27, stage_growth=1.25, n_stages=6)
    recs = as_records(w.author_runs("author", None, range(30), quality=1.0, protocol="solo"))
    st = score.Settings(n_resamples=1000)
    res, warnings = score.growth(recs, score.Penaliser(recs), st)
    (g,) = res
    assert g.curve == "author" and g.protocol == "solo" and g.n_trajectories == 30
    assert g.growth_per_stage.lo <= 1.25 <= g.growth_per_stage.hi
    assert g.loc_elasticity.point is not None
    assert [p["checkpoint"] for p in g.curve_points] == [1, 2, 3, 4, 5, 6]


# --------------------------------------------------------------------------------------- context


def context(raws, n_resamples=1000):
    recs = as_records(raws)
    st = score.Settings(n_resamples=n_resamples)
    res, notes = score.context_track(recs, score.Penaliser(recs), st)
    return {(r.protocol, r.scheme, r.base_anchor): r for r in res}, notes


def test_break_even_is_infinite_when_a_scheme_saves_nothing():
    w = SyntheticWorld(seed=31)
    res, notes = context(w.frozen("probe", "none", range(30), 1.0) + w.frozen("probe", "useless", range(30), 1.0))
    r = res[("frozen", "useless", "clean")]
    assert r.vs_none.ratio.lo <= 1.0 <= r.vs_none.ratio.hi
    assert r.break_even.point == math.inf
    assert "never" in r.break_even_statement
    assert r.upkeep.point > 0 and r.net_saving.point < r.saving.point
    assert not notes


def test_break_even_finite_when_the_scheme_saves():
    w = SyntheticWorld(seed=32)
    res, _ = context(w.frozen("probe", "none", range(30), 1.0)
                     + w.frozen("probe", "notes", range(30), 0.7, scribe_effort=50_000))
    r = res[("frozen", "notes", "clean")]
    assert r.vs_none.detected and r.vs_none.ratio.hi < 1.0
    assert r.vs_none.ratio.lo <= 0.7 <= r.vs_none.ratio.hi
    assert r.saving.lo > 0
    assert math.isfinite(r.break_even.point)
    assert r.break_even.point == pytest.approx(r.upkeep.point / r.saving.point)
    assert r.adoption.n == 90 and 0.6 < r.adoption.rate < 0.95
    assert r.doc_tokens.point == 1500
    assert "scribe effort (90 probe(s) linked" in r.upkeep_source
    assert r.vs_none.size_ratio.point == pytest.approx(1.0)


def test_staleness_penalty_against_none_and_fresh():
    w = SyntheticWorld(seed=33)
    res, _ = context(w.frozen("probe", "none", range(30), 1.0) + w.frozen("probe", "notes", range(30), 0.7)
                     + w.frozen("probe", "stale:notes", range(30), 1.2, stale=True))
    r = res[("frozen", "stale:notes", "clean")]
    assert r.stale_vs_none.ratio.lo <= 1.2 <= r.stale_vs_none.ratio.hi
    assert r.stale_vs_fresh.ratio.lo <= 1.2 / 0.7 <= r.stale_vs_fresh.ratio.hi
    assert r.stale_vs_fresh.detected


def test_docs_on_awful_code_are_a_separate_row():
    w = SyntheticWorld(seed=34)
    res, _ = context(w.frozen("probe", "none", range(20), 1.0, anchor="awful")
                     + w.frozen("probe", "notes", range(20), 0.8, anchor="awful")
                     + w.frozen("probe", "none", range(20), 1.0) + w.frozen("probe", "notes", range(20), 0.8))
    assert ("frozen", "notes", "awful") in res and ("frozen", "notes", "clean") in res


def test_living_upkeep_and_probe_saving():
    """Over 8 worlds: unbiased point estimates and near-nominal coverage (a single world misses 10% of the time)."""
    logs_a, logs_p, cover_a, cover_p = [], [], 0, 0
    for rep in range(8):
        w = SyntheticWorld(seed=350 + rep)
        res, _ = context(w.living("author", "probe", "none", range(20), 1.0, 1.0)
                         + w.living("author", "probe", "notes", range(20), 1.3, 0.7), n_resamples=500)
        r = res[("living", "notes", None)]
        assert r.upkeep.point > 0 and "minus under none" in r.upkeep_source
        logs_a.append(math.log(r.author_vs_none.ratio.point))
        logs_p.append(math.log(r.vs_none.ratio.point))
        cover_a += r.author_vs_none.ratio.lo <= 1.3 <= r.author_vs_none.ratio.hi
        cover_p += r.vs_none.ratio.lo <= 0.7 <= r.vs_none.ratio.hi
    assert math.exp(sum(logs_a) / 8) == pytest.approx(1.3, rel=0.05)
    assert math.exp(sum(logs_p) / 8) == pytest.approx(0.7, rel=0.05)
    assert cover_a >= 6 and cover_p >= 6


def test_compare_agents_and_schemes():
    w = SyntheticWorld(seed=36)
    raws = w.calibrate("a", seeds=range(30)) + w.calibrate("b", seeds=range(30), agent_shift=math.log(1.5))
    recs = as_records(raws)
    st = score.Settings(n_resamples=1000)
    res = score.compare(recs, score.Penaliser(recs), st, by="agent", a="b", b="a")
    assert res.ratio.lo <= 1.5 <= res.ratio.hi and res.detected
    assert len(res.stages) == 2 * 3  # clean and awful anchors at three checkpoints
    w2 = SyntheticWorld(seed=37)
    recs = as_records(w2.frozen("probe", "none", range(20), 1.0) + w2.frozen("probe", "notes", range(20), 0.8))
    res = score.compare(recs, score.Penaliser(recs), st, by="scheme", a="notes", b="none", role="probe")
    assert res.ratio.lo <= 0.8 <= res.ratio.hi
    assert score.compare(recs, score.Penaliser(recs), st, by="scheme", a="x", b="none") is None


def test_ladder_kinds(tmp_path):
    d = tmp_path / "ladders" / "tillr"
    d.mkdir(parents=True)
    (d / "cdb.toml").write_text('schema = 1\n[stages.checkpoint_2]\nkind = "additive"\n'
                                '[stages.checkpoint_3]\nkind = "reversal"\n')
    kinds, warnings = score.load_ladder_kinds([tmp_path / "ladders"])
    assert kinds == {("tillr", 1): "build", ("tillr", 2): "additive", ("tillr", 3): "reversal"}
    assert not warnings
    _, warnings = score.load_ladder_kinds([tmp_path])
    assert warnings
