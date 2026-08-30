"""Shared test fixtures. Every test runs against a throwaway root."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

FIXTURES = REPO / "tests" / "fixtures"


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    """Point the app at a temporary root so nothing touches a real install."""
    root = tmp_path / "vlaunch"
    (root / "media").mkdir(parents=True)
    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setenv("VLAUNCH_DEV", "1")
    monkeypatch.setenv("VLAUNCH_ROOT", str(root))
    monkeypatch.setenv("VLAUNCH_RUN_DIR", str(run))
    monkeypatch.delenv("VLAUNCH_AUDIO_FIXTURE", raising=False)
    return root


@pytest.fixture
def use_fixture(monkeypatch):
    def _use(name: str) -> Path:
        path = FIXTURES / name
        assert path.is_dir(), f"missing fixture {name}"
        monkeypatch.setenv("VLAUNCH_AUDIO_FIXTURE", str(path))
        return path

    return _use
