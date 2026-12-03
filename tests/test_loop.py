"""The loop adapter against a scripted fake OpenAI-compatible server. No model is ever called.

Docker cases skip cleanly without Docker or the grader image.
"""

import json
import os
import subprocess
import threading
import time

import pytest

from cdbench.agents import agent_from_dict
from cdbench.agents.base import ABORT, AgentConfig, Aborted, Caps
from cdbench.agents.loop import LoopAdapter, LoopSettings, clip, shell_read_paths
from cdbench.episode import EpisodeSpec, ParentRef, RunContext, run_episode
from cdbench.grade import DEFAULT_IMAGE, docker_available, image_present
from cdbench.integrity import writes_outside
from cdbench.metrics import adoption, file_reads
from cdbench.record_schema import validate_record
from cdbench.schemes import resolve_scheme
from cdbench.util import HarnessError

from .fake_llm import FakeLLM, Reply, api_error, text, tool

DOCKER_OK, DOCKER_WHY = docker_available()
needs_docker = pytest.mark.skipif(not (DOCKER_OK and image_present()),
                                  reason=f"Docker or {DEFAULT_IMAGE} unavailable: {DOCKER_WHY}")
EXEC_MODES = ["local", pytest.param("docker", marks=needs_docker)]
PRICES = {"fake-model": {"input": 1.0, "cached_input": 0.1, "output": 2.0}}


@pytest.fixture
def llm():
    servers = []

    def make(script, default=None, usage=None):
        server = FakeLLM(script, default=default, usage=usage)
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.close()


def config(url, model="fake-model", **opts):
    options = {"base_url": url, "exec": "local", "retry_base_s": 0.01, "retry_max_s": 0.05}
    options.update(opts)
    return AgentConfig(id="loop-test", adapter="loop", model=model, tier="open", options=options)


def run(tmp_path, server, caps=None, prices=None, seed=0, ws=None, **opts):
    ws = ws or tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    logs = tmp_path / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    adapter = LoopAdapter(config(server.url, **opts), prices)
    res = adapter.run(ws, "Do the task.", caps or Caps(max_turns=50, timeout_s=60), logs, seed)
    return res, ws, transcript(logs)


def transcript(logs):
    return [json.loads(line) for line in (logs / "transcript.jsonl").read_text().splitlines()]


def container_gone(name):
    out = subprocess.run(["docker", "container", "inspect", name], capture_output=True)
    return out.returncode != 0


# ---------------------------------------------------------------------- a full episode, graded


def _tree(mini, k, dest):
    mini.export_tree(mini.anchor_tree("clean", k), dest)
    return {p.relative_to(dest).as_posix(): p.read_text() for p in dest.rglob("*") if p.is_file()}


