"""Plugin-aware Codex setup: launcher-only install, owned-copy removal, reduced payload, doctor."""

import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None
from pathlib import Path
from types import SimpleNamespace

import pytest

import server.codex_plugin as codex_plugin
import server.command_matrix as command_matrix
import server.setup as _setup_impl
from server import onboarding
from server.command_matrix import probe_command_matrix
from server.setup import (
    BUNDLE_PATH,
    STATE_PATH,
    SetupError,
    install_setup,
    render_plan,
    restore_setup,
    setup_plan,
)

PACKAGE = Path(__file__).parents[1]
BUNDLE = BUNDLE_PATH


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, PACKAGE / f"scripts/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _stub(path: Path, version: str = "codex-cli 0.173.0") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho '{version}'\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _codex_home(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    launcher = _stub(home / ".local/bin/codex")
    return home, launcher


def write_config(home: Path, text: str) -> None:
    path = home / ".codex/config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def enable_plugin(home: Path, enabled: bool = True) -> Path:
    root = home / ".codex/plugins/cache/yuzushi/session-handoff/0.7.8"
    (root / "server").mkdir(parents=True, exist_ok=True)
    (root / "server/handoff_mcp.py").write_text("", encoding="utf-8")
    config = home / ".codex/config.toml"
    existing = config.read_text(encoding="utf-8") if config.is_file() else ""
    existing = existing.split('[plugins."session-handoff@yuzushi"]')[0]
    write_config(home, existing + f'[plugins."session-handoff@yuzushi"]\nenabled = {str(enabled).lower()}\n')
    return root


def register_mcp(home: Path, server: Path) -> None:
    config = home / ".codex/config.toml"
    existing = config.read_text(encoding="utf-8") if config.is_file() else ""
    write_config(
        home,
        existing
        + f'\n[mcp_servers.session-handoff]\ncommand = "python3"\nargs = ["{server}"]\n'
        + '\n[mcp_servers.session-handoff.env]\nSESSION_HANDOFF_CLIENT = "codex"\n',
    )


def state_of(home):
    return json.loads((home / STATE_PATH).read_text(encoding="utf-8"))


class Runner:
    def __init__(self, fail_remove: bool = False):
        self.calls = []
        self.fail_remove = fail_remove

    def __call__(self, argv):
        self.calls.append(list(argv))
        if self.fail_remove and argv[1:3] == ["mcp", "remove"]:
            raise subprocess.CalledProcessError(1, argv)

    def mcp(self, client, action):
        return [c for c in self.calls if Path(c[0]).name.startswith(client) and c[1:3] == ["mcp", action]]


def _install(home, launcher, runner, package=PACKAGE):
    return install_setup(package, home, ["codex"], executable_paths={"codex": launcher}, runner=runner)


def _doctor(home, monkeypatch):
    monkeypatch.setattr(command_matrix, "probe_central_store", lambda: {
        "status": "absent", "writable": True,
        "data_root": {"status": "absent", "path": "x"},
        "state_root": {"status": "absent", "path": "x"},
        "catalog": {"status": "absent", "path": "x"},
    })

    def runner(argv, **_kwargs):
        return SimpleNamespace(returncode=0, stdout="codex-cli 0.173.0\n", stderr="")

    return probe_command_matrix(home, runner=runner)


# ------------------------------------------------------------------ plan and install


def test_setup_plan_and_render_describe_launcher_only_codex(tmp_path):
    home = tmp_path / "home"
    enable_plugin(home)
    plan = setup_plan(PACKAGE, home, ["codex", "claude"], executable_paths={"codex": Path("/c"), "claude": Path("/l")})
    assert plan["launcher_only"] == ["codex"]
    text = render_plan(plan)
    assert "Codex plugin session-handoff detected: only the launcher is installed" in text
    assert "codex skill:" not in text and "claude skill:" in text
    assert "user-scoped MCP server" in text  # claude still gets one


def test_setup_codex_with_the_plugin_installs_only_the_launcher(tmp_path):
    home, launcher = _codex_home(tmp_path)
    enable_plugin(home)
    runner = Runner()

    result = _install(home, launcher, runner)

    assert result["installed"] is True
    assert launcher.read_text().startswith("#!/bin/sh\nexec python3")
    assert runner.calls == []
    assert not (home / ".codex/skills/session-handoff/SKILL.md").exists()
    state = state_of(home)
    assert state["launcher_only"] == ["codex"] and state["mcp_orphans"] == []
    assert "codex" not in state["skill_hashes"]


def test_setup_codex_without_the_plugin_is_unchanged(tmp_path):
    home, launcher = _codex_home(tmp_path)
    runner = Runner()

    _install(home, launcher, runner)

    assert len(runner.mcp("codex", "add")) == 1
    assert (home / ".codex/skills/session-handoff/SKILL.md").is_file()
    assert state_of(home)["launcher_only"] == [] and "codex" in state_of(home)["skill_hashes"]


def test_a_disabled_plugin_or_unreadable_config_keeps_the_user_copies(tmp_path, capsys):
    home, launcher = _codex_home(tmp_path)
    enable_plugin(home, enabled=False)
    runner = Runner()
    _install(home, launcher, runner)
    assert len(runner.mcp("codex", "add")) == 1

    home2, launcher2 = _codex_home(tmp_path / "second")
    write_config(home2, '[plugins."session-handoff@yuzushi"\nbroken\n')
    runner2 = Runner()
    _install(home2, launcher2, runner2)
    assert len(runner2.mcp("codex", "add")) == 1
    assert "inactive" in capsys.readouterr().err


def test_plugin_install_removes_an_earlier_owned_mcp_and_skill(tmp_path):
    home, launcher = _codex_home(tmp_path)
    first = Runner()
    _install(home, launcher, first)
    skill = home / ".codex/skills/session-handoff/SKILL.md"
    backup = skill.with_name("SKILL.md.bak-20260918233434")
    backup.write_text("an older skill\n", encoding="utf-8")
    assert skill.is_file() and len(first.mcp("codex", "add")) == 1
    register_mcp(home, home / BUNDLE / "server/handoff_mcp.py")

    enable_plugin(home)
    second = Runner()
    _install(home, launcher, second)

    assert not skill.exists() and backup.read_text() == "an older skill\n"
    assert len(second.mcp("codex", "remove")) == 1 and second.mcp("codex", "add") == []
    assert state_of(home)["launcher_only"] == ["codex"]
    third = Runner()  # and uninstall afterwards tries no MCP removal
    restore_setup(home, runner=third)
    assert third.mcp("codex", "remove") == []
    assert launcher.read_text().startswith("#!/bin/sh\necho")


def test_the_real_state_a_checkout_mcp_entry_and_a_skill_with_a_bak(tmp_path):
    """Plugin enabled, MCP user entry pointing into a checkout, SKILL.md plus a .bak."""
    home, launcher = _codex_home(tmp_path)
    _install(home, launcher, Runner())
    checkout = tmp_path / "Documenti/session-handoff"
    (checkout / "server").mkdir(parents=True)
    (checkout / "server/handoff_mcp.py").write_text("")
    (checkout / "package.json").write_text(json.dumps({"name": "session-handoff"}))
    register_mcp(home, checkout / "server/handoff_mcp.py")
    skill = home / ".codex/skills/session-handoff/SKILL.md"
    backup = skill.with_name("SKILL.md.bak-20260918233434")
    backup.write_text("old\n")
    enable_plugin(home)
    runner = Runner()

    _install(home, launcher, runner)

    assert len(runner.mcp("codex", "remove")) == 1
    assert not skill.exists() and backup.is_file()


