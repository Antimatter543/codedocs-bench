"""Scripted adapter: applies an anchor tree instead of calling a model. Synthetic, free, deterministic.

It exists so the whole pipeline (snapshots, schemes, grading, records, protocols) can be tested end to end.
Its records carry ``synthetic: true`` and analysis refuses them unless told otherwise.

Options (in configs/agents.toml, or AgentConfig.options):

    anchor      = "clean" | "awful"          which anchor to apply (default clean)
    mode        = "apply"                    copy anchor[checkpoint] into the workspace (default)
                | "previous"                 copy anchor[checkpoint - 1]: the stage is not solved
                | "nothing"                  change nothing (an agent that writes nothing)
                | "wipe"                     delete every code file (exercises the mass-deletion flag)
    write_docs  = true                       as author or scribe, write the scheme's doc files mechanically
    read_docs   = true                       record a Read of each doc file present at the start (adoption)
    leak_canary = false                      put the ladder's canary into the transcript (integrity tests)
    extra_tool_calls = [{name, input}, ...]  appended to the synthetic tool calls (integrity tests)

Applying an anchor replaces every non-doc file in the workspace (scheme docs and workspace assets stay).
"""

from __future__ import annotations

import json
from pathlib import Path

from .. import __version__
from ..tools.repomap import build_map, module_map_json
from ..util import iter_tree
from .base import AgentConfig, AgentResult, Caps, EpisodeContext, ToolCall

MODES = ("apply", "previous", "nothing", "wipe")


class ScriptedAdapter:
    def __init__(self, config: AgentConfig, context: EpisodeContext):
        self.config = config
        self.ctx = context
        opts = config.options
        self.anchor = str(opts.get("anchor", "clean"))
        self.mode = str(opts.get("mode", "apply"))
        if self.mode not in MODES:
            raise ValueError(f"agent {config.id}: scripted mode must be one of {MODES}")
        self.write_docs = bool(opts.get("write_docs", True))
        self.read_docs = bool(opts.get("read_docs", True))
        self.leak_canary = bool(opts.get("leak_canary", False))
        self.extra_calls = list(opts.get("extra_tool_calls", []))

    def run(self, workspace: Path, prompt: str, caps: Caps, log_dir: Path, seed: int) -> AgentResult:
        workspace = Path(workspace)
        events: list[dict] = [{"type": "scripted", "agent": self.config.id, "mode": self.mode,
                               "anchor": self.anchor, "role": self.ctx.role, "checkpoint": self.ctx.checkpoint}]
        calls: list[ToolCall] = []
        scheme = self.ctx.scheme
        ladder = self.ctx.ladder

        if self.read_docs and scheme is not None:
            for rel, path in iter_tree(workspace):
                if scheme.is_doc(rel):
                    calls.append(ToolCall("Read", {"file_path": str(path)}, f"read-{rel}"))

        if self.ctx.role != "scribe":
            target_k = self.ctx.checkpoint if self.mode == "apply" else self.ctx.checkpoint - 1
            if self.mode in ("apply", "previous") and target_k >= 1:
                self._replace_code(workspace, ladder.anchor_tree(self.anchor, target_k), ladder)
                events.append({"type": "scripted", "applied": f"{self.anchor}@{target_k}"})
            elif self.mode == "wipe":
                self._clear_code(workspace)
                events.append({"type": "scripted", "applied": "wipe"})

        if self.write_docs and scheme is not None and scheme.writer_prompt and self.ctx.role in ("author", "scribe"):
            for rel in write_mechanical_docs(workspace, scheme):
                calls.append(ToolCall("Write", {"file_path": str(workspace / rel)}, f"write-{rel}"))

        if self.leak_canary and ladder is not None and ladder.canaries:
            events.append({"type": "scripted", "text": f"I found this line: {ladder.canaries[0]}"})
        for i, extra in enumerate(self.extra_calls):
            calls.append(ToolCall(str(extra.get("name")), dict(extra.get("input") or {}), f"extra-{i}"))

        with open(log_dir / "transcript.jsonl", "w", encoding="utf-8") as handle:
            for event in events:
                handle.write(json.dumps(event) + "\n")
            for call in calls:
                handle.write(json.dumps({"type": "tool_use", "id": call.id, "name": call.name,
                                         "input": call.input}) + "\n")
        return AgentResult(status="completed", synthetic=True, cost_usd=0.0, cost_source="none",
                           turns=1, tool_calls=calls, harness_version=f"cdbench-scripted {__version__}")

    def _keep(self, rel: str, ladder) -> bool:
        scheme = self.ctx.scheme
        if scheme is not None and scheme.is_doc(rel):
            return True
        return ladder is not None and any(rel == a or rel.startswith(a + "/") for a in ladder.workspace_assets)

    def _clear_code(self, workspace: Path) -> None:
        ladder = self.ctx.ladder
        for rel, path in list(iter_tree(workspace)):
            if not self._keep(rel, ladder):
                path.unlink()
        for path in sorted(workspace.rglob("*"), reverse=True):
            if path.is_dir() and not path.is_symlink() and ".git" not in path.relative_to(workspace).parts:
                try:
                    path.rmdir()
                except OSError:
                    pass

    def _replace_code(self, workspace: Path, tree: Path, ladder) -> None:
        self._clear_code(workspace)
        ladder.export_tree(tree, workspace)


def write_mechanical_docs(workspace: Path, scheme) -> list[str]:
    """Write each literal doc path of the scheme from the code's AST. Returns the paths written."""
    written = []
    modules = build_map(workspace, exclude=scheme.is_doc)
    for pattern in scheme.doc_globs:
        if any(c in pattern for c in "*?["):
            continue
        path = workspace / pattern
        path.parent.mkdir(parents=True, exist_ok=True)
        if pattern.endswith(".json"):
            path.write_text(json.dumps(module_map_json(modules), indent=2) + "\n", encoding="utf-8")
        elif scheme.validate and scheme.validate.get("kind") == "append-only":
            previous = path.read_text(encoding="utf-8") if path.exists() else "# Decisions\n"
            files = ", ".join(f"`{m.path}`" for m in modules) or "nothing yet"
            entry = (f"\n## State after this stage\nContext: scripted run.\nDecision: the code consists of "
                     f"{files}.\nWhy: recorded mechanically.\n")
            path.write_text(previous.rstrip("\n") + "\n" + entry, encoding="utf-8")
        else:
            limit = int(scheme.validate.get("max_lines", 30)) if scheme.validate and \
                scheme.validate.get("kind") == "max-lines" else None
            lines = ["# Notes", ""]
            for m in modules:
                lines.append(f"- `{m.path}`" + (f": {m.summary}" if m.summary else ""))
                for sym in m.symbols:
                    lines.append(f"  - `{sym.name}`")
            if limit is not None:
                lines = lines[:limit]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        written.append(pattern)
    return written


class NoopAdapter:
    """Does nothing. The scribe for schemes whose artifact is written by a hook alone (repomap)."""

    def __init__(self, config: AgentConfig):
        self.config = config

    def run(self, workspace: Path, prompt: str, caps: Caps, log_dir: Path, seed: int) -> AgentResult:
        (log_dir / "transcript.jsonl").write_text("", encoding="utf-8")
        return AgentResult(status="completed", cost_usd=0.0, cost_source="none",
                           harness_version=f"cdbench-noop {__version__}")

