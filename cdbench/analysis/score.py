"""The metrics of DESIGN.md section 6, defined in docs/METRICS.md.

Every comparison here is built the same way: records are grouped into **stages** (ladder, checkpoint,
agent, plus whatever else must be held fixed), split into **arms** (clean/awful anchor, scheme, agent), and
reduced to one **unit** per seed or per snapshot. Units are what the bootstrap resamples. Failed runs are
never dropped: their cost is the PAR-2 penalty.
"""
from __future__ import annotations

import math
import tomllib
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from . import stats
from .load import Record
from .stats import EXP, Estimate, Rate, wilson

# ------------------------------------------------------------------------------------------ settings


@dataclass(frozen=True)
class Settings:
    seed: int = 0
    n_resamples: int = stats.DEFAULT_RESAMPLES
    conf: float = stats.DEFAULT_CONF
    min_clean_rate: float = 0.6
    min_n: int = 5
    target_ratio: float = 1.2
    power: float = stats.DEFAULT_POWER

    def boot(self, *labels: Any) -> dict[str, Any]:
        return {"n_resamples": self.n_resamples, "seed": stats.derive_seed(self.seed, *labels), "conf": self.conf}

    def to_dict(self) -> dict[str, Any]:
        return {"seed": self.seed, "n_resamples": self.n_resamples, "conf": self.conf,
                "min_clean_rate": self.min_clean_rate, "min_n": self.min_n,
                "target_ratio": self.target_ratio, "power": self.power}


# ------------------------------------------------------------------------------------------- signals


@dataclass(frozen=True)
class Signal:
    name: str
    label: str
    unit: str
    kind: str  # "cost": penalised and compared as a log ratio; "count": raw, compared as a difference
    cap_attr: str | None
    floor: float


SIGNALS: dict[str, Signal] = {s.name: s for s in [
    Signal("effort", "effort", "effort tokens", "cost", "effort_cap", 1.0),
    Signal("dollars", "dollars", "USD", "cost", "max_cost_usd", 1e-4),
    Signal("wall", "wall time", "seconds", "cost", "timeout_s", 0.1),
    Signal("tool_calls", "tool calls", "calls", "cost", None, 1.0),
    Signal("file_rereads", "file re-reads", "reads", "count", None, 0.0),
    Signal("lines_changed", "lines changed", "lines", "count", None, 0.0),
    Signal("legacy_touch", "legacy touch", "fraction of prior lines", "count", None, 0.0),
    Signal("regressions", "regressions", "tests", "count", None, 0.0),
    Signal("read_fraction", "read fraction", "fraction of source bytes", "count", None, 0.0),
    Signal("files_read", "files read", "files", "count", None, 0.0),
]}
COST_SIGNALS = ("effort", "dollars", "wall", "tool_calls")
COUNT_SIGNALS = ("file_rereads", "lines_changed", "legacy_touch", "regressions")
READ_SIGNALS = ("read_fraction", "files_read")    # H5: how much of the code the agent read (not penalised)


def raw_value(rec: Record, name: str) -> float | None:
    v: Any
    if name == "effort":
        v = rec.effort
    elif name == "dollars":
        v = rec.cost_usd
    elif name == "wall":
        v = rec.wall_s
    elif name == "lines_changed":
        v = rec.lines_changed
    else:
        v = getattr(rec, name)
    return None if v is None else float(v)


class Penaliser:
    """PAR-2 penalised values.

    A run that is not ``clean`` is charged ``2 x cap`` where the record carries a cap for the unit
    (``effort_cap``, ``max_cost_usd``, ``timeout_s``). Where it does not (tool calls, or a record without
    caps), the charge is ``2 x`` the largest clean value among loaded records of the same ladder,
    checkpoint and agent; with no clean value there, the penalty is undefined and the run is reported as
    missing for that signal. Scribe episodes are never penalised (they have no stage to solve), and count
    signals are never penalised.
    """

    def __init__(self, records: Sequence[Record]):
        self.records = list(records)
        self._max_clean: dict[tuple, float] = {}
        caps: dict[tuple, set] = defaultdict(set)
        for r in self.records:
            if r.role == "scribe":
                continue
            for s in COST_SIGNALS:
                sig = SIGNALS[s]
                if sig.cap_attr:
                    caps[(r.ladder, r.checkpoint, r.agent_id, s)].add(getattr(r, sig.cap_attr))
                if r.clean:
                    v = raw_value(r, s)
                    if v is not None:
                        k = (r.ladder, r.checkpoint, r.agent_id, s)
                        self._max_clean[k] = max(self._max_clean.get(k, v), v)
        self._mixed_caps = sorted(k for k, v in caps.items() if len(v) > 1)

    def penalty(self, rec: Record, name: str) -> float | None:
        sig = SIGNALS[name]
        if sig.cap_attr:
            cap = getattr(rec, sig.cap_attr)
            if cap is not None and cap > 0:
                return 2.0 * cap
        m = self._max_clean.get((rec.ladder, rec.checkpoint, rec.agent_id, name))
        return None if m is None else 2.0 * m

    def value(self, rec: Record, name: str = "effort") -> float | None:
        sig = SIGNALS[name]
        if sig.kind == "count" or rec.role == "scribe" or rec.clean:
            return raw_value(rec, name)
        return self.penalty(rec, name)

    def log(self, rec: Record, name: str = "effort") -> float | None:
        v = self.value(rec, name)
        return None if v is None else stats.safe_log(v, SIGNALS[name].floor)

    def warnings(self) -> list[str]:
        out = []
        for s in COST_SIGNALS:
            sig = SIGNALS[s]
            missing = sum(1 for r in self.records if r.role != "scribe" and self.value(r, s) is None)
            floored = sum(1 for r in self.records if (v := self.value(r, s)) is not None and v < sig.floor)
            above = sum(1 for r in self.records if r.clean and r.role != "scribe"
                        and (v := raw_value(r, s)) is not None and (p := self.penalty(r, s)) is not None and v > p)
            if missing:
                out.append(f"{s}: {missing} non-scribe record(s) have no usable value (missing field, or a "
                           f"failed run with no cap and no clean run at its stage); they are left out of {s} "
                           f"comparisons only.")
            if floored:
                out.append(f"{s}: {floored} value(s) below {sig.floor} {sig.unit} were raised to that floor "
                           f"before taking logs.")
            if above:
                out.append(f"{s}: {above} clean run(s) cost more than the failure penalty (2 x cap); a failure "
                           f"at that stage is cheaper than success, so check the cap.")
        if self._mixed_caps:
            shown = ", ".join(f"{l}/cp{c}/{a}/{s}" for l, c, a, s in self._mixed_caps[:5])
            out.append(f"Caps differ between records of the same stage ({len(self._mixed_caps)} case(s): {shown}); "
                       f"each failed run is charged its own record's cap.")
        return out


# ------------------------------------------------------------------------------------- unit helpers

# A unit is a tuple (ln cost, ln loc_before or None, ln(cost / loc_before) or None) for one seed or snapshot.
Unit = tuple


def unit_of(recs: Sequence[Record], pen: Penaliser, signal: str = "effort") -> Unit | None:
    logs = [(r, l) for r in recs if (l := pen.log(r, signal)) is not None]
    if not logs:
        return None
    le = stats.mean([l for _, l in logs])
    locs = [math.log(r.loc_before) for r, _ in logs if r.loc_before and r.loc_before > 0]
    adj = [l - math.log(r.loc_before) for r, l in logs if r.loc_before and r.loc_before > 0]
    return (le, stats.mean(locs) if locs else None, stats.mean(adj) if adj else None)