def test_plugin_install_leaves_user_owned_skill_and_foreign_mcp_alone(tmp_path):
    home, launcher = _codex_home(tmp_path)
    _install(home, launcher, Runner())
    skill = home / ".codex/skills/session-handoff/SKILL.md"
    skill.write_text("my own edited skill\n", encoding="utf-8")
    write_config(home, '[mcp_servers.session-handoff]\ncommand = "mine"\nargs = ["x"]\n')
    enable_plugin(home)
    runner = Runner()

    _install(home, launcher, runner)

    assert skill.read_text() == "my own edited skill\n"
    assert runner.calls == []
    assert 'command = "mine"' in (home / ".codex/config.toml").read_text()


def test_launcher_only_codex_gets_its_mcp_back_when_the_plugin_is_disabled(tmp_path):
    home, launcher = _codex_home(tmp_path)
    enable_plugin(home)
    _install(home, launcher, Runner())
    enable_plugin(home, enabled=False)
    runner = Runner()

    _install(home, launcher, runner)

    assert runner.mcp("codex", "remove") == [] and len(runner.mcp("codex", "add")) == 1
    assert (home / ".codex/skills/session-handoff/SKILL.md").is_file()
    assert state_of(home)["launcher_only"] == []


def test_setup_preflight_fails_before_runner_when_managed_launcher_and_target_are_missing(tmp_path):
    """A: missing managed launcher and target must fail in preflight with zero runner calls."""
    home, launcher = _codex_home(tmp_path)
    _install(home, launcher, Runner())
    # Simulate an upstream binary upgrade so target != backup (.session-handoff-active vs -original).
    _stub(launcher, "codex-cli 0.174.0")
    _install(home, launcher, Runner())
    state = state_of(home)
    target = Path(state["targets"]["codex"])
    backup = Path(state["backups"]["codex"])
    assert target != backup and target.is_file() and backup.is_file()

    launcher.unlink()
    target.unlink()
    runner = Runner()

    with pytest.raises(SetupError, match="managed launcher is missing"):
        _install(home, launcher, runner)

    assert runner.calls == []


