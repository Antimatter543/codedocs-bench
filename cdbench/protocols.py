"""Protocols (DESIGN.md section 3): expand an experiment TOML into a graph of episodes and run it.

Experiment file (see experiments/*.toml for commented examples):

    name = "calib-tillr"                 # run directory: runs/<name>  (default: the file's stem)
    protocol = "calibrate"               # calibrate | probe | solo | frozen | living
    ladders = ["tillr"]
    seeds = [0, 1, 2]                    # or n_seeds = 3
    sandbox = "docker"                   # docker | local   (CLI --sandbox overrides)
    scheme_paths = ["my_schemes"]        # optional extra scheme directories
    agents_file = "configs/agents.toml"  # optional
    [caps]
    max_turns = 150
    timeout_s = 1800
    max_cost_usd = 5.0
    effort_cap = 0
    [<protocol>]                         # protocol-specific table, below

Graph nodes have logical names; their episode ids are resolved lazily, because an episode's key holds its
parent's result snapshot, which exists only once the parent has run. Everything is content-addressed, so a
re-run skips completed episodes and resumes where it stopped.
"""

from __future__ import annotations

import json
import threading
import tomllib
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path

from .agents import NOOP_AGENT, load_agents, load_prices
from .agents.base import ABORT, AgentConfig, Aborted, Caps
from .episode import EpisodeSpec, ParentRef, RunContext, cleanup_staging, run_episode
from .grade import Grader
from .ladder import Ladder, load_ladder
from .schemes import Scheme, resolve_scheme
from .util import HarnessError, atomic_write_json, repo_root, utc_now

PROTOCOL_TABLES = {
    "calibrate": {"probes", "anchors", "stages", "scheme"},
    "probe": {"authors", "probe", "probe_at", "probe_seeds", "scheme"},
    "solo": {"authors", "scheme"},
    "frozen": {"scribe", "probe", "schemes", "anchors", "stages", "scribe_seed"},
    "living": {"authors", "schemes"},
}
TOP_LEVEL = {"name", "protocol", "ladders", "seeds", "n_seeds", "sandbox", "scheme_paths", "agents_file", "caps",
             "description", "repotasks"} | set(PROTOCOL_TABLES)
# [repotasks]: settings for ladders that are repository task sets ("agentbench:<repo>"), frozen protocol only.
REPOTASK_FIELDS = {"max_tasks", "tasks", "reference", "scribe_timeout_s"}


class ExperimentError(HarnessError):
    pass


@dataclass
class Node:
    name: str
    ladder: Ladder
    checkpoint: int
    role: str
    protocol: str
    agent: AgentConfig
    scheme: Scheme
    seed: int
    author: str | None = None
    parent: tuple = ("empty",)          # ("empty",) | ("anchor", name) | ("node", node_name)
    docs_from: str | None = None        # node name whose result supplies stale docs

    @property
    def deps(self) -> list[str]:
        out = [self.parent[1]] if self.parent[0] == "node" else []
        if self.docs_from:
            out.append(self.docs_from)
        return out

    def describe(self) -> dict:
        return {"name": self.name, "ladder": self.ladder.id, "checkpoint": self.checkpoint, "role": self.role,
                "protocol": self.protocol, "agent": self.agent.id, "scheme": self.scheme.id, "seed": self.seed,
                "author": self.author, "parent": list(self.parent), "docs_from": self.docs_from}


@dataclass
class Experiment:
    name: str
    protocol: str
    path: Path | None
    raw: dict
    ladders: list[Ladder]
    caps: Caps
    sandbox: str
    agents: dict[str, AgentConfig]
    scheme_paths: list[str]
    nodes: list[Node] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    run_dir_override: Path | None = None
    scribe_caps: Caps | None = None

    @property
    def run_dir(self) -> Path:
        return self.run_dir_override or (repo_root() / "runs" / self.name)


# ---------------------------------------------------------------------- loading and planning

def load_experiment(path: Path, *, agent_override: str | None = None, sandbox: str | None = None,
                    agents_file: Path | None = None) -> Experiment:
    path = Path(path)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ExperimentError(f"{path}: {exc}") from exc
    return experiment_from_dict(raw, path=path, agent_override=agent_override, sandbox=sandbox,
                                agents_file=agents_file)


