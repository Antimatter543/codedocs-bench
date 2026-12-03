"""Agent adapters and agent configurations (configs/agents.toml).

Each agent config names an adapter and its settings:

    [agents.cc-sonnet]
    adapter = "claude_code"          # claude_code | codex | command | scripted | loop
    tier = "standard"                # synthetic | open | cheap | standard | frontier (missing/unknown = frontier)
    model = "claude-sonnet-5-5"
    effort = "medium"                # optional, passed to the harness if it supports it
    prompt_variant = "default"       # default | maintained
    # any other key is an adapter option (e.g. command = "..." for the command adapter)

The tier only decides what `cdb run` will spend on without --allow-frontier; it is not part of the episode key.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

from ..util import HarnessError, repo_root
from .base import TIERS, AgentConfig, AgentResult, Caps, EpisodeContext, ToolCall  # noqa: F401
from .claude_code import ClaudeCodeAdapter
from .codex import CodexAdapter
from .command import CommandAdapter
from .loop import LoopAdapter, LoopSettings
from .scripted import NoopAdapter, ScriptedAdapter

ADAPTERS = ("claude_code", "codex", "command", "scripted", "loop", "noop")
USER_ADAPTERS = tuple(a for a in ADAPTERS if a != "noop")
EXPERIMENTAL_ADAPTERS = {"codex": "parser checked on one real run; little use beyond that"}
PROMPT_VARIANTS = ("default", "maintained")
NOOP_AGENT = AgentConfig(id="noop", adapter="noop", model=None, tier="synthetic")


def default_agents_file() -> Path:
    return Path(os.environ.get("CDB_AGENTS_FILE", repo_root() / "configs" / "agents.toml"))


def default_prices_file() -> Path:
    return Path(os.environ.get("CDB_PRICES_FILE", repo_root() / "configs" / "prices.toml"))


def load_agents(path: Path | None = None) -> dict[str, AgentConfig]:
    path = Path(path) if path else default_agents_file()
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise HarnessError(f"agent config file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise HarnessError(f"{path}: {exc}") from exc
    out: dict[str, AgentConfig] = {}
    for agent_id, spec in (raw.get("agents") or {}).items():
        out[agent_id] = agent_from_dict(agent_id, spec, str(path))
    return out


def agent_from_dict(agent_id: str, spec: dict, source: str = "") -> AgentConfig:
    spec = dict(spec)
    adapter = spec.pop("adapter", None)
    if adapter not in USER_ADAPTERS:
        raise HarnessError(f"{source}: agent {agent_id}: adapter must be one of {USER_ADAPTERS}")
    variant = spec.pop("prompt_variant", "default")
    if variant not in PROMPT_VARIANTS:
        raise HarnessError(f"{source}: agent {agent_id}: prompt_variant must be one of {PROMPT_VARIANTS}")
    model = spec.pop("model", None)
    effort = spec.pop("effort", None)
    tier = spec.pop("tier", None)     # kept as written; AgentConfig.effective_tier fails closed to frontier
    if adapter in ("claude_code", "codex", "loop") and not model:
        raise HarnessError(f"{source}: agent {agent_id}: a model is required for {adapter}")
    if adapter == "loop":
        try:
            LoopSettings.from_options(spec)     # catch config mistakes at load time, not mid-run
        except ValueError as exc:
            raise HarnessError(f"{source}: agent {agent_id}: {exc}") from exc
    return AgentConfig(id=agent_id, adapter=adapter, model=model, effort=effort, prompt_variant=variant,
                       options=spec, tier=None if tier is None else str(tier))


def load_prices(path: Path | None = None) -> dict[str, dict]:
    path = Path(path) if path else default_prices_file()
    if not path.exists():
        return {}
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise HarnessError(f"{path}: {exc}") from exc
    return {str(k): dict(v) for k, v in (raw.get("models") or {}).items()}


def make_adapter(config: AgentConfig, context: EpisodeContext, prices: dict | None = None):
    if config.adapter == "claude_code":
        return ClaudeCodeAdapter(config, prices, context)
    if config.adapter == "codex":
        return CodexAdapter(config, prices, context)
    if config.adapter == "command":
        return CommandAdapter(config, prices, context)
    if config.adapter == "scripted":
        return ScriptedAdapter(config, context)
    if config.adapter == "loop":
        return LoopAdapter(config, prices)
    if config.adapter == "noop":
        return NoopAdapter(config)
    raise HarnessError(f"unknown adapter {config.adapter!r}")
