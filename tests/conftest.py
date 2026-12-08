import os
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


_PASSWD_STUB = '''\
import os, pwd

_home = os.environ.get("SESSION_HANDOFF_TEST_PASSWD_HOME")
if _home:
    def _getpwuid(uid, _home=_home):
        return pwd.struct_passwd(("account", "x", uid, os.getgid(), "", _home, "/bin/sh"))

    pwd.getpwuid = _getpwuid
'''


@pytest.fixture
def account_home_env(tmp_path_factory):
    """Environment for a CLI subprocess that runs as if ``home`` were the account's passwd home.

    A test cannot change the real passwd entry, so a test-only ``sitecustomize`` on
    PYTHONPATH fakes ``pwd.getpwuid().pw_dir``; it also reaches Pythons started through npm.
    Production code reads no such override.
    """
    stub = tmp_path_factory.mktemp("passwd-stub")
    (stub / "sitecustomize.py").write_text(_PASSWD_STUB, encoding="utf-8")

    def build(env: dict, home) -> dict:
        python_path = os.pathsep.join(filter(None, [str(stub), env.get("PYTHONPATH")]))
        return {**env, "HOME": str(home), "SESSION_HANDOFF_HOME": str(home),
                "SESSION_HANDOFF_TEST_PASSWD_HOME": str(home), "PYTHONPATH": python_path}

    return build
