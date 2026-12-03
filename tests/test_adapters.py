import json
import os
import stat
import time
from pathlib import Path

import pytest

from cdbench.agents.base import AgentConfig, Caps
from cdbench.agents.claude_code import (ClaudeCodeAdapter, ambient_fingerprint, build_argv, parse_stream,
                                        result_from_stream)
from cdbench.agents.codex import parse_codex_events
from cdbench.agents.command import CommandAdapter
from cdbench.util import canonical_json, sha256_text

from .conftest import FIXTURES

STREAM = (FIXTURES / "claude_stream.jsonl").read_text().splitlines()
PRICES = {"claude-sonnet-5-5": {"input": 2.0, "cache_write": 2.5, "cached_input": 0.1, "output": 10.0}}


def finish(lines, **kw):
    params = {"timed_out": False, "returncode": 0, "wall_s": 1.5, "model": "claude-sonnet-5-5", "prices": PRICES}
    params.update(kw)
    return result_from_stream(parse_stream(lines), **params)


def test_stream_parser_full_result():
    res = finish(STREAM)
    assert res.status == "completed"
    # modelUsage summed across models, not the top-level usage (which excludes the subagent)
    assert (res.input_tokens, res.output_tokens) == (120, 60)
    assert (res.cache_read_tokens, res.cache_write_tokens) == (1300, 200)
    assert res.cost_usd == pytest.approx(0.0421) and res.cost_source == "reported"
    assert res.turns == 4
    # tool_use blocks deduplicated by id: toolu_1 appears twice
    assert [(c.name, c.id) for c in res.tool_calls] == [("Read", "toolu_1"), ("Bash", "toolu_2"), ("Read", "toolu_3")]
    assert res.harness_version == "claude-code 2.1.335"
    assert "1 unparsable stream lines" in res.status_detail
    expected = sha256_text(canonical_json({"tools": ["Bash", "Edit", "Glob", "Read"], "skills": ["alpha", "zeta"],
                                           "plugins": ["p-one", "p-two"]}))
    assert res.ambient_fingerprint == expected == ambient_fingerprint(json.loads(STREAM[0]))


@pytest.mark.parametrize("subtype,is_error,status", [
    ("error_max_turns", True, "budget"), ("error_max_budget_usd", True, "budget"),
    ("error_during_execution", True, "agent_error"), ("success", True, "agent_error"), ("weird", False, "agent_error"),
])
def test_stream_parser_result_statuses(subtype, is_error, status):
    result = json.loads(STREAM[-1])
    result.update(subtype=subtype, is_error=is_error)
    res = finish(STREAM[:-1] + [json.dumps(result)])
    assert res.status == status
    assert res.input_tokens == 120


def test_stream_without_result_uses_message_usage():
    res = finish(STREAM[:-1], returncode=1, stderr_tail="boom")
    assert res.status == "agent_error" and "no result event" in res.status_detail and "boom" in res.status_detail
    # msg_1 counted once (last seen usage), plus msg_2 and msg_3
    assert (res.input_tokens, res.output_tokens) == (10 + 3 + 7, 9 + 20 + 4)
    assert (res.cache_read_tokens, res.cache_write_tokens) == (500, 80)
    assert res.cost_source == "computed"
    assert res.cost_usd == pytest.approx((20 * 2.0 + 33 * 10.0 + 500 * 0.1 + 80 * 2.5) / 1e6)
    assert res.turns == 3


def test_stream_timeout_and_empty_stream():
    assert finish(STREAM[:3], timed_out=True).status == "timeout"
    empty = finish([], model="unknown-model")
    assert empty.status == "agent_error" and empty.cost_source == "none" and empty.ambient_fingerprint is None