def _enable_claude_plugin(home: Path, enabled: bool = True) -> Path:
    root = home / ".claude/plugins/cache/yuzushi/session-handoff/0.7.8"
    (root / "server").mkdir(parents=True, exist_ok=True)
    (root / "server/handoff_mcp.py").write_text("", encoding="utf-8")
    (home / ".claude/plugins/installed_plugins.json").write_text(
        json.dumps(
            {
                "version": 2,
                "plugins": {
                    "session-handoff@yuzushi": [
                        {"scope": "user", "installPath": str(root)}
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    (home / ".claude/settings.json").write_text(
        json.dumps({"enabledPlugins": {"session-handoff@yuzushi": enabled}}),
        encoding="utf-8",
    )
    return root


def test_setup_honors_codex_home_for_skill_and_plugin(tmp_path, monkeypatch):
    home, launcher = _codex_home(tmp_path)
    custom = tmp_path / "custom-codex"
    monkeypatch.setenv("CODEX_HOME", str(custom))
    _install(home, launcher, Runner())
    assert (custom / "skills/session-handoff/SKILL.md").is_file()
    assert not (home / ".codex/skills/session-handoff/SKILL.md").exists()


def test_legacy_codex_skill_under_dot_codex_is_cleaned_when_codex_home_is_elsewhere(
    tmp_path, monkeypatch
):
    # Installed by <= 0.7.7 (when skill went to <home>/.codex/skills regardless of CODEX_HOME).
    home, launcher = _codex_home(tmp_path)
    _install(home, launcher, Runner())
    legacy = home / ".codex/skills/session-handoff/SKILL.md"
    legacy_bak = legacy.with_name("SKILL.md.bak-20260918")
    legacy_bak.write_text("bak\n", encoding="utf-8")
    assert legacy.is_file()

    # Now CODEX_HOME points elsewhere with the plugin active: launcher-only setup removes legacy owned skill.
    custom = tmp_path / "custom-codex"
    monkeypatch.setenv("CODEX_HOME", str(custom))
    cached = custom / "plugins/cache/yuzushi/session-handoff/0.7.8/server"
    cached.mkdir(parents=True)
    (cached / "handoff_mcp.py").write_text("", encoding="utf-8")
    (custom / "config.toml").write_text('[plugins."session-handoff@yuzushi"]\n', encoding="utf-8")

    _install(home, launcher, Runner())

    assert not legacy.exists() and legacy_bak.read_text(encoding="utf-8") == "bak\n"

    # Also verify restore_setup removes a legacy owned skill (and preserves a user-edited one).
    home2, launcher2 = _codex_home(tmp_path / "second")
    monkeypatch.delenv("CODEX_HOME")
    _install(home2, launcher2, Runner())
    legacy2 = home2 / ".codex/skills/session-handoff/SKILL.md"
    assert legacy2.is_file()
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "other-codex"))
    restore_setup(home2, runner=Runner())
    assert not legacy2.exists()

    home3, launcher3 = _codex_home(tmp_path / "third")
    monkeypatch.delenv("CODEX_HOME")
    _install(home3, launcher3, Runner())
    legacy3 = home3 / ".codex/skills/session-handoff/SKILL.md"
    legacy3.write_text("user edited legacy skill\n", encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "other-codex-3"))
    restore_setup(home3, runner=Runner())
    assert legacy3.read_text(encoding="utf-8") == "user edited legacy skill\n"


def test_rollback_restores_exact_checkout_entry_and_custom_env_for_mock_runner(tmp_path, monkeypatch):
    home, launcher = _codex_home(tmp_path)
    _install(home, launcher, Runner())
    checkout = tmp_path / "Documenti/session-handoff"
    (checkout / "server").mkdir(parents=True)
    (checkout / "server/handoff_mcp.py").write_text("", encoding="utf-8")
    (checkout / "package.json").write_text(json.dumps({"name": "session-handoff"}), encoding="utf-8")
    checkout_server = checkout / "server/handoff_mcp.py"
    write_config(
        home,
        f'[plugins."session-handoff@yuzushi"]\nenabled = true\n\n'
        f'[mcp_servers.session-handoff]\ncommand = "python3"\nargs = ["{checkout_server}"]\n\n'
        f'[mcp_servers.session-handoff.env]\nSESSION_HANDOFF_CLIENT = "codex"\nMY_VAR = "keep-me"\n',
    )
    enable_plugin(home)
    # Re-write with both plugin + checkout + custom env intact
    write_config(
        home,
        f'[plugins."session-handoff@yuzushi"]\nenabled = true\n\n'
        f'[mcp_servers.session-handoff]\ncommand = "python3"\nargs = ["{checkout_server}"]\n\n'
        f'[mcp_servers.session-handoff.env]\nSESSION_HANDOFF_CLIENT = "codex"\nMY_VAR = "keep-me"\n',
    )

    monkeypatch.setattr(_setup_impl, "_write_json", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")))
    runner = Runner()

    with pytest.raises(OSError, match="disk full"):
        _install(home, launcher, runner)

    removes = runner.mcp("codex", "remove")
    adds = runner.mcp("codex", "add")
    assert len(removes) == 1 and len(adds) == 1
    rollback_cmd = adds[0]
    assert "--env" in rollback_cmd
    assert "MY_VAR=keep-me" in rollback_cmd
    assert "SESSION_HANDOFF_CLIENT=codex" in rollback_cmd
    assert str(checkout_server) in rollback_cmd
    assert str(home / BUNDLE / "server/handoff_mcp.py") not in rollback_cmd


def test_rollback_restores_exact_config_toml_when_remove_modified_disk(tmp_path, monkeypatch):
    home, launcher = _codex_home(tmp_path)
    _install(home, launcher, Runner())
    checkout = tmp_path / "Documenti/session-handoff"
    (checkout / "server").mkdir(parents=True)
    (checkout / "server/handoff_mcp.py").write_text("", encoding="utf-8")
    (checkout / "package.json").write_text(json.dumps({"name": "session-handoff"}), encoding="utf-8")
    checkout_server = checkout / "server/handoff_mcp.py"
    enable_plugin(home)
    original_toml = (
        '# user comment preserved\n'
        '[plugins."session-handoff@yuzushi"]\nenabled = true\n\n'
        f'[mcp_servers.session-handoff]\ncommand = "python3"\nargs = ["{checkout_server}"]\n'
        'tool_timeout_sec = 120\n\n'
        '[mcp_servers.session-handoff.env]\nSESSION_HANDOFF_CLIENT = "codex"\nMY_VAR = "keep-me"\n'
    )
    write_config(home, original_toml)

    calls = []

    def disk_mutating_runner(argv):
        calls.append(list(argv))
        if argv[1:3] == ["mcp", "remove"]:
            # Simulate real `codex mcp remove` stripping the table from config.toml
            write_config(home, '[plugins."session-handoff@yuzushi"]\nenabled = true\n')

    monkeypatch.setattr(_setup_impl, "_write_json", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")))

    with pytest.raises(OSError, match="disk full"):
        _install(home, launcher, disk_mutating_runner)

    assert (home / ".codex/config.toml").read_text(encoding="utf-8") == original_toml
    assert len(calls) == 1 and calls[0][1:3] == ["mcp", "remove"]


@pytest.mark.parametrize("with_plugin", [True, False])
def test_rollback_rewrites_symlinked_config_toml_target_in_place_without_replacing_link(
    tmp_path, monkeypatch, with_plugin
):
    home, launcher = _codex_home(tmp_path)
    _install(home, launcher, Runner())
    checkout = tmp_path / "Documenti/session-handoff"
    (checkout / "server").mkdir(parents=True)
    (checkout / "server/handoff_mcp.py").write_text("", encoding="utf-8")
    (checkout / "package.json").write_text(json.dumps({"name": "session-handoff"}), encoding="utf-8")
    checkout_server = checkout / "server/handoff_mcp.py"

    dotfiles = tmp_path / "dotfiles"
    dotfiles.mkdir()
    target_file = dotfiles / "codex-config.toml"
    plugin_block = '[plugins."session-handoff@yuzushi"]\nenabled = true\n\n' if with_plugin else ""
    original_toml = (
        "# dotfiles header\n"
        + plugin_block
        + f'[mcp_servers.session-handoff]\ncommand = "python3"\nargs = ["{checkout_server}"]\n'
        + 'tool_timeout_sec = 90\ncwd = "/tmp"\n\n'
        + '[mcp_servers.session-handoff.env]\nSESSION_HANDOFF_CLIENT = "codex"\nMY_VAR = "keep-me"\n'
    )
    target_file.write_text(original_toml, encoding="utf-8")
    if with_plugin:
        enable_plugin(home)
    cfg = home / ".codex/config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    if cfg.exists() or cfg.is_symlink():
        cfg.unlink()
    cfg.symlink_to(target_file)
    original_inode = target_file.stat().st_ino

    def disk_mutating_runner(argv):
        if argv[1:3] == ["mcp", "remove"]:
            # Simulate native `codex mcp remove` writing through the symlink.
            target_file.write_text("# dotfiles header\n" + plugin_block, encoding="utf-8")
        elif argv[1:3] == ["mcp", "add"]:
            target_file.write_text(
                "# dotfiles header\n[mcp_servers.session-handoff]\ncommand = \"python3\"\n",
                encoding="utf-8",
            )

    monkeypatch.setattr(_setup_impl, "_write_json", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")))

    with pytest.raises(OSError, match="disk full"):
        _install(home, launcher, disk_mutating_runner)

    assert cfg.is_symlink()
    assert os.readlink(cfg) == str(target_file)
    assert target_file.stat().st_ino == original_inode
    assert target_file.read_text(encoding="utf-8") == original_toml


def test_rollback_does_not_clobber_concurrent_writes_to_config_toml(tmp_path, monkeypatch):
    home, launcher = _codex_home(tmp_path)
    _install(home, launcher, Runner())
    checkout = tmp_path / "Documenti/session-handoff"
    (checkout / "server").mkdir(parents=True)
    (checkout / "server/handoff_mcp.py").write_text("", encoding="utf-8")
    (checkout / "package.json").write_text(json.dumps({"name": "session-handoff"}), encoding="utf-8")
    checkout_server = checkout / "server/handoff_mcp.py"
    enable_plugin(home)
    original_toml = (
        '[plugins."session-handoff@yuzushi"]\nenabled = true\n\n'
        f'[mcp_servers.session-handoff]\ncommand = "python3"\nargs = ["{checkout_server}"]\n'
    )
    write_config(home, original_toml)
    calls = []

    def runner_with_remove(argv):
        calls.append(list(argv))
        if argv[1:3] == ["mcp", "remove"]:
            write_config(home, '[plugins."session-handoff@yuzushi"]\nenabled = true\n')

    def fail_after_concurrent_edit(*_a, **_k):
        # Simulate another Codex session editing config.toml between `mcp remove` and rollback.
        write_config(home, '[plugins."session-handoff@yuzushi"]\nenabled = true\nmodel = "concurrent-edit"\n')
        raise OSError("disk full")

    monkeypatch.setattr(_setup_impl, "_write_json", fail_after_concurrent_edit)

    with pytest.raises(OSError, match="disk full"):
        _install(home, launcher, runner_with_remove)

    # Concurrent edit is preserved; rollback fell back to `mcp add` instead of overwriting the file.
    assert 'model = "concurrent-edit"' in (home / ".codex/config.toml").read_text(encoding="utf-8")
    assert any(c[1:3] == ["mcp", "add"] and str(checkout_server) in c for c in calls)


@pytest.mark.parametrize("symlinked", [False, True])
def test_claude_rollback_restores_exact_claude_json_in_place(tmp_path, monkeypatch, symlinked):
    home = tmp_path / "home"
    launcher = _stub(home / ".local/bin/claude", "claude 1")
    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": launcher}, runner=Runner())
    server = home / BUNDLE / "server/handoff_mcp.py"
    # Enable Claude plugin.
    install_path = tmp_path / "claude-plugin-cache"
    (install_path / "server").mkdir(parents=True)
    (install_path / "server/handoff_mcp.py").write_text("", encoding="utf-8")
    (home / ".claude/plugins").mkdir(parents=True, exist_ok=True)
    (home / ".claude/plugins/installed_plugins.json").write_text(
        json.dumps({"plugins": {"session-handoff@mp": [{"scope": "user", "installPath": str(install_path)}]}}),
        encoding="utf-8",
    )
    original_json = json.dumps(
        {
            "mcpServers": {
                "session-handoff": {
                    "command": "python3",
                    "args": [str(server)],
                    "env": {"SESSION_HANDOFF_CLIENT": "claude", "EXTRA": "1"},
                    "customField": True,
                }
            },
            "unrelatedKey": "keep",
        },
        indent=2,
    ) + "\n"
    claude_json = home / ".claude.json"
    if symlinked:
        target = tmp_path / "dotfiles-claude.json"
        target.write_text(original_json, encoding="utf-8")
        claude_json.symlink_to(target)
        orig_ino = target.stat().st_ino
    else:
        target = claude_json
        claude_json.write_text(original_json, encoding="utf-8")

    calls = []

    def claude_runner(argv):
        calls.append(list(argv))
        if argv[1:3] == ["mcp", "remove"]:
            target.write_text(json.dumps({"mcpServers": {}, "unrelatedKey": "keep"}) + "\n", encoding="utf-8")

    monkeypatch.setattr(_setup_impl, "_write_json", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")))

    with pytest.raises(OSError, match="disk full"):
        install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": launcher}, runner=claude_runner)

    if symlinked:
        assert claude_json.is_symlink()
        assert os.readlink(claude_json) == str(target)
        assert target.stat().st_ino == orig_ino
    assert target.read_text(encoding="utf-8") == original_json
    assert len(calls) == 1 and calls[0][1:3] == ["mcp", "remove"]


# --------------------------------------------- a failed removal never leaves a silent orphan


@pytest.mark.parametrize("client", ["codex", "claude"])
def test_failed_mcp_removal_warns_and_stays_tracked(tmp_path, capsys, client):
    home = tmp_path / "home"
    launcher = _stub(home / f".local/bin/{client}", f"{client} 1")
    first = Runner()
    install_setup(PACKAGE, home, [client], executable_paths={client: launcher}, runner=first)
    server = home / BUNDLE / "server/handoff_mcp.py"
    if client == "codex":
        register_mcp(home, server)
        enable_plugin(home)
    else:
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"session-handoff": {"command": "python3", "args": [str(server)]}}})
        )
        root = home / ".claude/plugins/cache/yuzushi/session-handoff/0.7.8"
        (root / "server").mkdir(parents=True)
        (root / "server/handoff_mcp.py").write_text("")
        (home / ".claude/plugins/installed_plugins.json").write_text(
            json.dumps({"version": 2, "plugins": {"session-handoff@yuzushi": [{"scope": "user", "installPath": str(root)}]}})
        )
    failing = Runner(fail_remove=True)

    install_setup(PACKAGE, home, [client], executable_paths={client: launcher}, runner=failing)

    err = capsys.readouterr().err
    assert "could not remove" in err and f"{client} plugin" in err and "mcp remove" in err
    state = state_of(home)
    assert state["launcher_only"] == [client] and state["mcp_orphans"] == [client]
    # the next setup retries, and the orphan flag clears once the removal works
    retry = Runner()
    install_setup(PACKAGE, home, [client], executable_paths={client: launcher}, runner=retry)
    assert len(retry.mcp(client, "remove")) == 1
    assert state_of(home)["mcp_orphans"] == []


def test_uninstall_removes_a_tracked_orphan_registration(tmp_path, capsys):
    home, launcher = _codex_home(tmp_path)
    _install(home, launcher, Runner())
    register_mcp(home, home / BUNDLE / "server/handoff_mcp.py")
    enable_plugin(home)
    _install(home, launcher, Runner(fail_remove=True))
    capsys.readouterr()
    runner = Runner()

    restore_setup(home, runner=runner)

    assert len(runner.mcp("codex", "remove")) == 1
    assert not (home / STATE_PATH).exists()


@pytest.mark.parametrize("client", ["codex", "claude"])
def test_uninstall_skips_orphan_when_foreign_or_already_absent(tmp_path, capsys, client):
    # Case (a): orphan replaced by foreign entry -> uninstall must NOT run mcp remove.
    home = tmp_path / "foreign"
    launcher = _stub(home / f".local/bin/{client}", f"{client} 1")
    install_setup(PACKAGE, home, [client], executable_paths={client: launcher}, runner=Runner())
    server = home / BUNDLE / "server/handoff_mcp.py"
    if client == "codex":
        register_mcp(home, server)
        enable_plugin(home)
    else:
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"session-handoff": {"command": "python3", "args": [str(server)]}}})
        )
        _enable_claude_plugin(home)
    install_setup(PACKAGE, home, [client], executable_paths={client: launcher}, runner=Runner(fail_remove=True))
    capsys.readouterr()

    if client == "codex":
        write_config(home, '[plugins."session-handoff@yuzushi"]\nenabled = true\n[mcp_servers.session-handoff]\ncommand = "mine"\nargs = ["x"]\n')
    else:
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"session-handoff": {"command": "mine", "args": ["x"]}}})
        )

    runner_foreign = Runner(fail_remove=True)
    restore_setup(home, runner=runner_foreign)
    assert runner_foreign.mcp(client, "remove") == []

    # Case (b): user manually removed the orphan entry before running uninstall -> must succeed,
    # even when `mcp remove` on an absent entry would exit non-zero (as Claude CLI does).
    home2 = tmp_path / "absent"
    launcher2 = _stub(home2 / f".local/bin/{client}", f"{client} 1")
    install_setup(PACKAGE, home2, [client], executable_paths={client: launcher2}, runner=Runner())
    server2 = home2 / BUNDLE / "server/handoff_mcp.py"
    if client == "codex":
        register_mcp(home2, server2)
        enable_plugin(home2)
    else:
        (home2 / ".claude.json").write_text(
            json.dumps({"mcpServers": {"session-handoff": {"command": "python3", "args": [str(server2)]}}})
        )
        _enable_claude_plugin(home2)
    install_setup(PACKAGE, home2, [client], executable_paths={client: launcher2}, runner=Runner(fail_remove=True))
    capsys.readouterr()

    if client == "codex":
        write_config(home2, '[plugins."session-handoff@yuzushi"]\nenabled = true\n')
    else:
        (home2 / ".claude.json").write_text(json.dumps({"mcpServers": {}}))

    runner_absent = Runner(fail_remove=True)
    restore_setup(home2, runner=runner_absent)
    assert runner_absent.mcp(client, "remove") == []
    assert not (home2 / STATE_PATH).exists()