def _m(xs: Iterable[float | None]) -> float | None:
    v = [x for x in xs if x is not None]
    return math.fsum(v) / len(v) if v else None


def _diff(a: float | None, b: float | None) -> float | None:
    return None if a is None or b is None else a - b


def _mean_of(values: Sequence[float | None]) -> float | None:
    if not values or any(v is None for v in values):
        return None
    return math.fsum(values) / len(values)  # type: ignore[arg-type]


def by_seed(recs: Iterable[Record]) -> dict[int, list[Record]]:
    d: dict[int, list[Record]] = defaultdict(list)
    for r in recs:
        d[r.seed].append(r)
    return dict(sorted(d.items()))


def clean_rate(recs: Sequence[Record], conf: float) -> Rate:
    return wilson(sum(1 for r in recs if r.clean), len(recs), conf)


def fmt_x(v: float | None, digits: int = 2) -> str:
    if v is None:
        return "n/a"
    if math.isinf(v):
        return "inf" if v > 0 else "-inf"
    return f"{v:.{digits}f}"


def fmt_est(e: Estimate | None, digits: int = 2, suffix: str = "") -> str:
    if e is None or e.point is None:
        return "n/a"
    if not e.has_interval:
        return f"{fmt_x(e.point, digits)}{suffix} [no interval]"
    return f"{fmt_x(e.point, digits)}{suffix} [{fmt_x(e.lo, digits)}, {fmt_x(e.hi, digits)}]"


def judge(what: str, est: Estimate | None, null: float, min_n: int, kind: str = "ratio") -> tuple[bool, str]:
    """A plain statement of whether a difference was detected. Never claims one without an interval
    that excludes ``null`` and at least ``min_n`` units."""
    if est is None or est.point is None:
        return False, f"{what}: not computable ({est.note if est else 'no data'})."
    pct = int(round(est.conf * 100))
    shown = fmt_est(est, 2, "x" if kind == "ratio" else "")
    if not est.has_interval:
        return False, f"{what}: {shown} from n={est.n} {est.unit}; no interval, so no difference can be claimed."
    if est.n < min_n:
        return False, (f"{what}: {shown} from n={est.n} {est.unit}, below the minimum of {min_n}; "
                       f"not assessable, treated as not detected.")
    if est.excludes(null):
        direction = "higher" if est.lo > null else "lower"
        return True, (f"{what}: difference detected, {direction} ({shown}, {pct}% interval, "
                      f"n={est.n} {est.unit}).")
    return False, (f"{what}: no difference detected; the {pct}% interval {shown} includes "
                   f"{fmt_x(null)} (n={est.n} {est.unit}).")


# ------------------------------------------------------------------------------------ calibration


@dataclass
class Separation:
    signal: str
    label: str
    unit: str
    kind: str
    n_pairs: int
    effect: Estimate  # cost: ratio awful/clean; count: mean difference awful - clean
    null: float
    ratio_of_means: Estimate | None
    dz: Estimate  # standardised paired effect: mean paired difference / sd of paired differences
    detected: bool
    statement: str


@dataclass
class StageCalibration:
    ladder: str
    checkpoint: int
    agent: str
    n_runs_clean: int
    n_runs_awful: int
    n_pairs: int
    seeds_clean_only: list[int]
    seeds_awful_only: list[int]
    seeds_with_repeats: int
    clean_rate_clean: Rate
    clean_rate_awful: Rate
    effort_ratio: Estimate
    size_ratio: Estimate
    size_adjusted_ratio: Estimate
    sd_log_diff: float | None
    n_required_target: int | None
    n_required_observed: int | None
    min_detectable_ratio: float | None
    verdict: str
    reason: str
    statement: str
    separation: list[Separation]
    _clean_units: dict[int, Unit] = field(default_factory=dict, repr=False)
    _awful_units: dict[int, Unit] = field(default_factory=dict, repr=False)

    @property
    def key(self) -> tuple[str, int, str]:
        return (self.ladder, self.checkpoint, self.agent)

    @property
    def admitted(self) -> bool:
        return self.verdict == "admitted"

    def anchor_pairs(self) -> list[tuple[Unit, Unit]]:
        return [(self._clean_units[s], self._awful_units[s]) for s in sorted(self._clean_units)
                if s in self._awful_units]


@dataclass
class CalibrationResult:
    stages: list[StageCalibration]
    ignored: dict[str, int]

    def lookup(self) -> dict[tuple[str, int, str], StageCalibration]:
        return {s.key: s for s in self.stages}

    @property
    def admitted(self) -> list[StageCalibration]:
        return [s for s in self.stages if s.admitted]


def _separation(signal: str, clean: dict[int, list[Record]], awful: dict[int, list[Record]], pen: Penaliser,
                st: Settings, label: tuple) -> Separation:
    sig = SIGNALS[signal]
    pairs = []
    for s in sorted(set(clean) & set(awful)):
        if sig.kind == "cost":
            a = _m(pen.log(r, signal) for r in awful[s])
            c = _m(pen.log(r, signal) for r in clean[s])
        else:
            a = _m(pen.value(r, signal) for r in awful[s])
            c = _m(pen.value(r, signal) for r in clean[s])
        if a is not None and c is not None:
            pairs.append((a, c))
    n = len(pairs)
    if n == 0:
        none = stats.undefined_estimate(0, st.conf, "pairs", "no paired values")
        return Separation(signal, sig.label, sig.unit, sig.kind, 0, none, 1.0 if sig.kind == "cost" else 0.0,
                          None if sig.kind == "cost" else none, none, False, f"{sig.label}: no paired values.")

    def dz(d: list[float]) -> float | None:
        k = len(d)
        if k < 2:
            return None
        m = math.fsum(d) / k
        v = math.fsum((x - m) ** 2 for x in d) / (k - 1)
        return m / math.sqrt(v) if v > 0 else None

    if sig.kind == "cost":
        diffs = [a - c for a, c in pairs]

        def stat(ss):
            d = ss[0]["p"]
            return (math.fsum(d) / len(d), dz(d))
        point, iv = stats.bootstrap([{"p": diffs}], stat, **st.boot("sep", signal, *label))
        eff, dzz = stats.make_estimates(point, iv, n=n, conf=st.conf, resamples=st.n_resamples, unit="pairs",
                                        transforms=[EXP, None])
        null = 1.0
        rom = None
        detected, text = judge(f"{sig.label} awful/clean", eff, null, st.min_n, "ratio")
    else:
        def stat(ss):
            p = ss[0]["p"]
            d = [a - c for a, c in p]
            ma, mc = stats.mean([a for a, _ in p]), stats.mean([c for _, c in p])
            r = (ma / mc) if mc > 0 else (math.inf if ma > 0 else None)
            return (stats.mean(d), r, dz(d))
        point, iv = stats.bootstrap([{"p": pairs}], stat, **st.boot("sep", signal, *label))
        eff, rom, dzz = stats.make_estimates(point, iv, n=n, conf=st.conf, resamples=st.n_resamples, unit="pairs")
        null = 0.0
        detected, text = judge(f"{sig.label} awful minus clean", eff, null, st.min_n, "diff")
    return Separation(signal, sig.label, sig.unit, sig.kind, n, eff, null, rom, dzz, detected, text)


