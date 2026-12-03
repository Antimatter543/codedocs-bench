"""Statistics: percentile bootstrap, summaries, proportions and power. Standard library only.

The bootstrap works on **strata** (stages). Each stratum maps a group name to a list of **units**. A unit
is whatever is resampled as one piece: a seed's value, a (clean, awful) pair from the same seed, or one
snapshot with all the probe runs made on it. Units are resampled with replacement within their own group
within their own stratum, so pairing survives (a pair is one unit) and stages never mix.

A statistic may return ``None`` (or NaN) for a resample where it is undefined (for example, an XI whose
denominator is not positive). Such resamples are not dropped: they are placed alternately at minus and plus
infinity, so an interval becomes unbounded exactly when undefined resamples reach its tail.
"""
from __future__ import annotations

import hashlib
import math
import random
import statistics
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Sequence

DEFAULT_RESAMPLES = 10_000
DEFAULT_CONF = 0.90
DEFAULT_POWER = 0.80

Strata = Sequence[Mapping[str, Sequence[Any]]]


# ----------------------------------------------------------------------------------------- summaries


def derive_seed(seed: int, *labels: Any) -> int:
    """A seed for one bootstrap call, stable across runs and independent of call order."""
    text = repr((int(seed),) + tuple(str(x) for x in labels))
    return int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big")


def mean(xs: Sequence[float]) -> float | None:
    return math.fsum(xs) / len(xs) if xs else None


def median(xs: Sequence[float]) -> float | None:
    return statistics.median(xs) if xs else None


def sd(xs: Sequence[float]) -> float | None:
    """Sample standard deviation (n - 1). ``None`` below two values."""
    return statistics.stdev(xs) if len(xs) >= 2 else None


def safe_log(x: float, floor: float) -> float:
    """``ln(max(x, floor))``. The floor keeps zero-cost records in the analysis instead of crashing it."""
    return math.log(max(float(x), floor))


def geomean(xs: Sequence[float], floor: float = 1e-12) -> float | None:
    if not xs:
        return None
    return math.exp(math.fsum(safe_log(x, floor) for x in xs) / len(xs))


def percentile(sorted_xs: Sequence[float], q: float) -> float:
    """Linear-interpolation percentile (type 7) of already sorted values; infinities are respected."""
    n = len(sorted_xs)
    if n == 0:
        raise ValueError("percentile of empty sequence")
    pos = q * (n - 1)
    lo_i = math.floor(pos)
    hi_i = min(lo_i + 1, n - 1)
    lo_v, hi_v = sorted_xs[lo_i], sorted_xs[hi_i]
    frac = pos - lo_i
    if lo_i == hi_i or frac == 0.0:
        return lo_v
    if math.isinf(lo_v) or math.isinf(hi_v):
        return lo_v if frac < 0.5 else hi_v
    return lo_v + (hi_v - lo_v) * frac


# ----------------------------------------------------------------------------------------- estimates


@dataclass(frozen=True)
class Estimate:
    """A point value with its percentile bootstrap interval.

    ``lo``/``hi`` are ``None`` when no interval could be computed (too few units); an estimate without an
    interval never counts as a detected difference. ``n`` is the number of independent units behind the
    estimate (pairs, seeds, snapshots or trajectories, as the caller states in ``unit``).
    """

    point: float | None
    lo: float | None
    hi: float | None
    n: int
    conf: float
    resamples: int
    unit: str = "units"
    note: str = ""

    @property
    def has_interval(self) -> bool:
        return self.lo is not None and self.hi is not None

    def excludes(self, null: float) -> bool:
        return self.has_interval and (self.lo > null or self.hi < null)

    def to_dict(self) -> dict[str, Any]:
        return {
            "point": self.point, "lo": self.lo, "hi": self.hi, "n": self.n, "unit": self.unit,
            "conf": self.conf, "resamples": self.resamples, "note": self.note,
        }


def undefined_estimate(n: int, conf: float, unit: str, note: str) -> Estimate:
    return Estimate(None, None, None, n, conf, 0, unit, note)


def _is_undefined(v: Any) -> bool:
    return v is None or (isinstance(v, float) and math.isnan(v))


