"""Plugin-aware Claude setup, doctor and bundle staging guard."""

import importlib.util
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

import server.command_matrix as command_matrix
from server.claude_plugin import has_user_mcp_entry, plugin_active, user_mcp_state
from server.command_matrix import probe_command_matrix
from server.setup import STATE_PATH, SetupError, install_setup, restore_setup, setup_plan

PACKAGE = Path(__file__).parents[1]


def _stub(path: Path, version: str = "2.1.337") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho '{version} (Claude Code)'\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def enable_plugin(home: Path, enabled: bool = True) -> None:
    root = home / ".claude/plugins/cache/yuzushi/session-handoff/0.7.7"
    (root / "server").mkdir(parents=True, exist_ok=True)
    (root / "server/handoff_mcp.py").write_text("", encoding="utf-8")
    (home / ".claude/plugins/installed_plugins.json").write_text(
        json.dumps({"version": 2, "plugins": {"session-handoff@yuzushi": [{"scope": "user", "installPath": str(root)}]}}),
        encoding="utf-8",
    )
    (home / ".claude/settings.json").write_text(
        json.dumps({"enabledPlugins": {"session-handoff@yuzushi": enabled}}), encoding="utf-8"
    )


def state_of(home):
    return json.loads((home / STATE_PATH).read_text(encoding="utf-8"))


def _doctor(home, monkeypatch):
    monkeypatch.setattr(command_matrix, "probe_central_store", lambda: {"status": "absent", "writable": True,
                                                                       "data_root": {"status": "absent", "path": "x"},
                                                                       "state_root": {"status": "absent", "path": "x"},
                                                                       "catalog": {"status": "absent", "path": "x"}})

    def runner(argv, **_kwargs):
        return SimpleNamespace(returncode=0, stdout="2.1.337 (Claude Code)\n", stderr="")

    return probe_command_matrix(home, runner=runner)


def _build_reduced_claude_payload(out: Path) -> Path:
    spec = importlib.util.spec_from_file_location(
        "build_claude_payload_helper", PACKAGE / "scripts/build_claude_payload.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.build_payload(PACKAGE, out)
    return out


def _copy_full_package(dst: Path) -> Path:
    shutil.copytree(
        PACKAGE,
        dst,
        ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", "node_modules", "benchmark"),
    )
    return dst


def _write_realistic_claude_cli(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if args == ['--version']:\n"
        "    print('2.1.337 (Claude Code)')\n"
        "    sys.exit(0)\n"
        "if args[:3] == ['mcp', 'get', 'session-handoff']:\n"
        "    # Real Claude CLI checks project .mcp.json in cwd AND user .claude.json.\n"
        "    proj = pathlib.Path.cwd() / '.mcp.json'\n"
        "    if proj.is_file():\n"
        "        data = json.loads(proj.read_text(encoding='utf-8'))\n"
        "        if 'session-handoff' in data.get('mcpServers', {}):\n"
        "            print('project scope')\n"
        "            sys.exit(0)\n"
        "    cfg_dir = os.environ.get('CLAUDE_CONFIG_DIR')\n"
        "    user_json = pathlib.Path(cfg_dir) / '.claude.json' if cfg_dir else pathlib.Path(os.environ['HOME']) / '.claude.json'\n"
        "    if user_json.is_file():\n"
        "        data = json.loads(user_json.read_text(encoding='utf-8'))\n"
        "        if 'session-handoff' in data.get('mcpServers', {}):\n"
        "            print('user scope')\n"
        "            sys.exit(0)\n"
        "    sys.exit(1)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


class Runner:
    def __init__(self):
        self.calls = []

    def __call__(self, argv):
        self.calls.append(list(argv))

    def mcp(self, client, action):
        return [c for c in self.calls if Path(c[0]).name.startswith(client) and c[1:3] == ["mcp", action]]


def test_plugin_active_requires_install_and_enabled(tmp_path):
    home = tmp_path / "home"
    assert not plugin_active(home)
    enable_plugin(home)
    assert plugin_active(home)
    enable_plugin(home, enabled=False)
    assert not plugin_active(home)
    enable_plugin(home)
    (home / ".claude/plugins/cache/yuzushi/session-handoff/0.7.7/server/handoff_mcp.py").unlink()
    assert not plugin_active(home)


def test_user_mcp_state_classifies_the_registration(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    server = home / "bundle/server/handoff_mcp.py"
    assert user_mcp_state(home, server) == "unknown"
    config = home / ".claude.json"
    config.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    assert user_mcp_state(home, server) == "absent"
    config.write_text(json.dumps({"mcpServers": {"session-handoff": {"command": "python3", "args": [str(server)]}}}))
    assert user_mcp_state(home, server) == "ours"
    config.write_text(json.dumps({"mcpServers": {"session-handoff": {"command": "other", "args": ["x"]}}}))
    assert user_mcp_state(home, server) == "foreign"


def test_plugin_install_removes_an_earlier_owned_mcp_and_skill(tmp_path):
    home = tmp_path / "home"
    version = _stub(home / ".local/share/claude/versions/2.1.337")
    (home / ".local/bin").mkdir(parents=True)
    (home / ".local/bin/claude").symlink_to(version)
    first = Runner()
    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": home / ".local/bin/claude"}, runner=first)
    skill = home / ".claude/skills/session-handoff/SKILL.md"
    assert skill.is_file() and len(first.mcp("claude", "add")) == 1
    server_path = home / ".local/share/session-handoff/plugin/server/handoff_mcp.py"
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"session-handoff": {"command": "python3", "args": [str(server_path)]}}}),
        encoding="utf-8",
    )

    enable_plugin(home)
    second = Runner()
    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": home / ".local/bin/claude"}, runner=second)

    assert not skill.exists()
    assert len(second.mcp("claude", "remove")) == 1 and second.mcp("claude", "add") == []
    assert state_of(home)["launcher_only"] == ["claude"]
    # and uninstall afterwards neither errors nor tries to remove an MCP entry
    third = Runner()
    restore_setup(home, runner=third)
    assert third.mcp("claude", "remove") == []
    assert (home / ".local/bin/claude").is_symlink()