@pytest.mark.parametrize("mode", EXEC_MODES)
def test_full_episode_solves_a_checkpoint(tmp_path, mini, llm, mode):
    """The scripted model turns the clean anchor of checkpoint 1 into checkpoint 2 with every tool; the normal
    pipeline grades it and writes a schema-valid record."""
    before, after = _tree(mini, 1, tmp_path / "c1"), _tree(mini, 2, tmp_path / "c2")
    root = "/work" if mode == "docker" else "."
    script = [tool("bash", command=f"ls -R {root} && cat tally.py"), tool("read_file", path="tallylib/cli.py")]
    for rel, content in sorted(after.items()):
        if rel not in before:
            script.append(tool("write_file", path=rel, content=content))
        elif before[rel] != content:
            script.append(tool("replace_in_file", path=rel, old=before[rel], new=content))
    sample = f"/tmp/cdb-loop-sample-{mode}-{os.getpid()}.txt"
    script += [tool("bash", command=f"printf 'a b\\n' > {sample} && cd {root} && python3 tally.py count {sample} "
                                    f"--json; echo exit=$?"),
               tool("done", summary="added checkpoint 2")]
    server = llm(script, usage={"prompt_tokens": 1000, "completion_tokens": 20,
                                "prompt_tokens_details": {"cached_tokens": 600}})
    rc = RunContext(run_dir=tmp_path / "run", caps=Caps(max_turns=30, timeout_s=120, max_cost_usd=1.0),
                    sandbox="local")
    try:
        agent = config(server.url, exec=mode)
        spec = EpisodeSpec(mini, 2, "probe", "calibrate",
                           ParentRef("anchor", anchor="clean", snapshot=rc.anchor_snapshot(mini, "clean", 1)),
                           agent, resolve_scheme("none"), seed=7)
        record, ran = run_episode(spec, rc)
    finally:
        rc.close()
    assert ran and validate_record(record) == [], validate_record(record)
    assert record["status"] == "completed" and record["status_detail"].startswith("done: added checkpoint 2")
    assert record["grade"]["solved"] and record["grade"]["clean"], record["grade"]["failed_tests"]
    assert record["integrity"]["flags"] == [], record["integrity"]
    assert record["synthetic"] is False
    effort = record["effort"]
    n = len(script)
    assert effort["turns"] == n and effort["tool_calls"] == n
    assert (effort["input_tokens"], effort["cache_read_tokens"], effort["output_tokens"]) == (400 * n, 600 * n, 20 * n)
    assert effort["cost_source"] == "none"
    names = effort["tool_calls_by_name"]
    assert names["Bash"] == 2 and names["Read"] == 1 and names["done"] == 1 and names.get("Edit", 0) >= 1
    assert effort["files_read"] == 2          # tallylib/cli.py (read_file) and tally.py (cat)
    assert f"exec={mode}" in record["environment"]["harness_version"]
    assert record["environment"]["ambient_fingerprint"]
    assert all(r["seed"] == 7 and r["temperature"] == 0 for r in server.requests)
    assert {t["function"]["name"] for t in server.requests[0]["tools"]} == \
        {"bash", "read_file", "write_file", "replace_in_file", "done"}
    episode = rc.episode_dir(record["episode_id"])
    events = [json.loads(line) for line in (episode / "transcript.jsonl").read_text().splitlines()]
    kinds = {e["type"] for e in events}
    assert {"start", "request", "response", "tool_use", "observation", "result"} <= kinds
    assert "exit=0" in next(e["content"] for e in events if e["type"] == "observation" and "exit=" in e["content"])
    if mode == "docker":
        assert container_gone(events[0]["container"])


# ---------------------------------------------------------------------- accounting


def test_token_accounting_with_cached_tokens(tmp_path, llm):
    script = [
        Reply(200, {"model": "fake-model-2025", "choices": [{"message": tool("bash", command="true")}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 50,
                              "prompt_tokens_details": {"cached_tokens": 800}}}),
        Reply(200, {"choices": [{"message": tool("done", summary="ok")}],
                    "usage": {"prompt_tokens": 1500, "completion_tokens": 70,
                              "prompt_tokens_details": {"cached_tokens": 1200}}}),
    ]
    res, _, _ = run(tmp_path, llm(script), prices=PRICES)
    assert res.status == "completed" and res.turns == 2
    assert (res.input_tokens, res.cache_read_tokens, res.output_tokens, res.cache_write_tokens) == (500, 2000, 120, 0)
    assert res.cost_source == "computed"
    assert res.cost_usd == pytest.approx((500 * 1.0 + 2000 * 0.1 + 120 * 2.0) / 1e6)
    assert res.model_reported == "fake-model-2025"

    # No price entry: no cost. No usage at all, or no details: zeros, not a crash.
    script = [Reply(200, {"choices": [{"message": tool("bash", command="true")}]}),
              Reply(200, {"choices": [{"message": tool("done")}], "usage": {"prompt_tokens": 10}})]
    res, _, _ = run(tmp_path / "b", llm(script), prices={})
    assert (res.input_tokens, res.cache_read_tokens, res.output_tokens) == (10, 0, 0)
    assert res.cost_usd is None and res.cost_source == "none"