def bootstrap(
    strata: Strata,
    statistic: Callable[[Strata], Any],
    *,
    n_resamples: int = DEFAULT_RESAMPLES,
    seed: int = 0,
    conf: float = DEFAULT_CONF,
    min_units: int = 2,
    require: Iterable[str] | None = None,
    expand: bool = True,
) -> tuple[tuple[Any, ...], list[tuple[float, float] | None]]:
    """Stratified percentile bootstrap.

    Returns the statistic on the original data (always a tuple) and, per component, a ``(lo, hi)``
    interval or ``None``. Intervals are ``None`` for every component when a required group has fewer than
    ``min_units`` units in some stratum (one unit has no spread to resample, and a zero-width interval
    would look like certainty). ``require`` names the groups that must meet ``min_units``; by default all.

    With ``expand`` (the default) the percentiles are those of Hesterberg's *expanded percentile*
    interval: the plain percentile interval is too narrow at small n (about 80% actual coverage for a
    nominal 90% at n = 8), so the tail probability is shrunk until ``z = sqrt(n/(n-1)) * t_{n-1}``. ``n``
    is the smallest required group in any stratum, which is conservative for stratified statistics.
    """
    point = statistic(strata)
    point_t = point if isinstance(point, tuple) else (point,)
    k = len(point_t)
    req = None if require is None else set(require)
    too_small = not strata or any(
        len(units) < min_units
        for s in strata for g, units in s.items() if req is None or g in req
    )
    if too_small or n_resamples <= 0:
        return point_t, [None] * k
    n_eff = min(len(units) for s in strata for g, units in s.items() if req is None or g in req)
    rng = random.Random(seed)
    samples: list[list[float]] = [[] for _ in range(k)]
    flip = [False] * k
    for _ in range(n_resamples):
        rs = [{g: (rng.choices(units, k=len(units)) if units else units) for g, units in s.items()} for s in strata]
        v = statistic(rs)
        vt = v if isinstance(v, tuple) else (v,)
        for j in range(k):
            x = vt[j]
            if _is_undefined(x):
                flip[j] = not flip[j]
                x = math.inf if flip[j] else -math.inf
            samples[j].append(float(x))
    a = expanded_tail(conf, n_eff) if expand else (1.0 - conf) / 2.0
    out: list[tuple[float, float] | None] = []
    for j in range(k):
        s = sorted(samples[j])
        out.append((percentile(s, a), percentile(s, 1.0 - a)))
    return point_t, out


def expanded_tail(conf: float, n: int) -> float:
    """Tail probability for Hesterberg's expanded percentile interval (one side).

    Hesterberg, T. (2015), "What teachers should know about the bootstrap", The American Statistician
    69(4). For large n this tends to the plain ``(1 - conf) / 2``.
    """
    if n < 2:
        return (1.0 - conf) / 2.0
    t = t_quantile(0.5 + conf / 2.0, n - 1)
    z = math.sqrt(n / (n - 1)) * t
    return statistics.NormalDist().cdf(-z)


def make_estimates(
    point: tuple[Any, ...],
    intervals: list[tuple[float, float] | None],
    *,
    n: int,
    conf: float,
    resamples: int,
    unit: str,
    transforms: Sequence[Callable[[float], float] | None] | None = None,
    notes: Sequence[str] | None = None,
) -> list[Estimate]:
    """Wrap bootstrap output in :class:`Estimate` objects, applying a monotone increasing transform."""
    res = []
    for j, p in enumerate(point):
        t = transforms[j] if transforms else None
        iv = intervals[j]

        def f(x: Any) -> float | None:
            if _is_undefined(x):
                return None
            return float(x) if t is None else t(float(x))

        lo, hi = (f(iv[0]), f(iv[1])) if iv is not None else (None, None)
        res.append(Estimate(f(p), lo, hi, n, conf, resamples if iv is not None else 0, unit,
                            notes[j] if notes else ""))
    return res


def _exp(x: float) -> float:
    if x == math.inf:
        return math.inf
    if x == -math.inf:
        return 0.0
    try:
        return math.exp(x)
    except OverflowError:
        return math.inf


EXP = _exp


# ------------------------------------------------------------------------------- paired log ratios


def paired_log_ratio(
    strata_pairs: Sequence[Sequence[tuple[float, float]]],
    *,
    n_resamples: int = DEFAULT_RESAMPLES,
    seed: int = 0,
    conf: float = DEFAULT_CONF,
    unit: str = "pairs",
) -> Estimate:
    """Geometric-mean ratio a/b from (ln a, ln b) pairs, averaged with equal weight per stratum.

    Within a stratum the statistic is the mean of ``ln a - ln b`` over pairs; across strata it is the
    mean of those stratum means. The result is ``exp`` of that, with its bootstrap interval.
    """
    strata = [{"pairs": list(ps)} for ps in strata_pairs if ps]
    n = sum(len(s["pairs"]) for s in strata)
    if not strata:
        return undefined_estimate(0, conf, unit, "no pairs")

    def stat(ss: Strata) -> float:
        return math.fsum(math.fsum(a - b for a, b in s["pairs"]) / len(s["pairs"]) for s in ss) / len(ss)

    point, iv = bootstrap(strata, stat, n_resamples=n_resamples, seed=seed, conf=conf)
    note = "" if iv[0] is not None else "fewer than 2 pairs in a stratum: no interval"
    return make_estimates(point, iv, n=n, conf=conf, resamples=n_resamples, unit=unit,
                          transforms=[EXP], notes=[note])[0]


