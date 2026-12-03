"""Report and CLI rendering on SYNTHETIC records."""
import argparse
import builtins
import json

import pytest

from cdbench.analysis import cli, report, score
from synthetic_records import SyntheticWorld, write_records


def strict_json(path):
    def bad(c):
        raise ValueError(f"non-standard JSON constant {c}")
    return json.loads(path.read_text(), parse_constant=bad)


def build(tmp_path, raws, name="exp", **kw):
    exp = write_records(tmp_path / "runs", name, raws)
    st = score.Settings(n_resamples=300)
    a = report.analyse([exp], settings=st, allow_synthetic=True, **kw)
    return a, report.write_report(a, tmp_path / "out", charts=False)


def full_world():
    w = SyntheticWorld(seed=41, default_ratio=2.0)
    return (w.calibrate("probe", seeds=range(20)) + w.author_runs("author", "probe", range(8), quality=0.5)
            + w.frozen("probe", "none", range(10), 1.0) + w.frozen("probe", "notes", range(10), 0.7)
            + w.frozen("probe", "stale:notes", range(10), 1.1, stale=True)
            + w.living("author", "probe", "none", range(6), 1.0, 1.0)
            + w.living("author", "probe", "notes", range(6), 1.2, 0.8))


def test_full_report_renders_every_section(tmp_path):
    a, paths = build(tmp_path, full_world())
    md = (tmp_path / "out" / "report.md").read_text()
    data = strict_json(tmp_path / "out" / "report.json")
    for heading in ("## 1. Calibration", "## 2. Extensibility", "## 3. Solo-probe gap", "## 4. Growth",
                    "## 5. Context track", "### Frozen", "### Living", "Staleness penalty"):
        assert heading in md
    assert "SYNTHETIC RECORDS INCLUDED" in md
    assert "*Measures:*" in md and "*Noise:*" in md and "*Excluded:*" in md
    assert data["admission"]["n_admitted"] == 3 and data["extensibility"]["xi_reported"] is True
    assert data["records"]["synthetic_included"] == len(a.load.records)
    (cand,) = data["extensibility"]["candidates"]
    assert set(cand["xi"]) >= {"point", "lo", "hi", "n", "conf"}
    # every ratio in the JSON carries n and an interval field
    stage = data["admission"]["stages"][0]
    assert stage["effort_ratio"]["n"] == 20 and stage["effort_ratio"]["lo"] is not None
    # infinite break-even is encoded as a string, not as non-standard JSON
    be = [c["break_even"]["point"] for c in data["context"] if c["scheme"] == "stale:notes"]
    assert be == ["inf"]


def test_report_with_zero_admitted_stages_refuses_xi(tmp_path):
    w = SyntheticWorld(seed=42, default_ratio=1.0)
    a, _ = build(tmp_path, w.calibrate("probe", seeds=range(20)) + w.author_runs("author", "probe", range(6), 0.5))
    md = (tmp_path / "out" / "report.md").read_text()
    assert a.n_admitted == 0
    assert "NO STAGE IS ADMITTED" in md and "XI refused" in md
    assert "XI (90% interval)" not in md
    data = strict_json(tmp_path / "out" / "report.json")
    assert data["extensibility"]["xi_reported"] is False
    assert all(c["xi"] is None for c in data["extensibility"]["candidates"])


def test_report_with_only_calibration(tmp_path):
    w = SyntheticWorld(seed=43)
    build(tmp_path, w.calibrate("probe", seeds=range(10)))
    md = (tmp_path / "out" / "report.md").read_text()
    assert "No probe-protocol records" in md and "No frozen or living records" in md
    assert "No author trajectories" in md


def test_report_with_only_context_records(tmp_path):
    w = SyntheticWorld(seed=44)
    build(tmp_path, w.frozen("probe", "none", range(8), 1.0) + w.frozen("probe", "notes", range(8), 0.8))
    md = (tmp_path / "out" / "report.md").read_text()
    assert "No calibrate-protocol records" in md and "### Frozen" in md


