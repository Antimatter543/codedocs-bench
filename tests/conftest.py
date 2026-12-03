"""Shared fixtures. The suite makes no model calls: agents are scripted, fake executables or shell commands.

Grading uses the local sandbox except in test_docker.py, which skips cleanly without Docker.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from cdbench.agents import load_agents
from cdbench.agents.base import Caps
from cdbench.episode import RunContext
from cdbench.ladder import load_ladder

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"
MINI = FIXTURES / "ladders" / "mini"


@pytest.fixture(autouse=True)
def _ladder_path(monkeypatch):
    monkeypatch.setenv("CDB_LADDER_PATH", str(FIXTURES / "ladders"))


@pytest.fixture
def mini():
    return load_ladder(MINI)


@pytest.fixture
def mini_copy(tmp_path):
    """A writable copy of the mini ladder, for tests that tamper with it."""
    dest = tmp_path / "ladders" / "mini"
    shutil.copytree(MINI, dest)
    return dest


@pytest.fixture
def agents():
    return load_agents(ROOT / "configs" / "agents.toml")


@pytest.fixture
def rc(tmp_path):
    ctx = RunContext(run_dir=tmp_path / "run", caps=Caps(max_turns=5, timeout_s=60, max_cost_usd=0.0, effort_cap=1000),
                     sandbox="local")
    yield ctx
    ctx.close()