def calibrate(records: Sequence[Record], pen: Penaliser, st: Settings) -> CalibrationResult:
    """Admission per (ladder, checkpoint, probe agent) from calibrate-protocol records."""
    ignored: Counter = Counter()
    groups: dict[tuple, dict[str, list[Record]]] = defaultdict(lambda: {"clean": [], "awful": []})
    for r in records:
        if r.protocol != "calibrate":
            continue
        if r.role != "probe":
            ignored["role is not probe"] += 1
        elif r.parent_kind != "anchor" or r.parent_anchor not in ("clean", "awful"):
            ignored["parent is not a clean or awful anchor"] += 1
        elif r.scheme != "none":
            ignored["scheme is not none (admission uses the bare code only)"] += 1
        else:
            groups[r.stage_key][r.parent_anchor].append(r)

    out = []
    for key in sorted(groups):
        ladder, cp, agent = key
        cl, aw = groups[key]["clean"], groups[key]["awful"]
        cs, as_ = by_seed(cl), by_seed(aw)
        cu = {s: u for s, rs in cs.items() if (u := unit_of(rs, pen)) is not None}
        au = {s: u for s, rs in as_.items() if (u := unit_of(rs, pen)) is not None}
        paired = sorted(set(cu) & set(au))
        pairs = [(au[s], cu[s]) for s in paired]
        n = len(pairs)
        label = ("cal", ladder, cp, agent)

        # one unit per paired seed: (ln effort diff, ln loc_before diff, ln effort-per-line diff)
        pair_diffs = [(a[0] - c[0], _diff(a[1], c[1]), _diff(a[2], c[2])) for a, c in pairs]

        def stat(ss):
            p = ss[0]["p"]
            return (math.fsum(u[0] for u in p) / len(p), _m(u[1] for u in p), _m(u[2] for u in p))

        if n:
            point, iv = stats.bootstrap([{"p": pair_diffs}], stat, **st.boot(*label))
            ratio, size, adj = stats.make_estimates(point, iv, n=n, conf=st.conf, resamples=st.n_resamples,
                                                    unit="pairs", transforms=[EXP, EXP, EXP])
        else:
            ratio = size = adj = stats.undefined_estimate(0, st.conf, "pairs", "no seed has runs on both anchors")
        diffs = [a[0] - c[0] for a, c in pairs]
        sd_ = stats.sd(diffs)
        n_req_t = stats.required_n(sd_, st.target_ratio, conf=st.conf, power=st.power) if sd_ is not None else None
        n_req_o = (stats.required_n(sd_, ratio.point, conf=st.conf, power=st.power)
                   if sd_ is not None and ratio.point and ratio.point > 1 else None)
        mdr = stats.min_detectable_ratio(sd_, n, conf=st.conf, power=st.power) if sd_ is not None else None
        rc, ra = clean_rate(cl, st.conf), clean_rate(aw, st.conf)
        verdict, reason = _verdict(n, rc, ratio, n_req_t, st)
        sep = [_separation(s, cs, as_, pen, st, label) for s in COST_SIGNALS + COUNT_SIGNALS]
        _, stmt = judge("Penalised effort awful/clean", ratio, 1.0, st.min_n)
        out.append(StageCalibration(
            ladder, cp, agent, len(cl), len(aw), n,
            sorted(set(cu) - set(au)), sorted(set(au) - set(cu)),
            sum(1 for rs in list(cs.values()) + list(as_.values()) if len(rs) > 1),
            rc, ra, ratio, size, adj, sd_, n_req_t, n_req_o, mdr, verdict, reason, stmt, sep, cu, au))
    return CalibrationResult(out, dict(ignored))


def _verdict(n: int, rc: Rate, ratio: Estimate, n_req: int | None, st: Settings) -> tuple[str, str]:
    """admitted | too_hard | insensitive | underpowered. See docs/METRICS.md, "Admission"."""
    pct = int(round(st.conf * 100))
    if n < st.min_n:
        need = max(st.min_n, n_req or 0)
        return "underpowered", (f"{n} paired seed(s), fewer than the minimum {st.min_n}; run at least {need} "
                                f"(clean-anchor clean rate so far {fmt_x(rc.rate)}).")
    if rc.rate is None or rc.rate < st.min_clean_rate:
        return "too_hard", (f"the probe ends clean on the clean anchor in {rc.k}/{rc.n} runs "
                            f"({fmt_x(rc.rate)} < {st.min_clean_rate}); a cost measure needs a solvable stage.")
    if ratio.has_interval and ratio.lo > 1.0:
        return "admitted", (f"awful costs {fmt_est(ratio, 2, 'x')} the clean anchor ({pct}% interval above 1) "
                            f"and the clean anchor is solved cleanly in {rc.k}/{rc.n} runs.")
    if ratio.has_interval and ratio.hi < st.target_ratio:
        rev = " The awful anchor is, if anything, cheaper." if ratio.hi < 1.0 else ""
        return "insensitive", (f"solvable, but the {pct}% interval {fmt_est(ratio, 2, 'x')} rules out a "
                               f"separation of {st.target_ratio}x or more.{rev}")
    if n_req is not None and n < n_req:
        return "underpowered", (f"interval {fmt_est(ratio, 2, 'x')} is too wide to decide; at the observed "
                                f"variance about {n_req} paired seeds are needed to detect {st.target_ratio}x "
                                f"(have {n}).")
    return "insensitive", (f"solvable, enough seeds for the target {st.target_ratio}x, and still no separation "
                           f"({fmt_est(ratio, 2, 'x')}).")


# ------------------------------------------------------------------------------- candidates: ECR, XI


@dataclass
class CandidateStage:
    ladder: str
    checkpoint: int
    kind: str | None
    n_snapshots: int
    n_runs: int
    clean_rate: Rate
    entry_passing: Rate
    calibration: str  # the stage's calibration verdict, or "no calibration"
    ecr: Estimate
    size_ratio: Estimate
    size_adjusted_ecr: Estimate
    xi: Estimate | None
    xi_note: str


@dataclass
class CandidateScore:
    author: str
    probe: str
    scheme: str
    stages: list[CandidateStage]
    n_admitted_stages: int
    xi: Estimate | None
    xi_note: str
    xi_by_entry: dict[str, Estimate | None]
    xi_by_kind: dict[str, Estimate | None]
    ecr_admitted: Estimate | None
    statement: str


def _xi_estimate(strata_spec: list[tuple[list[Unit], list[tuple[Unit, Unit]]]], st: Settings, label: tuple
                 ) -> tuple[Estimate, list[Estimate]]:
    """Mean XI over stages plus per-stage XI. ``strata_spec``: per stage (candidate units, anchor pairs)."""
    strata = [{"cand": cu, "anchors": ap} for cu, ap in strata_spec]

    def xi_of(s) -> float | None:
        la = stats.mean([a[0] for _, a in s["anchors"]])
        lc = stats.mean([c[0] for c, _ in s["anchors"]])
        lk = stats.mean([u[0] for u in s["cand"]])
        den = la - lc
        return None if den <= 0 else 100.0 * (la - lk) / den

    def stat(ss):
        xs = [xi_of(s) for s in ss]
        return (_mean_of(xs), *xs)

    point, iv = stats.bootstrap(strata, stat, **st.boot("xi", *label))
    n = sum(len(cu) for cu, _ in strata_spec)
    ests = stats.make_estimates(point, iv, n=n, conf=st.conf, resamples=st.n_resamples, unit="snapshots")
    for j, (cu, _) in enumerate(strata_spec):
        e = ests[j + 1]
        ests[j + 1] = Estimate(e.point, e.lo, e.hi, len(cu), e.conf, e.resamples, "snapshots", e.note)
    return ests[0], ests[1:]


