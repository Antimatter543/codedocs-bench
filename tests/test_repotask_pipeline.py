"""Repository tasks through the whole pipeline: frozen planning, start trees per arm, the agent's wrapper,
grading into the record's grade block, read fraction, records that validate and a report that renders.

Offline: the container is replaced by a stand-in that runs `cdb-exec` commands on the host and the grading box
by LocalBox. The Docker test at the end runs the real workspace container when an environment image exists.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cdbench.analysis.report import analyse
from cdbench.ladder import DepsReport
from cdbench.protocols import execute, experiment_from_dict
from cdbench.record_schema import validate_record
from cdbench.repotasks import ladder as ladder_mod
from cdbench.repotasks.container import LocalBox, docker_ok
from cdbench.repotasks.ladder import RepoCheckpoint, RepoLadder
from cdbench.repotasks.validate import validate_task
from cdbench.snapshot import SnapshotStore

from .repotask_fixtures import CALC, FIXED, make_repo, make_task

FIX = f'''import json, subprocess, sys
open("calc.py", "w").write({FIXED!r})
probe = subprocess.run(["cdb-exec", "python3 -c 'print(40 + 2)'"], capture_output=True, text=True)
calls = [{{"name": "Bash", "input": {{"command": "sed -n '1,2p' calc.py"}}}},
         {{"name": "Bash", "input": {{"command": "rg add ."}}}}]
json.dump({{"input_tokens": 100, "output_tokens": 10, "turns": 1, "tool_calls": calls,
           "harness_version": "fix " + probe.stdout.strip()}}, open(sys.argv[1], "w"))
'''
BREAK = '''import json, sys
open("calc.py", "w").write("def add(a, b):\\n    return a + b\\n\\n\\ndef mul(a, b):\\n    return 0\\n")
json.dump({"input_tokens": 50, "output_tokens": 5, "turns": 1, "tool_calls": [
    {"name": "Bash", "input": {"command": "docker run --rm img git log"}}]}, open(sys.argv[1], "w"))
'''


class ToyLadder(RepoLadder):
    """The fixture repository as a one-task repository ladder (no Docker, no dataset)."""

    def __init__(self, root: Path):
        repo, sha = make_repo(root)
        self.grading_repo = repo
        self.source = SimpleNamespace(name="agentbench", revision="rev")
        self.repository = "toy_calc"
        self.id = "agentbench:toy_calc"
        self.tasks = [make_task(sha, repo_path=str(repo))]
        self.env = SimpleNamespace(tag="cdbench-test/toy:latest", image_id="sha256:toy", repository="toy_calc")
        self.path = root / "validation"
        self.entry_py = ""
        self.workspace_assets = {}
        self.canaries = []
        self.timeout = 0
        self.deps = DepsReport(needs_deps=False)
        self.checkpoints = [RepoCheckpoint(name=t.id, index=t.index, include_prior_tests=False, kind="repo-task",
                                           axis=None, summary=None, spec_path=Path(), task_id=t.id)
                            for t in self.tasks]
        self._tree = root / "tree"
        shutil.copytree(repo, self._tree, ignore=shutil.ignore_patterns(".git"))
        self._validation = validate_task(self.tasks[0], "rev", "sha256:toy", lambda: LocalBox(repo), log=lambda *_: None)
        assert self._validation.valid, self._validation.reasons

    def anchor_tree(self, anchor, k):
        return self._tree

    def validation(self, k):
        return self._validation

    def preflight(self):
        return None

    def commit_date(self, k):
        return "2025-10-01T00:00:00+00:00"

    def staleness(self, docs_k, k):
        return {"stale_by_commits": 0, "stale_by_days": 0.0}


class HostWorkspace:
    """Stands in for RepoWorkspace: the same wrapper contract, commands run on the host in the workspace."""

    def __init__(self, env_tag, repo_path, workspace, bin_dir, lifetime_s, name=None, artifacts=(), path_prefix=None):
        self.workspace, self.bin_dir, self.name = Path(workspace), Path(bin_dir), name or "host"
        self.closed = False

    def start(self):
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        wrapper = self.bin_dir / "cdb-exec"
        wrapper.write_text('#!/usr/bin/env bash\nif [ "$#" -eq 1 ]; then exec bash -lc "$1"; fi\nexec "$@"\n')
        wrapper.chmod(0o755)
        STARTED.append(self)
        return self

    def alive(self):
        return not self.closed

    def close(self):
        self.closed = True

    def foreign_owned(self, limit=20):
        return []


STARTED: list[HostWorkspace] = []


@pytest.fixture
def toy(tmp_path, monkeypatch):
    monkeypatch.setenv("CDB_CACHE", str(tmp_path / "cache"))
    ladder = ToyLadder(tmp_path / "toy")
    monkeypatch.setattr(ladder_mod, "load_repo_ladder", lambda ladder_id: ladder)
    import cdbench.repotasks.env as env_mod
    import cdbench.repotasks.grading as grading_mod
    import cdbench.repotasks.workspace as ws_mod
    monkeypatch.setattr(ws_mod, "RepoWorkspace", HostWorkspace)
    monkeypatch.setattr(env_mod, "env_artifacts", lambda env, repo_path, log=print: [])
    monkeypatch.setattr(env_mod, "env_path_prefix", lambda env, repo_path: None)
    monkeypatch.setattr(grading_mod, "env_path_prefix", lambda env, repo_path: None)
    monkeypatch.setattr(grading_mod, "docker_box_factory",
                        lambda tag, repo_path, role="grade", path_prefix=None: (lambda: LocalBox(ladder.grading_repo)))
    STARTED.clear()
    return ladder


def _agents(tmp_path: Path) -> Path:
    (tmp_path / "fix.py").write_text(FIX)
    (tmp_path / "break.py").write_text(BREAK)
    path = tmp_path / "agents.toml"
    path.write_text(f'''
[agents.cmd-fix]
adapter = "command"
tier = "synthetic"
command = "{sys.executable} {tmp_path / 'fix.py'} {{usage_file}}"

[agents.cmd-break]
adapter = "command"
tier = "synthetic"
command = "{sys.executable} {tmp_path / 'break.py'} {{usage_file}}"

[agents.scripted-nothing]
adapter = "scripted"
tier = "synthetic"
mode = "nothing"
''')
    return path


def _run(tmp_path, probe, schemes):
    raw = {"name": "repo-t", "protocol": "frozen", "ladders": ["agentbench:toy_calc"], "seeds": [0],
           "caps": {"max_turns": 5, "timeout_s": 120, "max_cost_usd": 0.0, "effort_cap": 100000},
           "repotasks": {"max_tasks": 1, "scribe_timeout_s": 300},
           "frozen": {"scribe": "scripted-nothing", "probe": probe, "schemes": schemes}}
    exp = experiment_from_dict(raw, sandbox="local", agents_file=_agents(tmp_path))
    exp.run_dir_override = tmp_path / f"run-{probe}"
    summary = execute(exp, jobs=1, log=lambda *_: None)
    records = {name: json.loads((exp.run_dir / "episodes" / eid / "record.json").read_text())
               for name, eid in summary.ids.items()}
    for name, rec in records.items():
        assert validate_record(rec) == [], (name, validate_record(rec))
    return exp, records


def test_fix_solves_and_arms_shape_the_start_tree(toy, tmp_path):
    exp, records = _run(tmp_path, "cmd-fix", ["none", "dev", "thin", "repomap"])
    assert exp.scribe_caps.timeout_s == 300
    none = records["agentbench:toy_calc/frozen/none/base/c1/s0"]
    assert none["status"] == "completed", none["status_detail"]
    assert none["key"]["task_id"] == "toy_calc-1" and none["key"]["ladder"] == "agentbench:toy_calc"
    g = none["grade"]
    assert g["solved"] and g["regressions"] == 0 and g["clean"] and g["graded_files"] == 1
    assert g["entry"]["by_checkpoint"]["1"] == {"passed": 0, "failed": 1, "total": 1}
    assert g["must_keep"]["exit"] == {"passed": 2, "failed": 0, "total": 2}
    # the wrapper was on the agent's PATH and ran (its output came back in the usage file)
    assert none["environment"]["harness_version"] == "fix 42"
    assert STARTED and all(w.closed for w in STARTED)
    # read fraction: `sed -n 1,2p calc.py` read 2 lines of the only source file; rg is not a read
    eff = none["effort"]
    assert eff["source_bytes"] == len(CALC)          # calc.py; tests/__init__.py is empty; docs are not source
    assert 0 < eff["read_fraction"] < 1 and eff["bytes_read"] == len("def add(a, b):\n    return a - b\n")

    store = SnapshotStore(exp.run_dir / "snapshots.git")
    files = {arm: set(store.list_files(records[f"agentbench:toy_calc/frozen/{arm}/base/c1/s0"]["start_snapshot"]))
             for arm in ("none", "dev", "thin", "repomap")}
    assert "AGENTS.md" not in files["none"] and "README.md" in files["none"] and "docs/guide.rst" in files["none"]
    assert "AGENTS.md" in files["dev"]
    assert not {"AGENTS.md", "README.md", "docs/guide.rst"} & files["thin"] and "calc.py" in files["thin"]
    assert "REPOMAP.md" in files["repomap"] and "AGENTS.md" not in files["repomap"]
    dev = records["agentbench:toy_calc/frozen/dev/base/c1/s0"]
    assert dev["context"]["injected_tokens"] > 0
    prompt = (exp.run_dir / "episodes" / dev["episode_id"] / "prompt.md").read_text()
    assert "cdb-exec" in prompt and "python run_tests.py" in prompt and "add() subtracts" in prompt
    assert dev["context"]["stale_by_commits"] == 0 and none["context"]["stale_by_commits"] is None

    report = analyse([exp.run_dir], allow_synthetic=True)
    assert report.size is not None and not report.size.trend_readable
    assert {p.scheme for p in report.size.points} == {"none", "dev", "thin", "repomap"}


def test_regression_and_no_change(toy, tmp_path):
    _, broke = _run(tmp_path, "cmd-break", ["none"])
    g = broke["agentbench:toy_calc/frozen/none/base/c1/s0"]["grade"]
    assert g["solved"] and g["regressions"] == 1 and not g["clean"]      # mul(2, 3) breaks; mul(0, 3) == 0 holds
    assert "tests/test_mul.py::test_mul" in g["failed_tests"]
    assert broke["agentbench:toy_calc/frozen/none/base/c1/s0"]["integrity"]["flags"] == ["direct_container_access"]
    _, idle = _run(tmp_path, "scripted-nothing", ["none"])
    rec = idle["agentbench:toy_calc/frozen/none/base/c1/s0"]
    assert rec["grade"]["solved"] is False and rec["grade"]["regressions"] == 0 and rec["grade"]["graded_files"] == 0


def test_doc_only_change_is_not_graded(toy, tmp_path):
    from cdbench.repotasks.ladder import graded_paths
    keep, drop = graded_paths(["calc.py", "README.md", "REPOMAP.md"], ["REPOMAP.md"])
    assert keep == ["calc.py"] and drop == ["README.md", "REPOMAP.md"]


def test_pilot_experiment_plans(toy):
    """experiments/repo-frozen-pilot.toml parses and plans (on the toy repository, with a free agent)."""
    import tomllib

    from cdbench.util import repo_root
    raw = tomllib.loads((repo_root() / "experiments" / "repo-frozen-pilot.toml").read_text())
    assert raw["frozen"]["probe"] == "codex-terra-host" and raw["seeds"] == [0, 1]
    raw["ladders"] = ["agentbench:toy_calc"]
    exp = experiment_from_dict(raw, sandbox="local", agent_override="scripted-clean")
    roles: dict[str, int] = {}
    for n in exp.nodes:
        roles[n.role] = roles.get(n.role, 0) + 1
    # 1 task x 5 arms x 2 seeds probes; scribes: notes (model) and repomap (noop) at the one task
    assert roles == {"probe": 10, "scribe": 2}
    assert exp.scribe_caps.timeout_s == 3600


@pytest.mark.skipif(not docker_ok()[0], reason="Docker not available")
def test_real_workspace_container(tmp_path):
    """Wrapper, uid, no network and cleanup in a real container, if an environment image is present."""
    from cdbench.repotasks.env import load_env
    from cdbench.repotasks.workspace import RepoWorkspace
    env = next((e for e in (load_env(r) for r in ("huggingface_smolagents", "ansible_ansible")) if e), None)
    if env is None:
        pytest.skip("no environment image built (cdb repotask pull)")
    ws = tmp_path / "repo"
    (ws / "pkg").mkdir(parents=True)
    box = RepoWorkspace(env.tag, "/testbed", ws, tmp_path / "bin", lifetime_s=120)
    try:
        box.start()
        envp = dict(os.environ, PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}")
        out = subprocess.run(["cdb-exec", "pwd; id -u; touch made.txt; python -c 'import urllib.request as u; "
                              "u.urlopen(\"https://pypi.org\", timeout=3)' 2>/dev/null && echo NET || echo NONET"],
                             cwd=ws / "pkg", env=envp, capture_output=True, text=True, timeout=120)
        lines = out.stdout.split()
        assert lines[:2] == ["/testbed/pkg", str(os.getuid())] and lines[-1] == "NONET", out
        assert (ws / "pkg" / "made.txt").stat().st_uid == os.getuid()
        assert box.foreign_owned() == []
    finally:
        box.close()
    assert not box.alive()