def test_cost_cap_stops_a_priced_model(tmp_path, llm):
    server = llm([], default=tool("bash", command="true"),
                 usage={"prompt_tokens": 1_000_000, "completion_tokens": 0})
    res, _, _ = run(tmp_path, server, caps=Caps(max_turns=50, timeout_s=60, max_cost_usd=2.5), prices=PRICES)
    assert res.status == "budget" and "cost cap" in res.status_detail
    assert res.turns == 3 and res.cost_usd == pytest.approx(3.0)


# ---------------------------------------------------------------------- weak-model robustness


def test_malformed_tool_arguments_are_observations(tmp_path, llm):
    script = [
        tool("bash", _raw="{not json"),
        tool("bash"),                                   # missing 'command'
        tool("write_file", path=5, content="x"),       # wrong type
        tool("frobnicate", x=1),                       # unknown tool
        tool("bash", _raw=json.dumps(json.dumps({"command": "echo double-encoded"}))),
        {"role": "assistant", "content": None, "tool_calls": [{"type": "function", "function": {"name": "done"}}]},
    ]
    server = llm(script)
    res, ws, events = run(tmp_path, server)
    assert res.status == "completed"
    assert [c.name for c in res.tool_calls] == ["invalid:bash", "invalid:bash", "invalid:write_file",
                                                 "unknown:frobnicate", "Bash", "done"]
    seen = [server.tool_results(i)[-1] for i in range(1, 6)]
    assert "not valid JSON" in seen[0] and "missing argument 'command'" in seen[1]
    assert "must be a string" in seen[2] and "unknown tool" in seen[3] and "double-encoded" in seen[4]
    # The id-less tool call got a synthesised id that the follow-up conversation used consistently.
    assert not list(ws.iterdir())


def test_path_escapes_are_refused(tmp_path, llm):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOP-SECRET-VALUE")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "link").symlink_to(outside)
    (ws / "ok.py").write_text("x = 1\n")
    script = [
        tool("read_file", path="../outside/secret.txt"),
        tool("read_file", path="link/secret.txt"),
        tool("write_file", path="/etc/cdb-loop-test", content="x"),
        tool("write_file", path="link/new.py", content="x"),
        tool("write_file", path="link/sub/new.py", content="x"),
        tool("replace_in_file", path="../../x.py", old="a", new="b"),
        tool("read_file", path=str(ws / "ok.py")),     # an absolute path inside the workspace is fine (local)
        tool("done"),
    ]
    res, _, events = run(tmp_path, llm(script), ws=ws)
    assert res.status == "completed"
    assert [c.name for c in res.tool_calls] == ["refused:read_file", "refused:read_file", "refused:write_file",
                                                 "refused:write_file", "refused:write_file",
                                                 "refused:replace_in_file", "Read", "done"]
    assert sorted(p.name for p in outside.iterdir()) == ["secret.txt"]
    assert not os.path.exists("/etc/cdb-loop-test")
    body = (tmp_path / "logs" / "transcript.jsonl").read_text()
    assert "TOP-SECRET-VALUE" not in body and "outside the repository" in body
    assert writes_outside(res.tool_calls, ws) == []       # nothing was touched: no integrity flag


def test_a_model_that_never_stops_hits_the_step_limit(tmp_path, llm):
    res, _, _ = run(tmp_path, llm([], default=tool("bash", command="true")), max_steps=4)
    assert res.status == "budget" and res.turns == 4 and "max_steps" in res.status_detail
    res, _, _ = run(tmp_path / "b", llm([], default=tool("bash", command="true")),
                    caps=Caps(max_turns=3, timeout_s=60), max_steps=100)
    assert res.status == "budget" and res.turns == 3 and "caps.max_turns" in res.status_detail