def xi_placement(xi: Estimate, min_n: int) -> str:
    """Where an XI interval puts the candidate relative to the anchors (0 = awful, 100 = clean)."""
    if not xi.has_interval:
        return "no interval, so it cannot be placed"
    if xi.n < min_n:
        return f"fewer than {min_n} snapshots, so it cannot be placed"
    has0, has100 = xi.lo <= 0 <= xi.hi, xi.lo <= 100 <= xi.hi
    if has0 and has100:
        return "the interval spans both anchors, so it cannot be placed"
    if has100:
        return "not distinguishable from the clean anchor"
    if has0:
        return "not distinguishable from the awful anchor"
    if xi.lo > 100:
        return "cheaper to extend than the clean anchor"
    if xi.hi < 0:
        return "more expensive to extend than the awful anchor"
    return "between the anchors, distinguishable from both"


def candidates(records: Sequence[Record], pen: Penaliser, cal: CalibrationResult, st: Settings,
               kinds: dict[tuple[str, int], str] | None = None) -> list[CandidateScore]:
    """ECR and XI for each author's snapshots, read through the probe protocol's forked probe runs."""
    kinds = kinds or {}
    look = cal.lookup()
    groups: dict[tuple, dict[tuple, dict[str, list[Record]]]] = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    for r in records:
        if r.protocol == "probe" and r.role == "probe" and r.author:
            snap = r.parent_episode or r.parent_snapshot or r.episode_id
            groups[(r.author, r.agent_id, r.scheme)][(r.ladder, r.checkpoint)][snap].append(r)

    out = []
    for (author, probe, scheme) in sorted(groups):
        stages_in = groups[(author, probe, scheme)]
        stage_rows: list[CandidateStage] = []
        xi_inputs: list[tuple[tuple[str, int], list[tuple[Unit, bool | None]], list[tuple[Unit, Unit]]]] = []
        for (ladder, cp) in sorted(stages_in):
            snaps = stages_in[(ladder, cp)]
            cand_units: list[tuple[Unit, bool | None]] = []
            for sid in sorted(snaps):
                u = unit_of(snaps[sid], pen)
                if u is not None:
                    entry = next((r.entry_passing for r in snaps[sid] if r.entry_passing is not None), None)
                    cand_units.append((u, entry))
            runs = [r for rs in snaps.values() for r in rs]
            calib = look.get((ladder, cp, probe))
            ent = [u[1] for u in cand_units if u[1] is not None]
            label = ("ecr", author, probe, scheme, ladder, cp)
            if calib and calib._clean_units and cand_units:
                cu_list = [u for u, _ in cand_units]

                def stat(ss):
                    c, k = ss[0]["clean"], ss[0]["cand"]
                    return (stats.mean([u[0] for u in k]) - stats.mean([u[0] for u in c]),
                            _diff(_m(u[1] for u in k), _m(u[1] for u in c)),
                            _diff(_m(u[2] for u in k), _m(u[2] for u in c)))

                point, iv = stats.bootstrap([{"cand": cu_list, "clean": list(calib._clean_units.values())}], stat,
                                            **st.boot(*label))
                ecr, size, adj = stats.make_estimates(point, iv, n=len(cu_list), conf=st.conf,
                                                      resamples=st.n_resamples, unit="snapshots",
                                                      transforms=[EXP, EXP, EXP])
            else:
                why = "no calibration runs for this probe at this stage" if not calib else "no usable runs"
                ecr = size = adj = stats.undefined_estimate(len(cand_units), st.conf, "snapshots", why)
            admitted = bool(calib and calib.admitted)
            note = "" if admitted else (f"stage not admitted ({calib.verdict})" if calib else "stage not calibrated")
            stage_rows.append(CandidateStage(
                ladder, cp, kinds.get((ladder, cp)), len(cand_units), len(runs), clean_rate(runs, st.conf),
                wilson(sum(ent), len(ent), st.conf), calib.verdict if calib else "no calibration",
                ecr, size, adj, None, note))
            if admitted and cand_units:
                xi_inputs.append(((ladder, cp), cand_units, calib.anchor_pairs()))

        n_adm = len(xi_inputs)
        label = (author, probe, scheme)
        xi_by_entry: dict[str, Estimate | None] = {}
        xi_by_kind: dict[str, Estimate | None] = {}
        ecr_adm = None
        if n_adm == 0:
            xi = None
            xi_note = (f"refused: none of this candidate's stages is admitted for probe {probe}; "
                       f"an XI on unadmitted stages would measure noise or difficulty, not structure.")
        else:
            xi, per = _xi_estimate([([u for u, _ in cu], ap) for _, cu, ap in xi_inputs], st, label)
            xi_note = f"mean over {n_adm} admitted stage(s)"
            row_for = {(r.ladder, r.checkpoint): r for r in stage_rows}
            for (stage, _, _), e in zip(xi_inputs, per):
                row_for[stage].xi = e
            for flag, name in ((True, "entry_passing"), (False, "entry_failing")):
                spec = [([u for u, en in cu if en is flag], ap) for _, cu, ap in xi_inputs]
                spec = [s for s in spec if s[0]]
                xi_by_entry[name] = _xi_estimate(spec, st, label + (name,))[0] if spec else None
            if kinds:
                for kind in sorted({kinds.get(s) for s, _, _ in xi_inputs if kinds.get(s)}):
                    spec = [([u for u, _ in cu], ap) for s, cu, ap in xi_inputs if kinds.get(s) == kind]
                    xi_by_kind[kind] = _xi_estimate(spec, st, label + ("kind", kind))[0]
            # geometric-mean ECR across admitted stages, equal weight per stage
            strata = [{"cand": [u for u, _ in cu], "clean": [c for c, _ in ap]} for _, cu, ap in xi_inputs]

            def stat(ss):
                return _mean_of([stats.mean([u[0] for u in s["cand"]]) - stats.mean([u[0] for u in s["clean"]])
                                 for s in ss])

            point, iv = stats.bootstrap(strata, stat, **st.boot("ecr-adm", *label))
            ecr_adm = stats.make_estimates(point, iv, n=sum(len(s["cand"]) for s in strata), conf=st.conf,
                                           resamples=st.n_resamples, unit="snapshots", transforms=[EXP])[0]
        if xi is None:
            statement = f"{author} (probe {probe}): XI not reported. {xi_note}"
        else:
            pct = int(round(st.conf * 100))
            where = xi_placement(xi, st.min_n)
            statement = (f"{author} (probe {probe}): XI {fmt_est(xi, 1)} ({pct}% interval, {n_adm} admitted "
                         f"stage(s), {xi.n} snapshots): {where}.")
        out.append(CandidateScore(author, probe, scheme, stage_rows, n_adm, xi, xi_note, xi_by_entry, xi_by_kind,
                                  ecr_adm, statement))
    return out


# ------------------------------------------------------------------------------- solo-probe gap


@dataclass
class GapStage:
    ladder: str
    checkpoint: int
    n_pairs: int
    raw_gap: Estimate
    normalised_gap: Estimate | None


@dataclass
class GapResult:
    author: str
    probe: str
    stages: list[GapStage]
    raw_gap: Estimate
    normalised_gap: Estimate | None
    note: str
    statement: str