def test_build_argv():
    config = AgentConfig(id="x", adapter="claude_code", model="claude-haiku-5-5", effort="high")
    argv = build_argv(config, Caps(max_turns=42, max_cost_usd=1.5))
    assert argv[:4] == ["claude", "-p", "--safe-mode", "--strict-mcp-config"]
    assert argv[argv.index("--model") + 1] == "claude-haiku-5-5"
    assert argv[argv.index("--allowedTools") + 1: argv.index("--disallowedTools")] == \
        ["Read", "Edit", "Write", "Bash", "Glob", "Grep"]
    assert argv[argv.index("--max-turns") + 1] == "42"
    assert argv[argv.index("--effort") + 1] == "high"
    assert argv[argv.index("--max-budget-usd") + 1] == "1.5"
    assert {"--no-session-persistence", "--verbose"} <= set(argv)
    assert argv[argv.index("--output-format") + 1] == "stream-json"


def write_exe(path, body):
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def test_claude_adapter_with_fake_executable(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
    probe = tmp_path / "probe"
    fake = write_exe(tmp_path / "fake-claude", f"""
cat > {probe}.stdin
pwd > {probe}.cwd
env | grep -c -E '^(CLAUDECODE|ANTHROPIC_API_KEY)=' > {probe}.env
printf '%s\\n' "$@" > {probe}.argv
cat {FIXTURES / 'claude_stream.jsonl'}
""")
    ws = tmp_path / "ws"
    ws.mkdir()
    logs = tmp_path / "logs"
    logs.mkdir()
    adapter = ClaudeCodeAdapter(AgentConfig(id="x", adapter="claude_code", model="claude-sonnet-5-5",
                                            options={"executable": str(fake)}))
    res = adapter.run(ws, "do the thing", Caps(max_turns=3, timeout_s=30), logs, seed=0)
    assert res.status == "completed" and res.input_tokens == 120
    assert (tmp_path / "probe.stdin").read_text() == "do the thing"
    assert (tmp_path / "probe.cwd").read_text().strip() == str(ws)
    assert (tmp_path / "probe.env").read_text().strip() == "0"
    assert (logs / "transcript.jsonl").read_text().splitlines()[0].startswith('{"type":"system"')


def test_claude_adapter_timeout_kills_process_group(tmp_path):
    pidfile = tmp_path / "child.pid"
    fake = write_exe(tmp_path / "slow-claude", f"""
head -c 0 /dev/stdin
echo '{STREAM[0]}'
sleep 60 &
echo $! > {pidfile}
wait
""")
    ws = tmp_path / "ws"
    ws.mkdir()
    adapter = ClaudeCodeAdapter(AgentConfig(id="x", adapter="claude_code", model="m", options={"executable": str(fake)}))
    start = time.monotonic()
    res = adapter.run(ws, "hi", Caps(timeout_s=2), tmp_path, seed=0)
    assert res.status == "timeout"
    assert time.monotonic() - start < 20
    assert res.harness_version == "claude-code 2.1.335"
    child = int(pidfile.read_text())
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)


def test_claude_adapter_missing_executable(tmp_path):
    adapter = ClaudeCodeAdapter(AgentConfig(id="x", adapter="claude_code", model="m",
                                            options={"executable": "definitely-not-claude"}))
    res = adapter.run(tmp_path, "hi", Caps(), tmp_path, seed=0)
    assert res.status == "agent_error" and "not found" in res.status_detail


def test_command_adapter_usage_and_quoting(tmp_path):
    ws = tmp_path / "work space"
    ws.mkdir()
    usage = {"input_tokens": 100, "cache_read_tokens": 10, "output_tokens": 7, "cost_usd": 0.5, "turns": 3,
             "harness_version": "fake 1.0", "tool_calls": [{"name": "Read", "input": {"file_path": "a.py"}}]}
    usage_json = json.dumps(usage).replace("{", "{{").replace("}", "}}")
    config = AgentConfig(id="c", adapter="command", options={
        "command": f"cat {{prompt_file}} > got.txt && pwd > where.txt && echo '{usage_json}' > {{usage_file}}"})
    res = CommandAdapter(config).run(ws, "the prompt", Caps(timeout_s=30), tmp_path, seed=3)
    assert res.status == "completed", res.status_detail
    assert (ws / "got.txt").read_text() == "the prompt"
    assert (ws / "where.txt").read_text().strip() == str(ws)
    assert (res.input_tokens, res.cache_read_tokens, res.output_tokens, res.turns) == (100, 10, 7, 3)
    assert res.cost_usd == 0.5 and res.cost_source == "reported" and res.harness_version == "fake 1.0"
    assert [c.name for c in res.tool_calls] == ["Read"]