def test_plugin_install_leaves_user_owned_skill_and_foreign_mcp_alone(tmp_path):
    home = tmp_path / "home"
    version = _stub(home / ".local/share/claude/versions/2.1.337")
    (home / ".local/bin").mkdir(parents=True)
    (home / ".local/bin/claude").symlink_to(version)
    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": home / ".local/bin/claude"}, runner=Runner())
    skill = home / ".claude/skills/session-handoff/SKILL.md"
    skill.write_text("my own edited skill\n", encoding="utf-8")
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"session-handoff": {"command": "mine", "args": ["x"]}}})
    )
    enable_plugin(home)
    runner = Runner()

    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": home / ".local/bin/claude"}, runner=runner)

    assert skill.read_text() == "my own edited skill\n"
    assert runner.mcp("claude", "remove") == [] and runner.mcp("claude", "add") == []


def test_plugin_install_on_a_fresh_home_with_codex_unchanged(tmp_path):
    home = tmp_path / "home"
    enable_plugin(home)
    executables = {}
    for client in ("codex", "claude"):
        executables[client] = _stub(home / ".local/bin" / client)
    runner = Runner()

    install_setup(PACKAGE, home, ["codex", "claude"], executable_paths=executables, runner=runner)

    assert len(runner.mcp("codex", "add")) == 1
    assert runner.mcp("claude", "add") == []
    assert (home / ".codex/skills/session-handoff/SKILL.md").is_file()
    assert not (home / ".claude/skills/session-handoff/SKILL.md").exists()
    assert (home / ".local/bin/claude").read_text().startswith("#!/bin/sh")


def test_setup_plan_reports_launcher_only_clients(tmp_path):
    home = tmp_path / "home"
    enable_plugin(home)
    plan = setup_plan(PACKAGE, home, ["codex", "claude"], executable_paths={"codex": Path("/c"), "claude": Path("/l")})
    assert plan["launcher_only"] == ["claude"]


def test_uninstall_still_refuses_a_launcher_the_user_replaced_with_their_own_script(tmp_path):
    from server.setup import SetupError

    home = tmp_path / "home"
    bin_dir = home / ".local/bin"
    version = _stub(home / ".local/share/claude/versions/2.1.337")
    bin_dir.mkdir(parents=True)
    (bin_dir / "claude").symlink_to(version)
    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": bin_dir / "claude"}, runner=Runner())
    (bin_dir / "claude").write_text("#!/bin/sh\n# my own launcher\n", encoding="utf-8")

    with pytest.raises(SetupError, match="changed externally"):
        restore_setup(home, runner=Runner())
    assert (bin_dir / "claude.session-handoff-original").is_symlink()  # original kept