def solo_probe_gap(records: Sequence[Record], pen: Penaliser, cal: CalibrationResult, st: Settings) -> list[GapResult]:
    """Author's own cost on its snapshot vs the probe's cost on the same snapshot, each over its clean anchor."""
    look = cal.lookup()
    probes_by_parent: dict[str, list[Record]] = defaultdict(list)
    for r in records:
        if r.protocol == "probe" and r.role == "probe" and r.parent_episode:
            probes_by_parent[r.parent_episode].append(r)
    groups: dict[tuple, dict[tuple, list[tuple[float, float]]]] = defaultdict(lambda: defaultdict(list))
    for a in records:
        if a.protocol != "probe" or a.role != "author" or not a.parent_episode:
            continue
        la = pen.log(a)
        kids = [p for p in probes_by_parent.get(a.parent_episode, []) if p.checkpoint == a.checkpoint]
        for probe in sorted({p.agent_id for p in kids}):
            lp = _m(pen.log(p) for p in kids if p.agent_id == probe)
            if la is not None and lp is not None:
                groups[(a.agent_id, probe)][(a.ladder, a.checkpoint)].append((la, lp))
    out = []
    for (author, probe) in sorted(groups):
        stages_d = groups[(author, probe)]
        keys = sorted(stages_d)
        label = ("gap", author, probe)
        raw = stats.paired_log_ratio([stages_d[k] for k in keys], unit="snapshots", **st.boot(*label))
        rows = [GapStage(l, c, len(stages_d[(l, c)]),
                         stats.paired_log_ratio([stages_d[(l, c)]], unit="snapshots", **st.boot(*label, l, c)), None)
                         for (l, c) in keys]
        missing = [k for k in keys if not (look.get((k[0], k[1], author)) and look.get((k[0], k[1], probe)))]
        norm = None
        if missing:
            note = (f"not normalised: no clean-anchor calibration for both agents at "
                    f"{', '.join(f'{l}/cp{c}' for l, c in missing)}; the raw gap mixes code quality with the two "
                    f"agents' general efficiency.")
        else:
            note = "normalised by each agent's own clean-anchor cost at the stage"
            strata = [{"p": stages_d[k], "ca": list(look[(k[0], k[1], author)]._clean_units.values()),
                       "cp": list(look[(k[0], k[1], probe)]._clean_units.values())} for k in keys]

            def stat(ss):
                per = [stats.mean([a - b for a, b in s["p"]]) - (stats.mean([u[0] for u in s["ca"]])
                                                                 - stats.mean([u[0] for u in s["cp"]])) for s in ss]
                return (stats.mean(per), *per)

            point, iv = stats.bootstrap(strata, stat, **st.boot("gapn", *label))
            ests = stats.make_estimates(point, iv, n=raw.n, conf=st.conf, resamples=st.n_resamples,
                                        unit="snapshots", transforms=[EXP] * len(point))
            norm = ests[0]
            for row, e in zip(rows, ests[1:]):
                row.normalised_gap = Estimate(e.point, e.lo, e.hi, row.n_pairs, e.conf, e.resamples, e.unit)
        _, stmt = judge(f"{author} own cost / probe {probe} cost" + (" (normalised)" if norm else " (raw)"),
                        norm or raw, 1.0, st.min_n)
        out.append(GapResult(author, probe, rows, raw, norm, note, stmt))
    return out


# ------------------------------------------------------------------------------------------ growth


@dataclass
class Trajectory:
    root: str
    seed: int
    points: list[tuple[int, float, int | None]]  # (checkpoint, ln penalised effort, loc_before)
    slope_stage: float | None
    slope_loc: float | None


@dataclass
class GrowthResult:
    curve: str  # "author" (the solo curve) | "probe" (probe costs on the author's snapshots)
    agent: str
    probe: str | None
    scheme: str
    protocol: str
    ladder: str
    n_trajectories: int
    growth_per_stage: Estimate  # exp(mean slope of ln effort on stage index)
    loc_elasticity: Estimate  # mean slope of ln effort on ln loc_before
    curve_points: list[dict[str, Any]]
    statement: str
    _trajectories: list[Trajectory] = field(default_factory=list, repr=False)


def ols_slope(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) < 2:
        return None
    mx, my = stats.mean(xs), stats.mean(ys)
    sxx = math.fsum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return None
    return math.fsum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx


def _slopes(points: list[tuple[int, float, int | None]]) -> tuple[float | None, float | None]:
    s1 = ols_slope([p[0] for p in points], [p[1] for p in points])
    lp = [(math.log(p[2]), p[1]) for p in points if p[2] and p[2] > 0]
    s2 = ols_slope([x for x, _ in lp], [y for _, y in lp])
    return s1, s2


def trajectories(records: Sequence[Record]) -> tuple[list[list[Record]], list[str]]:
    """Author chains: each starts at an author episode with an empty parent and follows author children."""
    warnings = []
    kids: dict[str, list[Record]] = defaultdict(list)
    roots = []
    for r in records:
        if r.role != "author":
            continue
        if r.parent_kind == "empty" or (r.parent_kind is None and r.parent_episode is None):
            roots.append(r)
        elif r.parent_episode:
            kids[r.parent_episode].append(r)
    chains = []
    branched = 0
    for root in sorted(roots, key=lambda r: (r.ladder, r.agent_id, r.scheme, r.protocol, r.seed, r.episode_id)):
        chain, cur, seen = [root], root, {root.episode_id}
        while kids.get(cur.episode_id):
            nxt = sorted(kids[cur.episode_id], key=lambda r: r.episode_id)
            if len(nxt) > 1:
                branched += 1
            cur = nxt[0]
            if cur.episode_id in seen:
                break
            seen.add(cur.episode_id)
            chain.append(cur)
        chains.append(chain)
    if branched:
        warnings.append(f"{branched} author episode(s) had more than one author child; the first by episode id "
                        f"was followed and the others are not in any growth trajectory.")
    return chains, warnings


def growth(records: Sequence[Record], pen: Penaliser, st: Settings) -> tuple[list[GrowthResult], list[str]]:
    chains, warnings = trajectories(records)
    probes_by_parent: dict[str, list[Record]] = defaultdict(list)
    for r in records:
        if r.role == "probe" and r.parent_episode:
            probes_by_parent[r.parent_episode].append(r)
    buckets: dict[tuple, list[Trajectory]] = defaultdict(list)
    curves: dict[tuple, dict[int, list[float]]] = defaultdict(lambda: defaultdict(list))
    for chain in chains:
        root = chain[0]
        pts = [(r.checkpoint, l, r.loc_before) for r in chain if (l := pen.log(r)) is not None]
        key = ("author", root.agent_id, None, root.scheme, root.protocol, root.ladder)
        s1, s2 = _slopes(pts)
        buckets[key].append(Trajectory(root.episode_id, root.seed, pts, s1, s2))
        for cp, l, _ in pts:
            curves[key][cp].append(l)
        by_probe: dict[str, list[tuple[int, float, int | None]]] = defaultdict(list)
        for e in chain:
            kids = probes_by_parent.get(e.episode_id, [])
            for probe in sorted({k.agent_id for k in kids}):
                ks = [k for k in kids if k.agent_id == probe]
                l = _m(pen.log(k) for k in ks)
                if l is not None:
                    by_probe[probe].append((ks[0].checkpoint, l, ks[0].loc_before))
        for probe, ppts in by_probe.items():
            pkey = ("probe", root.agent_id, probe, root.scheme, root.protocol, root.ladder)
            s1, s2 = _slopes(ppts)
            buckets[pkey].append(Trajectory(root.episode_id, root.seed, ppts, s1, s2))
            for cp, l, _ in ppts:
                curves[pkey][cp].append(l)
    out = []
    for key in sorted(buckets, key=lambda k: tuple("" if x is None else str(x) for x in k)):
        curve, agent, probe, scheme, protocol, ladder = key
        trajs = buckets[key]
        units = [(t.slope_stage, t.slope_loc) for t in trajs]

        def stat(ss):
            u = ss[0]["t"]
            return (_m(a for a, _ in u), _m(b for _, b in u))

        point, iv = stats.bootstrap([{"t": units}], stat, **st.boot("growth", *map(str, key)))
        g, e = stats.make_estimates(point, iv, n=len(trajs), conf=st.conf, resamples=st.n_resamples,
                                    unit="trajectories", transforms=[EXP, None])
        cps = []
        for cp in sorted(curves[key]):
            ls = curves[key][cp]
            cps.append({"checkpoint": cp, "n": len(ls), "geomean_effort": math.exp(stats.mean(ls))})
        who = f"{agent} solo curve" if curve == "author" else f"probe {probe} on {agent}'s snapshots"
        _, stmt = judge(f"{who} ({ladder}, {protocol}, scheme {scheme}): growth per stage", g, 1.0, st.min_n)
        out.append(GrowthResult(curve, agent, probe, scheme, protocol, ladder, len(trajs), g, e, cps, stmt, trajs))
    return out, warnings


