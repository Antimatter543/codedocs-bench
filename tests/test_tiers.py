"""The spending guard: frontier-tier episodes need --allow-frontier; a missing or unknown tier is frontier."""

import tomllib

import pytest

from cdbench.agents import load_agents
from cdbench.agents.base import TIERS, AgentConfig
from cdbench.cli import main as cdb
from cdbench.protocols import ExperimentError, execute, experiment_from_dict, frontier_refusal
from cdbench.util import repo_root

from .conftest import FIXTURES, MINI

TEST_AGENTS = FIXTURES / "agents.toml"
CAPS = {"max_turns": 5, "timeout_s": 60, "max_cost_usd": 0.0, "effort_cap": 1000}


def calibrate(*probes, **kw):
    raw = {"name": "t", "protocol": "calibrate", "ladders": [str(MINI)], "seeds": [0, 1], "caps": CAPS,
           "calibrate": {"probes": list(probes), "anchors": ["clean"], "stages": [2]}}
    return experiment_from_dict(raw, sandbox="local", agents_file=TEST_AGENTS, **kw)


def write_exp(tmp_path, probes):
    path = tmp_path / "e.toml"
    path.write_text(f'protocol = "calibrate"\nladders = ["mini"]\nseeds = [0, 1]\nagents_file = "{TEST_AGENTS}"\n'
                    f'[calibrate]\nprobes = {probes!r}\nanchors = ["clean"]\nstages = [2]\n'.replace("'", '"'))
    return path


def test_effective_tier_fails_closed():
    assert AgentConfig(id="a", adapter="scripted", tier="cheap").effective_tier == "cheap"
    assert AgentConfig(id="a", adapter="scripted").effective_tier == "frontier"
    assert AgentConfig(id="a", adapter="scripted", tier="chaep").effective_tier == "frontier"
    assert AgentConfig(id="a", adapter="scripted", tier="cheap").key() == AgentConfig(id="a", adapter="scripted").key()


def test_execute_refuses_frontier_and_writes_nothing(tmp_path):
    exp = calibrate("scripted-clean", "scripted-frontier")
    exp.run_dir_override = tmp_path / "run"
    with pytest.raises(ExperimentError) as info:
        execute(exp, log=lambda *_: None)
    message = str(info.value)
    assert "scripted-frontier (tier frontier) would run 2 episodes" in message and "--allow-frontier" in message
    assert "scripted-clean" not in message and "2 of 4 planned episodes" in message
    assert not (tmp_path / "run").exists()


def test_allow_frontier_runs(tmp_path):
    exp = calibrate("scripted-frontier")
    exp.run_dir_override = tmp_path / "run"
    summary = execute(exp, log=lambda *_: None, allow_frontier=True)
    assert summary.ran == 2 and dict(summary.statuses) == {"completed": 2}


@pytest.mark.parametrize("agent_id,label", [("scripted-untiered", "no tier declared"),
                                            ("scripted-typo-tier", "unknown tier 'chaep'")])
def test_missing_or_unknown_tier_is_refused(agent_id, label):
    refusal = frontier_refusal(calibrate(agent_id))
    assert refusal and agent_id in refusal and label in refusal


def test_agent_override_to_a_cheaper_agent_lifts_the_refusal(tmp_path):
    assert frontier_refusal(calibrate("scripted-frontier")) is not None
    assert frontier_refusal(calibrate("scripted-frontier", agent_override="scripted-clean")) is None
    assert frontier_refusal(calibrate("scripted-clean", agent_override="scripted-frontier")) is not None


def test_cli_refusal_flag_override_and_dry_run(tmp_path, capsys):
    exp = write_exp(tmp_path, ["scripted-frontier", "scripted-clean"])
    run_dir = tmp_path / "run"
    assert cdb(["run", str(exp), "--sandbox", "local", "--run-dir", str(run_dir)]) == 2
    err = capsys.readouterr().err
    assert "refusing to run" in err and "scripted-frontier (tier frontier) would run 2 episodes" in err
    assert not run_dir.exists()

    # --dry-run never needs the flag, and shows each agent's tier and episode count.
    assert cdb(["run", str(exp), "--dry-run"]) == 0
    out = capsys.readouterr().out
    rows = {line.split()[0]: line.split()[1:] for line in out.splitlines() if line.startswith("scripted-")}
    assert rows["scripted-frontier"] == ["frontier", "2"] and rows["scripted-clean"] == ["synthetic", "2"]
    assert "needs --allow-frontier" in out

    assert cdb(["run", str(exp), "--sandbox", "local", "--run-dir", str(run_dir), "--allow-frontier"]) == 0
    capsys.readouterr()
    assert cdb(["run", str(exp), "--sandbox", "local", "--run-dir", str(tmp_path / "run2"),
                "--agent-override", "scripted-clean"]) == 0
    capsys.readouterr()

    untiered = write_exp(tmp_path, ["scripted-untiered"])
    assert cdb(["run", str(untiered), "--sandbox", "local", "--run-dir", str(tmp_path / "run3")]) == 2
    assert "no tier declared" in capsys.readouterr().err


def test_cli_agents_shows_tiers(capsys):
    assert cdb(["agents"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[1].split()[:3] == ["id", "tier", "adapter"]
    tier_of = {line.split()[0]: line.split()[1] for line in lines[2:] if line.strip() and not line.startswith("`")}
    assert tier_of["cc-opus"] == "frontier" and tier_of["cc-haiku"] == "cheap" and tier_of["loop-ollama"] == "open"


def test_shipped_agents_have_the_specified_tiers():
    shipped = load_agents()
    for agent in shipped.values():
        assert agent.tier in TIERS, f"{agent.id} has no valid tier"
    expected = {"cc-haiku": "cheap", "cc-sonnet": "standard", "cc-sonnet-maintained": "standard",
                "cc-opus": "frontier", "cc-fable": "frontier", "codex-default": "standard", "codex-luna": "cheap", "codex-luna-host": "cheap",
                "codex-terra": "cheap", "codex-terra-host": "cheap",
                "loop-ollama": "open", "loop-openrouter": "open", "loop-vllm": "open"}
    for agent_id, tier in expected.items():
        assert shipped[agent_id].tier == tier
    for agent in shipped.values():
        if agent.adapter == "scripted":
            assert agent.tier == "synthetic"


EXPERIMENTS = sorted(p.stem for p in (repo_root() / "experiments").glob("*.toml"))


@pytest.mark.parametrize("name", EXPERIMENTS)
def test_shipped_experiments_use_cheap_probes_and_say_what_they_spend(name):
    path = repo_root() / "experiments" / f"{name}.toml"
    text = path.read_text()
    assert text.startswith("# Spends on:"), f"{name}: first line must say which agents it spends on"
    raw = tomllib.loads(text)
    raw["ladders"] = [str(MINI)]
    exp = experiment_from_dict(raw, sandbox="local")
    table = raw[raw["protocol"]]
    tiers = {agent_id: agent.tier for agent_id, agent in exp.agents.items()}
    cheap = lambda a: tiers.get(a) in ("cheap", "open") or (name == "smoke-mini" and tiers.get(a) == "synthetic")
    for key in ("probe", "scribe"):
        if key in table:
            assert cheap(table[key]), f"{name}: {key} = {table[key]}"
    for probe in table.get("probes", []):
        assert cheap(probe), f"{name}: probe {probe}"
    # Only probe.toml (frontier authors) needs the flag, and its header says so.
    needs_flag = frontier_refusal(exp) is not None
    assert needs_flag == (name == "probe")
    assert ("--allow-frontier" in text.split("\n\n")[0]) or not needs_flag
