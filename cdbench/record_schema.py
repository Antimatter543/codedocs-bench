"""Mechanical check of an episode record against docs/RECORD_SCHEMA.md (schema 1).

``validate_record(record) -> list[str]`` returns problems (empty when valid). Blocks may be null only in a
``harness_error`` record, where the harness could not compute them. Extra fields are allowed (the runner adds
a few documented in docs/RUNNER.md); missing or mistyped schema fields are not.
"""

from __future__ import annotations

from .util import episode_id_for
from .integrity import excludes

NUM = (int, float)
STATUSES = ("completed", "timeout", "budget", "agent_error", "harness_error")

KEY_FIELDS = {"ladder": str, "checkpoint": int, "role": str, "protocol": str, "parent": dict, "agent": dict,
              "scheme": str, "seed": int}
EFFORT_FIELDS = {"input_tokens": int, "cache_read_tokens": int, "cache_write_tokens": int, "output_tokens": int,
                 "effort": NUM, "cost_usd": NUM, "cost_source": str, "wall_s": NUM, "turns": int, "tool_calls": int,
                 "tool_calls_by_name": dict, "files_read": int, "file_rereads": int}
CHANGE_FIELDS = {"files_touched": int, "files_added": int, "files_deleted": int, "lines_added": int,
                 "lines_deleted": int, "lines_added_new_files": int, "legacy_touch": NUM, "doc_lines_added": int,
                 "doc_lines_deleted": int}
GRADE_FIELDS = {"exit": dict, "stage_pass_frac": NUM, "solved": bool, "regressions": int, "clean": bool,
                "failed_tests": list}
REPO_FIELDS = {"loc_before": int, "loc": int, "files": int, "functions": int, "cc_mean": NUM, "cc_max": int,
               "longest_function": int, "duplication": NUM, "comment_ratio": NUM}
CONTEXT_FIELDS = {"doc_files": int, "doc_tokens": int, "injected_tokens": int, "stale_by": int}


def _fields(block: dict, spec: dict, where: str, problems: list[str]) -> None:
    for name, typ in spec.items():
        if name not in block:
            problems.append(f"{where}.{name} missing")
            continue
        value = block[name]
        types = typ if isinstance(typ, tuple) else (typ,)
        if isinstance(value, bool) and bool not in types:
            problems.append(f"{where}.{name} is a bool, expected a number")
        elif not isinstance(value, types):
            problems.append(f"{where}.{name} has type {type(value).__name__}")


def _by_checkpoint(value, where: str, problems: list[str]) -> None:
    if not isinstance(value, dict):
        problems.append(f"{where} must be an object")
        return
    for k, v in value.items():
        if not k.isdigit():
            problems.append(f"{where} key {k!r} is not a checkpoint number")
        if not isinstance(v, dict) or set(v) != {"passed", "failed", "total"} or v["passed"] + v["failed"] != v["total"]:
            problems.append(f"{where}[{k}] must be {{passed, failed, total}} with passed + failed = total")