# ------------------------------------------------------------------------------- arm comparisons


def scheme_parts(scheme: str) -> tuple[bool, str, bool]:
    """``stale:notes+precedence`` -> (True, "notes", True)."""
    if scheme.startswith("stale:"):
        rest = scheme[len("stale:"):]
        prec = rest.endswith("+precedence")
        return True, (rest[: -len("+precedence")] if prec else rest), prec
    return False, scheme, False


def resolve_base(rec: Record, index: dict[str, Record], depth: int = 0) -> str | None:
    """The anchor (clean/awful) a snapshot ultimately came from, following parent episodes."""
    if rec.parent_kind == "anchor":
        return rec.parent_anchor
    if rec.parent_episode and rec.parent_episode in index and depth < 50:
        return resolve_base(index[rec.parent_episode], index, depth + 1)
    return None


@dataclass
class ArmStage:
    stage: str
    n_pairs: int
    seeds_a_only: list[int]
    seeds_b_only: list[int]
    clean_rate_a: Rate
    clean_rate_b: Rate
    ratio: Estimate
    size_ratio: Estimate


@dataclass
class ArmComparison:
    a: str
    b: str
    signal: str
    stages: list[ArmStage]
    ratio: Estimate  # geometric-mean ratio a/b, equal weight per stage
    size_ratio: Estimate  # loc_before a/b
    size_adjusted_ratio: Estimate  # (cost per entry line) a/b
    diff_b_minus_a: Estimate  # mean paired difference in raw signal units (b - a), equal weight per stage
    detected: bool
    statement: str
    _strata: list[list[tuple]] = field(default_factory=list, repr=False)


ArmIndex = dict[tuple, dict[str, dict[int, list[Record]]]]


def build_index(recs: Iterable[Record], stage_fn: Callable[[Record], tuple], arm_fn: Callable[[Record], str]) -> ArmIndex:
    idx: ArmIndex = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    for r in recs:
        idx[stage_fn(r)][arm_fn(r)][r.seed].append(r)
    return idx


def stage_label(k: tuple) -> str:
    return "/".join("-" if x is None else (f"cp{x}" if isinstance(x, int) else str(x)) for x in k)


def compare_arms(idx: ArmIndex, a: str, b: str, pen: Penaliser, st: Settings, what: str,
                 signal: str = "effort") -> ArmComparison | None:
    """Paired by seed within each stage; stages weighted equally. ``None`` when no stage has both arms."""
    sig = SIGNALS[signal]
    rows: list[ArmStage] = []
    strata: list[list[tuple]] = []
    for k in sorted(idx, key=lambda t: tuple("" if x is None else str(x) for x in t)):
        arms = idx[k]
        if a not in arms or b not in arms:
            continue
        sa, sb = arms[a], arms[b]
        units = []
        for s in sorted(set(sa) & set(sb)):
            ua, ub = unit_of(sa[s], pen, signal), unit_of(sb[s], pen, signal)
            va = _m(pen.value(r, signal) for r in sa[s])
            vb = _m(pen.value(r, signal) for r in sb[s])
            if ua is not None and ub is not None and va is not None and vb is not None:
                units.append((ua, ub, va, vb))
        if not units:
            continue
        strata.append(units)
        label = ("arm", what, a, b, signal, stage_label(k))
        r_est = stats.paired_log_ratio([[(ua[0], ub[0]) for ua, ub, _, _ in units]], **st.boot(*label))
        sizes = [(ua[1], ub[1]) for ua, ub, _, _ in units if ua[1] is not None and ub[1] is not None]
        s_est = (stats.paired_log_ratio([sizes], **st.boot(*label, "size")) if sizes
                 else stats.undefined_estimate(0, st.conf, "pairs", "no loc_before"))
        all_a = [r for rs in sa.values() for r in rs]
        all_b = [r for rs in sb.values() for r in rs]
        rows.append(ArmStage(stage_label(k), len(units), sorted(set(sa) - set(sb)), sorted(set(sb) - set(sa)),
                             clean_rate(all_a, st.conf), clean_rate(all_b, st.conf), r_est, s_est))
    if not strata:
        return None

    def stat(ss):
        r = [stats.mean([ua[0] - ub[0] for ua, ub, _, _ in s["p"]]) for s in ss]
        z = [_m(_diff(ua[1], ub[1]) for ua, ub, _, _ in s["p"]) for s in ss]
        j = [_m(_diff(ua[2], ub[2]) for ua, ub, _, _ in s["p"]) for s in ss]
        d = [stats.mean([vb - va for _, _, va, vb in s["p"]]) for s in ss]
        return (stats.mean(r), _mean_of(z), _mean_of(j), stats.mean(d))

    point, iv = stats.bootstrap([{"p": s} for s in strata], stat, **st.boot("arms", what, a, b, signal))
    n = sum(len(s) for s in strata)
    ratio, size, adj, diff = stats.make_estimates(point, iv, n=n, conf=st.conf, resamples=st.n_resamples,
                                                  unit="pairs", transforms=[EXP, EXP, EXP, None])
    detected, stmt = judge(f"{what}: {sig.label} {a} / {b}", ratio, 1.0, st.min_n)
    return ArmComparison(a, b, signal, rows, ratio, size, adj, diff, detected, stmt, strata)


# --------------------------------------------------------------------------------------- context


@dataclass
class SchemeResult:
    protocol: str
    scheme: str
    base_anchor: str | None
    vs_none: ArmComparison | None  # probe cost, scheme / none
    saving: Estimate | None  # mean probe cost (none - scheme) per handoff, effort units
    upkeep: Estimate | None  # frozen: mean scribe effort; living: mean author cost (scheme - none)
    upkeep_source: str
    net_saving: Estimate | None
    break_even: Estimate | None
    break_even_statement: str
    author_vs_none: ArmComparison | None  # living only: author cost, scheme / none
    stale_vs_none: ArmComparison | None
    stale_vs_fresh: ArmComparison | None
    adoption: Rate | None
    doc_tokens: Estimate | None
    injected_tokens: Estimate | None
    reference_rot_docs: Estimate | None  # rot of the docs as written (scribe / author output)
    reference_rot_probe: Estimate | None  # rot in the probe's result snapshot
    scribe_regression_rate: Rate | None
    notes: list[str]


