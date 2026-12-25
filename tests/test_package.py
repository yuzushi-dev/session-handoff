import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from server import handoff_mcp, session_switch
from server.version import VERSION_PATTERN


ROOT = Path(__file__).parents[1]


def load_json(relative):
    return json.loads((ROOT / relative).read_text(encoding="utf-8"))


def test_portable_and_native_manifests_agree():
    assert not (ROOT / "plugin.json").exists(), "Root portable manifest disables native Codex hooks"
    portable = load_json("docs/portable/plugin.json")
    codex = load_json(".codex-plugin/plugin.json")
    claude = load_json(".claude-plugin/plugin.json")

    assert portable["$schema"].endswith("/schemas/1.0.0/plugin.schema.json")
    assert portable["name"] == codex["name"] == claude["name"] == "session-handoff"
    assert portable["version"] == codex["version"] == claude["version"] == load_json("package.json")["version"]
    assert codex["hooks"] == "./hooks/hooks.json"
    # Claude auto-loads hooks/hooks.json; its manifest adds only the mod file.
    # Codex rejects unknown keys in hooks/hooks.json (verified on codex 0.159.3:
    # "unknown field `modules`"), so the mod's "modules" key must live elsewhere.
    assert claude["hooks"] == "./hooks/claude-mod.json"
    assert "modules" not in load_json("hooks/hooks.json")
    assert load_json("hooks/claude-mod.json")["modules"] == ["./mod.tsx"]
    assert set(load_json("hooks/hooks.json")) <= {"description", "hooks"}
    assert set(portable) <= {
        "$schema",
        "name",
        "version",
        "description",
        "author",
        "homepage",
        "repository",
        "license",
        "keywords",
        "extensions",
    }


def test_all_package_version_sources_agree():
    package = load_json("package.json")
    sources = {
        "package.json": package["version"],
        "package-lock.json": load_json("package-lock.json")["version"],
        "package-lock.json root": load_json("package-lock.json")["packages"][""]["version"],
        "docs/portable/plugin.json": load_json("docs/portable/plugin.json")["version"],
        ".codex-plugin/plugin.json": load_json(".codex-plugin/plugin.json")["version"],
        ".claude-plugin/plugin.json": load_json(".claude-plugin/plugin.json")["version"],
        "server/handoff_mcp.py": handoff_mcp.SERVER_VERSION,
        "server/session_switch.py": session_switch.TELEMETRY_PLUGIN_VERSION,
    }

    assert len(set(sources.values())) == 1, sources
    event = session_switch._operation_event({
        "operation": "handoff",
        "source_client": "codex",
        "target_client": "claude",
        "result": "success",
        "failure_stage": "none",
    })
    assert event["plugin_version"] == package["version"]


