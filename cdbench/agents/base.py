"""Adapter interface shared by every agent: ``run(workspace, prompt, caps, log_dir, seed) -> AgentResult``.

The adapter's only jobs are to start the agent in the workspace with the prompt, enforce caps, and report
what it cost. Grading, snapshots and metrics happen in episode.py, identically for every adapter.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

AGENT_STATUSES = ("completed", "timeout", "budget", "agent_error")

# Spending tiers, cheapest first. `cdb run` refuses frontier episodes without --allow-frontier; a missing or
# unknown tier counts as frontier (fail closed). synthetic = no model at all (scripted, noop).
TIERS = ("synthetic", "open", "cheap", "standard", "frontier")

# Set by the runner on Ctrl-C / SIGTERM: running agents are killed and their episodes leave no record.
ABORT = threading.Event()


class Aborted(BaseException):
    """The harness is shutting down. A BaseException so per-episode error handling does not record it."""


@dataclass(frozen=True)
class Caps:
    max_turns: int = 150
    timeout_s: int = 1800
    max_cost_usd: float | None = 5.0
    effort_cap: int = 0                     # 0: failures are charged relative to clean runs, see from_dict

    def as_dict(self) -> dict:
        return {"max_turns": self.max_turns, "timeout_s": self.timeout_s,
                "max_cost_usd": self.max_cost_usd, "effort_cap": self.effort_cap}

    @classmethod
    def from_dict(cls, raw: dict | None) -> "Caps":
        raw = dict(raw or {})
        unknown = set(raw) - {"max_turns", "timeout_s", "max_cost_usd", "effort_cap"}
        if unknown:
            raise ValueError(f"unknown caps: {sorted(unknown)}")
        caps = cls(**raw)
        # effort_cap = 0 means "no fixed cap": a failed run is then charged twice the costliest clean run at
        # its stage for the same agent (see docs/METRICS.md, penalised effort).
        if caps.max_turns < 1 or caps.timeout_s < 1 or caps.effort_cap < 0:
            raise ValueError("caps must be positive")
        return caps


@dataclass
class ToolCall:
    name: str
    input: dict[str, Any]
    id: str | None = None
    # Files this call read without being a Read call (the loop adapter's best-effort parse of cat/head/tail/
    # sed -n in a shell command). Counted by metrics.file_reads; empty for every other adapter.
    reads: list[str] = field(default_factory=list)


@dataclass
class AgentResult:
    status: str = "completed"               # completed | timeout | budget | agent_error
    status_detail: str = ""
    input_tokens: int = 0                   # uncached input
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None
    cost_source: str = "none"               # reported | computed | none
    wall_s: float = 0.0
    turns: int = 0
    tool_calls: list[ToolCall] = field(default_factory=list)
    harness_version: str = ""
    ambient_fingerprint: str | None = None
    synthetic: bool = False
    model_reported: str | None = None

    def __post_init__(self):
        if self.status not in AGENT_STATUSES:
            raise ValueError(f"bad agent status {self.status!r}")


@dataclass(frozen=True)
class AgentConfig:
    id: str
    adapter: str
    model: str | None = None
    effort: str | None = None
    prompt_variant: str = "default"
    options: dict = field(default_factory=dict, hash=False, compare=False)
    tier: str | None = field(default=None, compare=False)    # as declared; see effective_tier

    def key(self) -> dict:
        # The tier is a spending label, not part of what the agent is: it stays out of the key (and the id).
        return {"id": self.id, "adapter": self.adapter, "model": self.model, "effort": self.effort,
                "prompt_variant": self.prompt_variant}

    @property
    def effective_tier(self) -> str:
        """The declared tier, or "frontier" when it is missing or not one of TIERS (fail closed)."""
        return self.tier if self.tier in TIERS else "frontier"


@dataclass
class EpisodeContext:
    """What an adapter may know about the episode beyond the prompt (only the scripted adapter uses it)."""
    ladder: Any = None
    checkpoint: int = 0
    role: str = "author"
    scheme: Any = None
    # Repository tasks: directories put first on the agent's PATH (the container wrapper lives there) and
    # extra environment variables. Adapters that start a host process apply them with ``agent_env``.
    path_prepend: tuple[str, ...] = ()
    extra_env: dict = field(default_factory=dict)
    # Repository tasks: the running workspace container, for adapters that execute commands themselves (loop).
    container: Any = None


def agent_env(env: dict[str, str], context: "EpisodeContext | None") -> dict[str, str]:
    """``env`` with the episode's PATH additions and extra variables applied."""
    if context is None:
        return env
    env = dict(env)
    env.update({str(k): str(v) for k, v in (context.extra_env or {}).items()})
    if context.path_prepend:
        env["PATH"] = os.pathsep.join([*context.path_prepend, env.get("PATH", os.defpath)])
    return env


class Adapter(Protocol):
    def run(self, workspace: Path, prompt: str, caps: Caps, log_dir: Path, seed: int) -> AgentResult: ...


# ---------------------------------------------------------------------- process running

@dataclass
class ProcessOutcome:
    returncode: int | None
    timed_out: bool
    wall_s: float


def run_process(argv: list[str], *, cwd: Path, stdin_text: str | None, timeout_s: float,
                stdout_path: Path, stderr_path: Path, env: dict[str, str] | None = None,
                shell: bool = False) -> ProcessOutcome:
    """Run a command in its own process group, streaming stdout/stderr to files.

    On timeout the whole group gets SIGTERM, then SIGKILL after a grace period, so agents cannot leave
    orphaned children running. Raises FileNotFoundError if the program does not exist.
    """
    stdout_path.parent.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    with open(stdout_path, "wb") as out, open(stderr_path, "wb") as err:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env, shell=shell, start_new_session=True,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=out, stderr=err,
        )
        try:
            if stdin_text is not None:
                try:
                    proc.stdin.write(stdin_text.encode("utf-8"))
                    proc.stdin.close()
                except BrokenPipeError:
                    pass
            deadline = start + timeout_s
            timed_out = False
            while True:
                if ABORT.is_set():
                    _kill_group(proc, grace_s=2.0)
                    raise Aborted()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    _kill_group(proc)
                    break
                try:
                    proc.wait(timeout=min(1.0, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
        except BaseException:
            _kill_group(proc)
            raise
    return ProcessOutcome(returncode=proc.returncode, timed_out=timed_out, wall_s=time.monotonic() - start)


def _kill_group(proc: subprocess.Popen, grace_s: float = 10.0) -> None:
    for sig, wait in ((signal.SIGTERM, grace_s), (signal.SIGKILL, 5.0)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


def compute_cost(model: str | None, input_tokens: int, cache_read: int, cache_write: int, output: int,
                 prices: dict) -> float | None:
    """Dollar cost from a price table {model: {input, cached_input, cache_write, output}} in USD per 1M tokens."""
    if not model or model not in prices:
        return None
    p = prices[model]
    try:
        cost = (input_tokens * p["input"] + output * p["output"]
                + cache_read * p.get("cached_input", p["input"])
                + cache_write * p.get("cache_write", p["input"])) / 1_000_000
    except (KeyError, TypeError):
        return None
    return round(cost, 6)
