"""``cdb repotask ...``: list, show, pull, validate and clean up repository tasks."""

from __future__ import annotations

import json
import sys
from collections import defaultdict

from . import find_task, get_source, tasks_for
from .container import docker_ok, image_info, remove_labelled


def _table(rows, header):
    widths = [max(len(str(r[i])) for r in [header, *rows]) for i in range(len(header))]
    for row in [header, *rows]:
        print("  ".join(str(c).ljust(w) for c, w in zip(row, widths)).rstrip())


def _validations(source, tasks):
    from .env import load_env
    from .validate import load_validation
    out = {}
    envs = {}
    for task in tasks:
        if task.repository not in envs:
            envs[task.repository] = load_env(task.repository)
        env = envs[task.repository]
        out[task.id] = load_validation(task, source.revision, env.image_id) if env else None
    return out, envs


def cmd_list(args) -> int:
    from .trees import tree_meta

    source = get_source(args.source)
    tasks = tasks_for(source, args.repo)
    vals, envs = _validations(source, tasks)
    by_repo = defaultdict(list)
    for task in tasks:
        by_repo[task.repository].append(task)
    if args.repo:
        rows = []
        for task in by_repo[args.repo]:
            v = vals.get(task.id)
            meta = tree_meta(task.repository, task.base_commit)
            rows.append([task.index, task.id, task.date[:10], task.base_commit[:10],
                         f"{meta['loc']:,}" if meta else "-",
                         "-" if v is None else ("valid" if v.valid else "INVALID: " + "; ".join(v.reasons)[:70])])
        _table(rows, ["#", "task", "merged", "base", "loc", "validation"])
        return 0
    rows = []
    for repo, items in sorted(by_repo.items()):
        image = image_info(items[0].image)
        latest = max(items, key=lambda t: (t.date, t.id))
        meta = tree_meta(repo, latest.base_commit)
        checked = [vals[t.id] for t in items if vals.get(t.id) is not None]
        rows.append([f"{source.name}:{repo}", len(items), f"{min(t.date for t in items)[:10]}..{max(t.date for t in items)[:10]}",
                     f"{meta['loc']:,}" if meta else "-", f"{meta['code_files']:,}" if meta else "-",
                     f"{image['size'] / 1e9:.2f} GB" if image else "not pulled",
                     "yes" if envs.get(repo) else "-",
                     f"{sum(v.valid for v in checked)}/{len(checked)}" if checked else "-"])
    _table(rows, ["repository", "tasks", "merged", "loc", "code files", "image", "env", "valid/checked"])
    print(f"\n{source.licence_note()}")
    print("loc and files are measured at the latest task's base commit, once its tree has been exported "
          "(`cdb repotask pull`).")
    return 0


def cmd_show(args) -> int:
    source = get_source(args.source)
    task = find_task(source, args.task_id)
    vals, envs = _validations(source, [task])
    v = vals.get(task.id)
    if args.json:
        data = {k: getattr(task, k) for k in ("id", "source", "repository", "index", "image", "repo_path",
                                                 "base_commit", "date", "url", "setup_commands")}
        data["hidden_files"] = list(task.hidden.files)
        data["keep_passing_expected"] = sum(task.keep_passing.values())
        data["validation"] = v.to_json() if v else None
        print(json.dumps(data, indent=2, default=list))
        return 0
    print(f"{task.id}  #{task.index} of {task.ladder_id}  merged {task.date}  {task.url}")
    print(f"image {task.image}  repo at {task.repo_path}  base {task.base_commit}")
    print(f"hidden tests: {', '.join(task.hidden.files)}  via {list(task.hidden.commands)}")
    print(f"repository suite via {list(task.regression.commands)}; source expects {sum(task.keep_passing.values())} "
          "passing after the reference change")
    if v is None:
        print("validation: not run (or stale)")
    else:
        print(f"validation: {'valid' if v.valid else 'INVALID'} {'; '.join(v.reasons)}  must_keep {len(v.must_keep)} "
              f"dropped {v.dropped}")
    print("\n--- problem statement ---\n" + task.problem_statement.strip())
    return 0