# ------------------------------------------------------------------- reduced Codex payload


@pytest.fixture(scope="module")
def reduced_codex(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("codex-payload") / "payload"
    _load("build_codex_payload").build_payload(PACKAGE, out)
    return out


@pytest.fixture(scope="module")
def reduced_claude(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("claude-payload") / "payload"
    _load("build_claude_payload").build_payload(PACKAGE, out)
    return out


def test_reduced_codex_payload_sets_up_launcher_only_on_a_fresh_home(tmp_path, reduced_codex):
    home, launcher = _codex_home(tmp_path)
    enable_plugin(home)
    runner = Runner()

    result = _install(home, launcher, runner, package=reduced_codex)

    assert result["installed"] is True and runner.calls == []
    bundle = home / BUNDLE
    assert (bundle / "server/handoff_mcp.py").is_file() and (bundle / "bin/session-handoff").is_file()
    assert (bundle / ".codex-plugin/plugin.json").is_file()
    assert not (bundle / "commands").exists() and not (bundle / ".claude-plugin").exists()
    assert state_of(home)["launcher_only"] == ["codex"]
    assert not (home / ".codex/skills/session-handoff/SKILL.md").exists()


def test_reduced_codex_payload_is_refused_when_codex_is_not_plugin_active(tmp_path, reduced_codex):
    home, launcher = _codex_home(tmp_path)

    with pytest.raises(SetupError) as exc_info:
        _install(home, launcher, Runner(), package=reduced_codex)

    msg = str(exc_info.value)
    assert "reduced codex plugin payload" in msg and "launcher-only" in msg
    assert "npx session-handoff@latest setup" in msg and "README.md" in msg
    assert not (home / BUNDLE).exists() and not (home / STATE_PATH).exists()
    assert launcher.read_text().startswith("#!/bin/sh\necho")


def test_reduced_codex_payload_cannot_set_up_claude(tmp_path, reduced_codex):
    home = tmp_path / "home"
    claude = _stub(home / ".local/bin/claude", "2.1.337")
    with pytest.raises(SetupError, match=r"\.claude-plugin.*npx session-handoff@latest setup"):
        install_setup(reduced_codex, home, ["claude"], executable_paths={"claude": claude}, runner=Runner())


def test_reduced_claude_payload_cannot_set_up_codex_even_with_the_codex_plugin(tmp_path, reduced_claude):
    home, launcher = _codex_home(tmp_path)
    enable_plugin(home)
    with pytest.raises(SetupError, match=r"\.codex-plugin.*npx session-handoff@latest setup"):
        _install(home, launcher, Runner(), package=reduced_claude)
    assert not (home / BUNDLE).exists()


def test_reduced_codex_payload_never_replaces_a_bundle_serving_a_full_client(tmp_path, reduced_codex):
    home, launcher = _codex_home(tmp_path)
    claude = _stub(home / ".local/bin/claude", "2.1.337")
    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": claude}, runner=Runner())
    enable_plugin(home)
    assert (home / BUNDLE / "commands").is_dir()

    with pytest.raises(SetupError, match="refusing to replace existing bundle"):
        _install(home, launcher, Runner(), package=reduced_codex)
    assert (home / BUNDLE / "commands").is_dir()


def test_both_plugins_launcher_only_can_install_from_their_own_slim_payloads(
    tmp_path, reduced_claude, reduced_codex
):
    # Claude launcher-only from slim Claude payload, then Codex launcher-only from slim Codex payload.
    home = tmp_path / "claude-then-codex"
    claude = _stub(home / ".local/bin/claude", "2.1.339")
    codex = _stub(home / ".local/bin/codex", "codex-cli 0.173.0")
    _enable_claude_plugin(home)
    enable_plugin(home)

    install_setup(reduced_claude, home, ["claude"], executable_paths={"claude": claude}, runner=Runner())
    assert state_of(home)["launcher_only"] == ["claude"]

    cmd = onboarding._setup_command(reduced_codex, home, "codex")
    assert not cmd.startswith("npx ")
    result = install_setup(reduced_codex, home, ["codex"], executable_paths={"codex": codex}, runner=Runner())
    assert result["installed"] is True
    assert set(state_of(home)["clients"]) == {"claude", "codex"}
    assert set(state_of(home)["launcher_only"]) == {"claude", "codex"}

    # Symmetric: Codex launcher-only from slim Codex payload, then Claude launcher-only from slim Claude payload.
    home2 = tmp_path / "codex-then-claude"
    claude2 = _stub(home2 / ".local/bin/claude", "2.1.339")
    codex2 = _stub(home2 / ".local/bin/codex", "codex-cli 0.173.0")
    _enable_claude_plugin(home2)
    enable_plugin(home2)

    install_setup(reduced_codex, home2, ["codex"], executable_paths={"codex": codex2}, runner=Runner())
    cmd2 = onboarding._setup_command(reduced_claude, home2, "claude")
    assert not cmd2.startswith("npx ")
    result2 = install_setup(reduced_claude, home2, ["claude"], executable_paths={"claude": claude2}, runner=Runner())
    assert result2["installed"] is True
    assert set(state_of(home2)["launcher_only"]) == {"claude", "codex"}


def test_setup_command_falls_back_to_npx_when_another_managed_client_is_full(
    tmp_path, reduced_codex, reduced_claude
):
    home, codex = _codex_home(tmp_path)
    claude = _stub(home / ".local/bin/claude", "2.1.339")
    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": claude}, runner=Runner())
    enable_plugin(home)

    # Claude is managed full (not launcher-only): slim Codex payload cannot replace its bundle.
    assert onboarding._setup_command(reduced_codex, home, "codex") == "npx session-handoff@latest setup --client codex"
    with pytest.raises(SetupError, match="refusing to replace existing bundle"):
        _install(home, codex, Runner(), package=reduced_codex)

    # Symmetric: Codex managed full, Claude plugin active, slim Claude payload -> npx.
    home2, codex2 = _codex_home(tmp_path / "sym")
    _install(home2, codex2, Runner())
    _enable_claude_plugin(home2)
    assert onboarding._setup_command(reduced_claude, home2, "claude") == "npx session-handoff@latest setup --client claude"


def test_launcher_notice_from_slim_payload_without_active_plugin_falls_back_to_manual_once(
    tmp_path, reduced_codex, monkeypatch
):
    home, _codex = _codex_home(tmp_path)
    monkeypatch.setenv("SESSION_HANDOFF_HOME", str(home))
    # the account's own home: only the slim payload's limits can decline the install here
    monkeypatch.setattr(onboarding, "_passwd_home", lambda: home.resolve())
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(home / ".local/bin"))
    monkeypatch.delenv("SESSION_HANDOFF_CONTROL", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    spawned = []
    monkeypatch.setattr(onboarding, "_spawn_detached_setup", lambda *a: spawned.append(a))

    first = onboarding.launcher_notice(reduced_codex)
    assert first is not None
    assert "Automatic session switching (optional)" in first
    assert "Installing it for" not in first
    assert "npx session-handoff@latest setup --client codex" in first
    assert spawned == []
    # Marker stays so subsequent SessionStarts do not repeat the notice...
    assert onboarding.launcher_notice(reduced_codex) is None
    # ...and handoff_setup still lists codex (not treated as in-progress forever).
    cmds = onboarding.installation_commands(reduced_codex, home)["setup_commands"]
    assert "codex" in cmds and cmds["codex"].startswith("npx ")


def test_reduced_codex_payload_may_replace_the_bundle_of_a_codex_that_became_launcher_only(tmp_path, reduced_codex):
    home, launcher = _codex_home(tmp_path)
    _install(home, launcher, Runner())
    asset = home / BUNDLE / "assets/openai/read-only.html"
    assert asset.is_file()
    register_mcp(home, home / BUNDLE / "server/handoff_mcp.py")
    enable_plugin(home)
    runner = Runner()

    result = _install(home, launcher, runner, package=reduced_codex)

    assert result["installed"] is True and len(runner.mcp("codex", "remove")) == 1
    assert not asset.exists()


def test_payload_marker_and_recognition(reduced_codex, reduced_claude, tmp_path):
    from server.setup import _reduced_payload

    assert json.loads((reduced_codex / "package.json").read_text())["sessionHandoffPayload"] == "codex"
    assert json.loads((reduced_claude / "package.json").read_text())["sessionHandoffPayload"] == "claude"
    assert _reduced_payload(reduced_codex) == "codex"
    assert _reduced_payload(reduced_claude) == "claude"
    assert _reduced_payload(PACKAGE) is None
    # payloads published before the marker existed are told apart by their manifest
    legacy = tmp_path / "legacy"
    shutil.copytree(reduced_codex, legacy)
    package = json.loads((legacy / "package.json").read_text())
    del package["sessionHandoffPayload"]
    (legacy / "package.json").write_text(json.dumps(package))
    assert _reduced_payload(legacy) == "codex"


# ---------------------------------------------------- onboarding from the plugin cache (key scenario)


def _payload_in_codex_cache(home: Path, payload: Path) -> Path:
    root = home / ".codex/plugins/cache/yuzushi/session-handoff/0.7.8"
    shutil.copytree(payload, root)
    write_config(home, '[plugins."session-handoff@yuzushi"]\nenabled = true\n')
    return root


def _wait_for(path: Path, seconds: float = 30.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.is_file():
            return True
        time.sleep(0.1)
    return False


def _notice_from_payload(root: Path, env: dict, *, passwd_home: Path) -> subprocess.CompletedProcess:
    """Run ``launcher_notice`` from an installed payload, as if ``passwd_home`` were the passwd home."""
    code = (
        "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]);"
        "from server import onboarding; onboarding._passwd_home = lambda: Path(sys.argv[2]).resolve();"
        "print(onboarding.launcher_notice(Path(sys.argv[1])))"
    )
    return subprocess.run(
        [sys.executable, "-I", "-c", code, str(root), str(passwd_home)],
        env=env, capture_output=True, text=True, check=True,
    )


def _assert_manual_notice_and_untouched(result, root: Path, home: Path, launcher: Path, before: bytes) -> None:
    assert "Automatic session switching (optional)" in result.stdout
    assert "Installing it for" not in result.stdout
    # the local command, not the npx fallback: the payload could install, the guard declined
    local = shlex.join(["python3", str(root / "bin/session-handoff"), "setup", "--client", "codex"])
    assert local in result.stdout
    time.sleep(1.0)  # a (wrongly) spawned detached setup would have acted by now
    assert launcher.read_bytes() == before and not launcher.is_symlink()
    assert not list(launcher.parent.glob("codex.session-handoff-*"))
    assert not (home / STATE_PATH).exists()
    assert (home / ".config/session-handoff/launcher-notice-v1").read_text() == "manual\n"


def test_onboarding_from_the_slim_codex_cache_never_wraps_a_launcher_outside_home(tmp_path, reduced_codex):
    # Live probe: a session with a temporary HOME but the real PATH replaced the user's
    # real ~/.local/bin/codex (outside that HOME) with a launcher into a temporary bundle.
    home = tmp_path / "home"
    root = _payload_in_codex_cache(home, reduced_codex)
    outside = tmp_path / "real-user/.local/bin"
    launcher = _stub(outside / "codex", "codex-cli 0.173.0")
    (outside / "python3").symlink_to(sys.executable)
    before = launcher.read_bytes()
    env = {
        "HOME": str(home), "SESSION_HANDOFF_HOME": str(home), "PATH": str(outside),
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    # passwd home == HOME, so only the launcher-outside-HOME guard can decline here
    result = _notice_from_payload(root, env, passwd_home=home)

    _assert_manual_notice_and_untouched(result, root, home, launcher, before)


def test_onboarding_with_home_other_than_the_passwd_home_shows_the_manual_notice(tmp_path, reduced_codex):
    home = tmp_path / "home"
    root = _payload_in_codex_cache(home, reduced_codex)
    bindir = home / ".local/bin"
    launcher = _stub(bindir / "codex", "codex-cli 0.173.0")
    (bindir / "python3").symlink_to(sys.executable)
    before = launcher.read_bytes()
    env = {
        "HOME": str(home), "SESSION_HANDOFF_HOME": str(home), "PATH": str(bindir),
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    # the launcher is inside HOME, but HOME is not the account's passwd home
    result = _notice_from_payload(root, env, passwd_home=tmp_path / "account-home")

    _assert_manual_notice_and_untouched(result, root, home, launcher, before)


def test_onboarding_from_the_slim_codex_plugin_cache_installs_launcher_only(tmp_path, reduced_codex, account_home_env):
    home = tmp_path / "home"
    root = _payload_in_codex_cache(home, reduced_codex)
    bindir, log = home / "bin", tmp_path / "codex-calls.log"
    bindir.mkdir(parents=True)
    (bindir / "python3").symlink_to(sys.executable)
    real = _stub(tmp_path / "real/codex")  # a symlink in HOME may point outside it: moved aside, not followed
    (bindir / "codex").symlink_to(real)
    # a stand-in for the Codex CLI that records every `mcp ...` call it receives
    real.write_text(f"#!/bin/sh\necho \"$@\" >> {shlex.quote(str(log))}\necho 'codex-cli 0.173.0'\n")
    # the account's own home, also for the detached `setup --yes` the notice spawns
    env = account_home_env({
        "PATH": str(bindir), "PYTHONDONTWRITEBYTECODE": "1",
        # Codex hooks do not export CODEX_THREAD_ID, and a Codex started from a Claude
        # Code shell inherits this one: the payload, not the environment, names the host.
        "CLAUDE_CODE_SESSION_ID": "inherited-from-a-claude-shell",
    }, home)
    result = _notice_from_payload(root, env, passwd_home=home)

    assert "Installing it for codex in the background" in result.stdout
    assert "setup --client codex" not in result.stdout  # nothing to suggest for the running client
    assert _wait_for(home / STATE_PATH), "the detached setup never wrote state.json"
    state = state_of(home)
    assert state["clients"] == ["codex"] and state["launcher_only"] == ["codex"]
    assert (home / ".codex/config.toml").read_text() == '[plugins."session-handoff@yuzushi"]\nenabled = true\n'
    assert not (home / ".codex/skills").exists()
    assert not log.exists() or "mcp" not in log.read_text()
    assert (bindir.resolve() / "codex").is_symlink() is False
    assert (bindir / "codex").read_text().startswith("#!/bin/sh\nexec python3")
    assert not list(real.parent.glob("codex.session-handoff-*"))


# ------------------------------------------------------------------------------- doctor


def test_doctor_counts_the_codex_plugin_as_skill_and_mcp(tmp_path, monkeypatch):
    home, launcher = _codex_home(tmp_path)
    enable_plugin(home)
    _install(home, launcher, Runner())

    codex = _doctor(home, monkeypatch)["clients"]["codex"]

    assert codex["launcher_status"] == "managed" and codex["plugin"] is True
    assert codex["skill"] is True and codex["mcp"] is True and codex["ready"] is True
    assert codex["duplicate_mcp"] is False and codex["duplicate_skill"] is False
    assert any("Codex plugin is enabled" in note for note in codex["notes"])


def test_doctor_reports_duplicate_mcp_and_skill_next_to_the_codex_plugin(tmp_path, monkeypatch):
    home, launcher = _codex_home(tmp_path)
    enable_plugin(home)
    _install(home, launcher, Runner())
    register_mcp(home, "/anywhere/server/handoff_mcp.py")
    skill = home / ".codex/skills/session-handoff/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("a copy\n")

    result = _doctor(home, monkeypatch)

    codex = result["clients"]["codex"]
    assert codex["duplicate_mcp"] is True and codex["duplicate_skill"] is True
    human = command_matrix.render_human(result)
    assert "duplicate user-scope MCP entry 'session-handoff' found alongside the active Codex plugin" in human
    assert "duplicate user-level skill 'session-handoff' found alongside the active Codex plugin" in human
    assert "setup --client codex" in human


def test_doctor_without_the_codex_plugin_reports_no_duplicates(tmp_path, monkeypatch):
    home, launcher = _codex_home(tmp_path)
    _install(home, launcher, Runner())

    codex = _doctor(home, monkeypatch)["clients"]["codex"]

    assert codex["plugin"] is False and codex["duplicate_mcp"] is False and codex["duplicate_skill"] is False


# ------------------------------------------------------------------------------- hints


def test_installation_commands_leave_out_clients_that_are_installed_or_installing(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    both = onboarding.installation_commands(PACKAGE, home)["setup_commands"]
    assert set(both) == {"claude", "codex"}

    marker = home / ".config/session-handoff/launcher-notice-v1"
    marker.parent.mkdir(parents=True)
    marker.write_text("")
    monkeypatch.setenv("CODEX_THREAD_ID", "t")  # first session of a codex host, setup running
    assert set(onboarding.installation_commands(PACKAGE, home)["setup_commands"]) == {"claude"}
    assert set(onboarding.installation_commands(PACKAGE, home, skip_in_progress=False)["setup_commands"]) == {"claude", "codex"}

    monkeypatch.delenv("CODEX_THREAD_ID")
    (home / STATE_PATH).write_text(json.dumps({"clients": ["codex"]}))
    assert set(onboarding.installation_commands(PACKAGE, home)["setup_commands"]) == {"claude"}


def test_managed_non_launcher_only_client_with_active_plugin_stays_in_setup_commands(tmp_path, reduced_codex):
    # Real user state: codex managed non-launcher-only, plugin enabled, duplicate MCP/skill present.
    home, launcher = _codex_home(tmp_path)
    _install(home, launcher, Runner())
    enable_plugin(home)

    cmds = onboarding.installation_commands(reduced_codex, home)["setup_commands"]
    assert "codex" in cmds
    assert shlex.split(cmds["codex"]) == [
        "python3",
        str(reduced_codex / "bin/session-handoff"),
        "setup",
        "--client",
        "codex",
    ]
    # Once setup --client codex runs and moves codex to launcher_only, it is omitted again.
    _install(home, launcher, Runner(), package=reduced_codex)
    assert "codex" not in onboarding.installation_commands(reduced_codex, home)["setup_commands"]


def test_uninstall_and_stale_marker_do_not_hide_setup_commands(tmp_path, reduced_codex, monkeypatch):
    home, launcher = _codex_home(tmp_path)
    enable_plugin(home)
    _install(home, launcher, Runner(), package=reduced_codex)
    marker = home / ".config/session-handoff/launcher-notice-v1"
    marker.write_text("", encoding="utf-8")

    restore_setup(home, runner=Runner())

    # After uninstall, handoff_setup offers codex again for reinstall...
    cmds = onboarding.installation_commands(reduced_codex, home)["setup_commands"]
    assert "codex" in cmds
    # ...while SessionStart does not silently auto-reinstall what the user uninstalled.
    monkeypatch.setenv("SESSION_HANDOFF_HOME", str(home))
    monkeypatch.delenv("SESSION_HANDOFF_CONTROL", raising=False)
    assert onboarding.launcher_notice(reduced_codex) is None

    # A stale 0-byte marker (e.g. crashed detached setup) expires after TTL.
    home2 = tmp_path / "stale"
    enable_plugin(home2)
    stale = home2 / ".config/session-handoff/launcher-notice-v1"
    stale.parent.mkdir(parents=True)
    stale.write_text("", encoding="utf-8")
    old = time.time() - 120
    os.utime(stale, (old, old))
    assert "codex" in onboarding.installation_commands(reduced_codex, home2)["setup_commands"]


def test_a_reduced_payload_names_its_own_host(reduced_codex, reduced_claude, monkeypatch):
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    assert onboarding._detect_client() is None
    assert onboarding._detect_client(reduced_codex) == "codex"
    assert onboarding._detect_client(reduced_claude) == "claude"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s")
    assert onboarding._detect_client(reduced_codex) == "codex"
    assert onboarding._detect_client(PACKAGE) == "claude"  # a full package still reads the environment


def test_a_reduced_payload_points_at_npx_only_for_the_client_it_cannot_set_up(tmp_path, reduced_codex, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    enable_plugin(home)

    commands = onboarding.installation_commands(reduced_codex, home)["setup_commands"]

    assert commands["claude"] == "npx session-handoff@latest setup --client claude"
    assert shlex.split(commands["codex"]) == ["python3", str(reduced_codex / "bin/session-handoff"), "setup", "--client", "codex"]
    # without the plugin enabled, the reduced payload cannot set up codex either
    other = tmp_path / "other-home"
    assert onboarding.installation_commands(reduced_codex, other)["setup_commands"]["codex"].startswith("npx ")


def test_the_skill_does_not_push_npx_at_clients_that_are_set_up():
    skill = (PACKAGE / "skills/session-handoff/SKILL.md").read_text(encoding="utf-8")
    assert "never suggest setup" in skill and "for a client it leaves out" in skill


# ------------------------------------------- the supervised launch must keep Codex startable


def _main_with_control_path(client: str, args: list[str], control: Path) -> list[str]:
    """Exact pre-codex-round implementation on main for byte-identical argv regression checks."""
    from server.session_switch import CLIENT_ENV, CONTROL_PATH_ENV, CONTROL_PROTOCOL_ENV, CONTROL_PROTOCOL_VERSION

    if client != "codex":
        return list(args)
    settings = [
        f"mcp_servers.session-handoff.env.{CONTROL_PATH_ENV}={json.dumps(str(control))}",
        f"mcp_servers.session-handoff.env.{CONTROL_PROTOCOL_ENV}={json.dumps(CONTROL_PROTOCOL_VERSION)}",
        f"mcp_servers.session-handoff.env.{CLIENT_ENV}={json.dumps(client)}",
    ]
    prefix = [item for setting in settings if setting not in args for item in ("-c", setting)]
    return [*prefix, *args]


def _control_settings(monkeypatch, home: Path) -> list[str]:
    from server.session_switch import _with_control_path

    monkeypatch.setenv("SESSION_HANDOFF_HOME", str(home))
    args = _with_control_path("codex", ["resume", "abc"], home / "control.sock")
    return [args[index + 1] for index, value in enumerate(args) if value == "-c"]


def test_launcher_only_codex_gets_a_complete_mcp_override_preferring_plugin_cache_server(tmp_path, monkeypatch):
    """Env-only `-c mcp_servers.session-handoff.env.*` without a command makes Codex 0.173
    exit with "invalid transport": the launcher-only wrapper would break `codex` entirely."""
    home = tmp_path / "home"
    cached_root = enable_plugin(home)
    cached_v9 = home / ".codex/plugins/cache/yuzushi/session-handoff/0.7.9"
    (cached_v9 / "server").mkdir(parents=True)
    (cached_v9 / "server/handoff_mcp.py").write_text("", encoding="utf-8")

    settings = _control_settings(monkeypatch, home)

    assert any(s.startswith("mcp_servers.session-handoff.env.SESSION_HANDOFF_CONTROL=") for s in settings)
    assert 'mcp_servers.session-handoff.command="python3"' in settings
    args_setting = next(s for s in settings if s.startswith("mcp_servers.session-handoff.args="))
    assert json.loads(args_setting.split("=", 1)[1]) == [str(cached_v9 / "server/handoff_mcp.py")]
    assert cached_root.is_dir()
    assert (home / ".codex/config.toml").read_text() == '[plugins."session-handoff@yuzushi"]\nenabled = true\n'


def test_codex_injects_no_mcp_override_when_plugin_disabled_or_cache_absent(tmp_path, monkeypatch):
    """N5: when the plugin is disabled or its cache is absent (and there is no user MCP entry
    with command/url), the wrapper injects NO MCP override at all — neither env nor command —
    so Codex starts cleanly without session-handoff and respects the disable."""
    from server.session_switch import _with_control_path

    sample = ["plugin", "list"]
    control = tmp_path / "control.sock"

    # Disabled plugin, no user MCP entry -> no MCP overrides at all.
    home = tmp_path / "disabled"
    enable_plugin(home, enabled=False)
    monkeypatch.setenv("SESSION_HANDOFF_HOME", str(home))
    assert _with_control_path("codex", sample, control) == sample

    # No config.toml at all -> no MCP overrides at all.
    home2 = tmp_path / "fresh"
    monkeypatch.setenv("SESSION_HANDOFF_HOME", str(home2))
    assert _with_control_path("codex", sample, control) == sample

    # Plugin enabled in config.toml but cache deleted -> no MCP overrides at all.
    home3 = tmp_path / "no-cache"
    write_config(home3, '[plugins."session-handoff@yuzushi"]\nenabled = true\n')
    monkeypatch.setenv("SESSION_HANDOFF_HOME", str(home3))
    assert _with_control_path("codex", sample, control) == sample


def test_codex_unreadable_toml_1_1_config_uses_textual_transport_check(tmp_path, monkeypatch):
    """N1: when tomllib rejects config.toml (e.g. TOML 1.1 multiline inline table with trailing
    comma or \\e escape), check textually for [mcp_servers.session-handoff] with command/url.
    If absent, inject no MCP override (N5) rather than an env-only override."""
    from server.session_switch import _with_control_path

    control = tmp_path / "control.sock"
    sample = ["plugin", "list"]

    # TOML 1.1 config without [mcp_servers.session-handoff] -> no MCP overrides at all.
    home1 = tmp_path / "toml11-no-entry"
    enable_plugin(home1)
    write_config(
        home1,
        '[plugins."session-handoff@yuzushi"]\nenabled = true\n'
        '[mcp_servers.other]\ncommand = "foo"\nenv = {\n  A = "1",\n}\n',
    )
    assert codex_plugin.read_config(home1) == (None, "unreadable")
    monkeypatch.setenv("SESSION_HANDOFF_HOME", str(home1))
    assert _with_control_path("codex", sample, control) == sample

    # TOML 1.1 config WITH [mcp_servers.session-handoff] command -> env-only overrides (like main).
    home2 = tmp_path / "toml11-with-entry"
    write_config(
        home2,
        'esc = "\\e[0m"\n'
        '[mcp_servers.session-handoff]\ncommand = "python3"\nargs = ["/some/server/handoff_mcp.py"]\n',
    )
    assert codex_plugin.read_config(home2) == (None, "unreadable")
    monkeypatch.setenv("SESSION_HANDOFF_HOME", str(home2))
    assert _with_control_path("codex", sample, control) == _main_with_control_path("codex", sample, control)

    # Unreadable directory in place of config.toml -> no MCP overrides at all.
    home3 = tmp_path / "config-dir"
    (home3 / ".codex/config.toml").mkdir(parents=True)
    monkeypatch.setenv("SESSION_HANDOFF_HOME", str(home3))
    assert _with_control_path("codex", sample, control) == sample


def test_codex_unreadable_toml_1_1_with_plugin_table_warns_switching_is_off(tmp_path, monkeypatch, capsys):
    """B: unreadable config.toml containing [plugins."session-handoff@..."] must keep argv
    unchanged and emit an explicit stderr warning that supervised session switching is off."""
    from server.session_switch import _with_control_path

    control = tmp_path / "control.sock"
    sample = ["plugin", "list"]

    # TOML 1.1 with plugin table and no user MCP transport -> unchanged argv + explicit stderr warning.
    home1 = tmp_path / "toml11-plugin-only"
    enable_plugin(home1)
    write_config(
        home1,
        '[plugins."session-handoff@yuzushi"]\nenabled = true\n'
        '[mcp_servers.other]\ncommand = "foo"\nenv = {\n  A = "1",\n}\n',
    )
    monkeypatch.setenv("SESSION_HANDOFF_HOME", str(home1))
    capsys.readouterr()
    assert _with_control_path("codex", sample, control) == sample
    err = capsys.readouterr().err
    assert "supervised session switching is off" in err
    assert "if the session-handoff plugin is enabled" in err
    assert "tomllib" in err
    assert str(home1 / ".codex/config.toml") in err

    # G2: TOML 1.1 with the plugin table set to enabled = false -> unchanged argv, no warning.
    home_disabled = tmp_path / "toml11-plugin-disabled"
    enable_plugin(home_disabled, enabled=False)
    write_config(
        home_disabled,
        '[plugins."session-handoff@yuzushi"]\nenabled = false\n'
        '[mcp_servers.other]\ncommand = "foo"\nenv = {\n  A = "1",\n}\n',
    )
    assert codex_plugin.read_config(home_disabled) == (None, "unreadable")
    monkeypatch.setenv("SESSION_HANDOFF_HOME", str(home_disabled))
    capsys.readouterr()
    assert _with_control_path("codex", sample, control) == sample
    assert "supervised session switching is off" not in capsys.readouterr().err

    # G2: TOML 1.1 with the plugin enabled but no plugin cache -> unchanged argv, conditional warning.
    home_nocache = tmp_path / "toml11-plugin-no-cache"
    write_config(
        home_nocache,
        '[plugins."session-handoff@yuzushi"]\nenabled = true\n'
        '[mcp_servers.other]\ncommand = "foo"\nenv = {\n  A = "1",\n}\n',
    )
    assert not (home_nocache / ".codex/plugins/cache").exists()
    monkeypatch.setenv("SESSION_HANDOFF_HOME", str(home_nocache))
    capsys.readouterr()
    assert _with_control_path("codex", sample, control) == sample
    err = capsys.readouterr().err
    assert "if the session-handoff plugin is enabled, supervised session switching is off" in err

    # TOML 1.1 with plugin table AND user MCP transport -> env-only override, no switching-off warning.
    home2 = tmp_path / "toml11-plugin-and-user"
    write_config(
        home2,
        'esc = "\\e[0m"\n'
        '[plugins."session-handoff@yuzushi"]\nenabled = true\n'
        '[mcp_servers.session-handoff]\ncommand = "python3"\nargs = ["/some/server/handoff_mcp.py"]\n',
    )
    monkeypatch.setenv("SESSION_HANDOFF_HOME", str(home2))
    capsys.readouterr()
    assert _with_control_path("codex", sample, control) == _main_with_control_path("codex", sample, control)
    assert "supervised session switching is off" not in capsys.readouterr().err

    # TOML 1.1 without plugin table (only commented out) -> unchanged argv, no switching-off warning.
    home3 = tmp_path / "toml11-no-plugin"
    write_config(
        home3,
        '# [plugins."session-handoff@yuzushi"]\n'
        '[mcp_servers.other]\nenv = {\n  A = "1",\n}\n',
    )
    monkeypatch.setenv("SESSION_HANDOFF_HOME", str(home3))
    capsys.readouterr()
    assert _with_control_path("codex", sample, control) == sample
    assert "supervised session switching is off" not in capsys.readouterr().err


@pytest.mark.skipif(tomllib is None, reason="tomllib needs Python 3.11+")
def test_codex_transport_args_use_utf8_not_surrogate_pairs_for_non_bmp_paths(tmp_path, monkeypatch):
    home = tmp_path / "home-\U0001f680"
    cached = enable_plugin(home)
    settings = _control_settings(monkeypatch, home)
    args_setting = next(s for s in settings if s.startswith("mcp_servers.session-handoff.args="))
    raw_value = args_setting.split("=", 1)[1]
    assert "\\ud83d" not in raw_value.lower()
    assert "\U0001f680" in raw_value
    # Must parse as valid TOML (Codex rejects JSON surrogate pairs in -c values).
    assert tomllib.loads(f"args = {raw_value}\n") == {"args": [str(cached / "server/handoff_mcp.py")]}


def test_control_overrides_are_byte_identical_to_main_with_user_mcp_or_claude(tmp_path, monkeypatch):
    from server.session_switch import _with_control_path

    control = tmp_path / "control.sock"
    sample_args = ["--model", "gpt-5.4", "resume", "abc"]

    # Claude client: byte-identical to main regardless of Codex config.
    home = tmp_path / "home"
    monkeypatch.setenv("SESSION_HANDOFF_HOME", str(home))
    assert _with_control_path("claude", sample_args, control) == _main_with_control_path("claude", sample_args, control)

    # Codex with user command entry (no plugin): valid TOML, byte-identical to main.
    write_config(
        home,
        '[mcp_servers.session-handoff]\ncommand = "python3"\nargs = ["/some/server/handoff_mcp.py"]\n',
    )
    assert codex_plugin.read_config(home)[1] == "ok"
    assert _with_control_path("codex", sample_args, control) == _main_with_control_path("codex", sample_args, control)

    # Codex with user command entry + active plugin: MUST be valid TOML with plugin_active True.
    enable_plugin(home)
    write_config(
        home,
        '[plugins."session-handoff@yuzushi"]\nenabled = true\n'
        '[mcp_servers.session-handoff]\ncommand = "python3"\nargs = ["/some/server/handoff_mcp.py"]\n',
    )
    assert codex_plugin.read_config(home)[1] == "ok"
    assert codex_plugin.plugin_active(home) is True
    assert _with_control_path("codex", sample_args, control) == _main_with_control_path("codex", sample_args, control)

    # Codex with user url entry + active plugin: valid TOML, byte-identical to main.
    write_config(
        home,
        '[plugins."session-handoff@yuzushi"]\nenabled = true\n[mcp_servers.session-handoff]\nurl = "https://x/mcp"\n',
    )
    assert codex_plugin.read_config(home)[1] == "ok"
    assert codex_plugin.plugin_active(home) is True
    assert _with_control_path("codex", sample_args, control) == _main_with_control_path("codex", sample_args, control)