def test_replies_without_tool_calls(tmp_path, llm):
    server = llm([text("I will now think."), text("Still thinking.")])
    res, _, _ = run(tmp_path, server)
    assert res.status == "agent_error" and "never called a tool" in res.status_detail and res.turns == 2
    assert "without calling a tool" in server.requests[1]["messages"][-1]["content"]     # the nudge

    server = llm([tool("bash", command="true"), text("hmm"), tool("bash", command="true"), text("a"), text("b")])
    res, _, _ = run(tmp_path / "b", server)
    assert res.status == "completed" and "two replies in a row" in res.status_detail and res.turns == 5


# ---------------------------------------------------------------------- endpoint behaviour


def test_429_then_success_honours_retry_after(tmp_path, llm):
    server = llm([api_error(429, "rate limited", {"Retry-After": "1"}), Reply(503, {"error": "overloaded"}),
                  tool("done")])
    start = time.monotonic()
    res, _, events = run(tmp_path, server)
    assert res.status == "completed" and res.turns == 1 and len(server.requests) == 3
    assert time.monotonic() - start >= 1.0
    assert "2 retried requests" in res.status_detail
    retries = [e for e in events if e["type"] == "retry"]
    assert retries[0]["delay_s"] == 1.0 and "429" in retries[0]["reason"] and "503" in retries[1]["reason"]


def test_retries_give_up_as_a_harness_error(tmp_path, llm):
    with pytest.raises(HarnessError, match="giving up after 3 attempts"):
        run(tmp_path, llm([], default=Reply(500, {"error": {"message": "boom"}})), max_retries=2)
    with pytest.raises(HarnessError, match="authentication refused"):
        run(tmp_path / "b", llm([api_error(401, "bad key")]))
    with pytest.raises(HarnessError, match="404"):
        run(tmp_path / "c", llm([api_error(404, "model 'nope' not found")]))


def test_unreachable_endpoint_is_a_harness_error(tmp_path):
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    adapter = LoopAdapter(config(f"http://127.0.0.1:{port}/v1", max_retries=1))
    (tmp_path / "ws").mkdir()
    with pytest.raises(HarnessError, match="giving up"):
        adapter.run(tmp_path / "ws", "p", Caps(timeout_s=30), tmp_path, 0)


def test_context_length_error_ends_with_budget(tmp_path, llm):
    server = llm([tool("bash", command="true"),
                  api_error(400, "This model's maximum context length is 8192 tokens. However, your messages "
                                 "resulted in 9001 tokens.", code="context_length_exceeded")])
    res, _, events = run(tmp_path, server)
    assert res.status == "budget" and "context length exceeded" in res.status_detail and res.turns == 1
    assert events[-1]["type"] == "result" and events[-1]["status"] == "budget"


def test_gateway_error_inside_a_200_body(tmp_path, llm):
    server = llm([Reply(200, {"error": {"message": "prompt is too long for this model", "code": 400}})])
    res, _, _ = run(tmp_path, server)
    assert res.status == "budget" and "too long" in res.status_detail and len(server.requests) == 1
    # Without a client-error code it is a transient failure: retried, then a harness error.
    with pytest.raises(HarnessError, match="giving up"):
        run(tmp_path / "b", llm([], default=Reply(200, {"error": {"message": "upstream hiccup"}})), max_retries=1)


def test_parallel_calls_with_repeated_ids_and_content_parts(tmp_path, llm):
    twice = {"role": "assistant", "content": [{"type": "text", "text": "two at once"}], "tool_calls": [
        {"id": "call_0", "type": "function", "function": {"name": "bash", "arguments": '{"command": "echo one"}'}},
        {"id": "call_0", "type": "function", "function": {"name": "bash", "arguments": '{"command": "echo two"}'}}]}
    server = llm([twice, tool("done")])
    res, _, _ = run(tmp_path, server)
    assert res.status == "completed" and [c.name for c in res.tool_calls] == ["Bash", "Bash", "done"]
    history = server.requests[1]["messages"]
    assert history[2]["content"] == "two at once"
    ids = [c["id"] for c in history[2]["tool_calls"]]
    assert len(set(ids)) == 2 and [m["tool_call_id"] for m in history[3:5]] == ids
    assert [m["content"] for m in history[3:5]] == ["exit code: 0\none\n", "exit code: 0\ntwo\n"]


