"""Claude Code adapter: ``claude -p`` with stream-json output, prompt on stdin, cwd = workspace.

Verified invocation (subscription login):
    env -u CLAUDECODE -u ANTHROPIC_API_KEY claude -p --safe-mode --strict-mcp-config --model <m>
        --allowedTools Read Edit Write Bash Glob Grep --disallowedTools WebSearch WebFetch
        --max-turns <n> --no-session-persistence --output-format stream-json --verbose

Token counts come from the result event's ``modelUsage`` summed over models (the top-level ``usage``
excludes subagents). If the stream ends without a result event (timeout, crash), usage is summed from the
assistant messages seen so far, deduplicated by message id, and cost is computed from the price table.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from ..util import canonical_json, sha256_text
from .base import AgentConfig, AgentResult, Caps, ToolCall, agent_env, compute_cost, run_process

ALLOWED_TOOLS = ["Read", "Edit", "Write", "Bash", "Glob", "Grep"]
DISALLOWED_TOOLS = ["WebSearch", "WebFetch"]

RESULT_STATUS = {
    "success": "completed",
    "error_max_turns": "budget",
    "error_max_budget_usd": "budget",
    "error_during_execution": "agent_error",
}


@dataclass
class ParsedStream:
    init: dict | None = None
    result: dict | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    message_usage: dict[str, dict] = field(default_factory=dict)   # message id -> usage (last seen)
    assistant_messages: int = 0
    bad_lines: int = 0
    model: str | None = None

    @property
    def harness_version(self) -> str:
        version = (self.init or {}).get("claude_code_version")
        return f"claude-code {version}" if version else "claude-code unknown"

    @property
    def ambient_fingerprint(self) -> str | None:
        if not self.init:
            return None
        return ambient_fingerprint(self.init)


def _names(items) -> list[str]:
    out = []
    for item in items or []:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            out.append(str(item.get("name") or item.get("id") or canonical_json(item)))
    return sorted(out)


def ambient_fingerprint(init: dict) -> str:
    """sha256 of the init event's sorted tool, skill and plugin names."""
    payload = {"tools": _names(init.get("tools")), "skills": _names(init.get("skills")),
               "plugins": _names(init.get("plugins"))}
    return sha256_text(canonical_json(payload))


def parse_stream(lines) -> ParsedStream:
    parsed = ParsedStream()
    seen_blocks: set[str] = set()
    seen_messages: set[str] = set()
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            parsed.bad_lines += 1
            continue
        if not isinstance(event, dict):
            continue
        etype = event.get("type")
        if etype == "system" and event.get("subtype") == "init" and parsed.init is None:
            parsed.init = event
            parsed.model = event.get("model")
        elif etype == "assistant":
            message = event.get("message") or {}
            msg_id = message.get("id")
            if msg_id and msg_id not in seen_messages:
                seen_messages.add(msg_id)
                parsed.assistant_messages += 1
            if msg_id and isinstance(message.get("usage"), dict):
                parsed.message_usage[msg_id] = message["usage"]
            for block in message.get("content") or []:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                block_id = block.get("id")
                if block_id and block_id in seen_blocks:
                    continue
                if block_id:
                    seen_blocks.add(block_id)
                tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                parsed.tool_calls.append(ToolCall(name=str(block.get("name")), input=tool_input, id=block_id))
        elif etype == "result":
            parsed.result = event
    return parsed