def test_setup_codex_from_reduced_claude_payload_fails_with_npx_instruction(tmp_path):
    reduced = _build_reduced_claude_payload(tmp_path / "reduced")
    home = tmp_path / "home"
    codex = _stub(home / ".local/bin/codex", "codex-cli 0.1")

    with pytest.raises(SetupError, match=r"npx session-handoff@latest setup"):
        install_setup(reduced, home, ["codex"], executable_paths={"codex": codex}, runner=Runner())
    assert not (home / ".local/share/session-handoff/plugin").exists()


def test_setup_allows_reduced_claude_payload_when_only_claude_is_managed(tmp_path):
    reduced = _build_reduced_claude_payload(tmp_path / "reduced")
    home = tmp_path / "home"
    claude = _stub(home / ".local/bin/claude", "2.1.337")
    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": claude}, runner=Runner())
    asset = home / ".local/share/session-handoff/plugin/assets/openai/read-only.html"
    assert asset.is_file()

    result = install_setup(reduced, home, ["claude"], executable_paths={"claude": claude}, runner=Runner())
    assert result["installed"] is True
    assert not asset.exists()


def test_setup_claude_from_reduced_payload_succeeds_on_fresh_home(tmp_path):
    reduced = _build_reduced_claude_payload(tmp_path / "reduced")
    home = tmp_path / "home"
    enable_plugin(home)
    claude = _stub(home / ".local/bin/claude", "2.1.337")

    result = install_setup(reduced, home, ["claude"], executable_paths={"claude": claude}, runner=Runner())
    assert result["installed"] is True


def test_plugin_active_honors_claude_config_dir_default_enabled_and_user_scope(tmp_path, monkeypatch):
    home = tmp_path / "home"
    custom_cfg = tmp_path / "custom-claude-config"
    root = custom_cfg / "plugins/cache/yuzushi/session-handoff/0.7.7"
    (root / "server").mkdir(parents=True)
    (root / "server/handoff_mcp.py").write_text("", encoding="utf-8")
    (custom_cfg / "plugins/installed_plugins.json").write_text(
        json.dumps({"version": 2, "plugins": {"session-handoff@yuzushi": [{"scope": "user", "installPath": str(root)}]}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom_cfg))

    # No settings.json / no enabledPlugins entry -> Claude default is ENABLED.
    assert plugin_active(home) is True

    # Explicitly false -> disabled.
    (custom_cfg / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"session-handoff@yuzushi": False}}), encoding="utf-8"
    )
    assert plugin_active(home) is False

    # Unrelated key in enabledPlugins (session-handoff omitted) -> default ENABLED.
    (custom_cfg / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"other@mp": False}}), encoding="utf-8"
    )
    assert plugin_active(home) is True

    # Project or local scope must NOT count as user-scope launcher_only plugin_active.
    for non_user_scope in ("project", "local"):
        (custom_cfg / "plugins/installed_plugins.json").write_text(
            json.dumps({
                "version": 2,
                "plugins": {"session-handoff@yuzushi": [{"scope": non_user_scope, "installPath": str(root)}]},
            }),
            encoding="utf-8",
        )
        assert plugin_active(home) is False


def test_user_mcp_state_resolves_symlinked_home(tmp_path):
    real_home = tmp_path / "real_home"
    real_home.mkdir()
    link_home = tmp_path / "link_home"
    link_home.symlink_to(real_home)
    real_server = real_home / ".local/share/session-handoff/plugin/server/handoff_mcp.py"
    link_server = link_home / ".local/share/session-handoff/plugin/server/handoff_mcp.py"
    (real_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"session-handoff": {"command": "python3", "args": [str(real_server)]}}}),
        encoding="utf-8",
    )

    assert user_mcp_state(link_home, link_server) == "ours"


def test_uninstall_refuses_when_managed_launcher_is_missing(tmp_path):
    home = tmp_path / "home"
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    claude = _stub(bin_dir / "claude", "2.1.337")
    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": claude}, runner=Runner())
    claude.unlink()

    with pytest.raises(SetupError, match="changed externally"):
        restore_setup(home, runner=Runner())
    assert (bin_dir / "claude.session-handoff-original").is_file()


