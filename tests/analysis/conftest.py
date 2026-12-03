import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))  # for the test-only synthetic_records helper

from cdbench.analysis.load import parse_record  # noqa: E402
from cdbench.analysis import score  # noqa: E402


def as_records(raws):
    """Parse generator dicts straight into Records (no disk), as load_runs would."""
    out = []
    for r in raws:
        rec, reason = parse_record(r, "test", "mem")
        assert rec is not None, reason
        out.append(rec)
    return out


def run_calibration(raws, **settings):
    recs = as_records(raws)
    st = score.Settings(**{"n_resamples": 2000, **settings})
    pen = score.Penaliser(recs)
    return score.calibrate(recs, pen, st), recs, pen, st


@pytest.fixture
def fast():
    return score.Settings(n_resamples=2000)