def paired_log_diffs(pairs: Sequence[tuple[float, float]]) -> list[float]:
    return [a - b for a, b in pairs]


# ----------------------------------------------------------------------------------------- proportions


def z_quantile(p: float) -> float:
    return statistics.NormalDist().inv_cdf(p)


@dataclass(frozen=True)
class Rate:
    k: int
    n: int
    lo: float | None
    hi: float | None
    conf: float

    @property
    def rate(self) -> float | None:
        return self.k / self.n if self.n else None

    def to_dict(self) -> dict[str, Any]:
        return {"k": self.k, "n": self.n, "rate": self.rate, "lo": self.lo, "hi": self.hi, "conf": self.conf}


def wilson(k: int, n: int, conf: float = DEFAULT_CONF) -> Rate:
    """Wilson score interval for a proportion k/n."""
    if n == 0:
        return Rate(k, n, None, None, conf)
    z = z_quantile(0.5 + conf / 2.0)
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return Rate(k, n, max(0.0, centre - half), min(1.0, centre + half), conf)


# --------------------------------------------------------------------------------------------- power


def t_quantile(p: float, df: float) -> float:
    """Student-t quantile. Exact for df = 1, 2; Cornish-Fisher expansion (A&S 26.7.5) above that.

    Accurate to about 1e-3 for df >= 3 at the probabilities used here (0.8 to 0.995).
    """
    if not 0.0 < p < 1.0:
        raise ValueError("p must be in (0, 1)")
    if df <= 0:
        raise ValueError("df must be positive")
    if df == 1:
        return math.tan(math.pi * (p - 0.5))
    if df == 2:
        return (2 * p - 1) / math.sqrt(2 * p * (1 - p))
    z = z_quantile(p)
    g1 = (z ** 3 + z) / 4
    g2 = (5 * z ** 5 + 16 * z ** 3 + 3 * z) / 96
    g3 = (3 * z ** 7 + 19 * z ** 5 + 17 * z ** 3 - 15 * z) / 384
    g4 = (79 * z ** 9 + 776 * z ** 7 + 1482 * z ** 5 - 1920 * z ** 3 - 945 * z) / 92160
    return z + g1 / df + g2 / df ** 2 + g3 / df ** 3 + g4 / df ** 4


def _detectable_log_effect(sd_: float, n: int, conf: float, power: float, paired: bool) -> float:
    """Smallest |ln ratio| that a two-sided ``conf`` interval excludes with probability ``power``."""
    if paired:
        df = max(n - 1, 1)
        se = sd_ / math.sqrt(n)
    else:
        df = max(2 * n - 2, 1)
        se = sd_ * math.sqrt(2.0 / n)
    return (t_quantile(0.5 + conf / 2.0, df) + t_quantile(power, df)) * se


def required_n(
    sd_: float,
    ratio: float,
    *,
    conf: float = DEFAULT_CONF,
    power: float = DEFAULT_POWER,
    paired: bool = True,
    max_n: int = 1_000_000,
) -> int | None:
    """Seeds needed so a two-sided ``conf`` interval excludes 1 when the true ratio is ``ratio``.

    ``sd_`` is the standard deviation of per-seed log differences (paired) or of per-run log values in
    each arm (unpaired; ``n`` is then per arm). Uses t quantiles, so small n is not flattered. Returns
    ``None`` for a ratio of 1 (nothing to detect) or when more than ``max_n`` would be needed.
    """
    if ratio <= 0:
        raise ValueError("ratio must be positive")
    effect = abs(math.log(ratio))
    if effect == 0.0:
        return None
    if sd_ <= 0.0:
        return 2

    def ok(n: int) -> bool:
        return _detectable_log_effect(sd_, n, conf, power, paired) <= effect

    # The detectable effect falls monotonically with n: find a bracket, then bisect to the smallest n.
    lo, hi = 1, 2
    while not ok(hi):
        lo, hi = hi, hi * 2
        if hi > max_n:
            return None
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if ok(mid):
            hi = mid
        else:
            lo = mid
    return max(hi, 2)


def min_detectable_ratio(
    sd_: float,
    n: int,
    *,
    conf: float = DEFAULT_CONF,
    power: float = DEFAULT_POWER,
    paired: bool = True,
) -> float | None:
    """The smallest ratio (> 1) detectable with ``power`` at the current ``n``. ``None`` below n = 2."""
    if n < 2:
        return None
    return math.exp(_detectable_log_effect(max(sd_, 0.0), n, conf, power, paired))
