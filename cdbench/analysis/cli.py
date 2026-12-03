"""Command-line entry points: ``report``, ``admit``, ``power``, ``compare``.

Integration contract: the runner's CLI calls :func:`register` with its ``argparse`` subparsers object.
Each subcommand sets ``func`` (via ``set_defaults``) to a callable taking the parsed namespace and
returning an exit code. ``python3 -m cdbench.analysis <command> ...`` works on its own as well.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from typing import Any, Sequence

from . import report as rep
from . import score, stats
from .load import load_runs
from .score import Settings, fmt_est, fmt_x


def _common(p: argparse.ArgumentParser, *, dirs: bool = True) -> None:
    if dirs:
        p.add_argument("experiments", nargs="+", metavar="EXPERIMENT_DIR",
                       help="runs/<experiment> directories (or a runs/ directory holding several)")
    g = p.add_argument_group("data selection")
    g.add_argument("--allow-synthetic", action="store_true",
                   help="include records written by the scripted adapter (no model ran); the report is marked")
    g.add_argument("--penalise-harness-errors", action="store_true",
                   help="keep harness_error records and penalise them as failures instead of excluding them")
    g.add_argument("--ladders", nargs="*", default=[], metavar="DIR",
                   help="ladder directories (or ladders/) whose cdb.toml give stage kinds")
    s = p.add_argument_group("statistics")
    s.add_argument("--seed", type=int, default=0, help="bootstrap seed (default 0)")
    s.add_argument("--resamples", type=int, default=stats.DEFAULT_RESAMPLES, help="bootstrap resamples (default 10000)")
    s.add_argument("--conf", type=float, default=stats.DEFAULT_CONF, help="interval level (default 0.90)")
    s.add_argument("--min-n", type=int, default=5, help="fewest units before any difference is claimed (default 5)")
    s.add_argument("--min-clean-rate", type=float, default=0.6, help="admission: clean-anchor clean rate (default 0.6)")
    s.add_argument("--target-ratio", type=float, default=1.2,
                   help="smallest awful/clean ratio worth admitting a stage for; used by the power check (default 1.2)")
    s.add_argument("--power", type=float, default=stats.DEFAULT_POWER, help="power for seed-count advice (default 0.8)")


def settings_from(args: argparse.Namespace) -> Settings:
    if not 0.5 <= args.conf < 1.0:
        raise SystemExit("--conf must be in [0.5, 1)")
    if args.resamples < 0:
        raise SystemExit("--resamples must be non-negative")
    if args.target_ratio <= 1.0:
        raise SystemExit("--target-ratio must be above 1")
    return Settings(seed=args.seed, n_resamples=args.resamples, conf=args.conf, min_clean_rate=args.min_clean_rate,
                    min_n=max(2, args.min_n), target_ratio=args.target_ratio, power=args.power)


def _analysis(args: argparse.Namespace) -> rep.Analysis:
    return rep.analyse(args.experiments, settings=settings_from(args), allow_synthetic=args.allow_synthetic,
                       penalise_harness_errors=args.penalise_harness_errors, ladders=args.ladders)


# ---------------------------------------------------------------------------------------- commands


def cmd_report(args: argparse.Namespace) -> int:
    a = _analysis(args)
    paths = rep.write_report(a, args.out, charts=not args.no_charts)
    print(f"wrote {paths['markdown']}")
    print(f"wrote {paths['json']}")
    for c in paths["charts"]:
        print(f"wrote {c}")
    if paths["charts_notice"]:
        print(paths["charts_notice"])
    print(f"{len(a.load.records)} record(s) used, {a.load.n_excluded} excluded; "
          f"{a.n_admitted}/{len(a.calibration.stages)} stage(s) admitted.")
    if a.calibration.stages and a.n_admitted == 0:
        print("NO STAGE IS ADMITTED: no XI was reported.")
    return 0


def cmd_admit(args: argparse.Namespace) -> int:
    a = _analysis(args)
    if args.json:
        print(json.dumps(rep.jsonable({"settings": a.settings, "excluded": a.load.exclusion_counts(),
                                       "stages": a.calibration.stages, "ignored": a.calibration.ignored}),
                         indent=1, allow_nan=False))
        return 0
    lines: list[str] = []
    rep._calibration_md(a, lines)
    print(f"{len(a.load.records)} record(s) used; excluded: {a.load.exclusion_counts() or 'none'}")
    if a.load.synthetic_included:
        print(f"SYNTHETIC RECORDS INCLUDED: {a.load.synthetic_included}")
    print("\n".join(lines))
    return 0


def cmd_power(args: argparse.Namespace) -> int:
    conf, power = args.conf, args.power
    paired = not args.unpaired
    kind = "paired seeds" if paired else "runs per arm"
    if args.sd is not None:
        rows = [("given", args.sd, args.n)]
    else:
        if not args.experiments:
            raise SystemExit("power: give --sd, or experiment directories to read calibration variance from")
        st = settings_from(args)
        lr = load_runs(args.experiments, allow_synthetic=args.allow_synthetic,
                       penalise_harness_errors=args.penalise_harness_errors)
        pen = score.Penaliser(lr.records)
        cal = score.calibrate(lr.records, pen, Settings(**{**st.to_dict(), "n_resamples": 0}))
        rows = []
        for s in cal.stages:
            if paired:
                sd_, n = s.sd_log_diff, s.n_pairs
            else:
                c = [u[0] for u in s._clean_units.values()]
                w = [u[0] for u in s._awful_units.values()]
                vc, vw = stats.sd(c), stats.sd(w)
                sd_ = math.sqrt((vc ** 2 + vw ** 2) / 2) if vc is not None and vw is not None else None
                n = min(len(c), len(w))
            rows.append((f"{s.ladder}/cp{s.checkpoint} {s.agent}", sd_, args.n if args.n else n))
        if not rows:
            print("No calibrate records found: nothing to estimate variance from. Use --sd.")
            return 1
    pct = int(round(conf * 100))
    print(f"Detecting a ratio of {args.ratio}x with a two-sided {pct}% interval and {power:.0%} power "
          f"({'paired' if paired else 'unpaired'}; sd is of ln effort {'differences' if paired else 'per run'}).")
    print(f"{'stage':<32} {'sd':>7} {'n now':>6} {'n needed':>9} {'smallest detectable now':>24}")
    for label, sd_, n in rows:
        need = stats.required_n(sd_, args.ratio, conf=conf, power=power, paired=paired) if sd_ is not None else None
        mdr = stats.min_detectable_ratio(sd_, n, conf=conf, power=power, paired=paired) if sd_ is not None and n else None
        print(f"{label:<32} {fmt_x(sd_, 3):>7} {str(n if n is not None else '-'):>6} "
              f"{(str(need) + ' ' if need else 'n/a '):>9} {(fmt_x(mdr) + 'x') if mdr else 'n/a':>24}")
    print(f"(n is {kind}; 'n/a' for sd means fewer than two units to estimate it from.)")
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    if bool(args.agents) == bool(args.schemes):
        raise SystemExit("compare: give exactly one of --agents A B or --schemes A B")
    by, (a_, b_) = ("agent", args.agents) if args.agents else ("scheme", args.schemes)
    st = settings_from(args)
    lr = load_runs(args.experiments, allow_synthetic=args.allow_synthetic,
                   penalise_harness_errors=args.penalise_harness_errors)
    if lr.synthetic_included:
        print(f"SYNTHETIC RECORDS INCLUDED: {lr.synthetic_included}")
    pen = score.Penaliser(lr.records)
    res = score.compare(lr.records, pen, st, by=by, a=a_, b=b_, signal=args.signal, protocol=args.protocol,
                        role=args.role)
    if res is None:
        print(f"No stage has both {by}s '{a_}' and '{b_}' on the same inputs with matching seeds. Nothing to compare.")
        return 1
    if args.json:
        print(json.dumps(rep.jsonable(res), indent=1, allow_nan=False))
        return 0
    print(res.statement)
    print(f"Size (LOC on entry) {a_}/{b_}: {fmt_est(res.size_ratio, 2, 'x')}; cost per entry line {a_}/{b_}: "
          f"{fmt_est(res.size_adjusted_ratio, 2, 'x')}; mean paired difference {b_} - {a_}: "
          f"{fmt_est(res.diff_b_minus_a, 2)} {score.SIGNALS[args.signal].unit}.")
    print(f"{'stage':<48} {'pairs':>5} {'unpaired':>8}  {'clean ' + a_:>12} {'clean ' + b_:>12}  ratio")
    for s in res.stages:
        print(f"{s.stage:<48} {s.n_pairs:>5} {len(s.seeds_a_only) + len(s.seeds_b_only):>8}  "
              f"{fmt_x(s.clean_rate_a.rate):>12} {fmt_x(s.clean_rate_b.rate):>12}  {fmt_est(s.ratio, 2, 'x')}")
    return 0


# ---------------------------------------------------------------------------------------- register


def register(subparsers: Any) -> None:
    """Add ``report``, ``admit``, ``power`` and ``compare`` to an argparse subparsers object."""
    p = subparsers.add_parser("report", help="write report.md, report.json and charts for experiments",
                              description="Analyse experiment directories and write a report.")
    _common(p)
    p.add_argument("--out", default="report", help="output directory (default: report/)")
    p.add_argument("--no-charts", action="store_true", help="skip charts even if matplotlib is installed")
    p.set_defaults(func=cmd_report)

    p = subparsers.add_parser("admit", help="the calibration admission table alone",
                              description="Decide, per stage and probe, whether the instrument can see quality.")
    _common(p)
    p.add_argument("--json", action="store_true", help="print JSON instead of a table")
    p.set_defaults(func=cmd_admit)

    p = subparsers.add_parser("power", help="seeds needed to detect a ratio; smallest ratio detectable now",
                              description="Power calculation for paired or unpaired log-effort comparisons.")
    p.add_argument("experiments", nargs="*", metavar="EXPERIMENT_DIR",
                   help="read the observed variance from these experiments' calibrate records")
    _common(p, dirs=False)
    p.add_argument("--sd", type=float, help="standard deviation of ln effort (differences when paired)")
    p.add_argument("--n", type=int, help="current n (default: as observed)")
    p.add_argument("--ratio", type=float, default=1.2, help="ratio to detect (default 1.2)")
    p.add_argument("--unpaired", action="store_true", help="independent arms; n is per arm")
    p.set_defaults(func=cmd_power)

    p = subparsers.add_parser("compare", help="two agents or two schemes head to head, paired by seed",
                              description="Paired comparison on otherwise identical inputs.")
    _common(p)
    p.add_argument("--agents", nargs=2, metavar=("A", "B"))
    p.add_argument("--schemes", nargs=2, metavar=("A", "B"))
    p.add_argument("--signal", default="effort", choices=list(score.COST_SIGNALS))
    p.add_argument("--protocol", choices=["calibrate", "probe", "solo", "frozen", "living"])
    p.add_argument("--role", choices=["author", "probe", "scribe"])
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_compare)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cdb", description="codedocs-bench analysis")
    sub = parser.add_subparsers(dest="command", required=True)
    register(sub)
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
