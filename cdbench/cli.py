"""cdb: the codedocs-bench command line."""

from __future__ import annotations

import argparse
import importlib.util
import json
import signal
import sys
from collections import Counter
from pathlib import Path

from . import __version__
from .util import HarnessError, repo_root

SCB_URL = "https://github.com/gabeorlanski/scb-problems"
SCB_COMMIT = "9cd9ca3a51c3d3e2a99d2488a25baf73a2204451"


def _print_table(rows: list[list[str]], header: list[str]) -> None:
    widths = [max(len(str(r[i])) for r in [header, *rows]) for i in range(len(header))]
    for row in [header, *rows]:
        print("  ".join(str(c).ljust(w) for c, w in zip(row, widths)).rstrip())


# ---------------------------------------------------------------------- ladder

def cmd_ladder_list(args) -> int:
    from .ladder import Ladder, LadderError, list_ladders

    rows = []
    for path in list_ladders():
        try:
            ladder = Ladder(path)
            deps = "needs_deps" if ladder.deps.needs_deps else "ok"
            rows.append([ladder.id, ladder.source, str(ladder.n_checkpoints), ",".join(ladder.anchors_available()) or "-",
                         deps, str(path.parent.relative_to(repo_root()) if path.is_relative_to(repo_root()) else path.parent)])
        except LadderError as exc:
            rows.append([path.name, "?", "?", "?", f"error: {exc}"[:60], str(path.parent)])
    if not rows:
        print("no ladders found (ladders/ is empty; `cdb scb fetch` adds the SlopCodeBench problems)")
        return 0
    _print_table(rows, ["ladder", "source", "stages", "anchors", "runnable", "where"])
    return 0


def cmd_ladder_show(args) -> int:
    from .ladder import load_ladder

    ladder = load_ladder(args.ladder)
    if args.spec:
        print(ladder.render_spec(args.spec), end="")
        return 0
    info = ladder.describe()
    if args.json:
        print(json.dumps(info, indent=2))
        return 0
    print(f"{info['id']}  ({info['source']}, {info['path']})")
    print(f"entry: python3 {info['entry_file']}   timeout per test: {info['timeout']}s   anchors: "
          f"{', '.join(info['anchors']) or 'none'}")
    for cp in info["checkpoints"]:
        extra = "" if cp["include_prior_tests"] else "  (prior tests not run)"
        print(f"  checkpoint {cp['index']}: {cp['kind']:<13} {cp['axis'] or '':<18} {cp['summary'] or ''}{extra}")
    if info["needs_deps"]:
        print("needs_deps: " + "; ".join(info["deps_reasons"]))
    return 0


def structural_problems(ladder) -> list[str]:
    from .ladder import STAGE_KINDS

    problems = []
    if not (ladder.path / "cdb.toml").exists():
        problems.append("no cdb.toml (required for native ladders)")
    else:
        if not ladder.cdb.get("canary"):
            problems.append("cdb.toml has no canary")
        for cp in ladder.checkpoints[1:]:
            if cp.kind not in STAGE_KINDS:
                problems.append(f"checkpoint {cp.index}: kind {cp.kind!r} not one of {STAGE_KINDS[1:]}")
            if not cp.axis:
                problems.append(f"checkpoint {cp.index}: no axis")
    if ladder.config.get("name") and ladder.config["name"] != ladder.id:
        problems.append(f"config.yaml name {ladder.config['name']!r} differs from directory {ladder.id!r}")
    for cp in ladder.checkpoints:
        if not (ladder.tests_dir / f"test_checkpoint_{cp.index}.py").exists():
            problems.append(f"missing tests/test_checkpoint_{cp.index}.py")
        if not cp.include_prior_tests and ladder.source == "native":
            problems.append(f"checkpoint {cp.index}: native ladders must keep include_prior_tests")
    if not (ladder.tests_dir / "conftest.py").exists():
        problems.append("missing tests/conftest.py")
    canary = ladder.cdb.get("canary")
    if canary:
        for path in [*(ladder.path / f"{c.name}.md" for c in ladder.checkpoints),
                     *sorted(ladder.tests_dir.glob("test_checkpoint_*.py"))]:
            if canary not in path.read_text(errors="replace")[:500]:
                problems.append(f"{path.relative_to(ladder.path)} does not start with the canary")
    if ladder.deps.needs_deps:
        problems.append("needs packages the grader lacks: " + "; ".join(ladder.deps.reasons[:3]))
    return problems


