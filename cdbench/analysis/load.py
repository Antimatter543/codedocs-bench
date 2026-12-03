"""Read episode records (``runs/<experiment>/episodes/*/record.json``) into typed rows.

The contract is ``docs/RECORD_SCHEMA.md`` (schema version 1). Every optional field may be missing; a
missing value becomes ``None`` and the analysis that needs it reports how many rows lacked it.

Records are excluded, never silently, for these reasons (``LoadResult.excluded`` maps reason to items):

- ``synthetic``: written by the scripted adapter (no model ran). Kept only with ``allow_synthetic``.
- ``integrity_excluded``: the runner's integrity checks set ``integrity.excluded``.
- ``harness_error``: ``status == "harness_error"`` is a fault of the harness, not an agent outcome. Kept and
  penalised as a failure with ``penalise_harness_errors``.
- ``unreadable``: the file is not valid JSON or not an object.
- ``unsupported_schema``: ``schema`` is present and not 1.
- ``missing_key_fields``: no ladder, checkpoint, role, protocol, agent id or seed, so the record cannot be
  placed in any comparison.
- ``duplicate_episode``: the same ``episode_id`` was already loaded (an experiment directory given twice).
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

SUPPORTED_SCHEMA = 1

# Weights of DESIGN.md section 6: input + 0.1*cache_read + 1.25*cache_write + 5*output.
EFFORT_WEIGHTS = {"input_tokens": 1.0, "cache_read_tokens": 0.1, "cache_write_tokens": 1.25, "output_tokens": 5.0}

EXCLUSION_REASONS = (
    "synthetic",
    "integrity_excluded",
    "harness_error",
    "unreadable",
    "unsupported_schema",
    "missing_key_fields",
    "duplicate_episode",
)


@dataclass(frozen=True)
class Record:
    """One episode, flattened. ``None`` means the field was missing or not applicable."""

    episode_id: str
    experiment: str
    path: str
    synthetic: bool
    # key
    ladder: str
    checkpoint: int
    role: str
    protocol: str
    parent_kind: str | None
    parent_anchor: str | None
    parent_episode: str | None
    parent_snapshot: str | None
    agent_id: str
    agent_model: str | None
    scheme: str
    seed: int
    author: str | None
    # outcome
    status: str | None
    clean: bool
    clean_source: str  # "grade.clean" | "solved+regressions" | "missing_grade"
    solved: bool | None
    regressions: int | None
    stage_pass_frac: float | None
    entry_passing: bool | None
    # effort
    effort: float | None
    effort_source: str  # "record" | "tokens" | "missing"
    cost_usd: float | None
    wall_s: float | None
    turns: int | None
    tool_calls: int | None
    files_read: int | None
    file_rereads: int | None
    # change
    lines_added: int | None
    lines_deleted: int | None
    legacy_touch: float | None
    locality: float | None
    # repo
    loc_before: int | None
    loc: int | None
    # context
    doc_tokens: int | None
    injected_tokens: int | None
    adopted: bool | None
    reference_rot: float | None
    stale_by: int | None
    # integrity / environment
    flags: tuple[str, ...]
    effort_cap: float | None
    max_cost_usd: float | None
    timeout_s: float | None
    max_turns: int | None
    # repository tasks and read volume (absent in older records)
    bytes_read: int | None = None
    source_bytes: int | None = None
    read_fraction: float | None = None
    task_id: str | None = None
    stale_by_commits: int | None = None
    docs_from_episode: str | None = None   # frozen readers whose docs come from a scribe that is not the parent
    stale_by_days: float | None = None

    @property
    def lines_changed(self) -> int | None:
        if self.lines_added is None and self.lines_deleted is None:
            return None
        return (self.lines_added or 0) + (self.lines_deleted or 0)

    @property
    def stage_key(self) -> tuple[str, int, str]:
        """(ladder, checkpoint, agent id): the unit at which admission is decided."""
        return (self.ladder, self.checkpoint, self.agent_id)


@dataclass
class LoadResult:
    records: list[Record]
    excluded: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    experiments: list[str] = field(default_factory=list)
    files_seen: int = 0
    allow_synthetic: bool = False
    penalise_harness_errors: bool = False

    @property
    def n_excluded(self) -> int:
        return sum(len(v) for v in self.excluded.values())

    @property
    def synthetic_included(self) -> int:
        return sum(1 for r in self.records if r.synthetic)

    def exclusion_counts(self) -> dict[str, int]:
        return {reason: len(items) for reason, items in sorted(self.excluded.items()) if items}

    def notes(self) -> list[str]:
        """Records that were kept but needed an inferred or substituted value."""
        out: list[str] = []
        n_missing_grade = sum(1 for r in self.records if r.clean_source == "missing_grade")
        if n_missing_grade:
            out.append(f"{n_missing_grade} record(s) had no grade and are counted as not clean (penalised).")
        n_inferred = sum(1 for r in self.records if r.clean_source == "solved+regressions")
        if n_inferred:
            out.append(f"{n_inferred} record(s) had no grade.clean; clean was inferred from solved and regressions.")
        n_tok = sum(1 for r in self.records if r.effort_source == "tokens")
        if n_tok:
            out.append(f"{n_tok} record(s) had no effort.effort; it was computed from the token counts.")
        n_noeff = sum(1 for r in self.records if r.effort_source == "missing")
        if n_noeff:
            out.append(f"{n_noeff} record(s) have no effort figure at all.")
        n_flag = sum(1 for r in self.records if r.flags)
        if n_flag:
            out.append(f"{n_flag} record(s) carry integrity flags but were not marked excluded by the runner; "
                       f"they are kept.")
        n_hx = sum(1 for r in self.records if r.status == "harness_error")
        if n_hx:
            out.append(f"{n_hx} harness_error record(s) were kept and are penalised as failures.")
        return out


# --------------------------------------------------------------------------------------------- helpers


def _get(d: Any, *path: str) -> Any:
    for p in path:
        if not isinstance(d, dict):
            return None
        d = d.get(p)
    return d


def _num(x: Any) -> float | None:
    if isinstance(x, bool) or x is None:
        return None
    if isinstance(x, (int, float)):
        v = float(x)
        return v if math.isfinite(v) else None
    return None


def _int(x: Any) -> int | None:
    v = _num(x)
    return None if v is None else int(round(v))


def _bool(x: Any) -> bool | None:
    return x if isinstance(x, bool) else None


def _str(x: Any) -> str | None:
    return x if isinstance(x, str) and x != "" else None


def episode_dirs(path: Path) -> tuple[list[tuple[str, Path]], list[str]]:
    """Find experiment directories under ``path``.

    ``path`` may be an experiment directory (it contains ``episodes/``), a run store holding several
    experiments (``runs/``), or a single ``record.json``.
    """
    warnings: list[str] = []
    if path.is_file():
        return [(path.parent.parent.parent.name, path)], warnings
    if (path / "episodes").is_dir():
        return [(path.name, path)], warnings
    if path.is_dir():
        found = sorted(p for p in path.iterdir() if (p / "episodes").is_dir())
        if found:
            return [(p.name, p) for p in found], warnings
        warnings.append(f"{path}: no episodes/ directory found (nothing loaded from it).")
        return [], warnings
    warnings.append(f"{path}: does not exist.")
    return [], warnings


def parse_record(raw: dict[str, Any], experiment: str, path: str) -> tuple[Record | None, str | None]:
    """Turn one decoded ``record.json`` into a :class:`Record`, or return the exclusion reason."""
    schema = raw.get("schema")
    if schema is not None and schema != SUPPORTED_SCHEMA:
        return None, "unsupported_schema"
    key = raw.get("key") if isinstance(raw.get("key"), dict) else {}
    ladder = _str(key.get("ladder"))
    checkpoint = _int(key.get("checkpoint"))
    role = _str(key.get("role"))
    protocol = _str(key.get("protocol"))
    agent_id = _str(_get(key, "agent", "id"))
    seed = _int(key.get("seed"))
    if None in (ladder, checkpoint, role, protocol, agent_id, seed):
        return None, "missing_key_fields"

    grade = raw.get("grade") if isinstance(raw.get("grade"), dict) else None
    solved = _bool(_get(grade, "solved"))
    regressions = _int(_get(grade, "regressions"))
    clean_flag = _bool(_get(grade, "clean"))
    if clean_flag is not None:
        clean, clean_source = clean_flag, "grade.clean"
    elif solved is not None and regressions is not None:
        clean, clean_source = (solved and regressions == 0), "solved+regressions"
    else:
        clean, clean_source = False, "missing_grade"

    eff = raw.get("effort") if isinstance(raw.get("effort"), dict) else {}
    effort = _num(eff.get("effort"))
    effort_source = "record"
    if effort is None:
        parts = [(_num(eff.get(k)), w) for k, w in EFFORT_WEIGHTS.items()]
        if any(v is not None for v, _ in parts):
            effort = sum((v or 0.0) * w for v, w in parts)
            effort_source = "tokens"
        else:
            effort_source = "missing"
    cost = _num(eff.get("cost_usd"))
    if eff.get("cost_source") == "none":
        cost = None  # a zero here means "unknown", not "free"

    caps = _get(raw, "environment", "caps") or {}
    flags = _get(raw, "integrity", "flags")
    return (
        Record(
            episode_id=_str(raw.get("episode_id")) or Path(path).parent.name,
            experiment=experiment,
            path=path,
            synthetic=bool(raw.get("synthetic", False)),
            ladder=ladder,
            checkpoint=checkpoint,
            role=role,
            protocol=protocol,
            parent_kind=_str(_get(key, "parent", "kind")),
            parent_anchor=_str(_get(key, "parent", "anchor")),
            parent_episode=_str(_get(key, "parent", "episode_id")),
            parent_snapshot=_str(_get(key, "parent", "snapshot")),
            agent_id=agent_id,
            agent_model=_str(_get(key, "agent", "model")),
            scheme=_str(key.get("scheme")) or "none",
            seed=seed,
            author=_str(key.get("author")),
            status=_str(raw.get("status")),
            clean=clean,
            clean_source=clean_source,
            solved=solved,
            regressions=regressions,
            stage_pass_frac=_num(_get(grade, "stage_pass_frac")),
            entry_passing=_bool(_get(grade, "entry", "passing")),
            effort=effort,
            effort_source=effort_source,
            cost_usd=cost,
            wall_s=_num(eff.get("wall_s")),
            turns=_int(eff.get("turns")),
            tool_calls=_int(eff.get("tool_calls")),
            files_read=_int(eff.get("files_read")),
            file_rereads=_int(eff.get("file_rereads")),
            lines_added=_int(_get(raw, "change", "lines_added")),
            lines_deleted=_int(_get(raw, "change", "lines_deleted")),
            legacy_touch=_num(_get(raw, "change", "legacy_touch")),
            locality=_num(_get(raw, "change", "locality")),
            loc_before=_int(_get(raw, "repo", "loc_before")),
            loc=_int(_get(raw, "repo", "loc")),
            doc_tokens=_int(_get(raw, "context", "doc_tokens")),
            injected_tokens=_int(_get(raw, "context", "injected_tokens")),
            adopted=_bool(_get(raw, "context", "adopted")),
            reference_rot=_num(_get(raw, "context", "reference_rot")),
            stale_by=_int(_get(raw, "context", "stale_by")),
            stale_by_commits=_int(_get(raw, "context", "stale_by_commits")),
            docs_from_episode=_str(_get(key, "parent", "docs_from", "episode_id")),
            bytes_read=_int(eff.get("bytes_read")),
            source_bytes=_int(eff.get("source_bytes")),
            read_fraction=_num(eff.get("read_fraction")),
            task_id=_str(key.get("task_id")),
            stale_by_days=_num(_get(raw, "context", "stale_by_days")),
            flags=tuple(str(f) for f in flags) if isinstance(flags, list) else (),
            effort_cap=_num(caps.get("effort_cap")) if isinstance(caps, dict) else None,
            max_cost_usd=_num(caps.get("max_cost_usd")) if isinstance(caps, dict) else None,
            timeout_s=_num(caps.get("timeout_s")) if isinstance(caps, dict) else None,
            max_turns=_int(caps.get("max_turns")) if isinstance(caps, dict) else None,
        ),
        None,
    )


def load_runs(
    paths: Iterable[str | Path],
    *,
    allow_synthetic: bool = False,
    penalise_harness_errors: bool = False,
) -> LoadResult:
    """Load every ``record.json`` under the given experiment directories."""
    result = LoadResult(records=[], allow_synthetic=allow_synthetic,
                        penalise_harness_errors=penalise_harness_errors)
    result.excluded = {r: [] for r in EXCLUSION_REASONS}
    seen: set[str] = set()
    for p in paths:
        exps, warns = episode_dirs(Path(p))
        result.warnings.extend(warns)
        for exp_name, exp_dir in exps:
            if exp_name not in result.experiments:
                result.experiments.append(exp_name)
            files = [exp_dir] if exp_dir.is_file() else sorted((exp_dir / "episodes").glob("*/record.json"))
            for f in files:
                result.files_seen += 1
                item = {"path": str(f), "experiment": exp_name}
                try:
                    raw = json.loads(f.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        raise ValueError("record is not a JSON object")
                except (OSError, ValueError) as exc:
                    result.excluded["unreadable"].append({**item, "detail": str(exc)[:200]})
                    continue
                rec, reason = parse_record(raw, exp_name, str(f))
                if rec is None:
                    result.excluded[reason].append(item)
                    continue
                item["episode_id"] = rec.episode_id
                if rec.episode_id in seen:
                    result.excluded["duplicate_episode"].append(item)
                    continue
                seen.add(rec.episode_id)
                if _bool(_get(raw, "integrity", "excluded")):
                    result.excluded["integrity_excluded"].append({**item, "flags": list(rec.flags)})
                    continue
                if rec.synthetic and not allow_synthetic:
                    result.excluded["synthetic"].append(item)
                    continue
                if rec.status == "harness_error" and not penalise_harness_errors:
                    result.excluded["harness_error"].append({**item, "detail": _str(raw.get("status_detail")) or ""})
                    continue
                result.records.append(rec)
    result.records.sort(key=lambda r: (r.experiment, r.ladder, r.checkpoint, r.protocol, r.role, r.agent_id,
                                       r.scheme, r.seed, r.episode_id))
    return result
