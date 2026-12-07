import sys
from pathlib import Path


ROOT = Path(__file__).parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import pytest


@pytest.fixture(autouse=True)
def _ambient_codex_home(monkeypatch, tmp_path_factory):
    """Tests must not read the developer's real CODEX_HOME, SESSION_HANDOFF_HOME, HOME or XDG dirs."""
    base = tmp_path_factory.getbasetemp()
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("SESSION_HANDOFF_HOME", raising=False)
    monkeypatch.setenv("HOME", str(base))
    monkeypatch.setenv("XDG_DATA_HOME", str(base / "xdg-data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(base / "xdg-state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(base / "xdg-config"))
