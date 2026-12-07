import sys
from pathlib import Path


ROOT = Path(__file__).parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import pytest


@pytest.fixture(autouse=True)
def _ambient_codex_home(monkeypatch, tmp_path_factory):
    """Tests must not read the developer's real CODEX_HOME, SESSION_HANDOFF_HOME or ~/.codex."""
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("SESSION_HANDOFF_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path_factory.getbasetemp()))