def test_setup_allows_npm_62_files_over_63_file_git_checkout_bundle(tmp_path):
    home = tmp_path / "home"
    codex = _stub(home / ".local/bin/codex", "codex-cli 0.1")
    install_setup(PACKAGE, home, ["codex"], executable_paths={"codex": codex}, runner=Runner())
    bundle = home / ".local/share/session-handoff/plugin"
    assert (bundle / "scripts/build_claude_payload.py").is_file()

    # Simulate an npm tarball install: excludes scripts/build_claude_payload.py (62 files vs 63).
    npm_pkg = _copy_full_package(tmp_path / "npm-pkg")
    (npm_pkg / "scripts/build_claude_payload.py").unlink()
    assert (npm_pkg / "scripts/verify_client_compat.py").is_file()

    result = install_setup(npm_pkg, home, ["codex"], executable_paths={"codex": codex}, runner=Runner())
    assert result["installed"] is True
    assert not (bundle / "scripts/build_claude_payload.py").exists()
    assert (bundle / "scripts/verify_client_compat.py").is_file()


def test_setup_allows_replacing_bundle_with_stray_extra_file(tmp_path):
    home = tmp_path / "home"
    codex = _stub(home / ".local/bin/codex", "codex-cli 0.1")
    install_setup(PACKAGE, home, ["codex"], executable_paths={"codex": codex}, runner=Runner())
    bundle = home / ".local/share/session-handoff/plugin"
    (bundle / "stray-extra.txt").write_text("leftover\n", encoding="utf-8")

    result = install_setup(PACKAGE, home, ["codex"], executable_paths={"codex": codex}, runner=Runner())
    assert result["installed"] is True
    assert not (bundle / "stray-extra.txt").exists()


def test_setup_allows_future_release_with_fewer_files_when_required_entries_present(tmp_path):
    home = tmp_path / "home"
    codex = _stub(home / ".local/bin/codex", "codex-cli 0.1")
    install_setup(PACKAGE, home, ["codex"], executable_paths={"codex": codex}, runner=Runner())

    # Future release merges/drops an extra file inside tests/compat/fixtures while keeping every required entry.
    future_pkg = _copy_full_package(tmp_path / "future-pkg")
    fixture_files = sorted(p for p in (future_pkg / "tests/compat/fixtures").rglob("*") if p.is_file())
    assert len(fixture_files) >= 2
    fixture_files[0].unlink()

    result = install_setup(future_pkg, home, ["codex"], executable_paths={"codex": codex}, runner=Runner())
    assert result["installed"] is True


def test_setup_refuses_reduced_claude_payload_over_bundle_with_codex_managed(tmp_path):
    reduced = _build_reduced_claude_payload(tmp_path / "reduced")
    home = tmp_path / "home"
    codex = _stub(home / ".local/bin/codex", "codex-cli 0.1")
    claude = _stub(home / ".local/bin/claude", "2.1.337")
    install_setup(PACKAGE, home, ["codex"], executable_paths={"codex": codex}, runner=Runner())
    asset = home / ".local/share/session-handoff/plugin/assets/openai/read-only.html"
    assert asset.is_file()

    with pytest.raises(SetupError) as exc_info:
        install_setup(reduced, home, ["claude"], executable_paths={"claude": claude}, runner=Runner())
    msg = str(exc_info.value)
    assert "assets" in msg
    assert ".codex-plugin" in msg
    assert "npx session-handoff@latest setup" in msg
    assert asset.is_file()


