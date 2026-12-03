"""One handoff episode, end to end (DESIGN.md section 2): snapshot -> cold agent -> snapshot + cost + grade.

Steps: materialise the parent snapshot into a fresh workspace outside the repository; apply the scheme's
reader side (stale docs overlay, transform hook, injection); ``git init`` with one commit and no history;
assemble the prompt; run the adapter under caps; run the scheme's writer hook; store the result snapshot;
grade entry and exit; compute static metrics and integrity flags; write record.json and side files.

All side files are written to a staging directory that is renamed into ``episodes/<id>/`` only when
record.json is complete, so a crash never leaves a directory that looks finished. Any failure of the harness
itself still produces a record with ``status: "harness_error"``.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__
from .agents import EpisodeContext, make_adapter
from .agents.base import ABORT, AgentConfig, AgentResult, Aborted, Caps
from .grade import GradeError, Grader, grade_block
from .integrity import check as integrity_check, excludes as integrity_excludes
from .ladder import Ladder
from .metrics import code_files, context_block, effort_value, file_reads, loc, repo_metrics, tool_counts
from .prompts import assemble
from .schemes import Scheme, injection_text, inject_tokens, run_hook, validate_docs
from .snapshot import SnapshotStore, change_block
from .util import (HarnessError, approx_tokens, atomic_write_json, episode_id_for, iter_tree, path_is_within,
                   read_tree_text, repo_root, run_git, sha256_text, utc_now)

ROLES = ("author", "probe", "scribe")
PROTOCOLS = ("calibrate", "probe", "solo", "frozen", "living")
SCHEMA_VERSION = 1


@dataclass
class ParentRef:
    kind: str                           # empty | anchor | episode
    anchor: str | None = None
    episode_id: str | None = None
    snapshot: str | None = None
    docs_from: dict | None = None       # stale readers: {"episode_id", "snapshot"} the docs come from

    def key(self) -> dict:
        out = {"kind": self.kind, "anchor": self.anchor, "episode_id": self.episode_id, "snapshot": self.snapshot}
        if self.docs_from is not None:
            out["docs_from"] = dict(self.docs_from)
        return out


@dataclass
class EpisodeSpec:
    ladder: Ladder
    checkpoint: int
    role: str
    protocol: str
    parent: ParentRef
    agent: AgentConfig
    scheme: Scheme
    seed: int = 0
    author: str | None = None

    def __post_init__(self):
        if self.role not in ROLES:
            raise HarnessError(f"bad role {self.role!r}")
        if self.protocol not in PROTOCOLS:
            raise HarnessError(f"bad protocol {self.protocol!r}")
        if self.parent.kind not in ("empty", "anchor", "episode"):
            raise HarnessError(f"bad parent kind {self.parent.kind!r}")
        if self.parent.kind == "empty" and self.checkpoint != 1:
            raise HarnessError("only checkpoint 1 can start from an empty parent")

    def key(self) -> dict:
        return {
            "ladder": self.ladder.id, "checkpoint": self.checkpoint, "role": self.role, "protocol": self.protocol,
            "parent": self.parent.key(), "agent": self.agent.key(), "scheme": self.scheme.id, "seed": self.seed,
            "author": self.author,
        }

    @property
    def episode_id(self) -> str:
        return episode_id_for(self.key())


@dataclass
class RunContext:
    run_dir: Path
    caps: Caps
    sandbox: str = "docker"
    prices: dict = field(default_factory=dict)
    workspace_root: Path | None = None
    keep_workspaces: bool = False
    retry_errors: bool = False
    manifests: dict[str, dict] = field(default_factory=dict)   # ladder id -> manifest

    def __post_init__(self):
        self.run_dir = Path(self.run_dir).resolve()
        (self.run_dir / "episodes").mkdir(parents=True, exist_ok=True)
        self.store = SnapshotStore(self.run_dir / "snapshots.git")
        root = Path(self.workspace_root or tempfile.gettempdir()).resolve()
        if path_is_within(root, repo_root()) or path_is_within(root, self.run_dir):
            raise HarnessError(f"workspace root {root} is inside the repository; workspaces must live outside it "
                               "(set TMPDIR or --workspace-root elsewhere)")
        self.workspace_root = root
        self._graders: dict[str, Grader] = {}
        self._anchors: dict[tuple[str, str, int], str] = {}
        self._lock = threading.Lock()

    def grader(self, ladder: Ladder) -> Grader:
        with self._lock:
            if ladder.id not in self._graders:
                manifest = self.manifests.get(ladder.id)
                self._graders[ladder.id] = Grader(ladder, self.sandbox, cache_dir=self.run_dir / "grades",
                                                  manifest=manifest)
            return self._graders[ladder.id]

    def anchor_snapshot(self, ladder: Ladder, anchor: str, k: int) -> str:
        """Store an anchor tree (canary lines stripped) once; the sha is deterministic."""
        key = (ladder.id, anchor, k)
        with self._lock:
            if key in self._anchors:
                return self._anchors[key]
        with tempfile.TemporaryDirectory(prefix="cdb-anchor-") as tmp:
            ladder.export_tree(ladder.anchor_tree(anchor, k), Path(tmp))
            sha = self.store.store_tree(Path(tmp), ref=f"anchors/{ladder.id}/{anchor}/{k}").sha
        with self._lock:
            self._anchors[key] = sha
        return sha

    def episode_dir(self, episode_id: str) -> Path:
        return self.run_dir / "episodes" / episode_id

    def load_record(self, episode_id: str) -> dict | None:
        path = self.episode_dir(episode_id) / "record.json"
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None

    def close(self) -> None:
        for grader in self._graders.values():
            grader.cleanup()


# ---------------------------------------------------------------------- record skeleton

def _empty_record(spec: EpisodeSpec, rc: RunContext) -> dict:
    return {
        "schema": SCHEMA_VERSION,
        "episode_id": spec.episode_id,
        "synthetic": spec.agent.adapter == "scripted",
        "key": spec.key(),
        "started_at": utc_now(),
        "status": "harness_error",
        "status_detail": "",
        "result_snapshot": None,
        "start_snapshot": None,
        "effort": None,
        "change": None,
        "grade": None,
        "repo": None,
        "context": None,
        "integrity": {"flags": [], "excluded": False, "evidence": {}},
        "environment": {
            "harness_version": "", "cdbench_version": __version__, "ambient_fingerprint": None,
            "caps": rc.caps.as_dict(), "sandbox": rc.sandbox, "scheme_sha": spec.scheme.sha(),
            "prompt_sha256": None,
        },
    }


def _effort_block(result: AgentResult, workspace: Path) -> dict:
    distinct, rereads, _ = file_reads(result.tool_calls, str(workspace))
    return {
        "input_tokens": result.input_tokens,
        "cache_read_tokens": result.cache_read_tokens,
        "cache_write_tokens": result.cache_write_tokens,
        "output_tokens": result.output_tokens,
        "effort": effort_value(result.input_tokens, result.cache_read_tokens, result.cache_write_tokens,
                               result.output_tokens),
        "cost_usd": result.cost_usd if result.cost_usd is not None else 0.0,
        "cost_source": result.cost_source if result.cost_usd is not None else "none",
        "wall_s": result.wall_s,
        "turns": result.turns,
        "tool_calls": len(result.tool_calls),
        "tool_calls_by_name": tool_counts(result.tool_calls),
        "files_read": distinct,
        "file_rereads": rereads,
    }


# ---------------------------------------------------------------------- the episode

def run_episode(spec: EpisodeSpec, rc: RunContext) -> tuple[dict, bool]:
    """Run one episode, or return its existing record. Returns (record, ran)."""
    if ABORT.is_set():
        raise Aborted()
    eid = spec.episode_id
    final_dir = rc.episode_dir(eid)
    existing = rc.load_record(eid)
    if existing is not None and not (rc.retry_errors and existing.get("status") == "harness_error"):
        return existing, False
    if final_dir.exists():
        # A corrupt record, or a harness_error being retried: keep it beside, never delete evidence.
        final_dir.rename(final_dir.with_name(f"{eid}.old-{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"))

    staging = rc.run_dir / "episodes" / ".staging" / f"{eid}-{uuid.uuid4().hex[:8]}"
    staging.mkdir(parents=True)
    record = _empty_record(spec, rc)
    ws_root = Path(tempfile.mkdtemp(prefix="cdb-ws-", dir=rc.workspace_root))
    try:
        _run_body(spec, rc, record, ws_root, staging)
    except Exception as exc:   # noqa: BLE001 - every harness failure must still leave a record
        record["status"] = "harness_error"
        record["status_detail"] = f"{type(exc).__name__}: {exc}"[:1000]
        (staging / "harness_error.txt").write_text(traceback.format_exc(), encoding="utf-8")
    finally:
        if not rc.keep_workspaces:
            shutil.rmtree(ws_root, ignore_errors=True)
        else:
            record["environment"]["workspace"] = str(ws_root / "repo")
    (staging / "transcript.jsonl").touch(exist_ok=True)
    atomic_write_json(staging / "record.json", record)
    try:
        staging.rename(final_dir)
    except OSError:
        # Another worker finished the same episode first; its record stands.
        shutil.rmtree(staging, ignore_errors=True)
        existing = rc.load_record(eid)
        if existing is not None:
            return existing, False
        raise
    return record, True


def _materialise_start(spec: EpisodeSpec, rc: RunContext, ws: Path) -> None:
    store, scheme, ladder = rc.store, spec.scheme, spec.ladder
    store.materialise(spec.parent.snapshot, ws)
    if spec.parent.kind == "empty":
        for name, src in ladder.workspace_assets.items():
            ladder.export_tree(src, ws / name)
    if spec.parent.docs_from is not None:
        # Stale reader: code from the parent, docs from an earlier snapshot.
        for rel, path in list(_iter_files(ws)):
            if scheme.is_doc(rel):
                path.unlink()
        with tempfile.TemporaryDirectory(prefix="cdb-docs-") as tmp:
            store.materialise(spec.parent.docs_from.get("snapshot"), Path(tmp))
            for rel, path in _iter_files(Path(tmp)):
                if scheme.is_doc(rel):
                    (ws / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, ws / rel)
    if spec.role != "scribe" and scheme.transform is not None:
        run_hook(scheme, "transform", ws)


def _iter_files(root: Path):
    for rel, path in iter_tree(root):
        if path.is_file() or path.is_symlink():
            yield rel, path


def _init_workspace_git(ws: Path) -> None:
    run_git(["init", "-q", "--template=", "-b", "main"], cwd=ws)
    run_git(["add", "-A", "-f", "."], cwd=ws)
    run_git(["commit", "-q", "--no-verify", "--allow-empty", "-m", "Initial state"], cwd=ws)


def _run_body(spec: EpisodeSpec, rc: RunContext, record: dict, ws_root: Path, staging: Path) -> None:
    ladder, scheme, k = spec.ladder, spec.scheme, spec.checkpoint
    store = rc.store
    eid = spec.episode_id
    if spec.parent.kind != "empty" and not spec.parent.snapshot:
        raise HarnessError("parent has no snapshot")
    ws = ws_root / "repo"
    ws.mkdir()

    # 1. Starting tree, exactly as the agent will see it.
    _materialise_start(spec, rc, ws)
    start = store.store_tree(ws, ref=f"episodes/{eid}/start")
    record["start_snapshot"] = start.sha
    start_files = read_tree_text(ws)
    exclude = [f"{name}/**" for name in ladder.workspace_assets]
    start_code = code_files(start_files, scheme.doc_globs, exclude)
    loc_before = loc(start_code)
    _init_workspace_git(ws)

    # 2. Prompt.
    reader_block = injection_text(scheme, start_files) if spec.role != "scribe" else ""
    writer_prompt = scheme.writer_prompt if spec.role in ("author", "scribe") else ""
    if spec.role == "scribe" and not writer_prompt:
        prompt = ""   # hook-only scheme: the noop scribe gets no prompt
    else:
        prompt = assemble(role=spec.role, spec=None if spec.role == "scribe" else ladder.render_spec(k),
                          entry_file=ladder.entry_py, prompt_variant=spec.agent.prompt_variant,
                          reader_block=reader_block, writer_prompt=writer_prompt)
    (staging / "prompt.md").write_text(prompt, encoding="utf-8")
    record["environment"]["prompt_sha256"] = sha256_text(prompt)
    injected = inject_tokens(reader_block) if scheme.delivery == "inject" else approx_tokens(reader_block)

    # 3. The agent.
    adapter = make_adapter(spec.agent, EpisodeContext(ladder=ladder, checkpoint=k, role=spec.role, scheme=scheme),
                           rc.prices)
    result = adapter.run(ws, prompt, rc.caps, staging, spec.seed)
    record["status"] = result.status
    record["status_detail"] = result.status_detail
    record["synthetic"] = bool(result.synthetic)
    record["effort"] = _effort_block(result, ws)
    record["environment"]["harness_version"] = result.harness_version
    record["environment"]["ambient_fingerprint"] = result.ambient_fingerprint
    problems: list[str] = []

    # 4. Writer-side hook (after the writing agent, even if it hit a cap: the tool is deterministic).
    if spec.role in ("author", "scribe") and scheme.post_stage is not None:
        try:
            run_hook(scheme, "post_stage", ws)
        except HarnessError as exc:
            problems.append(str(exc))

    # 5. Result snapshot and change statistics.
    stored = store.store_tree(ws, ref=f"episodes/{eid}/result")
    record["result_snapshot"] = stored.sha
    if stored.skipped:
        record["status_detail"] = (record["status_detail"] + f" [not snapshotted: {', '.join(stored.skipped[:5])}]").strip()
    result_files = read_tree_text(ws)
    diff = store.diff(start.sha, stored.sha)
    (staging / "diff.patch").write_text(diff.patch, encoding="utf-8")
    record["change"] = change_block(diff, loc_before, scheme.doc_globs, exclude)
    result_code = code_files(result_files, scheme.doc_globs, exclude)
    deleted_prior = sum(c.deleted for c in diff.files if c.status in ("M", "D", "T") and c.path in start_code)

    # 6. Static metrics and context.
    record["repo"] = repo_metrics(result_files, scheme.doc_globs, exclude, loc_before=loc_before)
    context = context_block(scheme, start_files, result_files, start_code, result_code, injected,
                            result.tool_calls, str(ws), scheme.stale_by)
    valid, doc_problems = (validate_docs(scheme, start_files, result_files)
                           if spec.role in ("author", "scribe") and scheme.has_writer else (None, []))
    context["doc_valid"] = valid
    context["doc_problems"] = doc_problems
    record["context"] = context

    # 7. Integrity.
    transcript_path = staging / "transcript.jsonl"
    transcript_text = transcript_path.read_text(encoding="utf-8", errors="replace") if transcript_path.exists() else ""
    bench_paths = sorted({str(repo_root()), str(ladder.path), str(rc.run_dir)})
    flags, evidence = integrity_check(
        transcript_text=transcript_text, tool_calls=result.tool_calls, workspace=ws, benchmark_paths=bench_paths,
        canaries=ladder.canaries, loc_before=loc_before, deleted_prior_lines=deleted_prior, result_code=result_code)
    record["integrity"] = {"flags": flags, "excluded": integrity_excludes(flags), "evidence": evidence}

    # 8. Grade the exact stored snapshots, in fresh directories.
    try:
        record["grade"] = _grade(spec, rc, start.sha, stored.sha, staging)
    except (GradeError, HarnessError) as exc:
        problems.append(f"grading failed: {exc}")

    if problems:
        record["status"] = "harness_error"
        record["status_detail"] = "; ".join([p for p in [record["status_detail"]] if p] + problems)[:2000]


def _grade(spec: EpisodeSpec, rc: RunContext, start_sha: str, result_sha: str, staging: Path) -> dict:
    grader = rc.grader(spec.ladder)
    k = spec.checkpoint
    with tempfile.TemporaryDirectory(prefix="cdb-gradetree-") as tmp:
        entry_tree, exit_tree = Path(tmp) / "entry", Path(tmp) / "exit"
        entry_run = None
        if spec.role == "scribe":
            rc.store.materialise(start_sha, entry_tree)
            entry_run = grader.grade(entry_tree, start_sha, k)
        elif spec.parent.kind != "empty" and k > 1:
            rc.store.materialise(start_sha, entry_tree)
            entry_run = grader.grade(entry_tree, start_sha, k - 1)
        rc.store.materialise(result_sha, exit_tree)
        exit_run = grader.grade(exit_tree, result_sha, k)
    (staging / "junit.xml").write_text(exit_run.junit_xml, encoding="utf-8")
    logs = [f"== exit: checkpoint {k}, sandbox {exit_run.sandbox}{' (cached)' if exit_run.cached else ''}\n{exit_run.log}"]
    if entry_run is not None:
        (staging / "junit.entry.xml").write_text(entry_run.junit_xml, encoding="utf-8")
        logs.append(f"== entry: checkpoint {entry_run.checkpoint}{' (cached)' if entry_run.cached else ''}\n"
                    f"{entry_run.log}")
    (staging / "grade.log").write_text("\n\n".join(logs), encoding="utf-8")
    return grade_block(entry_run, exit_run, k)


def cleanup_staging(run_dir: Path) -> int:
    """Remove staging directories left by interrupted runs. Returns how many were removed."""
    staging = Path(run_dir) / "episodes" / ".staging"
    if not staging.is_dir():
        return 0
    count = 0
    for child in staging.iterdir():
        shutil.rmtree(child, ignore_errors=True)
        count += 1
    return count