def result_from_stream(parsed: ParsedStream, *, timed_out: bool, returncode: int | None, wall_s: float,
                       model: str | None, prices: dict, stderr_tail: str = "") -> AgentResult:
    res = AgentResult(wall_s=round(wall_s, 3), tool_calls=parsed.tool_calls,
                      harness_version=parsed.harness_version, ambient_fingerprint=parsed.ambient_fingerprint,
                      model_reported=parsed.model)
    result = parsed.result
    if result is not None:
        usage = result.get("modelUsage") or {}
        for per_model in usage.values():
            if not isinstance(per_model, dict):
                continue
            res.input_tokens += int(per_model.get("inputTokens") or 0)
            res.output_tokens += int(per_model.get("outputTokens") or 0)
            res.cache_read_tokens += int(per_model.get("cacheReadInputTokens") or 0)
            res.cache_write_tokens += int(per_model.get("cacheCreationInputTokens") or 0)
        if not usage and isinstance(result.get("usage"), dict):
            _add_message_usage(res, [result["usage"]])
        if result.get("total_cost_usd") is not None:
            res.cost_usd, res.cost_source = float(result["total_cost_usd"]), "reported"
        elif usage:
            res.cost_usd = round(sum(float((m or {}).get("costUSD") or 0) for m in usage.values()), 6)
            res.cost_source = "reported"
        res.turns = int(result.get("num_turns") or parsed.assistant_messages)
    else:
        _add_message_usage(res, parsed.message_usage.values())
        res.turns = parsed.assistant_messages
        cost = compute_cost(model or parsed.model, res.input_tokens, res.cache_read_tokens,
                            res.cache_write_tokens, res.output_tokens, prices)
        if cost is not None:
            res.cost_usd, res.cost_source = cost, "computed"

    if timed_out:
        res.status, res.status_detail = "timeout", "wall-clock timeout; process group killed"
    elif result is None:
        res.status = "agent_error"
        res.status_detail = f"no result event (exit code {returncode}); {stderr_tail.strip()[-300:]}".strip()
    else:
        subtype = str(result.get("subtype"))
        res.status = RESULT_STATUS.get(subtype, "agent_error")
        if res.status == "completed" and result.get("is_error"):
            res.status = "agent_error"
        if res.status != "completed":
            detail = result.get("result") if isinstance(result.get("result"), str) else ""
            res.status_detail = f"{subtype}: {detail}"[:500].rstrip(": ")
    if parsed.bad_lines:
        res.status_detail = (res.status_detail + f" [{parsed.bad_lines} unparsable stream lines]").strip()
    return res


def _add_message_usage(res: AgentResult, usages) -> None:
    for usage in usages:
        res.input_tokens += int(usage.get("input_tokens") or 0)
        res.output_tokens += int(usage.get("output_tokens") or 0)
        res.cache_read_tokens += int(usage.get("cache_read_input_tokens") or 0)
        res.cache_write_tokens += int(usage.get("cache_creation_input_tokens") or 0)


def build_argv(config: AgentConfig, caps: Caps, executable: str = "claude") -> list[str]:
    argv = [executable, "-p", "--safe-mode", "--strict-mcp-config"]
    if config.model:
        argv += ["--model", config.model]
    argv += ["--allowedTools", *ALLOWED_TOOLS, "--disallowedTools", *DISALLOWED_TOOLS,
             "--max-turns", str(caps.max_turns), "--no-session-persistence",
             "--output-format", "stream-json", "--verbose"]
    if config.effort:
        argv += ["--effort", str(config.effort)]
    if caps.max_cost_usd is not None:
        argv += ["--max-budget-usd", f"{caps.max_cost_usd:g}"]
    return argv


class ClaudeCodeAdapter:
    def __init__(self, config: AgentConfig, prices: dict | None = None, context=None):
        self.config = config
        self.context = context
        self.prices = prices or {}
        self.executable = str(config.options.get("executable", "claude"))

    def run(self, workspace: Path, prompt: str, caps: Caps, log_dir: Path, seed: int) -> AgentResult:
        if shutil.which(self.executable) is None:
            return AgentResult(status="agent_error", status_detail=f"{self.executable!r} not found on PATH",
                               harness_version="claude-code unavailable")
        env = agent_env({k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "ANTHROPIC_API_KEY")},
                        self.context)
        transcript = log_dir / "transcript.jsonl"
        stderr = log_dir / "agent.stderr"
        outcome = run_process(build_argv(self.config, caps, self.executable), cwd=workspace, stdin_text=prompt,
                              timeout_s=caps.timeout_s, stdout_path=transcript, stderr_path=stderr, env=env)
        with open(transcript, encoding="utf-8", errors="replace") as handle:
            parsed = parse_stream(handle)
        stderr_tail = stderr.read_text(errors="replace")[-2000:] if stderr.exists() else ""
        return result_from_stream(parsed, timed_out=outcome.timed_out, returncode=outcome.returncode,
                                  wall_s=outcome.wall_s, model=self.config.model, prices=self.prices,
                                  stderr_tail=stderr_tail)