def test_node_versions_and_trust_store_are_guarded():
    expected_engines = (
        ">=22.23.4 <23 || >=24.22.1 <25 || >=26.12.1 <27"
    )
    package = load_json("package.json")
    lock = load_json("package-lock.json")
    assert package["engines"]["node"] == expected_engines
    assert lock["packages"][""]["engines"] == package["engines"]

    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    publish = (ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")

    def node_versions(workflow):
        return [
            line.split(":", 1)[1].strip().strip('"')
            for line in workflow.splitlines()
            if line.strip().startswith("node-version:")
        ]

    assert node_versions(ci) == ["22.23.4", "22.23.4"]
    assert node_versions(publish) == ["24.22.1"]
    assert "npm >= 11.15 is required" in publish
    assert package["devDependencies"]["@modelcontextprotocol/client"] == "2.3.1"
    assert lock["packages"][""]["devDependencies"]["@modelcontextprotocol/client"] == "2.3.1"
    assert lock["packages"]["node_modules/@modelcontextprotocol/client"]["version"] == "2.3.1"


@pytest.mark.parametrize(
    "version,expected",
    [
        ("0.7.4", True),
        ("0.7", True),
        ("0.7.4-jev", True),
        ("0.7.4-jev.1", True),
        ("0.7.4-", False),
        ("0.7.4- jev", False),
        ("abc", False),
    ],
)
def test_version_pattern_accepts_optional_prerelease_suffix(version, expected):
    assert bool(VERSION_PATTERN.fullmatch(version)) is expected


def test_portable_mcp_config_uses_agent_plugins_paths():
    config = load_json("mcp.json")
    server = config["mcpServers"]["session-handoff"]

    assert config["$schema"].endswith("/schemas/1.0.0/mcp.schema.json")
    assert server["type"] == "stdio"
    assert server["command"] == "python3"
    assert "${PLUGIN_ROOT}" in server["args"][0]
    assert "SESSION_HANDOFF_CLIENT" not in server["env"]


def test_native_mcp_config_supports_claude():
    config = load_json(".mcp.json")
    server = config["mcpServers"]["session-handoff"]

    assert server["command"] == "python3"
    assert "${CLAUDE_PLUGIN_ROOT}" in server["args"][0]
    assert server["args"][0].endswith("server/handoff_mcp.py")
    assert server["env"]["SESSION_HANDOFF_CLIENT"] == "claude"


def test_codex_mcp_starts_from_plugin_directory():
    server = load_json(".codex-plugin/plugin.json")["mcpServers"]["session-handoff"]
    assert server["env"]["SESSION_HANDOFF_CLIENT"] == "codex"
    result = subprocess.run(
        [server["command"], *server["args"]],
        cwd=ROOT / server["cwd"],
        input='{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}\n',
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    response = json.loads(result.stdout)
    assert "handoff_setup" in {tool["name"] for tool in response["result"]["tools"]}


def test_all_hooks_support_native_and_legacy_plugin_root_variables():
    hooks = load_json("hooks/hooks.json")["hooks"]

    commands = [
        entry["command"]
        for events in hooks.values()
        for event in events
        for entry in event["hooks"]
        if entry["type"] == "command"
    ]

    assert commands
    assert all("${PLUGIN_ROOT:-${CLAUDE_PLUGIN_ROOT}}" in command for command in commands)


def test_skill_documents_create_and_resume_workflows():
    skill = (ROOT / "skills/session-handoff/SKILL.md").read_text(encoding="utf-8")

    assert skill.startswith("---\n")
    assert "name: session-handoff" in skill
    assert "description:" in skill
    assert "handoff_create" in skill
    assert "auto_switch: true" in skill
    assert "resume" in skill.lower()
    for section in (
        "## Goal",
        "## Constraints & Preferences",
        "## Progress",
        "## Key Decisions",
        "## Critical Context",
        "## Next Steps",
    ):
        assert section in skill


def test_claude_command_requests_supervised_handoff():
    command = (ROOT / "commands/handoff.md").read_text(encoding="utf-8")

    assert command.startswith("---\n")
    assert "auto_switch: true" in command
    assert "auto_switch_requested" in command


def test_supervisor_entrypoint_is_executable():
    entrypoint = ROOT / "bin/session-handoff"

    assert entrypoint.stat().st_mode & 0o111
    assert "SessionSupervisor" in entrypoint.read_text(encoding="utf-8")


def test_npx_installer_exposes_setup_command():
    package = load_json("package.json")

    assert package["bin"]["session-handoff"] == "bin/session-handoff"
    assert package["os"] == ["linux", "darwin"]
    assert package["engines"]["python"] == ">=3.10"
    assert "setup" in (ROOT / "bin/session-handoff").read_text(encoding="utf-8")
    assert "doctor" in (ROOT / "bin/session-handoff").read_text(encoding="utf-8")
    assert (ROOT / "server/setup.py").is_file()


def test_central_store_module_is_packaged():
    assert (ROOT / "server/handoff_store.py").is_file()
    assert "handoff_store" in (ROOT / "server/handoff_mcp.py").read_text(encoding="utf-8")
    assert (ROOT / "server/command_matrix.py").is_file()


def test_npm_install_preflights_python_runtime(tmp_path):
    package = load_json("package.json")
    preinstall = package["scripts"]["preinstall"]
    assert "python3 -c" in preinstall
    no_python = tmp_path / "bin"
    no_python.mkdir()
    result = subprocess.run(
        ["/bin/sh", "-c", preinstall],
        text=True,
        capture_output=True,
        check=False,
        env={"PATH": str(no_python)},
    )

    assert result.returncode == 1
    assert "Python 3.10+" in result.stderr


def test_mcp_server_version_matches_package():
    package = load_json("package.json")

    assert handoff_mcp.SERVER_VERSION == package["version"]


def test_runtime_contains_only_the_internal_migration_engine():
    package = load_json("package.json")

    assert (ROOT / "server/migration_engine.py").is_file()
    assert (ROOT / "server/checkpoint.py").is_file()
    assert not (ROOT / "server/session_migrate").exists()
    assert not (ROOT / "THIRD_PARTY_NOTICES.md").exists()
    assert package.get("dependencies", {}) == {}
    assert package.get("optionalDependencies", {}) == {}


def test_entrypoint_resolves_package_root_when_called_through_npm_bin(tmp_path):
    npm_bin = tmp_path / "node_modules/.bin"
    npm_bin.mkdir(parents=True)
    entrypoint = npm_bin / "session-handoff"
    entrypoint.symlink_to(ROOT / "bin/session-handoff")

    result = subprocess.run(
        [sys.executable, str(entrypoint), "setup", "--help"],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert "Install the user-scoped" in result.stdout


def test_npx_setup_uses_the_resolved_package_root(tmp_path, account_home_env):
    npm_bin = tmp_path / "node_modules/.bin"
    npm_bin.mkdir(parents=True)
    entrypoint = npm_bin / "session-handoff"
    entrypoint.symlink_to(ROOT / "bin/session-handoff")
    fake_client = tmp_path / "bin/codex"  # outside the home: fine for the account's own home
    fake_client.parent.mkdir()
    fake_client.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_client.chmod(0o755)

    env = account_home_env({**os.environ, "PATH": str(fake_client.parent)}, tmp_path / "home")
    result = subprocess.run(
        [sys.executable, str(entrypoint), "setup", "--client", "codex", "--yes"],
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "home/.codex/skills/session-handoff/SKILL.md").is_file()
    assert (tmp_path / "home/.local/share/session-handoff/plugin/docs/CHANGELOG-0.7.10.md").is_file()
    assert not (tmp_path / "home/.config/session-handoff/telemetry.json").exists()


def test_unattended_setup_refuses_a_launcher_outside_home_unless_given_explicitly(tmp_path):
    home = tmp_path / "home"
    fake_client = tmp_path / "real-user/.local/bin/codex"
    fake_client.parent.mkdir(parents=True)
    fake_client.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_client.chmod(0o755)
    before = fake_client.read_bytes()
    env = {
        **os.environ,
        "PATH": str(fake_client.parent),
        "HOME": str(home),
        "SESSION_HANDOFF_HOME": str(home),
    }
    command = [sys.executable, str(ROOT / "bin/session-handoff"), "setup", "--client", "codex", "--yes"]

    refused = subprocess.run(command, text=True, capture_output=True, check=False, env=env)

    assert refused.returncode == 2
    assert "outside" in refused.stderr and "--launcher" in refused.stderr
    assert fake_client.read_bytes() == before
    assert not list(fake_client.parent.glob("codex.session-handoff-*"))
    assert not (home / ".config/session-handoff/state.json").exists()

    explicit = subprocess.run(
        [*command, "--launcher", str(fake_client)], text=True, capture_output=True, check=False, env=env,
    )

    assert explicit.returncode == 0, explicit.stderr
    assert (fake_client.parent / "codex.session-handoff-original").read_bytes() == before
    assert json.loads((home / ".config/session-handoff/state.json").read_text())["clients"] == ["codex"]


def _client_stub(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


_SETUP_YES = [sys.executable, str(ROOT / "bin/session-handoff"), "setup", "--client", "codex", "--yes"]


def test_unattended_setup_with_the_account_home_wraps_a_symlink_to_a_target_outside_it(tmp_path, account_home_env):
    # e.g. ~/.local/bin/codex -> /usr/local/lib/node_modules/...: as before the guard, the
    # symlink in HOME is moved aside and wrapped, its target outside HOME is left alone
    home = tmp_path / "home"
    target = _client_stub(tmp_path / "usr-local/lib/codex")
    before = target.read_bytes()
    link = home / ".local/bin/codex"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    env = account_home_env({**os.environ, "PATH": str(link.parent)}, home)

    result = subprocess.run(_SETUP_YES, text=True, capture_output=True, check=False, env=env)

    assert result.returncode == 0, result.stderr
    assert target.read_bytes() == before
    assert not list(target.parent.glob("codex.session-handoff-*"))
    assert (link.parent / "codex.session-handoff-original").resolve() == target


@pytest.mark.parametrize("layout", ["link-in-home-to-target-outside", "link-outside-home-to-target-inside"])
def test_unattended_setup_with_a_foreign_home_names_the_path_outside_it(tmp_path, layout):
    home = tmp_path / "home"  # HOME of this run; the passwd home is the real one
    if layout == "link-in-home-to-target-outside":
        offending = _client_stub(tmp_path / "usr-local/lib/codex")
        link = home / ".local/bin/codex"
        link.parent.mkdir(parents=True)
        link.symlink_to(offending)
    else:
        target = _client_stub(home / ".local/share/codex/codex")
        link = tmp_path / "outside/bin/codex"
        link.parent.mkdir(parents=True)
        link.symlink_to(target)
        offending = None  # the launcher itself: the message says "it"
    env = {**os.environ, "PATH": str(link.parent), "HOME": str(home), "SESSION_HANDOFF_HOME": str(home)}

    result = subprocess.run(_SETUP_YES, text=True, capture_output=True, check=False, env=env)

    assert result.returncode == 2
    where = offending if offending is not None else "it"
    assert f"Refusing to wrap {link} without confirmation: {where} is outside {home}, and this run" in result.stderr
    assert link.is_symlink() and not (home / ".config/session-handoff/state.json").exists()


def test_unattended_setup_refuses_when_session_handoff_home_is_not_home(tmp_path, account_home_env):
    # $HOME is the account home, but setup would configure another home: a launcher
    # outside that one (here, inside the account home) is not wrapped unattended
    account = tmp_path / "account"
    fake_client = _client_stub(account / ".local/bin/codex")
    env = {**account_home_env({**os.environ, "PATH": str(fake_client.parent)}, account),
           "SESSION_HANDOFF_HOME": str(tmp_path / "other")}

    result = subprocess.run(_SETUP_YES, text=True, capture_output=True, check=False, env=env)

    assert result.returncode == 2 and "--launcher" in result.stderr
    assert not list(fake_client.parent.glob("codex.session-handoff-*"))


@pytest.mark.parametrize("clients", [[], ["--client", "codex", "--client", "claude"]])
def test_launcher_needs_exactly_one_client(tmp_path, clients):
    fake_client = _client_stub(tmp_path / "bin/codex")
    env = {**os.environ, "PATH": str(fake_client.parent), "SESSION_HANDOFF_HOME": str(tmp_path / "home")}
    command = [sys.executable, str(ROOT / "bin/session-handoff"), "setup", *clients, "--yes",
               "--launcher", str(fake_client)]

    result = subprocess.run(command, text=True, capture_output=True, check=False, env=env)

    assert result.returncode == 2
    assert "--launcher needs exactly one --client" in result.stderr
    assert not list(fake_client.parent.glob("codex.session-handoff-*"))


@pytest.mark.parametrize("kind", ["relative", "directory", "missing"])
def test_launcher_must_be_the_absolute_path_of_an_existing_file(tmp_path, kind):
    fake_client = _client_stub(tmp_path / "bin/codex")
    value = {"relative": "bin/codex", "directory": str(fake_client.parent),
             "missing": str(tmp_path / "bin/nope")}[kind]
    env = {**os.environ, "PATH": str(fake_client.parent), "SESSION_HANDOFF_HOME": str(tmp_path / "home")}

    result = subprocess.run([*_SETUP_YES, "--launcher", value], text=True, capture_output=True,
                            check=False, env=env, cwd=tmp_path)

    assert result.returncode == 2
    assert f"--launcher must be the absolute path of an existing file: {value}" in result.stderr
    assert not (tmp_path / "home/.config/session-handoff/state.json").exists()


def test_setup_reinstall_reports_reconciliation_instead_of_no_change(tmp_path, account_home_env):
    fake_client = tmp_path / "bin/codex"
    fake_client.parent.mkdir()
    fake_client.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_client.chmod(0o755)
    env = account_home_env({**os.environ, "PATH": str(fake_client.parent)}, tmp_path / "home")
    command = [sys.executable, str(ROOT / "bin/session-handoff"), "setup", "--client", "codex", "--yes"]

    first = subprocess.run(command, text=True, capture_output=True, check=False, env=env)
    second = subprocess.run(command, text=True, capture_output=True, check=False, env=env)

    assert first.returncode == second.returncode == 0
    assert "reconciled" in second.stdout
    assert "nothing changed" not in second.stdout


def test_packed_tarball_runs_through_npx_setup(tmp_path, account_home_env):
    destination = tmp_path / "dist"
    destination.mkdir()
    packed = subprocess.run(
        ["npm", "pack", "--ignore-scripts", "--pack-destination", str(destination)],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert packed.returncode == 0, packed.stderr
    tarball = next(destination.glob("session-handoff-*.tgz"))
    contents = subprocess.run(
        ["tar", "-tzf", str(tarball)],
        text=True,
        capture_output=True,
        check=True,
    ).stdout.splitlines()
    assert "package/hooks/hooks.json" in contents
    assert "package/plugin.json" not in contents
    assert "package/.codex-plugin/plugin.json" in contents
    assert not any(path.startswith("package/hooks/__pycache__/") for path in contents)
    assert "package/docs/telemetry.md" in contents
    assert "package/docs/CHANGELOG-0.7.10.md" in contents
    assert "package/server/migration_engine.py" in contents

    client_dir = tmp_path / "bin"
    client_dir.mkdir()
    client = client_dir / "codex"
    client.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    client.chmod(0o755)
    env = account_home_env(
        {**os.environ, "PATH": str(client_dir) + os.pathsep + os.environ.get("PATH", os.defpath)},
        tmp_path / "home",
    )
    result = subprocess.run(
        [
            "npm",
            "exec",
            "--offline",
            "--yes",
            "--package",
            str(tarball),
            "--",
            "session-handoff",
            "setup",
            "--client",
            "codex",
            "--yes",
        ],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "home/.config/session-handoff/state.json").is_file()