def test_setup_refuses_non_reduced_incomplete_package_without_suggesting_npx(tmp_path):
    broken_full = _copy_full_package(tmp_path / "broken-full")
    shutil.rmtree(broken_full / "assets")
    assert (broken_full / ".codex-plugin").is_dir()

    # Fresh codex install from broken full package: names missing entry, no npx suggestion.
    home1 = tmp_path / "home1"
    codex1 = _stub(home1 / ".local/bin/codex", "codex-cli 0.1")
    with pytest.raises(SetupError) as exc1:
        install_setup(broken_full, home1, ["codex"], executable_paths={"codex": codex1}, runner=Runner())
    assert "assets" in str(exc1.value)
    assert "npx session-handoff@latest setup" not in str(exc1.value)

    # Replacing existing codex bundle with broken full package: names missing entry, no npx suggestion.
    home2 = tmp_path / "home2"
    codex2 = _stub(home2 / ".local/bin/codex", "codex-cli 0.1")
    claude2 = _stub(home2 / ".local/bin/claude", "2.1.337")
    install_setup(PACKAGE, home2, ["codex"], executable_paths={"codex": codex2}, runner=Runner())
    with pytest.raises(SetupError) as exc2:
        install_setup(broken_full, home2, ["claude"], executable_paths={"claude": claude2}, runner=Runner())
    assert "assets" in str(exc2.value)
    assert "npx session-handoff@latest setup" not in str(exc2.value)


def test_doctor_duplicate_mcp_distinguishes_user_scope_from_project_mcp_json(tmp_path, monkeypatch):
    home = tmp_path / "home"
    claude = _write_realistic_claude_cli(home / ".local/bin/claude")
    enable_plugin(home)
    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": claude}, runner=Runner())
    monkeypatch.setattr(
        command_matrix,
        "probe_central_store",
        lambda: {
            "status": "absent",
            "writable": True,
            "data_root": {"status": "absent", "path": "x"},
            "state_root": {"status": "absent", "path": "x"},
            "catalog": {"status": "absent", "path": "x"},
        },
    )

    project = tmp_path / "project-with-mcp"
    project.mkdir()
    (project / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"session-handoff": {"command": "python3", "args": ["server/handoff_mcp.py"]}}}),
        encoding="utf-8",
    )
    monkeypatch.chdir(project)

    # Only project .mcp.json (no user-level entry in ~/.claude.json) -> NOT a duplicate.
    (home / ".claude.json").write_text(
        json.dumps({
            "mcpServers": {},
            "projects": {str(project): {"mcpServers": {"session-handoff": {"command": "python3"}}}},
        }),
        encoding="utf-8",
    )
    res_project_only = probe_command_matrix(home)
    assert res_project_only["clients"]["claude"]["duplicate_mcp"] is False
    assert res_project_only["clients"]["claude"]["mcp"] is True

    # User-level entry present in ~/.claude.json -> duplicate!
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"session-handoff": {"command": "python3", "args": ["x"]}}}),
        encoding="utf-8",
    )
    res_user_dup = probe_command_matrix(home)
    assert res_user_dup["clients"]["claude"]["duplicate_mcp"] is True
    assert "duplicate" in command_matrix.render_human(res_user_dup).lower()


def test_claude_json_under_claude_config_dir_for_setup_and_doctor(tmp_path, monkeypatch):
    home = tmp_path / "home"
    custom_cfg = tmp_path / "custom-claude-config"
    custom_cfg.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom_cfg))

    claude = _write_realistic_claude_cli(home / ".local/bin/claude")
    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": claude}, runner=Runner())
    server_path = home / ".local/share/session-handoff/plugin/server/handoff_mcp.py"

    # Put owned entry ONLY in CLAUDE_CONFIG_DIR/.claude.json (not home/.claude.json).
    (custom_cfg / ".claude.json").write_text(
        json.dumps({"mcpServers": {"session-handoff": {"command": "python3", "args": [str(server_path)]}}}),
        encoding="utf-8",
    )
    assert not (home / ".claude.json").exists()
    assert user_mcp_state(home, server_path) == "ours"

    # Doctor without plugin reads CLAUDE_CONFIG_DIR/.claude.json via isolated probe env.
    monkeypatch.setattr(
        command_matrix,
        "probe_central_store",
        lambda: {
            "status": "absent",
            "writable": True,
            "data_root": {"status": "absent", "path": "x"},
            "state_root": {"status": "absent", "path": "x"},
            "catalog": {"status": "absent", "path": "x"},
        },
    )
    doc_no_plugin = probe_command_matrix(home)
    assert doc_no_plugin["clients"]["claude"]["mcp"] is True
    assert doc_no_plugin["clients"]["claude"]["duplicate_mcp"] is False

    # Enable plugin under custom_cfg -> doctor sees duplicate from custom_cfg/.claude.json!
    root = custom_cfg / "plugins/cache/yuzushi/session-handoff/0.7.7"
    (root / "server").mkdir(parents=True)
    (root / "server/handoff_mcp.py").write_text("", encoding="utf-8")
    (custom_cfg / "plugins/installed_plugins.json").write_text(
        json.dumps({"version": 2, "plugins": {"session-handoff@yuzushi": [{"scope": "user", "installPath": str(root)}]}}),
        encoding="utf-8",
    )
    doc_with_dup = probe_command_matrix(home)
    assert doc_with_dup["clients"]["claude"]["plugin"] is True
    assert doc_with_dup["clients"]["claude"]["duplicate_mcp"] is True

    # Setup transitioning to plugin-active removes our owned MCP entry because it reads custom_cfg/.claude.json.
    runner = Runner()
    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": claude}, runner=runner)
    assert len(runner.mcp("claude", "remove")) == 1

    # Clear custom_cfg/.claude.json while planting a decoy in home/.claude.json -> doctor sees NO duplicate.
    (custom_cfg / ".claude.json").write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"session-handoff": {"command": "python3", "args": [str(server_path)]}}}),
        encoding="utf-8",
    )
    doc_clean = probe_command_matrix(home)
    assert doc_clean["clients"]["claude"]["duplicate_mcp"] is False