def experiment_from_dict(raw: dict, *, path: Path | None = None, agent_override: str | None = None,
                         sandbox: str | None = None, agents_file: Path | None = None) -> Experiment:
    unknown = set(raw) - TOP_LEVEL
    if unknown:
        raise ExperimentError(f"unknown experiment fields: {sorted(unknown)}")
    protocol = raw.get("protocol")
    if protocol not in PROTOCOL_TABLES:
        raise ExperimentError(f"protocol must be one of {sorted(PROTOCOL_TABLES)}")
    table = raw.get(protocol) or {}
    bad = set(table) - PROTOCOL_TABLES[protocol]
    if bad:
        raise ExperimentError(f"[{protocol}] has unknown fields {sorted(bad)}; allowed {sorted(PROTOCOL_TABLES[protocol])}")
    name = raw.get("name") or (path.stem if path else None)
    if not name or any(c in name for c in "/\\") or name.startswith("."):
        raise ExperimentError("experiment needs a plain 'name'")
    if agent_override:
        name = f"{name}@{agent_override}"
    if agents_file is None and raw.get("agents_file"):
        agents_file = (path.parent if path else Path.cwd()) / raw["agents_file"]
        if not agents_file.exists():
            agents_file = repo_root() / raw["agents_file"]
    agents = load_agents(agents_file)
    ladders = []
    for ladder_id in raw.get("ladders") or []:
        # A path-like entry ("tests/fixtures/ladders/mini") is relative to the repository root.
        ladder = load_ladder(repo_root() / ladder_id if "/" in str(ladder_id) and ":" not in str(ladder_id)
                             else ladder_id)
        if getattr(ladder, "is_repo", False) and protocol != "frozen":
            raise ExperimentError(f"{ladder.id}: repository task sets run only under the frozen protocol")
        if ladder.deps.needs_deps:
            raise ExperimentError(
                f"ladder {ladder.id} needs packages the grader does not have ({'; '.join(ladder.deps.reasons[:3])}). "
                "It is loadable but cannot be run: the grader image is standard library + pytest only.")
        ladders.append(ladder)
    if not ladders:
        raise ExperimentError("experiment lists no ladders")
    try:
        caps = Caps.from_dict(raw.get("caps"))
    except (TypeError, ValueError) as exc:
        raise ExperimentError(f"[caps]: {exc}") from exc
    exp = Experiment(name=name, protocol=protocol, path=path, raw=raw, ladders=ladders, caps=caps,
                     sandbox=sandbox or raw.get("sandbox", "docker"), agents=agents,
                     scheme_paths=[str((path.parent if path else Path.cwd()) / p) for p in raw.get("scheme_paths", [])])
    if exp.sandbox not in ("docker", "local"):
        raise ExperimentError("sandbox must be docker or local")
    rt = raw.get("repotasks") or {}
    bad = set(rt) - REPOTASK_FIELDS
    if bad:
        raise ExperimentError(f"[repotasks] has unknown fields {sorted(bad)}; allowed {sorted(REPOTASK_FIELDS)}")
    if rt.get("scribe_timeout_s"):
        exp.scribe_caps = Caps(**{**caps.as_dict(), "timeout_s": int(rt["scribe_timeout_s"])})
    plan(exp, table, agent_override)
    return exp


def _seeds(raw: dict, key: str = "seeds", default=(0,)) -> list[int]:
    if key in raw:
        seeds = raw[key]
        if not isinstance(seeds, list) or not all(isinstance(s, int) for s in seeds) or not seeds:
            raise ExperimentError(f"{key} must be a non-empty list of integers")
        return list(seeds)
    if key == "seeds" and "n_seeds" in raw:
        return list(range(int(raw["n_seeds"])))
    return list(default)


