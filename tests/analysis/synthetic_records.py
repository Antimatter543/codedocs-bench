"""SYNTHETIC record generator. Test helper only: never part of the cdbench package.

Every record it writes is fake. By default it sets ``synthetic: true`` so the analysis refuses it unless
told otherwise; tests opt in with ``allow_synthetic=True``. It exists to plant known effects (an awful/clean
ratio, a candidate's position between the anchors, a scheme's saving) under realistic heavy-tailed noise
and check that the analysis recovers them.

Noise model, in log space, for one run:  ln effort = ln base_k + seed_k(s) + arm effect + noise
- ``seed_k(s)``: Normal(0, seed_sd), shared by every arm at the same stage and seed (pairing helps).
- ``noise``: Student-t with ``tail_df`` degrees of freedom, scaled by ``noise_sd`` (heavy tails).
- A run ends clean with probability ``clean_rate``; a run that does not is charged the PAR-2 penalty by
  the analysis, whatever effort it records.
"""
from __future__ import annotations

import hashlib
import json
import math
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def episode_id_for(key: dict[str, Any]) -> str:
    canon = json.dumps(key, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode()).hexdigest()[:16]


def make_record(
    *,
    ladder: str,
    checkpoint: int,
    role: str,
    protocol: str,
    parent: dict[str, Any],
    agent_id: str,
    seed: int,
    effort: float,
    clean: bool,
    scheme: str = "none",
    author: str | None = None,
    status: str | None = None,
    loc_before: int = 1000,
    effort_cap: float | None = 2_000_000,
    synthetic: bool = True,
    entry_passing: bool | None = True,
    file_rereads: int = 0,
    lines_added: int = 50,
    lines_deleted: int = 10,
    legacy_touch: float = 0.01,
    regressions: int = 0,
    doc_tokens: int = 0,
    injected_tokens: int = 0,
    adopted: bool | None = None,
    reference_rot: float | None = None,
    stale_by: int = 0,
    excluded: bool = False,
    flags: tuple[str, ...] = (),
    tag: str = "",
) -> dict[str, Any]:
    """One schema-version-1 record (docs/RECORD_SCHEMA.md) with consistent token, dollar and time fields."""
    key = {
        "ladder": ladder, "checkpoint": checkpoint, "role": role, "protocol": protocol, "parent": parent,
        "agent": {"id": agent_id, "adapter": "synthetic-test", "model": f"synthetic-{agent_id}", "effort": None,
                  "prompt_variant": "default" + (f"-{tag}" if tag else "")},
        "scheme": scheme, "seed": seed, "author": author,
    }
    eid = episode_id_for(key)
    solved = clean if regressions == 0 else True
    if status is None:
        status = "completed" if clean else "timeout"
    entry = None if parent.get("kind") == "empty" else {"passing": entry_passing, "by_checkpoint": {}}
    return {
        "schema": 1,
        "episode_id": eid,
        "synthetic": synthetic,
        "key": key,
        "started_at": "2026-12-03T00:00:00Z",
        "status": status,
        "status_detail": "",
        "result_snapshot": eid * 2 + "00000000",
        "effort": {
            "input_tokens": int(effort * 0.5),
            "cache_read_tokens": int(effort * 0.4 / 0.1),
            "cache_write_tokens": 0,
            "output_tokens": int(effort * 0.1 / 5),
            "effort": float(effort),
            "cost_usd": effort * 3e-6,
            "cost_source": "computed",
            "wall_s": effort / 1000.0,
            "turns": max(1, int(effort / 20000)),
            "tool_calls": max(0, int(effort / 5000)),
            "tool_calls_by_name": {},
            "files_read": 5,
            "file_rereads": file_rereads,
        },
        "change": {
            "files_touched": 2, "files_added": 1, "files_deleted": 0,
            "lines_added": lines_added, "lines_deleted": lines_deleted, "lines_added_new_files": lines_added // 2,
            "legacy_touch": legacy_touch, "locality": 0.5, "doc_lines_added": 0, "doc_lines_deleted": 0,
        },
        "grade": {
            "entry": entry,
            "exit": {"by_checkpoint": {}},
            "stage_pass_frac": 1.0 if solved else 0.5,
            "solved": solved,
            "regressions": regressions,
            "clean": clean,
            "failed_tests": [],
        },
        "repo": {"loc_before": loc_before, "loc": loc_before + lines_added - lines_deleted, "files": 5,
                 "functions": 20, "cc_mean": 3.0, "cc_max": 9, "longest_function": 40, "duplication": 0.0,
                 "comment_ratio": 0.1},
        "context": {"doc_files": 1 if doc_tokens else 0, "doc_tokens": doc_tokens, "injected_tokens": injected_tokens,
                    "adopted": adopted, "reference_rot": reference_rot, "stale_by": stale_by},
        "integrity": {"flags": list(flags), "excluded": excluded},
        "environment": {"harness_version": "synthetic", "cdbench_version": "0.1.0", "ambient_fingerprint": "x",
                        "caps": {"max_turns": 150, "timeout_s": 1800, "max_cost_usd": 5.0,
                                 "effort_cap": effort_cap}},
    }