def test_plugin_active_treats_missing_scope_field_as_user_scope(tmp_path):
    home = tmp_path / "home"
    root = home / ".claude/plugins/cache/yuzushi/session-handoff/0.7.7"
    (root / "server").mkdir(parents=True)
    (root / "server/handoff_mcp.py").write_text("", encoding="utf-8")
    (home / ".claude/plugins/installed_plugins.json").write_text(
        json.dumps({"version": 1, "plugins": {"session-handoff@yuzushi": [{"installPath": str(root)}]}}),
        encoding="utf-8",
    )

    assert plugin_active(home) is True


# ------------------------------------------------ rebased on a healthy install


def _claude_home(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    version = _stub(home / ".local/share/claude/versions/2.1.337")
    (home / ".local/bin").mkdir(parents=True)
    launcher = home / ".local/bin/claude"
    launcher.symlink_to(version)
    return home, launcher


def test_setup_claude_with_the_plugin_installs_only_the_launcher(tmp_path):
    home, launcher = _claude_home(tmp_path)
    enable_plugin(home)
    runner = Runner()

    result = install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": launcher}, runner=runner)

    assert result["installed"] is True
    assert launcher.read_text().startswith("#!/bin/sh\nexec python3")
    backup = home / ".local/bin/claude.session-handoff-original"
    assert backup.is_symlink() and f"--executable {backup} " in launcher.read_text()
    assert runner.calls == []
    assert not (home / ".claude/skills/session-handoff/SKILL.md").exists()
    state = state_of(home)
    assert state["launcher_only"] == ["claude"]
    assert "claude" not in state["skill_hashes"]


def test_setup_claude_without_the_plugin_keeps_user_mcp_and_skill(tmp_path):
    home, launcher = _claude_home(tmp_path)
    runner = Runner()

    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": launcher}, runner=runner)

    assert len(runner.mcp("claude", "add")) == 1
    assert (home / ".claude/skills/session-handoff/SKILL.md").is_file()
    assert state_of(home)["launcher_only"] == []
    assert "claude" in state_of(home)["skill_hashes"]


def test_setup_with_unknown_claude_json_does_not_run_mcp_remove(tmp_path):
    home, launcher = _claude_home(tmp_path)
    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": launcher}, runner=Runner())
    (home / ".claude.json").write_text("{corrupt json", encoding="utf-8")
    enable_plugin(home)
    runner = Runner()

    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": launcher}, runner=runner)

    assert runner.calls == []
    assert state_of(home)["launcher_only"] == ["claude"]


def test_launcher_only_claude_gets_its_mcp_back_when_the_plugin_is_disabled(tmp_path):
    home, launcher = _claude_home(tmp_path)
    enable_plugin(home)
    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": launcher}, runner=Runner())
    enable_plugin(home, enabled=False)
    runner = Runner()

    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": launcher}, runner=runner)

    # never registered while launcher-only: add without a failing remove first
    assert runner.mcp("claude", "remove") == [] and len(runner.mcp("claude", "add")) == 1
    assert (home / ".claude/skills/session-handoff/SKILL.md").is_file()
    assert state_of(home)["launcher_only"] == []


def test_render_plan_describes_launcher_only_claude(tmp_path):
    from server.setup import render_plan

    home = tmp_path / "home"
    enable_plugin(home)
    plan = setup_plan(PACKAGE, home, ["claude"], executable_paths={"claude": Path("/l/claude")})
    text = render_plan(plan)
    assert "Claude plugin session-handoff detected" in text
    assert "claude skill:" not in text and "user-scoped MCP server" not in text


def test_has_user_mcp_entry_reads_only_top_level_mcp_servers(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    assert has_user_mcp_entry(home) is False
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {}, "projects": {"/p": {"mcpServers": {"session-handoff": {}}}}}),
        encoding="utf-8",
    )
    assert has_user_mcp_entry(home) is False
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {"session-handoff": {}}}), encoding="utf-8")
    assert has_user_mcp_entry(home) is True