def test_endpoint_without_tool_support(tmp_path, llm):
    server = llm([api_error(400, "registry.ollama.ai/library/gemma:2b does not support tools")])
    res, _, _ = run(tmp_path, server)
    assert res.status == "agent_error"
    assert "does not support tool calling" in res.status_detail and "gemma:2b does not support tools" in res.status_detail


def test_api_key_from_env_is_sent_and_never_logged(tmp_path, llm, monkeypatch):
    monkeypatch.delenv("CDB_LOOP_TEST_KEY", raising=False)
    with pytest.raises(HarnessError, match="CDB_LOOP_TEST_KEY is not set"):
        run(tmp_path, llm([tool("done")]), api_key_env="CDB_LOOP_TEST_KEY")
    monkeypatch.setenv("CDB_LOOP_TEST_KEY", "sk-very-secret-123")
    server = llm([tool("bash", command="env; echo key=$CDB_LOOP_TEST_KEY"), tool("done")])
    res, _, _ = run(tmp_path / "b", server, api_key_env="CDB_LOOP_TEST_KEY")
    assert res.status == "completed"
    assert server.headers[0]["Authorization"] == "Bearer sk-very-secret-123"
    assert "sk-very-secret-123" not in (tmp_path / "b" / "logs" / "transcript.jsonl").read_text()
    assert "sk-very-secret-123" not in server.tool_results(1)[0]       # local bash gets a minimal environment


def test_extra_body_effort_and_seed_pass_through(tmp_path, llm):
    server = llm([tool("done")])
    adapter = LoopAdapter(AgentConfig(id="x", adapter="loop", model="m", effort="low", options={
        "base_url": server.url, "exec": "local", "temperature": 0.3, "extra_body": {"max_tokens": 77, "top_p": 0.9}}))
    (tmp_path / "ws").mkdir()
    adapter.run(tmp_path / "ws", "p", Caps(timeout_s=30), tmp_path, 42)
    body = server.requests[0]
    assert (body["seed"], body["temperature"], body["max_tokens"], body["top_p"]) == (42, 0.3, 77, 0.9)
    assert body["reasoning_effort"] == "low" and body["model"] == "m"
    assert [m["role"] for m in body["messages"]] == ["system", "user"] and body["messages"][1]["content"] == "p"


@pytest.mark.parametrize("mode", EXEC_MODES)
def test_wall_clock_timeout_during_a_slow_request(tmp_path, llm, mode):
    server = llm([tool("bash", command="true"), Reply(200, {"choices": [{"message": tool("done")}]}, delay_s=12)])
    start = time.monotonic()
    res, _, events = run(tmp_path, server, caps=Caps(timeout_s=4), exec=mode)
    assert res.status == "timeout" and time.monotonic() - start < 10
    assert events[-1]["type"] == "result" and events[-1]["status"] == "timeout"
    if mode == "docker":
        assert container_gone(events[0]["container"])


def test_abort_during_a_request(tmp_path, llm):
    server = llm([Reply(200, {"choices": [{"message": tool("done")}]}, delay_s=8)])
    timer = threading.Timer(0.5, ABORT.set)
    try:
        timer.start()
        start = time.monotonic()
        with pytest.raises(Aborted):
            run(tmp_path, server)
        assert time.monotonic() - start < 5
    finally:
        timer.cancel()
        ABORT.clear()


# ---------------------------------------------------------------------- commands


