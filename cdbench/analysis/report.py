"""``cdb report``: every number into report.json, the readable version into report.md, charts if possible.

The report never prints a cost ratio without its n and interval, says in words whether each difference
was detected, and states for each table what it measures, what the noise is and what was left out.
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import json
import math
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import ANALYSIS_VERSION, score
from .load import LoadResult, load_runs
from .score import Settings, fmt_est, fmt_x
from .stats import Estimate, Rate


@dataclass
class Analysis:
    inputs: list[str]
    settings: Settings
    load: LoadResult
    penaliser: score.Penaliser
    calibration: score.CalibrationResult
    candidates: list[score.CandidateScore]
    gaps: list[score.GapResult]
    growth: list[score.GrowthResult]
    context: list[score.SchemeResult]
    kinds: dict[tuple[str, int], str]
    warnings: list[str] = field(default_factory=list)
    size: score.SizeAxis | None = None

    @property
    def n_admitted(self) -> int:
        return len(self.calibration.admitted)


def analyse(
    paths: Sequence[str | Path],
    *,
    settings: Settings | None = None,
    allow_synthetic: bool = False,
    penalise_harness_errors: bool = False,
    ladders: Sequence[str | Path] = (),
) -> Analysis:
    st = settings or Settings()
    lr = load_runs(paths, allow_synthetic=allow_synthetic, penalise_harness_errors=penalise_harness_errors)
    return analyse_records(lr, [str(p) for p in paths], st, ladders)


def analyse_records(lr: LoadResult, inputs: list[str], st: Settings, ladders: Sequence[str | Path] = ()) -> Analysis:
    warnings = list(lr.warnings) + lr.notes()
    kinds: dict[tuple[str, int], str] = {}
    if ladders:
        kinds, kw = score.load_ladder_kinds(ladders)
        warnings += kw
    pen = score.Penaliser(lr.records)
    warnings += pen.warnings()
    cal = score.calibrate(lr.records, pen, st)
    for reason, n in sorted(cal.ignored.items()):
        warnings.append(f"calibrate: {n} record(s) not used for admission: {reason}.")
    cands = score.candidates(lr.records, pen, cal, st, kinds)
    gaps = score.solo_probe_gap(lr.records, pen, cal, st)
    grow, gw = score.growth(lr.records, pen, st)
    ctx, cn = score.context_track(lr.records, pen, st)
    size = score.size_axis(lr.records, pen, st)
    return Analysis(inputs, st, lr, pen, cal, cands, gaps, grow, ctx, kinds, warnings + gw + cn, size)


# ------------------------------------------------------------------------------------------- JSON


def jsonable(obj: Any) -> Any:
    if isinstance(obj, (Estimate, Rate, Settings)):
        return jsonable(obj.to_dict())
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: jsonable(getattr(obj, f.name)) for f in dataclasses.fields(obj) if not f.name.startswith("_")}
    if isinstance(obj, float):
        if math.isnan(obj):
            return None
        if math.isinf(obj):
            return "inf" if obj > 0 else "-inf"
        return obj
    if isinstance(obj, dict):
        return {(k if isinstance(k, str) else "/".join(map(str, k)) if isinstance(k, tuple) else str(k)): jsonable(v)
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [jsonable(v) for v in obj]
    return obj


def to_json(a: Analysis) -> dict[str, Any]:
    lr = a.load
    return {
        "analysis_version": ANALYSIS_VERSION,
        "generated_at": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "inputs": a.inputs,
        "experiments": lr.experiments,
        "settings": jsonable(a.settings),
        "interval_method": "expanded percentile bootstrap (Hesterberg 2015), resampling units within stages",
        "records": {
            "loaded": len(lr.records), "files_seen": lr.files_seen, "excluded": lr.exclusion_counts(),
            "excluded_items": {k: v for k, v in lr.excluded.items() if v},
            "synthetic_included": lr.synthetic_included, "allow_synthetic": lr.allow_synthetic,
            "by_protocol": _count(r.protocol for r in lr.records),
        },
        "warnings": a.warnings,
        "admission": {
            "n_stages": len(a.calibration.stages), "n_admitted": a.n_admitted,
            "stages": jsonable(a.calibration.stages), "ignored": a.calibration.ignored,
        },
        "extensibility": {
            "xi_reported": a.n_admitted > 0,
            "candidates": jsonable(a.candidates),
        },
        "solo_probe_gap": jsonable(a.gaps),
        "growth": jsonable(a.growth),
        "context": jsonable(a.context),
        "size_axis": jsonable(a.size),
        "stage_kinds": jsonable(a.kinds),
    }


def _count(it: Iterable[str]) -> dict[str, int]:
    d: dict[str, int] = {}
    for x in it:
        d[x] = d.get(x, 0) + 1
    return dict(sorted(d.items()))


# --------------------------------------------------------------------------------------- markdown


def _rate(r: Rate | None) -> str:
    if r is None or r.n == 0:
        return "n/a"
    return f"{r.k}/{r.n} ({fmt_x(r.rate)})"


def _rate_iv(r: Rate | None) -> str:
    if r is None or r.n == 0:
        return "n/a"
    return f"{fmt_x(r.rate)} [{fmt_x(r.lo)}, {fmt_x(r.hi)}] of {r.n}"


def _x(e: Estimate | None, digits: int = 2) -> str:
    return fmt_est(e, digits, "x")


def _break_even(e: Estimate | None) -> str:
    if e is not None and e.point is not None and math.isinf(e.point):
        return "never"
    return fmt_est(e, 1)


def _n(e: Estimate | None) -> str:
    return "0" if e is None else str(e.n)


def _table(headers: list[str], rows: list[list[str]]) -> list[str]:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    for r in rows:
        out.append("| " + " | ".join(str(c).replace("|", "/") for c in r) + " |")
    return out


def _about(measures: str, noise: str, excluded: str) -> list[str]:
    return [f"*Measures:* {measures}", "", f"*Noise:* {noise}", "", f"*Excluded:* {excluded}", ""]


def render_markdown(a: Analysis) -> str:
    st, lr = a.settings, a.load
    pct = int(round(st.conf * 100))
    L: list[str] = ["# codedocs-bench report", ""]
    L.append(f"Generated {_dt.datetime.now(_dt.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} by analysis "
             f"{ANALYSIS_VERSION}. Experiments: {', '.join(lr.experiments) or 'none found'}.")
    L.append("")
    if lr.synthetic_included:
        L += [f"> **SYNTHETIC RECORDS INCLUDED.** {lr.synthetic_included} record(s) were written by the scripted "
              f"adapter or a test generator, not by a model. Nothing in this report is a measurement of any agent.", ""]
    if not lr.records:
        L += ["> **No records were loaded.** Every section below is empty. Check the experiment paths and the "
              "exclusion counts.", ""]
    if a.calibration.stages and a.n_admitted == 0:
        L += ["> **NO STAGE IS ADMITTED.** The calibration step could not show that the awful anchor is more "
              "expensive to extend than the clean one at any stage, so this run cannot measure code quality. "
              "No extensibility index (XI) is reported.", ""]

    # inputs
    L += ["## Inputs", ""]
    L.append(f"- Records used: **{len(lr.records)}** of {lr.files_seen} record file(s) found.")
    exc = lr.exclusion_counts()
    if exc:
        L.append("- Excluded: " + ", ".join(f"{k} {v}" for k, v in exc.items())
                 + ". (`synthetic`: no model ran; `integrity_excluded`: flagged by the runner's integrity checks; "
                   "`harness_error`: a harness fault, not an agent outcome; the rest are unreadable or unplaceable "
                   "records. Paths are in report.json.)")
    else:
        L.append("- Excluded: none.")
    if lr.records:
        L.append("- By protocol: " + ", ".join(f"{k} {v}" for k, v in _count(r.protocol for r in lr.records).items()) + ".")
    L.append(f"- Intervals: {pct}% expanded percentile bootstrap, {st.n_resamples} resamples, seed {st.seed}, "
             f"resampling seeds (or snapshots, or trajectories) within each stage; pairs are resampled whole.")
    L.append(f"- A difference is called **detected** only when its {pct}% interval excludes \"no difference\" and "
             f"it rests on at least {st.min_n} independent units. Anything else is reported as not detected.")
    L.append("- Failed runs are kept at twice the stage's cap (PAR-2); they are never dropped.")
    if a.warnings:
        L += ["", "Warnings and data notes:", ""] + [f"- {w}" for w in a.warnings]
    L.append("")

    _calibration_md(a, L)
    _extensibility_md(a, L)
    _gap_md(a, L)
    _growth_md(a, L)
    _context_md(a, L)
    _size_md(a, L)
    return "\n".join(L).rstrip() + "\n"


def _pct(e: Estimate | None) -> str:
    if e is None or e.point is None:
        return "-"
    if e.has_interval:
        return f"{e.point * 100:.2f}% [{e.lo * 100:.2f}, {e.hi * 100:.2f}]"
    return f"{e.point * 100:.2f}%"


def _size_md(a: Analysis, L: list[str]) -> None:
    s = a.size
    if s is None:
        return
    L += ["## 6. Repository size", ""]
    L += _about(
        "frozen probes on real repositories (`<source>:<repository>` ladders). Saving: the probe's penalised "
        "effort with the scheme divided by without (`none`), paired by seed within each task, tasks weighted "
        "equally; below 1 the scheme saves effort. Read fraction: bytes of the repository's own source files the "
        "agent read (each line once), over all its source bytes (docs/REPOTASKS.md says what counts as a read).",
        "run-to-run variation; resamples seeds within tasks. Stale: commits and days between the commit the "
        "docs were written at and the task's base commit.",
        "harness errors and integrity-flagged records, as everywhere in this report.")
    L += [f"**{s.statement}**", ""]
    rows = []
    for p in s.points:
        v = p.vs_none
        rows.append([p.ladder.split(":", 1)[1], f"{p.loc:,}" if p.loc else "-", p.scheme, str(p.n_tasks),
                     _x(v.ratio) if v else ("baseline" if p.scheme == "none" else "no pairs"),
                     _n(v.ratio) if v else "-", _pct(p.read_fraction),
                     fmt_est(p.files_read, 0) if p.files_read else "-",
                     "-" if p.stale_by_commits is None else f"{p.stale_by_commits:g} / {p.stale_by_days or 0:g} d"])
    L += _table(["Repository", "Lines", "Scheme", "Tasks", "Effort vs none", "Pairs", "Read fraction (median)",
                 "Files read (median)", "Stale (commits / days)"], rows)
    L.append("")


def _calibration_md(a: Analysis, L: list[str]) -> None:
    st = a.settings
    pct = int(round(st.conf * 100))
    L += ["## 1. Calibration: can the instrument see quality?", ""]
    stages = a.calibration.stages
    if not stages:
        L += ["No calibrate-protocol records. Without calibration no stage is admitted and no XI can be computed.", ""]
        return
    probes = sorted({s.agent for s in stages})
    for p in probes:
        ss = [s for s in stages if s.agent == p]
        counts = _count(s.verdict for s in ss)
        L.append(f"**Probe {p}: {sum(1 for s in ss if s.admitted)} of {len(ss)} stage(s) admitted** "
                 f"({', '.join(f'{k} {v}' for k, v in counts.items())}).")
    L.append("")
    L += _about(
        f"the probe's penalised effort extending the awful anchor divided by extending the clean anchor, as a "
        f"geometric mean over seeds paired by seed. A stage is admitted when the probe ends clean on the clean "
        f"anchor in at least {st.min_clean_rate:.0%} of runs and the {pct}% interval of this ratio lies above 1.",
        "run-to-run variation of the probe at a fixed seed pair; the interval resamples paired seeds. "
        "\"Need n\" is the paired-seed count the power calculator gives for detecting "
        f"{st.target_ratio}x at the observed variance ({pct}% interval, {st.power:.0%} power).",
        "seeds with runs on only one anchor (counted in the Unpaired column) from the ratio, but not from the "
        "clean rates. Calibrate records with a scheme other than none.")
    rows = []
    for s in stages:
        rows.append([f"{s.ladder}/cp{s.checkpoint}", s.agent, f"{s.n_pairs} ({len(s.seeds_clean_only)}+{len(s.seeds_awful_only)})",
                     _rate(s.clean_rate_clean), _rate(s.clean_rate_awful), _x(s.effort_ratio), _x(s.size_ratio),
                     _x(s.size_adjusted_ratio), fmt_x(s.sd_log_diff), str(s.n_required_target or "n/a"),
                     f"**{s.verdict}**"])
    L += _table(["Stage", "Probe", "Pairs (unpaired c+a)", "Clean rate, clean anchor", "Clean rate, awful anchor",
                 "Effort awful/clean", "Size (LOC) awful/clean", "Effort per line awful/clean", "sd ln diff",
                 f"Need n for {st.target_ratio}x", "Verdict"], rows)
    L += ["", "Verdicts:", ""]
    for s in stages:
        L.append(f"- {s.ladder}/cp{s.checkpoint} ({s.agent}): **{s.verdict}**, {s.reason}")
    L.append("")
    L += ["### Which signal separates the anchors", ""]
    L += _about(
        "for each signal, awful against clean on paired seeds. Cost signals (effort, dollars, wall time, tool "
        "calls) are penalised and given as a geometric-mean ratio; count signals (re-reads, lines changed, "
        "legacy touch, regressions) are raw and given as a mean difference. d_z is the mean paired difference "
        "divided by its standard deviation, comparable across signals.",
        "as above; each signal has its own interval.",
        "pairs where the signal is missing on either side (n is per signal).")
    rows = []
    for s in stages:
        for sep in s.separation:
            eff = _x(sep.effect) if sep.kind == "cost" else fmt_est(sep.effect, 2)
            rows.append([f"{s.ladder}/cp{s.checkpoint}", s.agent, sep.label, eff, fmt_est(sep.dz, 2), str(sep.n_pairs),
                         "yes" if sep.detected else "no"])
    L += _table(["Stage", "Probe", "Signal", "Awful vs clean", "d_z", "Pairs", "Detected"], rows)
    summary = {}
    for s in stages:
        for sep in s.separation:
            d = summary.setdefault(sep.label, [0, 0, []])
            d[1] += 1
            d[0] += sep.detected
            if sep.dz.point is not None:
                d[2].append(sep.dz.point)
    L += ["", "Across stages: " + "; ".join(
        f"{k} detected at {v[0]}/{v[1]} (median d_z {fmt_x(sorted(v[2])[len(v[2]) // 2]) if v[2] else 'n/a'})"
        for k, v in sorted(summary.items(), key=lambda kv: (-kv[1][0], kv[0]))) + ".", ""]


def _extensibility_md(a: Analysis, L: list[str]) -> None:
    st = a.settings
    pct = int(round(st.conf * 100))
    L += ["## 2. Extensibility: ECR and XI", ""]
    if not a.candidates:
        L += ["No probe-protocol records (probes forked from an author's snapshots).", ""]
        return
    if a.n_admitted == 0:
        L += ["> **XI refused: zero admitted stages.** The figures below are extension cost ratios on stages the "
              "calibration did not admit. They are not evidence about code quality.", ""]
    else:
        L += _about(
            "XI places the author's snapshots between the anchors on a log scale: 100 is as cheap for the probe "
            "to extend as the clean anchor, 0 as expensive as the awful one, averaged with equal weight over "
            "admitted stages. ECR is probe penalised effort on the snapshots divided by on the clean anchor "
            "(geometric means).",
            "probe run-to-run variation and the author's own variation between seeds: the interval resamples "
            "snapshots (all probe runs on one snapshot move together) and anchor seed pairs, within each stage. "
            "These groups are not paired with each other, so the intervals are wider than calibration's.",
            "stages that are not admitted for this probe (shown in the per-stage table, never in XI).")
        rows = []
        for c in a.candidates:
            rows.append([c.author, c.probe, c.scheme,
                         fmt_est(c.xi, 1) if c.xi else "refused", str(c.n_admitted_stages), _n(c.xi),
                         _x(c.ecr_admitted), fmt_est(c.xi_by_entry.get("entry_passing"), 1),
                         fmt_est(c.xi_by_entry.get("entry_failing"), 1)])
        L += _table(["Author", "Probe", "Scheme", f"XI ({pct}% interval)", "Admitted stages", "Snapshots",
                     "ECR, admitted stages", "XI, entry passing", "XI, entry failing"], rows)
        L += [""] + [f"- {c.statement}" for c in a.candidates] + [""]
        kinds = sorted({k for c in a.candidates for k in c.xi_by_kind})
        if kinds:
            rows = [[c.author, c.probe] + [fmt_est(c.xi_by_kind.get(k), 1) for k in kinds] for c in a.candidates]
            L += ["XI by stage kind (from the ladders' cdb.toml):", ""] + _table(["Author", "Probe"] + kinds, rows) + [""]
    L += ["Per stage. The size ratio is the snapshot's lines of code over the clean anchor's; ECR per line divides "
          "both costs by entry size first (the size-adjusted comparison).", ""]
    rows = []
    for c in a.candidates:
        for s in c.stages:
            rows.append([c.author, c.probe, f"{s.ladder}/cp{s.checkpoint}", s.kind or "", s.calibration,
                         str(s.n_snapshots), _rate(s.clean_rate), _rate(s.entry_passing), _x(s.ecr), _x(s.size_ratio),
                         _x(s.size_adjusted_ecr),
                         (fmt_est(s.xi, 1) if s.xi else ("refused" if a.n_admitted == 0 else s.xi_note or "n/a"))])
    L += _table(["Author", "Probe", "Stage", "Kind", "Calibration", "Snapshots", "Probe clean rate",
                 "Entry passing", "ECR", "Size ratio", "ECR per line", "XI"], rows)
    L.append("")


def _gap_md(a: Analysis, L: list[str]) -> None:
    L += ["## 3. Solo-probe gap", ""]
    if not a.gaps:
        L += ["No author episodes with probes forked from the same snapshot.", ""]
        return
    L += _about(
        "the author's own penalised effort on stage k divided by the probe's on the same stage from the same "
        "snapshot (paired by snapshot). Normalised: each side divided by that agent's clean-anchor cost at the "
        "stage, so the general speed of the two agents cancels. Above 1, the author finds its own code harder "
        "than the probe does; below 1, the code leans on the author's own habits.",
        "both agents' run-to-run variation; resamples snapshots within stages.",
        "author episodes with no probe on the same parent snapshot.")
    rows = [[g.author, g.probe, _x(g.raw_gap), _x(g.normalised_gap) if g.normalised_gap else "not available",
             _n(g.raw_gap)] for g in a.gaps]
    L += _table(["Author", "Probe", "Raw gap", "Normalised gap", "Snapshots"], rows)
    L += [""] + [f"- {g.statement} {g.note.rstrip('.')}." for g in a.gaps] + [""]


def _growth_md(a: Analysis, L: list[str]) -> None:
    L += ["## 4. Growth", ""]
    if not a.growth:
        L += ["No author trajectories.", ""]
        return
    L += _about(
        "per trajectory (one author seed down the ladder), the least-squares slope of ln penalised effort on "
        "stage index, shown as the growth factor per stage exp(slope); and the slope on ln(lines of code on "
        "entry), an elasticity (1.0: cost grows in proportion to size). The author curve is the author's own "
        "cost; the probe curve is the probe's cost on the author's snapshots.",
        "variation between trajectories; resamples trajectories.",
        "stage 1 from the size slope (no code on entry); trajectories with fewer than two usable points.")
    rows = [[g.curve, g.agent, g.probe or "", g.protocol, g.scheme, g.ladder, str(g.n_trajectories),
             _x(g.growth_per_stage), fmt_est(g.loc_elasticity, 2)] for g in a.growth]
    L += _table(["Curve", "Author", "Probe", "Protocol", "Scheme", "Ladder", "Trajectories", "Growth per stage",
                 "Size elasticity"], rows)
    L += [""] + [f"- {g.statement}" for g in a.growth] + [""]


def _context_md(a: Analysis, L: list[str]) -> None:
    L += ["## 5. Context track", ""]
    if not a.context:
        L += ["No frozen or living records with a scheme other than none.", ""]
        return
    for protocol in ("frozen", "living"):
        rs = [r for r in a.context if r.protocol == protocol]
        if not rs:
            continue
        L += [f"### {protocol.capitalize()}", ""]
        if protocol == "frozen":
            L += _about(
                "the probe's penalised effort with the scheme's docs on a frozen anchor snapshot, divided by "
                "with no docs (scheme none), paired by seed. Saving is the mean paired difference none minus "
                "scheme in effort units; upkeep is the scribe's effort; net saving is saving minus upkeep; "
                "break-even is upkeep divided by saving, the number of later handoffs needed to repay one round "
                "of upkeep (infinite when the saving is not detected above zero).",
                "probe run-to-run variation (resampled as seed pairs) and scribe variation (resampled scribes).",
                "probe runs without a seed partner in the none arm (unpaired counts are in report.json).")
        else:
            L += _about(
                "the same model plays the ladder under the scheme. Probe ratio: probes forked from the living "
                "snapshots, scheme / none, paired by seed. Upkeep: author penalised effort under the scheme minus "
                "under none, paired by seed; this is net of any help the author got from its own earlier docs.",
                "probe and author run-to-run variation, plus code differences between arms (code and docs co-vary "
                "here, unlike frozen).",
                "unpaired seeds.")
        rows = []
        for r in rs:
            v = r.vs_none
            rows.append([r.scheme, r.base_anchor or "-", _n(v.ratio) if v else "0", _x(v.ratio) if v else "n/a",
                         _x(v.size_ratio) if v else "n/a", fmt_est(r.saving, 0), fmt_est(r.upkeep, 0),
                         fmt_est(r.net_saving, 0), _break_even(r.break_even), _rate_iv(r.adoption),
                         fmt_est(r.doc_tokens, 0), fmt_est(r.injected_tokens, 0), fmt_est(r.reference_rot_docs, 3),
                         fmt_est(r.reference_rot_probe, 3), _rate(r.scribe_regression_rate)])
        L += _table(["Scheme", "Base", "Pairs", "Probe cost scheme/none", "Size ratio", "Saving per handoff",
                     "Upkeep", "Net saving", "Break-even handoffs", "Adoption", "Doc tokens (median)",
                     "Injected tokens (median)", "Reference rot, docs as written", "Reference rot, probe result",
                     "Scribes with regressions"], rows)
        L.append("")
        for r in rs:
            if r.vs_none:
                L.append(f"- {r.vs_none.statement}")
            L.append(f"- {r.scheme}{' on ' + r.base_anchor if r.base_anchor else ''}: {r.break_even_statement}")
            if r.author_vs_none:
                L.append(f"- {r.author_vs_none.statement}")
        L.append("")
        stale = [r for r in rs if r.stale_vs_none or r.stale_vs_fresh]
        if stale:
            L += ["Staleness penalty (docs one stage behind the code):", ""]
            rows = [[r.scheme, r.base_anchor or "-", _x(r.stale_vs_none.ratio) if r.stale_vs_none else "n/a",
                     _x(r.stale_vs_fresh.ratio) if r.stale_vs_fresh else "n/a"] for r in stale]
            L += _table(["Scheme", "Base", "Stale / none", "Stale / fresh docs"], rows)
            L += [""] + [f"- {r.stale_vs_fresh.statement}" for r in stale if r.stale_vs_fresh] + [""]


# ----------------------------------------------------------------------------------------- charts

PALETTE = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
VERDICT_COLOURS = {"admitted": "#0aac23", "underpowered": "#fbb315", "insensitive": "#f18a59", "too_hard": "#dc3c3d"}


def write_charts(a: Analysis, out: Path) -> tuple[list[str], str | None]:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as exc:  # matplotlib missing or broken: charts are optional
        return [], f"Charts skipped: matplotlib is not available ({type(exc).__name__})."
    plt.rcParams.update({"axes.spines.top": False, "axes.spines.right": False, "axes.grid": True,
                         "grid.color": "#e6e6e6", "axes.edgecolor": "#999999", "font.size": 9,
                         "axes.titlesize": 10, "figure.dpi": 120})
    from matplotlib.ticker import FuncFormatter, MaxNLocator
    written: list[str] = []
    times = FuncFormatter(lambda v, _: f"{v:g}x")

    def log_axis(axis: Any) -> None:
        axis.set_major_formatter(times)
        axis.set_minor_formatter(times)

    def err(e: Estimate) -> tuple[list[float], list[float]]:
        return [max(e.point - e.lo, 0.0)], [max(e.hi - e.point, 0.0)]

    def save(fig: Any, name: str) -> None:
        p = out / name
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)  # tight_layout gives up on very narrow figures
            fig.tight_layout()
        fig.savefig(p, bbox_inches="tight")
        plt.close(fig)
        written.append(str(p))

    stages = [s for s in a.calibration.stages if s.effort_ratio.point is not None]
    if stages:
        fig, ax = plt.subplots(figsize=(max(4.0, 0.6 * len(stages) + 2), 3.2))
        seen = set()
        for i, s in enumerate(stages):
            e = s.effort_ratio
            c = VERDICT_COLOURS.get(s.verdict, "#666666")
            lab = s.verdict if s.verdict not in seen else None
            seen.add(s.verdict)
            if e.has_interval and math.isfinite(e.hi):
                ax.errorbar([i], [e.point], yerr=err(e), fmt="o", color=c, ms=6, capsize=3, lw=1.5, label=lab)
            else:
                ax.plot([i], [e.point], "o", color=c, ms=6, label=lab)
        ax.axhline(1.0, color="#666666", lw=1)
        ax.set_yscale("log")
        log_axis(ax.yaxis)
        ax.set_xticks(range(len(stages)), [f"{s.ladder}\ncp{s.checkpoint}\n{s.agent}" for s in stages], fontsize=7)
        ax.set_ylabel("penalised effort, awful / clean")
        ax.set_title(f"Calibration separation per stage ({int(a.settings.conf * 100)}% intervals)")
        ax.legend(frameon=False, fontsize=7)
        save(fig, "calibration.png")

    cands = [c for c in a.candidates if any(s.ecr.point is not None for s in c.stages)]
    if cands:
        fig, ax = plt.subplots(figsize=(6, 3.4))
        for i, c in enumerate(cands[:8]):
            pts = [(s.checkpoint, s.ecr) for s in c.stages if s.ecr.point is not None]
            xs = [p[0] + (i - len(cands) / 2) * 0.04 for p in pts]
            ax.plot(xs, [p[1].point for p in pts], "-o", color=PALETTE[i], lw=2, ms=5, label=f"{c.author} ({c.probe})")
            for x, (_, e) in zip(xs, pts):
                if e.has_interval and math.isfinite(e.hi):
                    ax.errorbar([x], [e.point], yerr=err(e), color=PALETTE[i], lw=1, capsize=2)
        probe0 = cands[0].probe
        cps = {s.checkpoint for c in cands if c.probe == probe0 for s in c.stages}
        aw = sorted({(s.checkpoint, s.effort_ratio.point) for s in a.calibration.stages
                     if s.effort_ratio.point and s.agent == probe0 and s.checkpoint in cps})
        if aw:
            ax.plot([p[0] for p in aw], [p[1] for p in aw], "--", color="#666666", lw=1.5,
                    label=f"awful anchor ({probe0})")
        ax.axhline(1.0, color="#191919", lw=1, label="clean anchor")
        ax.set_yscale("log")
        log_axis(ax.yaxis)
        ax.xaxis.set_major_locator(MaxNLocator(integer=True))
        ax.set_xlabel("stage (checkpoint)")
        ax.set_ylabel("ECR: probe cost / clean anchor")
        ax.set_title("Extension cost over stages, per author")
        ax.legend(frameon=False, fontsize=7)
        save(fig, "extension_cost.png")

    xis = [c for c in a.candidates if c.xi is not None and c.xi.point is not None] if a.n_admitted else []
    if xis:
        fig, ax = plt.subplots(figsize=(max(5.5, 1.0 * len(xis) + 3), 3.4))
        for i, c in enumerate(xis):
            e = c.xi
            if e.has_interval and math.isfinite(e.lo) and math.isfinite(e.hi):
                ax.errorbar([i], [e.point], yerr=err(e), fmt="o", color=PALETTE[0], ms=7, capsize=4, lw=2)
            else:
                ax.plot([i], [e.point], "o", color=PALETTE[0], ms=7)
        ax.axhline(100, color="#008a17", lw=1)
        ax.axhline(0, color="#ec4647", lw=1)
        ax.text(len(xis) - 0.5, 100, "clean anchor", va="bottom", ha="right", fontsize=7, color="#191919")
        ax.text(len(xis) - 0.5, 0, "awful anchor", va="bottom", ha="right", fontsize=7, color="#191919")
        ax.set_xticks(range(len(xis)), [f"{c.author}\n({c.probe})" for c in xis], fontsize=7)
        ax.set_ylabel("XI")
        ax.set_title(f"Extensibility index on admitted stages ({int(a.settings.conf * 100)}% intervals)")
        save(fig, "xi.png")

    size_pts = a.size.points if a.size else []
    with_ratio = [p for p in size_pts if p.vs_none and p.vs_none.ratio.point is not None and p.loc]
    if with_ratio:
        fig, ax = plt.subplots(figsize=(5.5, 3.4))
        schemes = sorted({p.scheme for p in with_ratio})
        for i, scheme in enumerate(schemes):
            pts = sorted((p for p in with_ratio if p.scheme == scheme), key=lambda p: p.loc)
            for p in pts:
                e = p.vs_none.ratio
                if e.has_interval and math.isfinite(e.lo) and math.isfinite(e.hi):
                    ax.errorbar([p.loc], [e.point], yerr=err(e), fmt="o", color=PALETTE[i % len(PALETTE)],
                                capsize=3, lw=1.5, ms=6)
                else:
                    ax.plot([p.loc], [e.point], "o", color=PALETTE[i % len(PALETTE)], ms=6)
                ax.annotate(f"n={e.n}", (p.loc, e.point), textcoords="offset points", xytext=(5, 4), fontsize=6)
            ax.plot([p.loc for p in pts], [p.vs_none.ratio.point for p in pts], "-", color=PALETTE[i % len(PALETTE)],
                    lw=1, label=scheme)
        ax.set_xscale("log")
        ax.set_yscale("log")
        log_axis(ax.yaxis)
        ax.axhline(1.0, color="#191919", lw=1)
        ax.set_xlabel("repository size (lines of code at the task's base)")
        ax.set_ylabel("probe effort: scheme / none")
        title = "Scheme saving against repository size"
        if a.size and not a.size.trend_readable:
            title += f" ({a.size.n_repositories} repos: no trend readable)"
        ax.set_title(title)
        ax.legend(frameon=False, fontsize=7)
        save(fig, "size_saving.png")
    with_rf = [p for p in size_pts if p.read_fraction and p.read_fraction.point is not None and p.loc]
    if with_rf:
        fig, ax = plt.subplots(figsize=(5.5, 3.4))
        schemes = sorted({p.scheme for p in with_rf}, key=lambda s: (s != "none", s))
        for i, scheme in enumerate(schemes):
            pts = sorted((p for p in with_rf if p.scheme == scheme), key=lambda p: p.loc)
            for p in pts:
                e = p.read_fraction
                if e.has_interval:
                    ax.errorbar([p.loc], [e.point], yerr=err(e), fmt="o", color=PALETTE[i % len(PALETTE)],
                                capsize=3, lw=1.5, ms=5)
                else:
                    ax.plot([p.loc], [e.point], "o", color=PALETTE[i % len(PALETTE)], ms=5)
            ax.plot([p.loc for p in pts], [p.read_fraction.point for p in pts], "-", lw=1,
                    color=PALETTE[i % len(PALETTE)], label=scheme)
        ax.set_xscale("log")
        ax.set_yscale("log")
        pct = FuncFormatter(lambda v, _: f"{v * 100:.2g}%")
        ax.yaxis.set_major_formatter(pct)
        ax.yaxis.set_minor_formatter(pct)
        ax.set_xlabel("repository size (lines of code at the task's base)")
        ax.set_ylabel("read fraction (median per probe)")
        ax.set_title("How much of the code was read, by scheme")
        ax.legend(frameon=False, fontsize=7)
        save(fig, "size_read_fraction.png")

    sch = [r for r in a.context if r.vs_none and r.vs_none.ratio.point is not None]
    if sch:
        fig, ax = plt.subplots(figsize=(6, max(2.5, 0.35 * len(sch) + 1)))
        for i, r in enumerate(sch):
            e = r.vs_none.ratio
            c = PALETTE[0] if r.protocol == "frozen" else PALETTE[1]
            lab = r.protocol if r.protocol not in [x.protocol for x in sch[:i]] else None
            if e.has_interval and math.isfinite(e.hi):
                lo, hi = err(e)
                ax.errorbar([e.point], [i], xerr=(lo, hi), fmt="o", color=c, ms=6, capsize=3, lw=1.5, label=lab)
            else:
                ax.plot([e.point], [i], "o", color=c, ms=6, label=lab)
        ax.axvline(1.0, color="#666666", lw=1)
        ax.set_xscale("log")
        log_axis(ax.xaxis)
        ax.set_yticks(range(len(sch)), [f"{r.scheme}{' / ' + r.base_anchor if r.base_anchor else ''}" for r in sch],
                      fontsize=7)
        ax.set_xlabel("probe penalised effort, scheme / none")
        ax.set_title("Context schemes against no docs")
        ax.legend(frameon=False, fontsize=7)
        save(fig, "schemes.png")

    pts: dict[str, list[tuple[float, float]]] = {}
    for r in a.load.records:
        if r.role != "probe" or not r.loc_before or r.loc_before <= 0:
            continue
        v = a.penaliser.value(r)
        if v is None or v <= 0:
            continue
        grp = f"calibrate {r.parent_anchor}" if r.protocol == "calibrate" else r.protocol
        pts.setdefault(grp, []).append((r.loc_before, v))
    if pts:
        fig, ax = plt.subplots(figsize=(5.5, 3.6))
        for i, (g, ps) in enumerate(sorted(pts.items())[:8]):
            ax.scatter([p[0] for p in ps], [p[1] for p in ps], s=12, color=PALETTE[i], alpha=0.6, label=g,
                       edgecolors="white", linewidths=0.5)
        ax.set_xscale("log")
        ax.set_yscale("log")
        ax.set_xlabel("lines of code on entry")
        ax.set_ylabel("probe penalised effort")
        ax.set_title("Cost against codebase size (failures at 2 x cap)")
        ax.legend(frameon=False, fontsize=7)
        save(fig, "cost_vs_size.png")
    return written, None


# ----------------------------------------------------------------------------------------- writer


def write_report(a: Analysis, out: str | Path, *, charts: bool = True) -> dict[str, Any]:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    data = to_json(a)
    chart_files: list[str] = []
    notice = None
    if charts:
        chart_files, notice = write_charts(a, out)
    data["charts"] = [Path(p).name for p in chart_files]
    data["charts_notice"] = notice
    md = render_markdown(a)
    if chart_files:
        md += "\n## Charts\n\n" + "\n".join(f"![{Path(p).stem}]({Path(p).name})" for p in chart_files) + "\n"
    elif notice:
        md += f"\n## Charts\n\n{notice}\n"
    (out / "report.md").write_text(md, encoding="utf-8")
    (out / "report.json").write_text(json.dumps(data, indent=1, allow_nan=False), encoding="utf-8")
    return {"markdown": str(out / "report.md"), "json": str(out / "report.json"), "charts": chart_files,
            "charts_notice": notice}
