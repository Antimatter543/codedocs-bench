"""Codex CLI adapter. EXPERIMENTAL: written from the CLI's documented JSON event format and never run
against a real model by this project. Check one transcript by hand before trusting its numbers.

Invocation:
    CODEX_HOME=<fresh dir holding a copy of auth.json, or CODEX_API_KEY in the env>
    codex exec --json --ephemeral --ignore-user-config --ignore-rules --skip-git-repo-check
        -m <model> --sandbox workspace-write -C <workspace> -        (prompt on stdin)

Known limits, all recorded rather than hidden:
- ``codex exec`` has no turn or dollar cap; only the wall-clock timeout is enforced.
- Usage comes from ``turn.completed.usage.{input_tokens, cached_input_tokens, output_tokens}``.
  ``input_tokens`` includes cached tokens, so uncached input = input_tokens - cached_input_tokens.
  Cache writes are not reported (0).
- There is no dollar field; cost is computed from configs/prices.toml, and is ``none`` if the model has no
  price entry.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path

from .base import AgentConfig, AgentResult, Caps, ToolCall, compute_cost, run_process


@lru_cache(maxsize=1)
def codex_version(executable: str = "codex") -> str:
    try:
        out = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=30)
        return out.stdout.strip() or "codex unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "codex unknown"


def parse_codex_events(lines) -> dict:
    out = {"input": 0, "cached": 0, "output": 0, "turns": 0, "tool_calls": [], "errors": [], "bad_lines": 0}
    seen: set[str] = set()
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            out["bad_lines"] += 1
            continue
        etype = event.get("type")
        if etype == "turn.completed":
            usage = event.get("usage") or {}
            out["input"] += int(usage.get("input_tokens") or 0)
            out["cached"] += int(usage.get("cached_input_tokens") or 0)
            out["output"] += int(usage.get("output_tokens") or 0)
            out["turns"] += 1
        elif etype in ("turn.failed", "error"):
            err = event.get("error") or event.get("message") or event
            out["errors"].append(str(err.get("message") if isinstance(err, dict) else err)[:300])
        elif etype == "item.completed":
            item = event.get("item") or {}
            item_id = item.get("id")
            if item_id and item_id in seen:
                continue
            if item_id:
                seen.add(item_id)
            kind = item.get("type") or item.get("item_type")
            if kind == "command_execution":
                out["tool_calls"].append(ToolCall("Bash", {"command": item.get("command", "")}, item_id))
            elif kind == "file_change":
                for change in item.get("changes") or []:
                    out["tool_calls"].append(ToolCall("Edit", {"file_path": change.get("path", "")}, item_id))
            elif kind == "mcp_tool_call":
                name = f"mcp:{item.get('server', '?')}.{item.get('tool', '?')}"
                args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
                out["tool_calls"].append(ToolCall(name, args, item_id))
            elif kind == "web_search":
                out["tool_calls"].append(ToolCall("WebSearch", {"query": item.get("query", "")}, item_id))
    return out


class CodexAdapter:
    def __init__(self, config: AgentConfig, prices: dict | None = None):
        self.config = config
        self.prices = prices or {}
        self.executable = str(config.options.get("executable", "codex"))

    def run(self, workspace: Path, prompt: str, caps: Caps, log_dir: Path, seed: int) -> AgentResult:
        if shutil.which(self.executable) is None:
            return AgentResult(status="agent_error", status_detail=f"{self.executable!r} not found on PATH",
                               harness_version="codex unavailable")
        home = Path(tempfile.mkdtemp(prefix="cdb-codex-home-"))
        try:
            env = dict(os.environ)
            env["CODEX_HOME"] = str(home)
            source_home = Path(os.environ.get("CDB_CODEX_AUTH_HOME", Path.home() / ".codex"))
            if (source_home / "auth.json").is_file():
                shutil.copy2(source_home / "auth.json", home / "auth.json")
            elif not env.get("CODEX_API_KEY"):
                return AgentResult(status="agent_error", harness_version=codex_version(self.executable),
                                   status_detail="no codex credentials: need ~/.codex/auth.json or CODEX_API_KEY")
            argv = [self.executable, "exec", "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                    "--skip-git-repo-check"]
            if self.config.model:
                argv += ["-m", self.config.model]
            if self.config.effort:
                argv += ["-c", f"model_reasoning_effort={self.config.effort}"]
            argv += ["--sandbox", "workspace-write", "-C", str(workspace), "-"]
            transcript = log_dir / "transcript.jsonl"
            stderr = log_dir / "agent.stderr"
            outcome = run_process(argv, cwd=workspace, stdin_text=prompt, timeout_s=caps.timeout_s,
                                  stdout_path=transcript, stderr_path=stderr, env=env)
        finally:
            shutil.rmtree(home, ignore_errors=True)
        with open(transcript, encoding="utf-8", errors="replace") as handle:
            parsed = parse_codex_events(handle)
        res = AgentResult(
            input_tokens=max(parsed["input"] - parsed["cached"], 0), cache_read_tokens=parsed["cached"],
            output_tokens=parsed["output"], turns=parsed["turns"], tool_calls=parsed["tool_calls"],
            wall_s=round(outcome.wall_s, 3), harness_version=codex_version(self.executable),
        )
        cost = compute_cost(self.config.model, res.input_tokens, res.cache_read_tokens, 0, res.output_tokens,
                            self.prices)
        if cost is not None:
            res.cost_usd, res.cost_source = cost, "computed"
        if outcome.timed_out:
            res.status, res.status_detail = "timeout", "wall-clock timeout; process group killed"
        elif parsed["errors"] or outcome.returncode != 0:
            res.status = "agent_error"
            res.status_detail = f"exit {outcome.returncode}; " + "; ".join(parsed["errors"])[:400]
        if caps.max_cost_usd is not None and res.cost_usd is not None and res.cost_usd > caps.max_cost_usd:
            res.status_detail = (res.status_detail + f" [cost {res.cost_usd:.2f} exceeded cap; codex cannot "
                                 "enforce it live]").strip()
        return res