def test_doctor_counts_the_plugin_as_skill_and_mcp_and_notes_overrides(tmp_path, monkeypatch):
    home, launcher = _claude_home(tmp_path)
    enable_plugin(home)
    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": launcher}, runner=Runner())

    result = _doctor(home, monkeypatch)
    claude = result["clients"]["claude"]

    assert claude["launcher_status"] == "managed"
    assert claude["skill"] is True and claude["mcp"] is True and claude["plugin"] is True
    assert claude["duplicate_mcp"] is False and claude["ready"] is True
    assert any("plugin" in note and "project" in note and "local" in note for note in claude["notes"])
    human = command_matrix.render_human(result)
    assert "note:" in human and "plugin" in human

    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"session-handoff": {"command": "python3", "args": ["x"]}}}),
        encoding="utf-8",
    )
    duplicate = _doctor(home, monkeypatch)
    assert duplicate["clients"]["claude"]["duplicate_mcp"] is True
    assert "duplicate" in command_matrix.render_human(duplicate).lower()


def test_setup_refuses_reduced_claude_payload_when_bundle_is_missing_and_codex_managed(tmp_path):
    reduced = _build_reduced_claude_payload(tmp_path / "reduced")
    home = tmp_path / "home"
    codex = _stub(home / ".local/bin/codex", "codex-cli 0.1")
    claude = _stub(home / ".local/bin/claude", "2.1.337")
    install_setup(PACKAGE, home, ["codex"], executable_paths={"codex": codex}, runner=Runner())
    bundle = home / ".local/share/session-handoff/plugin"
    shutil.rmtree(bundle)
    state_before = (home / STATE_PATH).read_bytes()

    with pytest.raises(SetupError) as exc_info:
        install_setup(reduced, home, ["claude"], executable_paths={"claude": claude}, runner=Runner())

    msg = str(exc_info.value)
    assert ".codex-plugin" in msg and "npx session-handoff@latest setup" in msg
    assert not bundle.exists()
    assert (home / STATE_PATH).read_bytes() == state_before
    assert not claude.read_text().startswith("#!/bin/sh\nexec python3")


def _snapshot_dir(directory: Path) -> dict[str, tuple[str, object]]:
    snapshot = {}
    for entry in sorted(directory.iterdir()):
        if entry.is_symlink():
            snapshot[entry.name] = ("link", os.readlink(entry))
        else:
            snapshot[entry.name] = ("file", entry.read_bytes(), entry.stat().st_mode)
    return snapshot


@pytest.mark.parametrize("plugin", [False, True])
def test_setup_refuses_to_rewrap_our_wrapper_when_state_is_missing(tmp_path, plugin):
    home, launcher = _claude_home(tmp_path)
    if plugin:
        enable_plugin(home)
    install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": launcher}, runner=Runner())
    assert launcher.read_text().startswith("#!/bin/sh\nexec python3")
    (home / STATE_PATH).unlink()
    bin_dir = launcher.parent
    before = _snapshot_dir(bin_dir)
    runner = Runner()

    with pytest.raises(SetupError, match="launcher backup already exists"):
        install_setup(PACKAGE, home, ["claude"], executable_paths={"claude": launcher}, runner=runner)

    assert _snapshot_dir(bin_dir) == before
    assert runner.calls == []
    assert not (home / STATE_PATH).exists()