@pytest.mark.parametrize("mode", EXEC_MODES)
def test_per_command_timeout(tmp_path, llm, mode):
    server = llm([tool("bash", command="sleep 30; echo late"), tool("bash", command="echo after"), tool("done")])
    start = time.monotonic()
    res, _, _ = run(tmp_path, server, exec=mode, command_timeout_s=1)
    assert res.status == "completed" and time.monotonic() - start < 25
    timed_out, after = server.tool_results(1)[0], server.tool_results(2)[-1]
    assert timed_out.startswith("timed out after 1s") and "late" not in timed_out
    assert after == "exit code: 0\nafter\n"


def test_local_background_jobs_do_not_outlive_the_command(tmp_path, llm):
    server = llm([tool("bash", command="sleep 300 & echo $! > pid.txt; echo started"), tool("done")])
    res, ws, _ = run(tmp_path, server)
    pid = int((ws / "pid.txt").read_text())
    time.sleep(0.3)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_huge_output_is_bounded(tmp_path, llm):
    server = llm([tool("bash", command="yes 0123456789 | head -c 20000000; echo; echo THE-END"), tool("done")])
    res, _, _ = run(tmp_path, server, observation_chars=2000)
    seen = server.tool_results(1)[0]
    assert len(seen) < 2200 and seen.startswith("exit code: 0") and "THE-END" in seen and "omitted" in seen


def test_bash_reads_feed_files_read_and_adoption(tmp_path, llm):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("a\n")
    (ws / "b.py").write_text("b\n")
    (ws / "NOTES.md").write_text("notes\n")
    script = [tool("bash", command="cat a.py && head -n 1 b.py | wc -l; sed -n '1,2p' a.py; cat missing.py; "
                                   "sed -i s/a/c/ b.py"),
              tool("bash", command="cat NOTES.md"), tool("done")]
    res, _, _ = run(tmp_path, llm(script), ws=ws)
    assert [os.path.basename(p) for p in res.tool_calls[0].reads] == ["a.py", "b.py", "a.py"]
    assert file_reads(res.tool_calls, str(ws))[:2] == (3, 1)
    assert adoption(res.tool_calls, str(ws), ["NOTES.md"]) is True


def test_shell_read_paths():
    assert shell_read_paths("cat -n x.py y.py | grep foo") == ["x.py", "y.py"]
    assert shell_read_paths("head -n 20 a.py; tail -c 5 b.txt && sed -n '3,9p' c.py") == ["a.py", "b.txt", "c.py"]
    assert shell_read_paths("sed 's/a/b/' x.py; sed -i -e s/a/b/ y.py; cat > new.py <<EOF") == []
    assert shell_read_paths("sed -n -e '1p' z.py; cat *.py $F ~/x 'unterminated") == []
    assert shell_read_paths("sed -n -e '1p' z.py") == ["z.py"]


def test_clip_keeps_head_and_tail():
    clipped = clip("A" * 500 + "B" * 500, 200)
    assert clipped.startswith("A" * 100) and clipped.endswith("B" * 100) and "800 characters omitted" in clipped
    assert clip("short", 200) == "short"


# ---------------------------------------------------------------------- docker execution


