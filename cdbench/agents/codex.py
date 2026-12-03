"""Codex CLI adapter.

The event parser was checked against a real ``codex exec`` stream (codex-cli 0.172.0, model gpt-6-luna,
3 Dec 2026). It has had little use beyond that, so read a transcript by hand before trusting a new setup.

Invocation:
    CODEX_HOME=<fresh dir holding a copy of auth.json, or CODEX_API_KEY in the env>
    codex exec --json --ephemeral --ignore-user-config --ignore-rules --skip-git-repo-check
        -m <model> --sandbox <mode> -C <workspace> -        (prompt on stdin)

A fresh ``CODEX_HOME`` is what keeps the user's own ``~/.codex/AGENTS.md`` and settings out of the run.
It is created under ``~/.cache/cdbench`` and not under ``/tmp``: Codex refuses to install its helper
binaries in a temporary directory, and without them every file edit fails.

Options (``[agents.<id>.options]`` in configs/agents.toml):
- ``sandbox``: ``workspace-write`` (default), ``read-only`` or ``danger-full-access``. On hosts where
  unprivileged user namespaces are restricted (Ubuntu 24.04's AppArmor default), ``workspace-write``
  cannot write at all and every edit fails; such hosts need ``danger-full-access``, which runs the model's
  commands on the host with no sandbox. Only use that with a throwaway workspace.

Known limits, all recorded rather than hidden:
- ``codex exec`` has no turn or dollar cap; only the wall-clock timeout is enforced.
- Usage comes from ``turn.completed.usage.{input_tokens, cached_input_tokens, cache_write_input_tokens,
  output_tokens}``. ``input_tokens`` includes cached tokens, so uncached input = input - cached.
- Codex reports one "turn" for a whole run, so ``turns`` is the number of completed items (messages,
  commands and edits). It is a step count and is not comparable with another adapter's request count.
- There is no dollar field; cost is computed from configs/prices.toml, and is ``none`` if the model has no
  price entry.
- If Codex refreshes its login token during a run, the refreshed ``auth.json`` is copied back to the real
  Codex home, so the user's own login is never left holding a revoked token.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path

from .base import AgentConfig, AgentResult, Caps, ToolCall, agent_env, compute_cost, run_process


@lru_cache(maxsize=1)
def codex_version(executable: str = "codex") -> str:
    try:
        out = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=30)
        return out.stdout.strip() or "codex unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "codex unknown"


def parse_codex_events(lines) -> dict:
    out = {"input": 0, "cached": 0, "cache_write": 0, "output": 0, "turns": 0, "items": 0, "tool_calls": [],
           "errors": [], "bad_lines": 0, "failed_edits": 0, "ok_edits": 0}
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
            out["cache_write"] += int(usage.get("cache_write_input_tokens") or 0)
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
            out["items"] += 1
            if kind == "file_change":
                out["failed_edits" if item.get("status") == "failed" else "ok_edits"] += 1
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


SANDBOX_MODES = ("workspace-write", "read-only", "danger-full-access")


def agent_home_root() -> Path:
    """Where per-run Codex homes are made. Must not be a temporary directory (see the module docstring)."""
    root = Path(os.environ.get("CDB_AGENT_HOME_ROOT", Path.home() / ".cache" / "cdbench" / "codex-homes"))
    root.mkdir(parents=True, exist_ok=True)
    return root


def sync_refreshed_auth(run_auth: Path, real_auth: Path, original: bytes) -> bool:
    """Copy a token refreshed during the run back to the real Codex home.

    Refreshing rotates the token, which would otherwise leave the user's own login holding a revoked one.
    Nothing is written if the real file changed in the meantime (someone else refreshed it first).
    """
    try:
        current = run_auth.read_bytes()
        if current == original or real_auth.read_bytes() != original:
            return False
        staging = real_auth.with_name(real_auth.name + ".cdbench-tmp")
        fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(current)
        os.replace(staging, real_auth)
        return True
    except OSError:
        return False


class CodexAdapter:
    def __init__(self, config: AgentConfig, prices: dict | None = None, context=None):
        self.config = config
        self.context = context
        self.prices = prices or {}
        self.executable = str(config.options.get("executable", "codex"))
        self.sandbox = str(config.options.get("sandbox", "workspace-write"))
        if self.sandbox not in SANDBOX_MODES:
            raise ValueError(f"codex sandbox must be one of {SANDBOX_MODES}, got {self.sandbox!r}")

    def run(self, workspace: Path, prompt: str, caps: Caps, log_dir: Path, seed: int) -> AgentResult:
        if shutil.which(self.executable) is None:
            return AgentResult(status="agent_error", status_detail=f"{self.executable!r} not found on PATH",
                               harness_version="codex unavailable")
        home = Path(tempfile.mkdtemp(prefix="run-", dir=agent_home_root()))
        original_auth: bytes | None = None
        source_home = Path(os.environ.get("CDB_CODEX_AUTH_HOME", Path.home() / ".codex"))
        try:
            env = agent_env(dict(os.environ), self.context)
            env["CODEX_HOME"] = str(home)
            if (source_home / "auth.json").is_file():
                original_auth = (source_home / "auth.json").read_bytes()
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
            argv += ["--sandbox", self.sandbox, "-C", str(workspace), "-"]
            transcript = log_dir / "transcript.jsonl"
            stderr = log_dir / "agent.stderr"
            outcome = run_process(argv, cwd=workspace, stdin_text=prompt, timeout_s=caps.timeout_s,
                                  stdout_path=transcript, stderr_path=stderr, env=env)
        finally:
            if original_auth is not None:
                sync_refreshed_auth(home / "auth.json", source_home / "auth.json", original_auth)
            shutil.rmtree(home, ignore_errors=True)
        with open(transcript, encoding="utf-8", errors="replace") as handle:
            parsed = parse_codex_events(handle)
        res = AgentResult(
            input_tokens=max(parsed["input"] - parsed["cached"], 0), cache_read_tokens=parsed["cached"],
            cache_write_tokens=parsed["cache_write"], output_tokens=parsed["output"],
            turns=parsed["items"] or parsed["turns"], tool_calls=parsed["tool_calls"],
            wall_s=round(outcome.wall_s, 3), harness_version=codex_version(self.executable),
        )
        cost = compute_cost(self.config.model, res.input_tokens, res.cache_read_tokens, res.cache_write_tokens,
                            res.output_tokens, self.prices)
        if cost is not None:
            res.cost_usd, res.cost_source = cost, "computed"
        if outcome.timed_out:
            res.status, res.status_detail = "timeout", "wall-clock timeout; process group killed"
        elif parsed["errors"] or outcome.returncode != 0:
            res.status = "agent_error"
            res.status_detail = f"exit {outcome.returncode}; " + "; ".join(parsed["errors"])[:400]
        if parsed["failed_edits"] and not parsed["ok_edits"] and res.status == "completed":
            res.status = "agent_error"
            res.status_detail = (f"all {parsed['failed_edits']} file edits failed; with sandbox={self.sandbox!r} this "
                                 "usually means the host blocks Codex's sandbox (see the adapter docstring)")
        if caps.max_cost_usd is not None and res.cost_usd is not None and res.cost_usd > caps.max_cost_usd:
            res.status_detail = (res.status_detail + f" [cost {res.cost_usd:.2f} exceeded cap; codex cannot "
                                 "enforce it live]").strip()
        return res