def write_records(runs_dir: Path, experiment: str, records: list[dict[str, Any]]) -> Path:
    exp = Path(runs_dir) / experiment
    for r in records:
        d = exp / "episodes" / r["episode_id"]
        d.mkdir(parents=True, exist_ok=True)
        (d / "record.json").write_text(json.dumps(r, indent=1), encoding="utf-8")
    (exp / "episodes").mkdir(parents=True, exist_ok=True)
    return exp


def anchor_parent(anchor: str) -> dict[str, Any]:
    return {"kind": "anchor", "anchor": anchor, "episode_id": None, "snapshot": f"sha-{anchor}"}


def episode_parent(rec: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "episode", "anchor": None, "episode_id": rec["episode_id"], "snapshot": rec["result_snapshot"]}


EMPTY_PARENT = {"kind": "empty", "anchor": None, "episode_id": None, "snapshot": None}


@dataclass
class SyntheticWorld:
    """A ladder with planted per-stage costs and awful/clean ratios."""

    seed: int = 0
    ladder: str = "synth"
    n_stages: int = 4
    base_effort: float = 200_000.0
    stage_growth: float = 1.15
    awful_ratio: dict[int, float] = field(default_factory=dict)  # checkpoint -> planted ratio
    default_ratio: float = 1.3
    seed_sd: float = 0.25
    noise_sd: float = 0.2
    tail_df: float = 4.0
    effort_cap: float = 2_000_000.0
    clean_loc: int = 1000
    awful_loc_factor: float = 1.2

    def __post_init__(self) -> None:
        self.rng = random.Random(self.seed)
        self._seed_effects: dict[tuple, float] = {}

    # -- noise
    def t_noise(self) -> float:
        z = self.rng.gauss(0.0, 1.0)
        chi = self.rng.gammavariate(self.tail_df / 2.0, 2.0)
        return self.noise_sd * z / math.sqrt(chi / self.tail_df)

    def seed_effect(self, cp: int, seed: int) -> float:
        k = (cp, seed)
        if k not in self._seed_effects:
            self._seed_effects[k] = random.Random(f"{self.seed}-{cp}-{seed}").gauss(0.0, self.seed_sd)
        return self._seed_effects[k]

    def base(self, cp: int) -> float:
        return self.base_effort * self.stage_growth ** (cp - 1)

    def ratio(self, cp: int) -> float:
        return self.awful_ratio.get(cp, self.default_ratio)

    def cost(self, cp: int, seed: int, log_shift: float) -> float:
        return math.exp(math.log(self.base(cp)) + self.seed_effect(cp, seed) + log_shift + self.t_noise())

    def outcome(self, p: float) -> bool:
        return self.rng.random() < p

    # -- protocols
    def calibrate(self, agent: str = "probe-a", seeds: range | list[int] = range(30), stages: list[int] | None = None,
                  clean_rate: float = 1.0, awful_clean_rate: float | None = None, ratio: float | None = None,
                  agent_shift: float = 0.0, **kw: Any) -> list[dict[str, Any]]:
        out = []
        stages = stages if stages is not None else list(range(2, self.n_stages + 1))
        awful_clean_rate = clean_rate if awful_clean_rate is None else awful_clean_rate
        for cp in stages:
            r = ratio if ratio is not None else self.ratio(cp)
            for s in seeds:
                for anchor, shift, p, loc in (("clean", 0.0, clean_rate, self.clean_loc),
                                             ("awful", math.log(r), awful_clean_rate,
                                              int(self.clean_loc * self.awful_loc_factor))):
                    ok = self.outcome(p)
                    out.append(make_record(
                        ladder=self.ladder, checkpoint=cp, role="probe", protocol="calibrate",
                        parent=anchor_parent(anchor), agent_id=agent, seed=s,
                        effort=self.cost(cp, s, shift + agent_shift), clean=ok, loc_before=loc,
                        effort_cap=self.effort_cap,
                        file_rereads=self.rng.randint(0, 3) + (4 if anchor == "awful" else 0),
                        lines_added=60 if anchor == "clean" else 140, legacy_touch=0.01 if anchor == "clean" else 0.08,
                        **kw))
        return out

    def author_runs(self, author: str, probe: str | None, seeds: range | list[int], quality: float,
                    protocol: str = "probe", probes_per_snapshot: int = 1, clean_rate: float = 1.0,
                    probe_clean_rate: float = 1.0, author_shift: float = 0.0, scheme: str = "none",
                    entry_passing: bool | None = True, **kw: Any) -> list[dict[str, Any]]:
        """Author trajectories (1..n_stages) and, for protocol 'probe', forked probes on each snapshot.

        ``quality`` plants the candidate's position between the anchors: probe ln cost on its snapshots is
        ln clean + (1 - quality) * ln(awful ratio), so the planted XI is 100 * quality.
        """
        out = []
        for s in seeds:
            prev = None
            loc = 0
            for cp in range(1, self.n_stages + 1):
                parent = EMPTY_PARENT if prev is None else episode_parent(prev)
                a = make_record(
                    ladder=self.ladder, checkpoint=cp, role="author", protocol=protocol, parent=parent,
                    agent_id=author, seed=s, scheme=scheme,
                    effort=self.cost(cp, s + 10_000, author_shift), clean=self.outcome(clean_rate), loc_before=loc,
                    effort_cap=self.effort_cap, entry_passing=entry_passing, **kw)
                out.append(a)
                if probe and protocol == "probe" and prev is not None:
                    for j in range(probes_per_snapshot):
                        out.append(make_record(
                            ladder=self.ladder, checkpoint=cp, role="probe", protocol="probe",
                            parent=episode_parent(prev), agent_id=probe, seed=s * 100 + j, author=author,
                            scheme=scheme, effort=self.cost(cp, s * 100 + j, (1 - quality) * math.log(self.ratio(cp))),
                            clean=self.outcome(probe_clean_rate), loc_before=loc, effort_cap=self.effort_cap,
                            entry_passing=entry_passing, **kw))
                loc = loc + 300
                prev = a
        return out

    def frozen(self, probe: str, scheme: str, seeds: range | list[int], saving_ratio: float,
               scribe_effort: float = 20_000.0, stages: list[int] | None = None, anchor: str = "clean",
               clean_rate: float = 1.0, adopted_rate: float = 0.8, doc_tokens: int = 1500,
               reference_rot: float = 0.0, stale: bool = False) -> list[dict[str, Any]]:
        """Frozen-code arm. ``scheme='none'`` gives the control (no scribe)."""
        out = []
        stages = stages if stages is not None else list(range(2, self.n_stages + 1))
        shift_anchor = 0.0 if anchor == "clean" else math.log(self.ratio(2))
        for cp in stages:
            for s in seeds:
                parent = anchor_parent(anchor)
                stale_by = 0
                if scheme != "none":
                    scp = cp - 1 - (1 if stale else 0)
                    scribe = make_record(
                        ladder=self.ladder, checkpoint=max(scp, 1), role="scribe", protocol="frozen",
                        parent=anchor_parent(anchor), agent_id="scribe-a", seed=s,
                        scheme=scheme if not stale else scheme.split(":", 1)[1].replace("+precedence", ""),
                        effort=scribe_effort * math.exp(0.3 * self.rng.gauss(0, 1)), clean=False, status="completed",
                        loc_before=self.clean_loc, effort_cap=self.effort_cap, doc_tokens=doc_tokens,
                        reference_rot=0.0, tag=f"{scheme}-{cp}")
                    out.append(scribe)
                    parent = episode_parent(scribe)
                    stale_by = 1 if stale else 0
                out.append(make_record(
                    ladder=self.ladder, checkpoint=cp, role="probe", protocol="frozen", parent=parent,
                    agent_id=probe, seed=s, scheme=scheme,
                    effort=self.cost(cp, s, shift_anchor + math.log(saving_ratio)), clean=self.outcome(clean_rate),
                    loc_before=self.clean_loc, effort_cap=self.effort_cap,
                    adopted=(self.outcome(adopted_rate) if scheme != "none" else None),
                    injected_tokens=doc_tokens if scheme != "none" else 0,
                    doc_tokens=doc_tokens if scheme != "none" else 0,
                    reference_rot=(reference_rot if scheme != "none" else None), stale_by=stale_by))
        return out

    def living(self, author: str, probe: str | None, scheme: str, seeds: range | list[int],
               upkeep_ratio: float, probe_ratio: float) -> list[dict[str, Any]]:
        out = []
        for s in seeds:
            prev = None
            loc = 0
            for cp in range(1, self.n_stages + 1):
                parent = EMPTY_PARENT if prev is None else episode_parent(prev)
                a = make_record(ladder=self.ladder, checkpoint=cp, role="author", protocol="living", parent=parent,
                                agent_id=author, seed=s, scheme=scheme,
                                effort=self.cost(cp, s + 20_000, math.log(upkeep_ratio)), clean=True, loc_before=loc,
                                effort_cap=self.effort_cap, doc_tokens=800 if scheme != "none" else 0,
                                adopted=(True if scheme != "none" and cp > 1 else None))
                out.append(a)
                if probe and prev is not None:
                    out.append(make_record(ladder=self.ladder, checkpoint=cp, role="probe", protocol="living",
                                           parent=episode_parent(prev), agent_id=probe, seed=s, scheme=scheme,
                                           author=author, effort=self.cost(cp, s, math.log(probe_ratio)), clean=True,
                                           loc_before=loc, effort_cap=self.effort_cap,
                                           adopted=(True if scheme != "none" else None)))
                loc += 300
                prev = a
        return out