def cmd_ladder_validate(args) -> int:
    from .ladder import load_ladder

    ladder = load_ladder(args.ladder)
    problems = structural_problems(ladder) if ladder.source == "native" else []
    for p in problems:
        print(f"structure: {p}")
    script = repo_root() / "scripts" / "validate_ladder.py"
    if not script.exists():
        print(f"error: {script} not found", file=sys.stderr)
        return 2
    spec = importlib.util.spec_from_file_location("cdb_validate_ladder", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    anchors = args.anchors or ",".join(ladder.anchors_available()) or "clean"
    argv = ["validate_ladder.py", str(ladder.path), "--anchors", anchors]
    if args.json:
        argv += ["--json", str(args.json)]
    saved = sys.argv
    try:
        sys.argv = argv
        status = module.main()
    except SystemExit as exc:
        status = exc.code if isinstance(exc.code, int) else 1
        if not isinstance(exc.code, int) and exc.code:
            print(exc.code, file=sys.stderr)
    finally:
        sys.argv = saved
    return 1 if problems or status else 0


# ---------------------------------------------------------------------- scb

def cmd_scb_fetch(args) -> int:
    import subprocess

    dest = Path(args.dest) if args.dest else repo_root() / "vendor" / "scb-problems"
    if dest.exists():
        head = subprocess.run(["git", "-C", str(dest), "rev-parse", "HEAD"], capture_output=True, text=True)
        if head.returncode == 0 and head.stdout.strip() == args.commit:
            print(f"{dest} is already at {args.commit[:12]}")
            return 0
        if head.returncode != 0:
            print(f"error: {dest} exists and is not a git checkout; move it away first", file=sys.stderr)
            return 2
        fetch = subprocess.run(["git", "-C", str(dest), "fetch", "-q", "origin"], text=True)
        if fetch.returncode != 0:
            return fetch.returncode
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        clone = subprocess.run(["git", "clone", "-q", args.url, str(dest)], text=True)
        if clone.returncode != 0:
            print("error: clone failed", file=sys.stderr)
            return clone.returncode
    checkout = subprocess.run(["git", "-C", str(dest), "checkout", "-q", "--detach", args.commit], text=True)
    if checkout.returncode != 0:
        print(f"error: commit {args.commit} not found in {args.url}", file=sys.stderr)
        return checkout.returncode
    print(f"SlopCodeBench problems at {args.commit[:12]} in {dest}")
    return 0


# ---------------------------------------------------------------------- agents, schemes

def cmd_agents(args) -> int:
    from .agents import EXPERIMENTAL_ADAPTERS, default_agents_file, load_agents

    agents = load_agents(Path(args.agents_file) if args.agents_file else None)
    from .protocols import _tier_label

    rows = []
    for agent in agents.values():
        note = EXPERIMENTAL_ADAPTERS.get(agent.adapter, "")
        if agent.adapter == "scripted":
            note = f"synthetic: {agent.options.get('mode', 'apply')} {agent.options.get('anchor', 'clean')}"
        elif agent.adapter == "loop":
            key = agent.options.get("api_key_env")
            note = (f"{agent.options.get('base_url')} exec={agent.options.get('exec', 'docker')}"
                    + (f" key=${key}" if key else ""))
        rows.append([agent.id, _tier_label(agent),
                     agent.adapter + (" (experimental)" if agent.adapter in EXPERIMENTAL_ADAPTERS else ""),
                     agent.model or "-", agent.effort or "-", agent.prompt_variant, note])
    print(f"# {args.agents_file or default_agents_file()}")
    _print_table(rows, ["id", "tier", "adapter", "model", "effort", "variant", "note"])
    print("\n`cdb run` refuses frontier-tier agents (and any agent without a known tier) unless --allow-frontier.")
    return 0


def cmd_schemes(args) -> int:
    from .schemes import available_schemes

    rows = []
    for scheme in available_schemes(args.path).values():
        hooks = ",".join(h for h, v in (("post_stage", scheme.post_stage), ("transform", scheme.transform)) if v)
        rows.append([scheme.id, scheme.delivery, ",".join(scheme.doc_globs) or "-", hooks or "-",
                     (scheme.validate or {}).get("kind", "-"), scheme.description])
    _print_table(rows, ["id", "delivery", "docs", "hooks", "check", "description"])
    print("\nModifier: stale:<id>[+precedence]  (frozen protocol) - the reader sees docs one stage behind the code.")
    return 0


# ---------------------------------------------------------------------- run, status, episode

def cmd_run(args) -> int:
    from .protocols import execute, frontier_refusal, load_experiment, plan_summary

    exp = load_experiment(Path(args.experiment), agent_override=args.agent_override, sandbox=args.sandbox)
    if args.run_dir:
        exp.run_dir_override = Path(args.run_dir).resolve()
    summary = plan_summary(exp)
    refusal = frontier_refusal(exp)
    if args.dry_run:
        print(json.dumps(summary, indent=2))
        print()
        for node in exp.nodes:
            parent = node.parent[0] if node.parent[0] == "empty" else f"{node.parent[0]}:{node.parent[1]}"
            extra = f"  docs<-{node.docs_from}" if node.docs_from else ""
            print(f"{node.role:<7} c{node.checkpoint}  {node.name}  <- {parent}{extra}")
        print()
        _print_table([[aid, info["tier"], str(info["episodes"])] for aid, info in summary["spend"].items()],
                     ["agent", "tier", "episodes"])
        if refusal:
            print("\nneeds --allow-frontier to run: " + refusal)
        return 0
    if refusal and not args.allow_frontier:
        print("error: refusing to run: " + refusal, file=sys.stderr)
        return 2
    print(f"experiment {exp.name}: {summary['episodes']} episodes {summary['by_role']} -> {exp.run_dir}")
    for aid, info in summary["spend"].items():
        print(f"  {aid}: {info['episodes']} episodes, tier {info['tier']}")
    for note in exp.notes:
        print(f"note: {note}")

    def on_term(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, on_term)
    result = execute(exp, jobs=args.jobs, retry_errors=args.retry_errors, keep_workspaces=args.keep_workspaces,
                     workspace_root=Path(args.workspace_root) if args.workspace_root else None,
                     allow_frontier=args.allow_frontier)
    print(f"\nran {result.ran}, skipped {result.skipped} already complete, blocked {len(result.blocked)}; "
          f"statuses {dict(result.statuses)}")
    if result.interrupted:
        print("interrupted: run the same command again to resume")
        return 130
    return 0 if not result.blocked else 1


def _find_run_dir(name: str) -> Path:
    path = Path(name)
    if (path / "episodes").is_dir():
        return path
    candidate = repo_root() / "runs" / name
    if candidate.is_dir():
        return candidate
    raise HarnessError(f"no run directory for {name!r} (looked in {candidate})")


def _records(run_dir: Path) -> list[dict]:
    out = []
    for rec_path in sorted((run_dir / "episodes").glob("*/record.json")):
        try:
            out.append(json.loads(rec_path.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            out.append({"episode_id": rec_path.parent.name, "status": "unreadable", "key": {}})
    return out


def cmd_status(args) -> int:
    run_dir = _find_run_dir(args.experiment)
    exp = json.loads((run_dir / "experiment.json").read_text()) if (run_dir / "experiment.json").exists() else {}
    progress = json.loads((run_dir / "progress.json").read_text()) if (run_dir / "progress.json").exists() else {}
    records = _records(run_dir)
    planned = len(exp.get("graph", []))
    print(f"{run_dir}")
    if exp:
        print(f"protocol {exp.get('protocol')}  planned {planned}  sandbox {exp.get('sandbox')}  "
              f"(planned {exp.get('written_at')})")
    by_status = Counter(r.get("status") for r in records)
    by_role = Counter((r.get("key") or {}).get("role") for r in records)
    print(f"records {len(records)}: " + ", ".join(f"{k} {v}" for k, v in sorted(by_status.items())))
    print("by role: " + ", ".join(f"{k} {v}" for k, v in sorted(by_role.items(), key=str)))
    solved = sum(1 for r in records if (r.get("grade") or {}).get("solved"))
    clean = sum(1 for r in records if (r.get("grade") or {}).get("clean"))
    excluded = sum(1 for r in records if (r.get("integrity") or {}).get("excluded"))
    synthetic = sum(1 for r in records if r.get("synthetic"))
    cost = sum(float((r.get("effort") or {}).get("cost_usd") or 0) for r in records)
    print(f"solved {solved}  clean {clean}  excluded {excluded}  synthetic {synthetic}  cost ${cost:.2f}")
    if planned:
        missing = planned - len(progress.get("ids", {}))
        print(f"not yet run: {missing}" + (f"  blocked: {len(progress.get('blocked', []))}" if progress.get("blocked") else ""))
    staging = run_dir / "episodes" / ".staging"
    if staging.is_dir() and any(staging.iterdir()):
        print(f"unfinished episode directories: {len(list(staging.iterdir()))} (removed on the next run)")
    shas = Counter(((r.get("environment") or {}).get("scheme_sha"), (r.get("key") or {}).get("scheme")) for r in records)
    schemes_seen: dict[str, set] = {}
    for (sha, sid), _ in shas.items():
        schemes_seen.setdefault(sid, set()).add(sha)
    for sid, versions in schemes_seen.items():
        if len(versions) > 1:
            print(f"warning: scheme {sid} has {len(versions)} different definitions across records")
    sandboxes = Counter((r.get("environment") or {}).get("sandbox") for r in records if r.get("environment"))
    if len(sandboxes) > 1:
        print("warning: records were graded in different sandboxes: "
              + ", ".join(f"{k} {v}" for k, v in sorted(sandboxes.items(), key=str)))
    from .record_schema import validate_record

    invalid = [(r.get("episode_id"), validate_record(r)) for r in records if r.get("status") != "unreadable"]
    invalid = [(eid, problems) for eid, problems in invalid if problems]
    unreadable = by_status.get("unreadable", 0)
    if invalid or unreadable:
        print(f"warning: {len(invalid)} records fail the schema check, {unreadable} unreadable")
        for eid, problems in invalid[:5]:
            print(f"  {eid}: {'; '.join(problems[:3])}")
    errors = [r for r in records if r.get("status") == "harness_error"]
    for r in errors[:10]:
        print(f"  harness_error {r['episode_id']}: {r.get('status_detail', '')[:150]}")
    return 0


def cmd_episode_show(args) -> int:
    runs = [_find_run_dir(args.run)] if args.run else sorted((repo_root() / "runs").glob("*"))
    matches = [d for run in runs for d in (run / "episodes").glob(f"{args.episode_id}*") if (d / "record.json").exists()]
    if not matches:
        print(f"no episode matching {args.episode_id!r}", file=sys.stderr)
        return 1
    if len(matches) > 1:
        print("ambiguous: " + ", ".join(str(m) for m in matches[:10]), file=sys.stderr)
        return 1
    ep = matches[0]
    record = json.loads((ep / "record.json").read_text())
    if args.json:
        print(json.dumps(record, indent=2))
        return 0
    key = record["key"]
    print(f"{record['episode_id']}  {ep}")
    print(f"{key['protocol']} {key['role']}  ladder {key['ladder']} checkpoint {key['checkpoint']}  agent {key['agent']['id']}"
          f" ({key['agent']['model']})  scheme {key['scheme']}  seed {key['seed']}"
          + (f"  author {key['author']}" if key.get("author") else ""))
    parent = key["parent"]
    print(f"parent: {parent['kind']} {parent.get('anchor') or parent.get('episode_id') or ''} {parent.get('snapshot') or ''}"
          + (f"  docs from {parent['docs_from']['episode_id']}" if parent.get("docs_from") else ""))
    print(f"status: {record['status']} {record.get('status_detail', '')}" + ("  [SYNTHETIC]" if record.get("synthetic") else ""))
    for block in ("effort", "change", "grade", "repo", "context", "integrity"):
        value = record.get(block)
        if isinstance(value, dict) and block == "grade":
            value = {k: v for k, v in value.items() if k != "failed_tests"} | {"failed": len(value.get("failed_tests", []))}
        print(f"{block}: {json.dumps(value)}")
    print("files: " + ", ".join(sorted(p.name for p in ep.iterdir())))
    return 0


def cmd_grader_build(args) -> int:
    from .grade import DEFAULT_IMAGE, build_image, docker_available

    ok, detail = docker_available()
    if not ok:
        print(f"error: {detail}", file=sys.stderr)
        return 2
    proc = build_image(args.image or DEFAULT_IMAGE)
    return proc.returncode


# ---------------------------------------------------------------------- parser

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cdb", description="codedocs-bench runner")
    parser.add_argument("--version", action="version", version=f"cdb {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    ladder = sub.add_parser("ladder", help="list, inspect and validate ladders").add_subparsers(dest="sub", required=True)
    p = ladder.add_parser("list", help="ladders on the search path")
    p.set_defaults(func=cmd_ladder_list)
    p = ladder.add_parser("show", help="one ladder's stages, or a rendered spec")
    p.add_argument("ladder")
    p.add_argument("--spec", type=int, metavar="K", help="print checkpoint K's spec as the agent sees it")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_ladder_show)
    p = ladder.add_parser("validate", help="structure checks + scripts/validate_ladder.py")
    p.add_argument("ladder")
    p.add_argument("--anchors", help="comma list (default: the anchors present)")
    p.add_argument("--json", type=Path, help="write the validator's report here")
    p.set_defaults(func=cmd_ladder_validate)

    scb = sub.add_parser("scb", help="SlopCodeBench problems").add_subparsers(dest="sub", required=True)
    p = scb.add_parser("fetch", help=f"clone scb-problems at {SCB_COMMIT[:12]} into vendor/scb-problems")
    p.add_argument("--dest")
    p.add_argument("--url", default=SCB_URL)
    p.add_argument("--commit", default=SCB_COMMIT)
    p.set_defaults(func=cmd_scb_fetch)

    p = sub.add_parser("agents", help="configured agents")
    p.add_argument("--agents-file")
    p.set_defaults(func=cmd_agents)
    p = sub.add_parser("schemes", help="available context schemes")
    p.add_argument("--path", action="append", help="extra scheme file or directory")
    p.set_defaults(func=cmd_schemes)

    p = sub.add_parser("run", help="run an experiment (resumable)")
    p.add_argument("experiment")
    p.add_argument("--dry-run", action="store_true", help="print the episode graph and counts; run nothing")
    p.add_argument("--agent-override", help="replace every agent (runs go to runs/<name>@<agent>)")
    p.add_argument("--allow-frontier", action="store_true",
                   help="allow episodes with frontier-tier agents (or agents with no known tier)")
    p.add_argument("--jobs", type=int, default=1)
    p.add_argument("--sandbox", choices=["docker", "local"])
    p.add_argument("--retry-errors", action="store_true", help="re-run episodes recorded as harness_error")
    p.add_argument("--keep-workspaces", action="store_true")
    p.add_argument("--workspace-root", help="where temporary workspaces go (default: system temp)")
    p.add_argument("--run-dir", help="override runs/<name>")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("status", help="progress of an experiment")
    p.add_argument("experiment", help="experiment name or run directory")
    p.set_defaults(func=cmd_status)

    episode = sub.add_parser("episode", help="inspect episodes").add_subparsers(dest="sub", required=True)
    p = episode.add_parser("show")
    p.add_argument("episode_id", help="id or unique prefix")
    p.add_argument("--run", help="experiment name or run directory")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_episode_show)

    grader = sub.add_parser("grader", help="grader sandbox").add_subparsers(dest="sub", required=True)
    p = grader.add_parser("build", help="docker build the grader image from sandbox/")
    p.add_argument("--image")
    p.set_defaults(func=cmd_grader_build)

    from cdbench.repotasks.cli import register as register_repotasks
    register_repotasks(sub)
    try:
        from cdbench.analysis.cli import register
    except ImportError:
        pass
    else:
        register(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except HarnessError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