def _median_est(values: list[float], st: Settings, label: tuple, unit: str) -> Estimate | None:
    if not values:
        return None
    point, iv = stats.bootstrap([{"v": values}], lambda ss: stats.median(ss[0]["v"]), **st.boot(*label))
    return stats.make_estimates(point, iv, n=len(values), conf=st.conf, resamples=st.n_resamples, unit=unit)[0]


def _mean_est(values: list[float], st: Settings, label: tuple, unit: str) -> Estimate | None:
    if not values:
        return None
    point, iv = stats.bootstrap([{"v": values}], lambda ss: stats.mean(ss[0]["v"]), **st.boot(*label))
    return stats.make_estimates(point, iv, n=len(values), conf=st.conf, resamples=st.n_resamples, unit=unit)[0]


def _economics(saving_strata: list[list[tuple]], upkeep_strata: list[list[float]], st: Settings, label: tuple
               ) -> tuple[Estimate, Estimate | None, Estimate | None, Estimate | None, str]:
    """Saving per handoff (from paired probe units), upkeep, net saving, break-even handoffs."""
    strata = [{"sv": s} for s in saving_strata] + [{"up": u} for u in upkeep_strata]

    def stat(ss):
        sv = [stats.mean([vb - va for _, _, va, vb in s["sv"]]) for s in ss if "sv" in s]
        up = [stats.mean(s["up"]) for s in ss if "up" in s]
        saving = stats.mean(sv)
        upkeep = stats.mean(up) if up else None
        net = None if upkeep is None else saving - upkeep
        if upkeep is None:
            be = None
        elif saving <= 0:
            be = math.inf
        else:
            be = max(upkeep, 0.0) / saving
        return (saving, upkeep, net, be)

    point, iv = stats.bootstrap(strata, stat, require=["sv"], **st.boot("econ", *label))
    n = sum(len(s) for s in saving_strata)
    saving, upkeep, net, be = stats.make_estimates(point, iv, n=n, conf=st.conf, resamples=st.n_resamples,
                                                   unit="pairs")
    if not upkeep_strata:
        return saving, None, None, None, "Break-even not computable: no upkeep records."
    n_up = sum(len(u) for u in upkeep_strata)
    upkeep = Estimate(upkeep.point, upkeep.lo, upkeep.hi, n_up, upkeep.conf, upkeep.resamples, "upkeep records")
    if not (saving.has_interval and saving.lo > 0 and saving.n >= st.min_n):
        be = Estimate(math.inf, be.lo, be.hi, be.n, be.conf, be.resamples, be.unit,
                      "infinite: the saving's interval includes zero or is negative")
        text = (f"Break-even: never. The saving per handoff {fmt_est(saving, 0)} effort is not detected above "
                f"zero (n={saving.n} pairs), so the scheme's upkeep {fmt_est(upkeep, 0)} is not repaid.")
    else:
        text = (f"Break-even after {fmt_est(be, 1)} handoffs: upkeep {fmt_est(upkeep, 0)} effort, "
                f"saving {fmt_est(saving, 0)} effort per handoff (n={saving.n} pairs).")
    return saving, upkeep, net, be, text


def context_track(records: Sequence[Record], pen: Penaliser, st: Settings) -> tuple[list[SchemeResult], list[str]]:
    index = {r.episode_id: r for r in records}
    notes: list[str] = []
    results: list[SchemeResult] = []

    for protocol in ("frozen", "living"):
        recs = [r for r in records if r.protocol == protocol]
        if not recs:
            continue
        probes = [r for r in recs if r.role == "probe"]
        authors = [r for r in recs if r.role == "author"]
        scribes = [r for r in recs if r.role == "scribe"]
        base_of = {r.episode_id: resolve_base(r, index) for r in probes} if protocol == "frozen" else {}
        unresolved = sum(1 for v in base_of.values() if v is None)
        if unresolved:
            notes.append(f"{protocol}: {unresolved} probe record(s) could not be traced to a clean or awful "
                         f"anchor; they are grouped under base '-'.")
        pidx = build_index(probes, lambda r: (r.ladder, r.checkpoint, r.agent_id, base_of.get(r.episode_id)),
                           lambda r: r.scheme)
        aidx = build_index(authors, lambda r: (r.ladder, r.checkpoint, r.agent_id), lambda r: r.scheme)
        bases = sorted({k[3] for k in pidx}, key=lambda x: (x is None, x or "")) if probes else [None]
        schemes = sorted({r.scheme for r in recs if r.scheme != "none"})
        for scheme in schemes:
            stale, base_scheme, _ = scheme_parts(scheme)
            for base in (bases if protocol == "frozen" else [None]):
                sub = {k: v for k, v in pidx.items() if protocol == "living" or k[3] == base}
                has_arm = (any(scheme in arms for arms in sub.values())
                           or (protocol == "living" and any(scheme in arms for arms in aidx.values())))
                if not has_arm:
                    continue
                what = f"{protocol}{'/' + base if base else ''} probe"
                vs_none = compare_arms(sub, scheme, "none", pen, st, what)
                author_cmp = (compare_arms(aidx, scheme, "none", pen, st, f"{protocol} author")
                              if protocol == "living" else None)
                stale_none = vs_none if stale else None
                stale_fresh = compare_arms(sub, scheme, base_scheme, pen, st, what) if stale else None
                # upkeep
                upkeep_strata: list[list[float]] = []
                upkeep_source = ""
                if protocol == "frozen":
                    linked: dict[tuple, dict[str, Record]] = defaultdict(dict)
                    n_direct = n_fallback = 0
                    for p in probes:
                        if p.scheme != scheme or base_of.get(p.episode_id) != base:
                            continue
                        par = index.get(p.parent_episode or "") or index.get(p.docs_from_episode or "")
                        if par is not None and par.role == "scribe":
                            linked[(p.ladder, p.checkpoint)][par.episode_id] = par
                            n_direct += 1
                            continue
                        want_cp = p.checkpoint - 1 - (p.stale_by or (1 if stale else 0))
                        for s in scribes:
                            if (s.ladder == p.ladder and s.checkpoint == want_cp and s.scheme in (scheme, base_scheme)
                                    and resolve_base(s, index) == base and s.seed == p.seed):
                                linked[(p.ladder, p.checkpoint)][s.episode_id] = s
                                n_fallback += 1
                    for k in sorted(linked):
                        vals = [v for s in linked[k].values() if (v := raw_value(s, "effort")) is not None]
                        if vals:
                            upkeep_strata.append(vals)
                    upkeep_source = (f"scribe effort ({n_direct} probe(s) linked to their scribe by parent, "
                                     f"{n_fallback} by ladder/checkpoint/scheme/seed)")
                    scribe_recs = [s for k in linked for s in linked[k].values()]
                    scr_reg = wilson(sum(1 for s in scribe_recs if (s.regressions or 0) > 0),
                                     sum(1 for s in scribe_recs if s.regressions is not None), st.conf) \
                        if scribe_recs else None
                    doc_src = scribe_recs
                else:
                    if author_cmp is not None:
                        # each unit is one seed's paired difference: author cost under scheme minus under none
                        upkeep_strata = [[va - vb for _, _, va, vb in s] for s in author_cmp._strata]
                    upkeep_source = "author penalised effort under the scheme minus under none, paired by seed"
                    scr_reg = None
                    doc_src = [a for a in authors if a.scheme == scheme]
                if vs_none is not None:
                    saving, upkeep, net, be, be_text = _economics(vs_none._strata, upkeep_strata, st,
                                                                  (protocol, scheme, str(base)))
                else:
                    saving = net = be = None
                    upkeep = (_mean_est([v for u in upkeep_strata for v in u], st, ("up", protocol, scheme), "records")
                              if upkeep_strata else None)
                    be_text = "Break-even not computable: no probe runs paired with the none arm."
                arm_probes = [p for p in probes if p.scheme == scheme and (protocol == "living" or base_of.get(p.episode_id) == base)]
                readers = arm_probes + ([a for a in authors if a.scheme == scheme] if protocol == "living" else [])
                adopt = [r.adopted for r in readers if r.adopted is not None]
                lab = (protocol, scheme, str(base))
                results.append(SchemeResult(
                    protocol, scheme, base, vs_none, saving, upkeep, upkeep_source, net, be, be_text,
                    author_cmp, stale_none, stale_fresh,
                    wilson(sum(adopt), len(adopt), st.conf) if adopt else None,
                    _median_est([float(r.doc_tokens) for r in doc_src if r.doc_tokens is not None], st,
                                lab + ("doc",), "records"),
                    _median_est([float(r.injected_tokens) for r in arm_probes if r.injected_tokens is not None], st,
                                lab + ("inj",), "probe runs"),
                    _mean_est([r.reference_rot for r in doc_src if r.reference_rot is not None], st,
                              lab + ("rot",), "records"),
                    _mean_est([r.reference_rot for r in arm_probes if r.reference_rot is not None], st,
                              lab + ("rotp",), "probe runs"),
                    scr_reg, []))
                if protocol == "living":
                    break
    return results, notes


