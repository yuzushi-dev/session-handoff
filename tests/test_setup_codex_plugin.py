"""Plugin-aware Codex setup: launcher-only install, owned-copy removal, reduced payload, doctor."""

import importlib.util
import json
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import server.command_matrix as command_matrix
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
    """Gumi: plugin enabled, MCP user entry pointing into a checkout, SKILL.md plus a .bak."""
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


def test_setup_honors_codex_home_for_skill_and_plugin(tmp_path, monkeypatch):
    home, launcher = _codex_home(tmp_path)
    custom = tmp_path / "custom-codex"
    monkeypatch.setenv("CODEX_HOME", str(custom))
    _install(home, launcher, Runner())
    assert (custom / "skills/session-handoff/SKILL.md").is_file()
    assert not (home / ".codex/skills/session-handoff/SKILL.md").exists()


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


def test_onboarding_from_the_slim_codex_plugin_cache_installs_launcher_only(tmp_path, reduced_codex):
    home = tmp_path / "home"
    root = _payload_in_codex_cache(home, reduced_codex)
    bindir, log = home / "bin", tmp_path / "codex-calls.log"
    bindir.mkdir(parents=True)
    (bindir / "python3").symlink_to(sys.executable)
    real = _stub(tmp_path / "real/codex")
    (bindir / "codex").symlink_to(real)
    # a stand-in for the Codex CLI that records every `mcp ...` call it receives
    real.write_text(f"#!/bin/sh\necho \"$@\" >> {shlex.quote(str(log))}\necho 'codex-cli 0.173.0'\n")
    env = {
        "HOME": str(home), "SESSION_HANDOFF_HOME": str(home), "PATH": str(bindir),
        "PYTHONDONTWRITEBYTECODE": "1",
        # Codex hooks do not export CODEX_THREAD_ID, and a Codex started from a Claude
        # Code shell inherits this one: the payload, not the environment, names the host.
        "CLAUDE_CODE_SESSION_ID": "inherited-from-a-claude-shell",
    }
    code = (
        "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]);"
        "from server.onboarding import launcher_notice; print(launcher_notice(Path(sys.argv[1])))"
    )
    result = subprocess.run([sys.executable, "-I", "-c", code, str(root)], env=env, capture_output=True, text=True, check=True)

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


def _control_settings(monkeypatch, home: Path) -> list[str]:
    from server.session_switch import _with_control_path

    monkeypatch.setenv("SESSION_HANDOFF_HOME", str(home))
    args = _with_control_path("codex", ["resume", "abc"], home / "control.sock")
    return [args[index + 1] for index, value in enumerate(args) if value == "-c"]


def test_launcher_only_codex_gets_a_complete_mcp_override_not_a_transportless_table(tmp_path, monkeypatch):
    """Env-only `-c mcp_servers.session-handoff.env.*` without a command makes Codex 0.173
    exit with "invalid transport": the launcher-only wrapper would break `codex` entirely."""
    home = tmp_path / "home"
    enable_plugin(home)

    settings = _control_settings(monkeypatch, home)

    assert any(s.startswith("mcp_servers.session-handoff.env.SESSION_HANDOFF_CONTROL=") for s in settings)
    assert 'mcp_servers.session-handoff.command="python3"' in settings
    args = next(s for s in settings if s.startswith("mcp_servers.session-handoff.args="))
    assert json.loads(args.split("=", 1)[1]) == [str(PACKAGE / "server/handoff_mcp.py")]
    assert (home / ".codex/config.toml").read_text() == '[plugins."session-handoff@yuzushi"]\nenabled = true\n'


def test_control_overrides_are_unchanged_when_codex_has_its_own_mcp_entry_or_no_plugin(tmp_path, monkeypatch):
    home = tmp_path / "home"
    assert not any(".command" in s or ".args" in s for s in _control_settings(monkeypatch, home))  # no plugin

    enable_plugin(home)
    register_mcp(home, "/some/server/handoff_mcp.py")  # a user entry carries the transport
    assert not any(".command" in s or ".args" in s for s in _control_settings(monkeypatch, home))

    write_config(home, '[plugins."session-handoff@yuzushi"]\nenabled = true\n[mcp_servers.session-handoff]\nurl = "https://x/mcp"\n')
    assert not any(".command" in s or ".args" in s for s in _control_settings(monkeypatch, home))