def plan(exp: Experiment, table: dict, agent_override: str | None) -> None:
    def agent(agent_id: str) -> AgentConfig:
        chosen = agent_override or agent_id
        if chosen not in exp.agents:
            raise ExperimentError(f"unknown agent {chosen!r}; known: {', '.join(sorted(exp.agents))}")
        return exp.agents[chosen]

    def agent_list(key: str) -> list[AgentConfig]:
        ids = table.get(key)
        if not ids or not isinstance(ids, list):
            raise ExperimentError(f"[{exp.protocol}] needs a non-empty list '{key}'")
        # Under --agent-override several listed agents become one; keep it once.
        return list({a.id: a for a in (agent(i) for i in ids)}.values())

    def scheme(name: str) -> Scheme:
        resolved = resolve_scheme(name, exp.scheme_paths)
        if resolved.stale_by and exp.protocol != "frozen":
            raise ExperimentError(f"{name}: stale: schemes are only defined for the frozen protocol")
        return resolved

    def stages(ladder: Ladder) -> list[int]:
        if getattr(ladder, "is_repo", False):
            return repo_stages(ladder)
        wanted = table.get("stages", list(range(2, ladder.n_checkpoints + 1)))
        for s in wanted:
            if not 2 <= s <= ladder.n_checkpoints:
                raise ExperimentError(f"{ladder.id}: stage {s} out of range 2..{ladder.n_checkpoints}")
        return list(wanted)

    rt = exp.raw.get("repotasks") or {}

    def repo_stages(ladder) -> list[int]:
        """Validated task indices: [repotasks] tasks (ids or indices), else the first max_tasks by date."""
        valid = ladder.valid_indices()
        if rt.get("tasks"):
            wanted = []
            for t in rt["tasks"]:
                matches = [x.index for x in ladder.tasks if t in (x.index, x.id)]
                if not matches:
                    raise ExperimentError(f"{ladder.id}: no task {t!r}")
                if matches[0] not in valid:
                    raise ExperimentError(f"{ladder.id}: task {t!r} is not validated (`cdb repotask validate`)")
                wanted.append(matches[0])
            return wanted
        if not valid:
            raise ExperimentError(f"{ladder.id}: no validated tasks; run `cdb repotask validate --repo "
                                  f"{ladder.repository}` first")
        return valid[: int(rt.get("max_tasks", len(valid)))]

    def repo_reference(ladder, chosen: list[int]) -> int:
        ref = rt.get("reference", "earliest")
        if ref == "earliest":
            return min(chosen, key=lambda k: (ladder.commit_date(k) or ladder.task(k).date, k))
        matches = [x.index for x in ladder.tasks if ref in (x.index, x.id)]
        if not matches or matches[0] not in ladder.valid_indices():
            raise ExperimentError(f"{ladder.id}: reference {ref!r} is not a validated task")
        return matches[0]

    seeds = _seeds(exp.raw)
    nodes: list[Node] = []
    p = exp.protocol

    def chain(ladder, author_cfg, sch, seed, prefix, protocol) -> list[Node]:
        out = []
        for k in range(1, ladder.n_checkpoints + 1):
            parent = ("empty",) if k == 1 else ("node", out[-1].name)
            out.append(Node(f"{prefix}/c{k}", ladder, k, "author", protocol, author_cfg, sch, seed,
                            parent=parent))
        return out

    for ladder in exp.ladders:
        if p == "calibrate":
            sch = scheme(table.get("scheme", "none"))
            anchors = table.get("anchors", ["clean", "awful"])
            for probe in agent_list("probes"):
                for anchor in anchors:
                    for s in stages(ladder):
                        if not ladder.has_anchor(anchor, s - 1):
                            raise ExperimentError(f"{ladder.id}: no {anchor} anchor at checkpoint {s - 1}")
                        for seed in seeds:
                            nodes.append(Node(f"{ladder.id}/calibrate/{probe.id}/{anchor}/c{s}/s{seed}", ladder, s,
                                              "probe", p, probe, sch, seed, parent=("anchor", anchor)))
        elif p == "solo":
            sch = scheme(table.get("scheme", "none"))
            for author in agent_list("authors"):
                for seed in seeds:
                    nodes += chain(ladder, author, sch, seed, f"{ladder.id}/solo/{author.id}/{sch.id}/s{seed}", p)
        elif p == "living":
            schemes = table.get("schemes") or []
            if not schemes:
                raise ExperimentError("[living] needs a non-empty list 'schemes'")
            for author in agent_list("authors"):
                for name in schemes:
                    sch = scheme(name)
                    for seed in seeds:
                        nodes += chain(ladder, author, sch, seed, f"{ladder.id}/living/{author.id}/{sch.id}/s{seed}", p)
        elif p == "probe":
            sch = scheme(table.get("scheme", "none"))
            probe = agent(table.get("probe") or _require(table, "probe", p))
            probe_at = table.get("probe_at", list(range(1, ladder.n_checkpoints)))
            for k in probe_at:
                if not 1 <= k < ladder.n_checkpoints:
                    raise ExperimentError(f"{ladder.id}: probe_at {k} out of range 1..{ladder.n_checkpoints - 1}")
            probe_seeds = _seeds(table, "probe_seeds", default=(0,))
            for author in agent_list("authors"):
                for seed in seeds:
                    authors = chain(ladder, author, sch, seed, f"{ladder.id}/probe/{author.id}/s{seed}", p)
                    nodes += authors
                    for k in probe_at:
                        for ps in probe_seeds:
                            nodes.append(Node(f"{ladder.id}/probe/{author.id}/s{seed}/fork{k}/{probe.id}/p{ps}",
                                              ladder, k + 1, "probe", p, probe, sch, ps, author=author.id,
                                              parent=("node", authors[k - 1].name)))
        elif p == "frozen":
            scribe_agent = agent(table.get("scribe") or _require(table, "scribe", p))
            probe = agent(table.get("probe") or _require(table, "probe", p))
            scribe_seed = int(table.get("scribe_seed", 0))
            schemes = table.get("schemes") or []
            if not schemes:
                raise ExperimentError("[frozen] needs a non-empty list 'schemes'")
            scribes: dict[tuple[str, str, int], Node] = {}

            def scribe_node(base: Scheme, anchor: str, k: int) -> Node:
                key = (base.id, anchor, k)
                if key not in scribes:
                    who = scribe_agent if base.writer_prompt else NOOP_AGENT
                    node = Node(f"{ladder.id}/frozen/scribe/{base.id}/{anchor}/c{k}", ladder, k, "scribe", p, who,
                                base, scribe_seed, parent=("anchor", anchor))
                    scribes[key] = node
                    nodes.append(node)
                return scribes[key]

            if getattr(ladder, "is_repo", False):
                nodes += _plan_repo_frozen(ladder, stages(ladder), schemes, scheme, seeds, scribe_agent, probe,
                                           scribe_seed, repo_reference, exp)
                continue
            for anchor in table.get("anchors", ["clean"]):
                for s in stages(ladder):
                    if not ladder.has_anchor(anchor, s - 1):
                        raise ExperimentError(f"{ladder.id}: no {anchor} anchor at checkpoint {s - 1}")
                    for name in schemes:
                        sch = scheme(name)
                        base = resolve_scheme(sch.base_id, exp.scheme_paths) if sch.stale_by else sch
                        prefix = f"{ladder.id}/frozen/{sch.id}/{anchor}/c{s}"
                        if sch.stale_by:
                            if s - 1 - sch.stale_by < 1:
                                exp.notes.append(f"{prefix}: skipped, no checkpoint {s - 1 - sch.stale_by} to take "
                                                 "stale docs from")
                                continue
                            docs = scribe_node(base, anchor, s - 1 - sch.stale_by)
                            parent, docs_from = ("anchor", anchor), docs.name
                        elif base.has_writer:
                            parent, docs_from = ("node", scribe_node(base, anchor, s - 1).name), None
                        else:
                            parent, docs_from = ("anchor", anchor), None
                        for seed in seeds:
                            nodes.append(Node(f"{prefix}/s{seed}", ladder, s, "probe", p, probe, sch, seed,
                                              parent=parent, docs_from=docs_from))
    names = [n.name for n in nodes]
    dupes = [n for n, c in Counter(names).items() if c > 1]
    if dupes:
        raise ExperimentError(f"duplicate episodes in plan (repeated seeds or agents?): {dupes[:3]}")
    exp.nodes = nodes


