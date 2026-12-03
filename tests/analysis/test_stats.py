import math
import random

import pytest

from cdbench.analysis import stats


@pytest.mark.parametrize("p,df,expected", [
    (0.95, 1, 6.3138), (0.975, 2, 4.3027), (0.95, 5, 2.0150), (0.975, 10, 2.2281),
    (0.95, 30, 1.6973), (0.8, 4, 0.9410), (0.995, 20, 2.8453),
])
def test_t_quantile_matches_tables(p, df, expected):
    assert stats.t_quantile(p, df) == pytest.approx(expected, abs=2e-3)


def test_summaries():
    assert stats.geomean([1, 100]) == pytest.approx(10.0)
    assert stats.median([3, 1, 2]) == 2
    assert stats.mean([]) is None and stats.median([]) is None and stats.sd([1.0]) is None
    assert stats.percentile([1.0, 2.0, 3.0, 4.0], 0.5) == pytest.approx(2.5)
    assert stats.percentile([-math.inf, 1.0, math.inf], 0.99) == math.inf
    assert stats.safe_log(0.0, 1.0) == 0.0


def test_bootstrap_is_reproducible_under_a_seed():
    rng = random.Random(1)
    xs = [rng.lognormvariate(0, 1) for _ in range(30)]
    f = lambda ss: stats.mean(ss[0]["x"])
    a = stats.bootstrap([{"x": xs}], f, n_resamples=10_000, seed=42)
    b = stats.bootstrap([{"x": xs}], f, n_resamples=10_000, seed=42)
    c = stats.bootstrap([{"x": xs}], f, n_resamples=10_000, seed=43)
    assert a == b
    assert a[1] != c[1]
    assert stats.derive_seed(0, "x", 1) == stats.derive_seed(0, "x", 1) != stats.derive_seed(0, "x", 2)


def test_bootstrap_refuses_an_interval_from_one_unit():
    point, iv = stats.bootstrap([{"x": [5.0]}], lambda ss: stats.mean(ss[0]["x"]), n_resamples=100)
    assert point == (5.0,) and iv == [None]
    e = stats.paired_log_ratio([[(math.log(2), 0.0)]], n_resamples=100)
    assert e.point == pytest.approx(2.0) and not e.has_interval and not e.excludes(1.0)


def test_bootstrap_resamples_within_strata_and_keeps_pairs_whole():
    # pairs whose difference is exactly ln 1.3 regardless of level: any resample gives exactly 1.3
    rng = random.Random(0)
    pairs = [(x + math.log(1.3), x) for x in (rng.gauss(10, 2) for _ in range(20))]
    e = stats.paired_log_ratio([pairs, pairs[:5]], n_resamples=500)
    assert e.point == pytest.approx(1.3) and e.lo == pytest.approx(1.3) and e.hi == pytest.approx(1.3)
    assert e.n == 25


def test_undefined_resamples_make_the_interval_unbounded():
    # statistic undefined whenever the resample contains the value 0: happens in most resamples
    xs = [0.0, 1.0, 2.0, 3.0]
    point, iv = stats.bootstrap([{"x": xs}], lambda ss: None if 0.0 in ss[0]["x"] else 1.0, n_resamples=2000)
    assert point == (None,)
    assert iv[0] == (-math.inf, math.inf)


def test_expanded_percentile_is_wider_at_small_n_and_converges():
    plain = 0.05
    assert stats.expanded_tail(0.9, 5) < 0.03
    assert stats.expanded_tail(0.9, 10_000) == pytest.approx(plain, abs=1e-3)


def test_required_n_and_min_detectable_ratio_are_inverse():
    for sd_ in (0.2, 0.5, 1.0):
        for r in (1.1, 1.3, 2.0):
            n = stats.required_n(sd_, r)
            assert stats.min_detectable_ratio(sd_, n) <= r + 1e-9
            if n > 2:
                assert stats.min_detectable_ratio(sd_, n - 1) > r
    assert stats.required_n(0.4, 1.0) is None
    assert stats.required_n(0.0, 1.3) == 2
    assert stats.required_n(0.4, 1.3, paired=False) > stats.required_n(0.4, 1.3, paired=True)
    assert stats.min_detectable_ratio(0.4, 1) is None
    # known value: paired, sd 0.4, ratio 1.3, 90% two-sided, 80% power: normal approx ~14.4, t pushes it up
    assert 15 <= stats.required_n(0.4, 1.3) <= 18


def test_wilson():
    r = stats.wilson(0, 10)
    assert r.lo == 0.0 and 0 < r.hi < 0.3
    r = stats.wilson(10, 10)
    assert r.hi == 1.0 and r.lo > 0.7
    assert stats.wilson(0, 0).rate is None