def test_command_adapter_failures(tmp_path):
    def run(command, timeout=30):
        return CommandAdapter(AgentConfig(id="c", adapter="command", options={"command": command})).run(
            tmp_path, "p", Caps(timeout_s=timeout), tmp_path, seed=0)

    assert run("exit 3").status == "agent_error"
    bad = run("echo 'not json' > {usage_file}")
    assert bad.status == "completed" and "unreadable usage file" in bad.status_detail and bad.cost_source == "none"
    start = time.monotonic()
    assert run("sleep 30", timeout=1).status == "timeout"
    assert time.monotonic() - start < 15
    assert run("echo {nonsense}").status == "agent_error"


def test_command_adapter_requires_template():
    with pytest.raises(ValueError):
        CommandAdapter(AgentConfig(id="c", adapter="command"))


def test_codex_event_parser():
    events = [
        {"type": "thread.started", "thread_id": "t"},
        {"type": "item.completed", "item": {"id": "i1", "type": "command_execution", "command": "ls"}},
        {"type": "item.completed", "item": {"id": "i1", "type": "command_execution", "command": "ls"}},
        {"type": "item.completed", "item": {"id": "i2", "type": "file_change", "changes": [{"path": "a.py"}, {"path": "b.py"}]}},
        {"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 50}},
    ]
    parsed = parse_codex_events([json.dumps(e) for e in events] + ["garbage"])
    assert (parsed["input"], parsed["cached"], parsed["output"], parsed["turns"]) == (1000, 800, 50, 1)
    assert [(c.name, c.input) for c in parsed["tool_calls"]] == [
        ("Bash", {"command": "ls"}), ("Edit", {"file_path": "a.py"}), ("Edit", {"file_path": "b.py"})]
    assert parsed["bad_lines"] == 1


def test_codex_parser_on_real_streams():
    """Streams captured from codex-cli 0.172.0 (gpt-6-luna), local paths scrubbed."""
    fixtures = Path(__file__).parent / "fixtures"
    ok = parse_codex_events((fixtures / "codex_stream_ok.jsonl").read_text().splitlines())
    assert ok["bad_lines"] == 0 and not ok["errors"]
    assert [call.name for call in ok["tool_calls"]] == ["Bash", "Bash", "Edit", "Bash"]
    assert ok["items"] == 6 and ok["ok_edits"] == 1 and ok["failed_edits"] == 0
    assert ok["input"] > ok["cached"] > 0 and ok["output"] > 0

    blocked = parse_codex_events((fixtures / "codex_stream_sandbox_blocked.jsonl").read_text().splitlines())
    assert blocked["failed_edits"] == 1 and blocked["ok_edits"] == 0


def test_codex_refreshed_login_is_copied_back(tmp_path):
    from cdbench.agents.codex import sync_refreshed_auth

    real, run = tmp_path / "real.json", tmp_path / "run.json"
    real.write_bytes(b"old")
    run.write_bytes(b"old")
    assert sync_refreshed_auth(run, real, b"old") is False          # nothing refreshed
    run.write_bytes(b"new")
    assert sync_refreshed_auth(run, real, b"old") is True and real.read_bytes() == b"new"
    assert oct(real.stat().st_mode & 0o777) == "0o600"
    real.write_bytes(b"someone-else")                              # the real file moved on: leave it alone
    run.write_bytes(b"newer")
    assert sync_refreshed_auth(run, real, b"new") is False and real.read_bytes() == b"someone-else"