def _plan_repo_frozen(ladder, chosen: list[int], scheme_names: list[str], scheme, seeds, scribe_agent, probe,
                      scribe_seed: int, repo_reference, exp) -> list[Node]:
    """Frozen protocol on a repository: one scribe per (scheme, reference commit), its docs laid over every
    task's base tree. Hook-only schemes (repomap) cost nothing to regenerate, so they are generated per task and
    stay as fresh as on a ladder."""
    ref = repo_reference(ladder, chosen)
    out: list[Node] = []
    scribes: dict[tuple[str, int], Node] = {}

    def scribe_node(base, k: int) -> Node:
        if (base.id, k) not in scribes:
            who = scribe_agent if base.writer_prompt else NOOP_AGENT
            scribes[(base.id, k)] = Node(f"{ladder.id}/frozen/scribe/{base.id}/base/c{k}", ladder, k, "scribe",
                                         "frozen", who, base, scribe_seed, parent=("anchor", "base"))
            out.append(scribes[(base.id, k)])
        return scribes[(base.id, k)]

    for name in scheme_names:
        sch = scheme(name)
        if sch.stale_by:
            raise ExperimentError(f"{name}: stale: is not defined for repository tasks (docs are already written "
                                  "at one reference commit and laid over later tasks)")
        for k in chosen:
            if not sch.has_writer:
                docs_from = None
            elif sch.hook_only_writer:
                docs_from = scribe_node(sch, k).name
            else:
                docs_from = scribe_node(sch, ref).name
            for seed in seeds:
                out.append(Node(f"{ladder.id}/frozen/{sch.id}/base/c{k}/s{seed}", ladder, k, "probe", "frozen", probe,
                                sch, seed, parent=("anchor", "base"), docs_from=docs_from))
    exp.notes.append(f"{ladder.id}: tasks {chosen}; writer schemes document task {ref}'s base commit "
                     f"({ladder.task(ref).id})")
    return out