def cmd_pull(args) -> int:
    from .env import build_env, ensure_base_image
    from .trees import export_tree

    ok, detail = docker_ok()
    if not ok:
        print(f"error: docker unavailable: {detail}", file=sys.stderr)
        return 2
    source = get_source(args.source)
    tasks = tasks_for(source, args.repo)
    base = ensure_base_image(tasks[0], allow_pull=True)
    print(f"{tasks[0].image}: {base['size'] / 1e9:.2f} GB")
    if args.no_env:
        return 0
    env = build_env(tasks, rebuild=args.rebuild)
    print(f"environment {env.tag}: {env.size / 1e9:.2f} GB (built from {env.env_task}); "
          f"{sum(1 for s in env.steps if s['returncode'] not in (0,))} of {len(env.steps)} setup commands failed")
    for task in sorted(tasks, key=lambda t: t.index):
        tree = export_tree(env.tag, task.repo_path, task.repository, task.base_commit)
        print(f"  exported {task.id} base {task.base_commit[:10]} -> {tree}")
    return 0


def cmd_validate(args) -> int:
    from .env import require_env
    from .env import env_path_prefix
    from .validate import docker_box_factory, validate_many

    source = get_source(args.source)
    if args.repo:
        tasks = tasks_for(source, args.repo)
    elif args.task_ids:
        tasks = [find_task(source, t) for t in args.task_ids]
    else:
        print("error: give task ids or --repo", file=sys.stderr)
        return 2
    if args.limit:
        tasks = sorted(tasks, key=lambda t: (t.repository, t.index))[: args.limit]
    failures = 0
    for repo in sorted({t.repository for t in tasks}):
        env = require_env(repo)
        mine = [t for t in tasks if t.repository == repo]
        print(f"{repo}: validating {len(mine)} tasks in {env.tag} (gold twice, no patch once; jobs {args.jobs})")
        results = validate_many(mine, source.revision, env.image_id,
                                docker_box_factory(env.tag, mine[0].repo_path,
                                                   path_prefix=env_path_prefix(env, mine[0].repo_path)), jobs=args.jobs, force=args.force)
        for v in results:
            print(f"  {'valid  ' if v.valid else 'INVALID'} {v.task_id}  must_keep {len(v.must_keep)}  "
                  f"{'; '.join(v.reasons)}")
            failures += not v.valid
        print(f"  {sum(v.valid for v in results)}/{len(results)} valid")
    return 0 if not failures else 1


def cmd_cleanup(args) -> int:
    names = remove_labelled()
    print(f"removed {len(names)} containers" + (f": {', '.join(names)}" if names else ""))
    return 0


def register(sub) -> None:
    rt = sub.add_parser("repotask", help="tasks on real repositories (AGENTbench)").add_subparsers(dest="sub", required=True)
    p = rt.add_parser("list", help="repositories (size, task count, dates, validation) or one repository's tasks")
    p.add_argument("--repo")
    p.add_argument("--source", default="agentbench")
    p.set_defaults(func=cmd_list)
    p = rt.add_parser("show", help="one task")
    p.add_argument("task_id")
    p.add_argument("--source", default="agentbench")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_show)
    p = rt.add_parser("pull", help="pull a repository's image, build its environment (network), export base trees")
    p.add_argument("repo")
    p.add_argument("--source", default="agentbench")
    p.add_argument("--no-env", action="store_true", help="only pull the image")
    p.add_argument("--rebuild", action="store_true", help="rebuild the environment image")
    p.set_defaults(func=cmd_pull)
    p = rt.add_parser("validate", help="gold patch must pass twice, no patch must fail; results are cached")
    p.add_argument("task_ids", nargs="*")
    p.add_argument("--repo")
    p.add_argument("--source", default="agentbench")
    p.add_argument("--jobs", type=int, default=2)
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--force", action="store_true", help="re-validate even if a cached result exists")
    p.set_defaults(func=cmd_validate)
    p = rt.add_parser("cleanup", help="remove containers this harness left behind")
    p.set_defaults(func=cmd_cleanup)
