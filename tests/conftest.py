import sys
from pathlib import Path


ROOT = Path(__file__).parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import pytest


@pytest.fixture(autouse=True)
def _ambient_codex_home(monkeypatch):
    """Fake homes in tests must not be redirected by the developer's CODEX_HOME."""
    monkeypatch.delenv("CODEX_HOME", raising=False)