def _require(table: dict, key: str, protocol: str):
    raise ExperimentError(f"[{protocol}] needs '{key}'")


def plan_summary(exp: Experiment) -> dict:
    by_role = Counter(n.role for n in exp.nodes)
    by_agent = Counter(f"{n.role}:{n.agent.id}" for n in exp.nodes)
    return {"experiment": exp.name, "protocol": exp.protocol, "episodes": len(exp.nodes),
            "by_role": dict(sorted(by_role.items())), "by_agent": dict(sorted(by_agent.items())),
            "spend": tier_counts(exp),
            "ladders": [ladder.id for ladder in exp.ladders], "notes": exp.notes}


# ---------------------------------------------------------------------- spending guard

def _tier_label(agent: AgentConfig) -> str:
    if agent.tier is None:
        return f"{agent.effective_tier} (no tier declared)"
    if agent.tier != agent.effective_tier:
        return f"{agent.effective_tier} (unknown tier {agent.tier!r})"
    return agent.effective_tier


def tier_counts(exp: Experiment) -> dict[str, dict]:
    """Planned episodes per agent with its effective tier: {agent id: {"tier", "episodes"}}."""
    counts = Counter(n.agent.id for n in exp.nodes)
    agents = {n.agent.id: n.agent for n in exp.nodes}
    return {aid: {"tier": _tier_label(agents[aid]), "episodes": counts[aid]} for aid in sorted(counts)}


def frontier_refusal(exp: Experiment) -> str | None:
    """Why this experiment may not run without --allow-frontier, or None if it spends on no frontier agent.
    A missing or unknown tier counts as frontier."""
    counts = Counter(n.agent.id for n in exp.nodes if n.agent.effective_tier == "frontier")
    if not counts:
        return None
    agents = {n.agent.id: n.agent for n in exp.nodes}
    parts = [f"{aid} (tier {_tier_label(agents[aid])}) would run {n} episode{'s' if n != 1 else ''}"
             for aid, n in sorted(counts.items())]
    return (f"experiment {exp.name} spends on frontier-tier agents: {'; '.join(parts)} "
            f"({sum(counts.values())} of {len(exp.nodes)} planned episodes). Pass --allow-frontier to run them, "
            "or --agent-override <agent> to use a cheaper one (`cdb agents` lists tiers).")


# ---------------------------------------------------------------------- execution

