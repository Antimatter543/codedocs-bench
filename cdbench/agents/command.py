"""Generic command adapter: plug in any agent CLI with a shell template.

In configs/agents.toml:

    [agents.my-agent]
    adapter = "command"
    model = "my-model"
    command = "my-agent --cwd {workspace} --prompt-file {prompt_file} --usage-out {usage_file}"

Placeholders (each substituted shell-quoted): {workspace}, {prompt_file}, {usage_file}, {model}, {seed},
{max_turns}, {timeout_s}. Literal braces in the template must be doubled ({{ and }}). The command runs with cwd = workspace under the wall-clock timeout; its stdout is
kept as the transcript. Exit 0 means completed, anything else agent_error.

The command may write a JSON object to {usage_file}; every field is optional:

    {"input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0,
     "cost_usd": 0.0, "turns": 0, "harness_version": "my-agent 1.2",
     "status": "completed | budget | agent_error",
     "tool_calls": [{"name": "Read", "input": {"file_path": "..."}}]}

Tool calls in the claude-code naming (Read/Edit/Write/Bash with file_path/command inputs) feed the
files-read, adoption and integrity checks. Without a usage file the episode records zero tokens and
cost_source "none".
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import tempfile
from pathlib import Path

from .base import AgentConfig, AgentResult, Caps, ToolCall, agent_env, compute_cost, run_process


class CommandAdapter:
    def __init__(self, config: AgentConfig, prices: dict | None = None, context=None):
        self.config = config
        self.context = context
        self.prices = prices or {}
        template = config.options.get("command")
        if not template or not isinstance(template, str):
            raise ValueError(f"agent {config.id}: command adapter needs a 'command' template")
        self.template = template
        self.env = {str(k): str(v) for k, v in (config.options.get("env") or {}).items()}

    def run(self, workspace: Path, prompt: str, caps: Caps, log_dir: Path, seed: int) -> AgentResult:
        private = Path(tempfile.mkdtemp(prefix="cdb-cmd-"))
        try:
            prompt_file = private / "prompt.md"
            usage_file = private / "usage.json"
            prompt_file.write_text(prompt, encoding="utf-8")
            values = {"workspace": workspace, "prompt_file": prompt_file, "usage_file": usage_file,
                      "model": self.config.model or "", "seed": seed, "max_turns": caps.max_turns,
                      "timeout_s": caps.timeout_s}
            try:
                command = self.template.format(**{k: shlex.quote(str(v)) for k, v in values.items()})
            except (KeyError, IndexError, ValueError) as exc:
                return AgentResult(status="agent_error", status_detail=f"bad command template: {exc}",
                                   harness_version="command")
            env = dict(os.environ)
            env.update(self.env)
            env = agent_env(env, self.context)
            outcome = run_process(["/bin/sh", "-c", command], cwd=workspace, stdin_text=None,
                                  timeout_s=caps.timeout_s, stdout_path=log_dir / "transcript.jsonl",
                                  stderr_path=log_dir / "agent.stderr", env=env)
            usage, usage_problem = {}, ""
            if usage_file.exists():
                try:
                    usage = json.loads(usage_file.read_text(encoding="utf-8"))
                    if not isinstance(usage, dict):
                        usage, usage_problem = {}, "usage file is not a JSON object"
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    usage_problem = f"unreadable usage file: {exc}"
        finally:
            shutil.rmtree(private, ignore_errors=True)

        def num(name: str) -> int:
            try:
                return max(int(usage.get(name) or 0), 0)
            except (TypeError, ValueError):
                return 0

        calls = []
        for item in usage.get("tool_calls") or []:
            if isinstance(item, dict) and item.get("name"):
                calls.append(ToolCall(str(item["name"]), item.get("input") if isinstance(item.get("input"), dict)
                                      else {}))
        res = AgentResult(
            input_tokens=num("input_tokens"), cache_read_tokens=num("cache_read_tokens"),
            cache_write_tokens=num("cache_write_tokens"), output_tokens=num("output_tokens"), turns=num("turns"),
            tool_calls=calls, wall_s=round(outcome.wall_s, 3),
            harness_version=str(usage.get("harness_version") or f"command:{self.config.id}"),
        )
        if usage.get("cost_usd") is not None:
            try:
                res.cost_usd, res.cost_source = float(usage["cost_usd"]), "reported"
            except (TypeError, ValueError):
                usage_problem = "cost_usd is not a number"
        if res.cost_source == "none":
            cost = compute_cost(self.config.model, res.input_tokens, res.cache_read_tokens,
                                res.cache_write_tokens, res.output_tokens, self.prices)
            if cost is not None:
                res.cost_usd, res.cost_source = cost, "computed"
        if outcome.timed_out:
            res.status, res.status_detail = "timeout", "wall-clock timeout; process group killed"
        elif outcome.returncode != 0:
            res.status, res.status_detail = "agent_error", f"command exited {outcome.returncode}"
        elif usage.get("status") in ("completed", "budget", "agent_error"):
            res.status = usage["status"]
        if usage_problem:
            res.status_detail = (res.status_detail + f" [{usage_problem}]").strip()
        return res