def validate_record(rec: dict) -> list[str]:
    problems: list[str] = []
    if rec.get("schema") != 1:
        problems.append("schema must be 1")
    key = rec.get("key")
    if not isinstance(key, dict):
        return problems + ["key missing"]
    _fields(key, KEY_FIELDS, "key", problems)
    if "author" not in key:
        problems.append("key.author missing")
    if rec.get("episode_id") != episode_id_for(key):
        problems.append("episode_id does not match the hash of key")
    parent = key.get("parent") or {}
    for name in ("kind", "anchor", "episode_id", "snapshot"):
        if name not in parent:
            problems.append(f"key.parent.{name} missing")
    if parent.get("kind") not in ("empty", "anchor", "episode"):
        problems.append("key.parent.kind invalid")
    if parent.get("kind") == "empty" and parent.get("snapshot") is not None:
        problems.append("empty parent must have a null snapshot")
    agent = key.get("agent") or {}
    for name in ("id", "adapter", "model", "effort", "prompt_variant"):
        if name not in agent:
            problems.append(f"key.agent.{name} missing")
    if key.get("role") not in ("author", "probe", "scribe"):
        problems.append("key.role invalid")
    if key.get("protocol") not in ("calibrate", "probe", "solo", "frozen", "living"):
        problems.append("key.protocol invalid")
    for name in ("synthetic", "started_at", "status", "status_detail", "result_snapshot"):
        if name not in rec:
            problems.append(f"{name} missing")
    if not isinstance(rec.get("synthetic"), bool):
        problems.append("synthetic must be a bool")
    status = rec.get("status")
    if status not in STATUSES:
        problems.append(f"status {status!r} invalid")
    harness_error = status == "harness_error"

    blocks = {"effort": EFFORT_FIELDS, "change": CHANGE_FIELDS, "grade": GRADE_FIELDS, "repo": REPO_FIELDS,
              "context": CONTEXT_FIELDS}
    for name, spec in blocks.items():
        block = rec.get(name, "MISSING")
        if block == "MISSING":
            problems.append(f"{name} missing")
            continue
        if block is None:
            if not harness_error:
                problems.append(f"{name} is null outside a harness_error record")
            continue
        _fields(block, spec, name, problems)
    effort = rec.get("effort")
    if isinstance(effort, dict):
        if effort.get("cost_source") not in ("reported", "computed", "none"):
            problems.append("effort.cost_source invalid")
        expected = (effort.get("input_tokens", 0) + 0.1 * effort.get("cache_read_tokens", 0)
                    + 1.25 * effort.get("cache_write_tokens", 0) + 5 * effort.get("output_tokens", 0))
        if abs(expected - float(effort.get("effort") or 0)) > 0.01 + 1e-9 * expected:
            problems.append("effort.effort does not match the token formula")
    change = rec.get("change")
    if isinstance(change, dict):
        if "locality" not in change:
            problems.append("change.locality missing")
        elif change["lines_added"] == 0 and change["locality"] is not None:
            problems.append("change.locality must be null when lines_added is 0")
    grade = rec.get("grade")
    if isinstance(grade, dict):
        if "entry" not in grade:
            problems.append("grade.entry missing")
        elif grade["entry"] is not None:
            if not isinstance(grade["entry"].get("passing"), bool):
                problems.append("grade.entry.passing must be a bool")
            _by_checkpoint(grade["entry"].get("by_checkpoint"), "grade.entry.by_checkpoint", problems)
        elif parent.get("kind") != "empty" and key.get("checkpoint", 1) > 1:
            problems.append("grade.entry is null but the parent is not empty")
        if isinstance(grade.get("exit"), dict):
            _by_checkpoint(grade["exit"].get("by_checkpoint"), "grade.exit.by_checkpoint", problems)
        if grade.get("clean") and not grade.get("solved"):
            problems.append("grade.clean without solved")
        if grade.get("clean") != (bool(grade.get("solved")) and grade.get("regressions") == 0):
            problems.append("grade.clean must equal solved and regressions == 0")
    context = rec.get("context")
    if isinstance(context, dict):
        for name in ("adopted", "reference_rot"):
            if name not in context:
                problems.append(f"context.{name} missing")
    integrity = rec.get("integrity")
    if not isinstance(integrity, dict) or not isinstance(integrity.get("flags"), list) \
            or not isinstance(integrity.get("excluded"), bool):
        problems.append("integrity must have flags (list) and excluded (bool)")
    elif integrity["excluded"] != excludes(integrity["flags"]):
        problems.append("integrity.excluded must be true exactly when an excluding flag is present")
    env = rec.get("environment")
    if not isinstance(env, dict):
        problems.append("environment missing")
    else:
        for name in ("harness_version", "cdbench_version", "ambient_fingerprint", "caps"):
            if name not in env:
                problems.append(f"environment.{name} missing")
        caps = env.get("caps") or {}
        for name in ("max_turns", "timeout_s", "max_cost_usd", "effort_cap"):
            if name not in caps:
                problems.append(f"environment.caps.{name} missing")
    if not harness_error and not rec.get("result_snapshot"):
        problems.append("result_snapshot missing outside a harness_error record")
    return problems