@dataclass
class RunSummary:
    ran: int = 0
    skipped: int = 0
    blocked: list[str] = field(default_factory=list)
    statuses: Counter = field(default_factory=Counter)
    interrupted: bool = False
    ids: dict[str, str] = field(default_factory=dict)


def check_manifests(exp: Experiment) -> dict[str, dict]:
    """Write the run's manifest on first use; afterwards refuse to continue if a ladder changed."""
    path = exp.run_dir / "manifest.json"
    current = {ladder.id: ladder.manifest() for ladder in exp.ladders}
    if path.exists():
        stored = json.loads(path.read_text(encoding="utf-8"))
        for ladder_id, files in current.items():
            if ladder_id not in stored:
                stored[ladder_id] = files
                continue
            old = stored[ladder_id]
            changed = sorted(p for p in set(old) | set(files) if old.get(p) != files.get(p))
            if changed:
                raise ExperimentError(
                    f"ladder {ladder_id} changed since this experiment started ({len(changed)} files, e.g. "
                    f"{changed[0]}). Results would mix two versions of the ladder: start a new experiment name.")
        atomic_write_json(path, stored)
        return stored
    atomic_write_json(path, current)
    return current


def write_experiment_json(exp: Experiment) -> None:
    payload = {
        "written_at": utc_now(), "name": exp.name, "protocol": exp.protocol,
        "source": str(exp.path) if exp.path else None, "config": exp.raw, "sandbox": exp.sandbox,
        "caps": exp.caps.as_dict(), "agents": {a.id: a.key() for a in {n.agent.id: n.agent for n in exp.nodes}.values()},
        "schemes": {s.id: s.sha() for s in {n.scheme.id: n.scheme for n in exp.nodes}.values()},
        "summary": plan_summary(exp), "graph": [n.describe() for n in exp.nodes],
    }
    atomic_write_json(exp.run_dir / "experiment.json", payload)


def resolve_spec(node: Node, rc: RunContext, ids: dict[str, str]) -> EpisodeSpec | None:
    """Build the episode spec, or None if a dependency has no usable snapshot."""
    kind = node.parent[0]
    if kind == "empty":
        parent = ParentRef("empty")
    elif kind == "anchor":
        at = node.checkpoint if (node.role == "scribe" or getattr(node.ladder, "is_repo", False)) \
            else node.checkpoint - 1
        parent = ParentRef("anchor", anchor=node.parent[1], snapshot=rc.anchor_snapshot(node.ladder, node.parent[1], at))
    else:
        rec = rc.load_record(ids.get(node.parent[1], ""))
        if not rec or not rec.get("result_snapshot"):
            return None
        parent = ParentRef("episode", episode_id=rec["episode_id"], snapshot=rec["result_snapshot"])
    if node.docs_from:
        rec = rc.load_record(ids.get(node.docs_from, ""))
        if not rec or not rec.get("result_snapshot"):
            return None
        parent.docs_from = {"episode_id": rec["episode_id"], "snapshot": rec["result_snapshot"]}
    return EpisodeSpec(ladder=node.ladder, checkpoint=node.checkpoint, role=node.role, protocol=node.protocol,
                       parent=parent, agent=node.agent, scheme=node.scheme, seed=node.seed, author=node.author)