# --------------------------------------------------------------------------------------- compare


def compare(records: Sequence[Record], pen: Penaliser, st: Settings, *, by: str, a: str, b: str,
            signal: str = "effort", protocol: str | None = None, role: str | None = None) -> ArmComparison | None:
    """Head-to-head of two agents or two schemes, paired by seed on otherwise identical inputs."""
    index = {r.episode_id: r for r in records}
    recs = [r for r in records if (protocol is None or r.protocol == protocol) and (role is None or r.role == role)]
    if by == "agent":
        recs = [r for r in recs if r.agent_id in (a, b)]

        def parent_id(r: Record) -> str:
            if r.parent_kind == "anchor":
                return f"anchor:{r.parent_anchor}"
            return r.parent_snapshot or r.parent_episode or "empty"

        idx = build_index(recs, lambda r: (r.protocol, r.role, r.ladder, r.checkpoint, parent_id(r), r.scheme),
                          lambda r: r.agent_id)
    elif by == "scheme":
        recs = [r for r in recs if r.scheme in (a, b)]
        idx = build_index(recs, lambda r: (r.protocol, r.role, r.ladder, r.checkpoint, r.agent_id,
                                           resolve_base(r, index)), lambda r: r.scheme)
    else:
        raise ValueError("by must be 'agent' or 'scheme'")
    return compare_arms(idx, a, b, pen, st, f"{by} comparison", signal)


# ------------------------------------------------------------------------------- ladder annotations


# ------------------------------------------------------------------------------------- size axis


@dataclass
class SizePoint:
    """One repository and scheme, frozen protocol: probe cost against `none`, and how much code was read."""
    ladder: str
    scheme: str
    loc: int | None                 # median lines of code in the probes' start trees
    source_bytes: int | None
    n_tasks: int
    vs_none: ArmComparison | None   # probe effort scheme / none, paired by seed within each task
    read_fraction: Estimate | None  # median over the scheme's probes
    files_read: Estimate | None
    stale_by_commits: float | None  # median, writer schemes only
    stale_by_days: float | None


@dataclass
class SizeAxis:
    points: list[SizePoint]
    n_repositories: int
    trend_readable: bool
    statement: str


def size_axis(records: Sequence[Record], pen: Penaliser, st: Settings) -> SizeAxis | None:
    """Scheme saving and read fraction against repository size (frozen probes on repository task sets).

    A repository is a ladder whose id is ``<source>:<repository>``. With fewer than three repositories no trend
    in size can be read, whatever the intervals look like; the table is still given per repository.
    """
    probes = [r for r in records if r.protocol == "frozen" and r.role == "probe" and ":" in r.ladder]
    if not probes:
        return None
    points: list[SizePoint] = []
    for ladder in sorted({r.ladder for r in probes}):
        mine = [r for r in probes if r.ladder == ladder]
        idx = build_index(mine, lambda r: (r.ladder, r.checkpoint, r.agent_id), lambda r: r.scheme)
        locs = sorted(r.loc_before for r in mine if r.loc_before)
        sbytes = sorted(r.source_bytes for r in mine if r.source_bytes)
        for scheme in sorted({r.scheme for r in mine}, key=lambda s: (s != "none", s)):
            rs = [r for r in mine if r.scheme == scheme]
            label = ("size", ladder, scheme)
            fr = [r.read_fraction for r in rs if r.read_fraction is not None]
            fl = [float(r.files_read) for r in rs if r.files_read is not None]
            stale_c = sorted(float(r.stale_by_commits) for r in rs if r.stale_by_commits is not None)
            stale_d = sorted(r.stale_by_days for r in rs if r.stale_by_days is not None)
            points.append(SizePoint(
                ladder, scheme, locs[len(locs) // 2] if locs else None, sbytes[len(sbytes) // 2] if sbytes else None,
                len({r.checkpoint for r in rs}),
                compare_arms(idx, scheme, "none", pen, st, f"{ladder} probe") if scheme != "none" else None,
                _median_est(fr, st, label + ("rf",), "probes"), _median_est(fl, st, label + ("fl",), "probes"),
                stale_c[len(stale_c) // 2] if stale_c else None, stale_d[len(stale_d) // 2] if stale_d else None))
    n_repos = len({p.ladder for p in points})
    readable = n_repos >= 3
    statement = (f"{n_repos} repositories: enough points to look for a trend in size, though each point is one "
                 f"repository and size is confounded with everything else that differs between them."
                 if readable else
                 f"Only {n_repos} repositor{'y' if n_repos == 1 else 'ies'}: no trend in repository size can be read "
                 f"from fewer than 3. The rows below are per-repository results, not a size effect.")
    return SizeAxis(points, n_repos, readable, statement)


def load_ladder_kinds(paths: Iterable[str | Path]) -> tuple[dict[tuple[str, int], str], list[str]]:
    """Stage kinds from ``ladders/<id>/cdb.toml``. ``paths`` may be ladder dirs or a dir of ladders."""
    kinds: dict[tuple[str, int], str] = {}
    warnings: list[str] = []
    for p in map(Path, paths):
        dirs = [p] if (p / "cdb.toml").is_file() else sorted(d for d in p.glob("*") if (d / "cdb.toml").is_file())
        if not dirs:
            warnings.append(f"{p}: no cdb.toml found; stage kinds unavailable from it.")
        for d in dirs:
            try:
                data = tomllib.loads((d / "cdb.toml").read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError) as exc:
                warnings.append(f"{d / 'cdb.toml'}: unreadable ({exc}).")
                continue
            kinds[(d.name, 1)] = "build"
            for name, spec in (data.get("stages") or {}).items():
                if name.startswith("checkpoint_") and isinstance(spec, dict) and isinstance(spec.get("kind"), str):
                    try:
                        kinds[(d.name, int(name.split("_", 1)[1]))] = spec["kind"]
                    except ValueError:
                        warnings.append(f"{d / 'cdb.toml'}: stage name {name!r} has no checkpoint number.")
    return kinds, warnings