def test_report_with_empty_input(tmp_path):
    (tmp_path / "runs" / "empty" / "episodes").mkdir(parents=True)
    a = report.analyse([tmp_path / "runs" / "empty", tmp_path / "missing"], settings=score.Settings(n_resamples=10))
    report.write_report(a, tmp_path / "out")
    md = (tmp_path / "out" / "report.md").read_text()
    assert "No records were loaded" in md
    assert "does not exist" in md
    strict_json(tmp_path / "out" / "report.json")


def test_synthetic_records_refused_by_default(tmp_path):
    w = SyntheticWorld(seed=45)
    exp = write_records(tmp_path / "runs", "e", w.calibrate("probe", seeds=range(5)))
    a = report.analyse([exp], settings=score.Settings(n_resamples=10))
    assert a.load.records == [] and a.load.exclusion_counts() == {"synthetic": 30}
    md = report.render_markdown(a)
    assert "synthetic 30" in md and "SYNTHETIC RECORDS INCLUDED" not in md


def test_charts_written_or_skipped_with_notice(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib")
    exp = write_records(tmp_path / "runs", "exp", full_world())
    a = report.analyse([exp], settings=score.Settings(n_resamples=200), allow_synthetic=True)
    paths = report.write_report(a, tmp_path / "with")
    names = {p.split("/")[-1] for p in paths["charts"]}
    assert names == {"calibration.png", "extension_cost.png", "xi.png", "schemes.png", "cost_vs_size.png"}
    real_import = builtins.__import__

    def no_mpl(name, *args, **kwargs):
        if name.startswith("matplotlib"):
            raise ImportError("matplotlib hidden for this test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_mpl)
    paths = report.write_report(a, tmp_path / "without")
    assert paths["charts"] == [] and "Charts skipped" in paths["charts_notice"]
    assert "Charts skipped" in (tmp_path / "without" / "report.md").read_text()


# ------------------------------------------------------------------------------------------- CLI


def test_register_adds_commands():
    parser = argparse.ArgumentParser(prog="cdb")
    sub = parser.add_subparsers(dest="command")
    cli.register(sub)
    for cmd in ("report", "admit", "power", "compare"):
        assert cmd in sub.choices
    args = parser.parse_args(["report", "runs/x", "--out", "r", "--resamples", "50"])
    assert args.func is cli.cmd_report and args.resamples == 50


def test_cli_end_to_end(tmp_path, capsys):
    w = SyntheticWorld(seed=46, default_ratio=1.5)
    raws = (w.calibrate("probe", seeds=range(15)) + w.calibrate("probe2", seeds=range(15), agent_shift=0.3)
            + w.frozen("probe", "none", range(8), 1.0) + w.frozen("probe", "notes", range(8), 0.8))
    exp = str(write_records(tmp_path / "runs", "e", raws))
    common = ["--allow-synthetic", "--resamples", "200"]

    assert cli.main(["report", exp, "--out", str(tmp_path / "rep"), "--no-charts", *common]) == 0
    assert (tmp_path / "rep" / "report.json").exists()

    assert cli.main(["admit", exp, *common]) == 0
    out = capsys.readouterr().out
    assert "admitted" in out and "SYNTHETIC RECORDS INCLUDED" in out

    assert cli.main(["admit", exp, "--json", *common]) == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data["stages"]) == 6

    assert cli.main(["power", "--sd", "0.4", "--ratio", "1.3", "--n", "10"]) == 0
    out = capsys.readouterr().out
    assert "given" in out and "1.3x" in out

    assert cli.main(["power", exp, "--allow-synthetic", "--ratio", "1.2"]) == 0
    assert "synth/cp2 probe" in capsys.readouterr().out
    assert cli.main(["power", exp, "--allow-synthetic", "--unpaired"]) == 0
    capsys.readouterr()

    assert cli.main(["compare", exp, "--agents", "probe2", "probe", *common]) == 0
    out = capsys.readouterr().out
    assert "probe2 / probe" in out and "difference detected" in out

    assert cli.main(["compare", exp, "--schemes", "notes", "none", "--role", "probe", *common]) == 0
    assert "notes / none" in capsys.readouterr().out

    assert cli.main(["compare", exp, "--schemes", "nothing", "none", *common]) == 1

    with pytest.raises(SystemExit):
        cli.main(["compare", exp, *common])