def execute(exp: Experiment, *, jobs: int = 1, retry_errors: bool = False, keep_workspaces: bool = False,
            workspace_root: Path | None = None, run_dir: Path | None = None, log=print,
            allow_frontier: bool = False) -> RunSummary:
    if jobs < 1:
        raise ExperimentError("--jobs must be at least 1")
    refusal = frontier_refusal(exp)
    if refusal and not allow_frontier:     # before anything is written
        raise ExperimentError("refusing to run: " + refusal)
    for ladder in exp.ladders:   # fail before writing anything if the grader cannot run
        if getattr(ladder, "is_repo", False):
            ladder.preflight()
        else:
            Grader(ladder, exp.sandbox, manifest={}).preflight()
    if run_dir is not None:
        exp.run_dir_override = Path(run_dir).resolve()
    exp_run_dir = exp.run_dir
    exp_run_dir.mkdir(parents=True, exist_ok=True)
    manifests = check_manifests(exp)
    removed = cleanup_staging(exp_run_dir)
    if removed:
        log(f"removed {removed} unfinished episode director{'y' if removed == 1 else 'ies'} from an earlier run")
    write_experiment_json(exp)
    rc = RunContext(run_dir=exp_run_dir, caps=exp.caps, sandbox=exp.sandbox, prices=load_prices(),
                    workspace_root=workspace_root, keep_workspaces=keep_workspaces, retry_errors=retry_errors,
                    manifests=manifests, scribe_caps=exp.scribe_caps)

    summary = RunSummary()
    by_name = {n.name: n for n in exp.nodes}
    dependents: dict[str, list[str]] = {n.name: [] for n in exp.nodes}
    for n in exp.nodes:
        for d in n.deps:
            dependents[d].append(n.name)
    waiting = {n.name: len(n.deps) for n in exp.nodes}
    ready = [n.name for n in exp.nodes if waiting[n.name] == 0]
    done: set[str] = set()
    total = len(exp.nodes)
    lock = threading.Lock()
    progress_path = exp_run_dir / "progress.json"

    def save_progress():
        atomic_write_json(progress_path, {"updated_at": utc_now(), "ids": summary.ids,
                                          "blocked": summary.blocked, "interrupted": summary.interrupted})

    def block(name: str):
        stack = [name]
        while stack:
            current = stack.pop()
            for child in dependents[current]:
                if child not in summary.blocked:
                    summary.blocked.append(child)
                    stack.append(child)

    def work(name: str):
        node = by_name[name]
        spec = resolve_spec(node, rc, summary.ids)
        if spec is None:
            return name, None, False
        record, ran = run_episode(spec, rc)
        return name, record, ran

    ABORT.clear()
    pool = ThreadPoolExecutor(max_workers=jobs)
    futures: dict[Future, str] = {}
    try:
        while ready or futures:
            while ready and len(futures) < jobs:
                name = ready.pop(0)
                futures[pool.submit(work, name)] = name
            finished, _ = wait(list(futures), return_when=FIRST_COMPLETED)
            for fut in finished:
                name = futures.pop(fut)
                try:
                    _, record, ran = fut.result()
                except Aborted:
                    continue
                except Exception as exc:   # noqa: BLE001 - resolving a node failed; the node is unusable
                    log(f"[error] {name}: {type(exc).__name__}: {exc}")
                    record, ran = None, False
                with lock:
                    done.add(name)
                    if record is None:
                        summary.blocked.append(name)
                        block(name)
                        log(f"[blocked] {name}: a dependency has no result snapshot")
                    else:
                        summary.ids[name] = record["episode_id"]
                        summary.statuses[record["status"]] += 1
                        if ran:
                            summary.ran += 1
                        else:
                            summary.skipped += 1
                        log(_progress_line(len(done), total, name, record, ran))
                        usable = bool(record.get("result_snapshot"))
                        for child in dependents[name]:
                            if not usable:
                                if child not in summary.blocked:
                                    summary.blocked.append(child)
                                    block(child)
                                continue
                            waiting[child] -= 1
                            if waiting[child] == 0 and child not in summary.blocked:
                                ready.append(child)
                    save_progress()
    except KeyboardInterrupt:
        summary.interrupted = True
        ABORT.set()
        log("interrupted: stopping running agents; unfinished episodes leave no record and will re-run")
        wait(list(futures))
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        save_progress()
        rc.close()
    return summary


def _progress_line(i: int, total: int, name: str, record: dict, ran: bool) -> str:
    grade = record.get("grade") or {}
    effort = (record.get("effort") or {}).get("effort")
    flags = ",".join((record.get("integrity") or {}).get("flags", []))
    parts = [f"[{i}/{total}]", "ran " if ran else "skip", record["episode_id"], name, record["status"]]
    if grade:
        parts.append(f"solved={grade.get('solved')} regr={grade.get('regressions')}")
    if effort is not None:
        parts.append(f"effort={effort:g}")
    if flags:
        parts.append(f"flags={flags}")
    if record["status"] == "harness_error":
        parts.append(f"({record.get('status_detail', '')[:160]})")
    return " ".join(parts)

