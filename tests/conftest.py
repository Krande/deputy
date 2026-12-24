import pathlib
import sys

# Make the package importable without an install, so a bare `pytest` from the
# repo root works before `pip install -e .`.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

import pytest


@pytest.fixture(autouse=True)
def _no_job_summary(monkeypatch):
    # When the suite itself runs in Actions, a flow under test must not write to
    # that job's summary.
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