@needs_docker
def test_docker_container_isolation_and_cleanup(tmp_path, llm):
    script = [
        tool("bash", command="ls /sys/class/net; id -u; id -g; pwd"),
        tool("bash", command="python3 -c \"import socket; socket.create_connection(('1.1.1.1', 53), timeout=3)\" "
                             "2>&1 | tail -1"),
        tool("bash", command="echo hi > /work/made_in_container.txt && echo hi > /tmp/scratch.txt && touch /etc/x"),
        tool("write_file", path="/work/sub/abs.py", content="print(1)\n"),
        tool("done"),
    ]
    server = llm(script)
    res, ws, events = run(tmp_path, server, exec="docker")
    assert res.status == "completed"
    net, socket_try, writes = (server.tool_results(i)[-1] for i in (1, 2, 3))
    assert net.split("\n")[1:4] == ["lo", str(os.getuid()), str(os.getgid())] and "/work" in net
    assert "Network is unreachable" in socket_try or "Errno" in socket_try
    assert "Read-only file system" in writes                          # the container root is read-only
    made = ws / "made_in_container.txt"
    assert made.read_text() == "hi\n" and made.stat().st_uid == os.getuid()
    assert (ws / "sub" / "abs.py").read_text() == "print(1)\n"
    # /work in a command is reported as the host workspace: the write inside it raises no integrity flag,
    # the attempt on /etc does (as it would for any adapter).
    assert str(ws) in res.tool_calls[2].input["command"]
    assert writes_outside(res.tool_calls, ws) == ["/etc/x"]
    start = events[0]
    assert start["exec"] == "docker" and "--network none" in start["run"] and "--read-only" in start["run"]
    assert container_gone(start["container"])


@needs_docker
def test_docker_container_is_killed_on_abort(tmp_path, llm):
    names = []

    def slow(body):
        return Reply(200, {"choices": [{"message": tool("done")}]}, delay_s=8)

    server = llm([tool("bash", command="true"), slow])
    timer = threading.Timer(3.0, ABORT.set)
    try:
        timer.start()
        with pytest.raises(Aborted):
            run(tmp_path, server, exec="docker")
    finally:
        timer.cancel()
        ABORT.clear()
    names = [e["container"] for e in transcript(tmp_path / "logs") if e["type"] == "start"]
    assert names and container_gone(names[0])


def test_missing_image_is_a_harness_error(tmp_path, llm):
    if not DOCKER_OK:
        pytest.skip(f"Docker unavailable: {DOCKER_WHY}")
    with pytest.raises(HarnessError, match="cdb grader build"):
        run(tmp_path, llm([tool("done")]), exec="docker", image="cdbench-grader:does-not-exist")


# ---------------------------------------------------------------------- configuration


def test_settings_validation():
    ok = LoopSettings.from_options({"base_url": "http://localhost:11434/v1/"})
    assert ok.base_url == "http://localhost:11434/v1" and ok.exec == "docker" and ok.temperature == 0.0
    for bad, match in [({}, "base_url"), ({"base_url": "localhost:1"}, "base_url"),
                       ({"base_url": "http://h", "exec": "ssh"}, "exec"),
                       ({"base_url": "http://h", "extra_body": {"seed": 1}}, "extra_body"),
                       ({"base_url": "http://h", "max_steps": 0}, "max_steps"),
                       ({"base_url": "http://h", "max_steps": True}, "max_steps"),
                       ({"base_url": "http://h", "api_key_env": "sk-abc def"}, "NAME"),
                       ({"base_url": "http://h", "typo_option": 1}, "unknown")]:
        with pytest.raises(ValueError, match=match):
            LoopSettings.from_options(bad)
    with pytest.raises(HarnessError, match="model is required"):
        agent_from_dict("x", {"adapter": "loop", "base_url": "http://h"})
    with pytest.raises(HarnessError, match="exec"):
        agent_from_dict("x", {"adapter": "loop", "model": "m", "base_url": "http://h", "exec": "nope"})


def test_shipped_loop_templates():
    from cdbench.agents import load_agents

    shipped = load_agents()
    expected = {"loop-ollama": ("http://localhost:11434/v1", ""),
                "loop-openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
                "loop-vllm": ("http://localhost:8000/v1", "")}
    for agent_id, (url, key) in expected.items():
        agent = shipped[agent_id]
        settings = LoopSettings.from_options(agent.options)
        assert agent.adapter == "loop" and agent.effective_tier == "open" and agent.model
        assert (settings.base_url, settings.api_key_env, settings.exec) == (url, key, "docker")
