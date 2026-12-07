import json
import os
import stat
import subprocess
import threading
import time
from pathlib import Path

from server import setup as _setup_impl
from server.compatibility import content_hash
from server.setup import SetupError, install_setup, restore_setup, setup_plan


def test_setup_plan_describes_user_scope_and_managed_launchers(tmp_path):
    plan = setup_plan(
        Path("/package"),
        tmp_path / "home",
        ["codex", "claude"],
        executable_paths={
            "codex": tmp_path / "home" / ".local/bin/codex",
            "claude": tmp_path / "home" / ".local/bin/claude",
        },
    )

    assert plan["bundle"] == str(tmp_path / "home" / ".local/share/session-handoff/plugin")
    assert plan["skills"]["codex"] == str(tmp_path / "home" / ".codex/skills/session-handoff/SKILL.md")
    assert plan["skills"]["claude"] == str(tmp_path / "home" / ".claude/skills/session-handoff/SKILL.md")
    assert plan["launchers"] == {
        "codex": str(tmp_path / "home" / ".local/bin/codex"),
        "claude": str(tmp_path / "home" / ".local/bin/claude"),
    }


def test_setup_installs_skill_mcp_registration_and_launcher(tmp_path):
    package = Path(__file__).parents[1]
    home = tmp_path / "home"
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    for client in ("codex", "claude"):
        original = bin_dir / client
        original.write_text(f'#!/bin/sh\nexec {client} "$@"\n', encoding="utf-8")
        original.chmod(0o755)

    calls = []

    def runner(argv):
        calls.append(argv)

    result = install_setup(
        package,
        home,
        ["codex", "claude"],
        executable_paths={client: bin_dir / client for client in ("codex", "claude")},
        runner=runner,
    )

    assert (home / ".codex/skills/session-handoff/SKILL.md").is_file()
    assert (home / ".claude/skills/session-handoff/SKILL.md").is_file()
    assert (home / ".local/share/session-handoff/plugin/server/handoff_mcp.py").is_file()
    assert stat.S_IMODE((home / ".local/share/session-handoff").stat().st_mode) == 0o700
    assert not (home / ".local/share/session-handoff/plugin/.git").exists()
    assert (bin_dir / "codex.session-handoff-original").is_file()
    assert (bin_dir / "claude.session-handoff-original").is_file()
    assert "run codex" in (bin_dir / "codex").read_text(encoding="utf-8")
    assert "run claude" in (bin_dir / "claude").read_text(encoding="utf-8")
    codex_add = next(call for call in calls if call[0].endswith("/codex") and call[1:4] == ["mcp", "add", "session-handoff"])
    claude_add = next(call for call in calls if call[0].endswith("/claude") and call[1:6] == ["mcp", "add", "--scope", "user", "session-handoff"])
    assert codex_add[4:6] == ["--env", "SESSION_HANDOFF_CLIENT=codex"]
    assert claude_add[6:8] == ["--env", "SESSION_HANDOFF_CLIENT=claude"]
    state = json.loads((home / ".config/session-handoff/state.json").read_text(encoding="utf-8"))
    assert state["clients"] == ["codex", "claude"]
    assert result["installed"] is True


def test_stage_bundle_only_copies_runtime_package_files(tmp_path):
    package = tmp_path / "package"
    bundle = tmp_path / "bundle"
    for name in ("bin", "commands", "server", "skills", "hooks", "docs", "scripts", "assets", ".claude-plugin", ".codex-plugin"):
        path = package / name
        path.mkdir(parents=True)
        (path / "kept.txt").write_text("kept", encoding="utf-8")
    for name in (".mcp.json", "mcp.json", "plugin.json", "package.json", "README.md", "LICENSE", "SECURITY.md", "TERMS.md"):
        (package / name).write_text("kept", encoding="utf-8")
    (package / "docs/telemetry.md").write_text("kept", encoding="utf-8")
    (package / "docs/compatibility.md").write_text("kept", encoding="utf-8")
    fixtures = package / "tests/compat/fixtures"
    fixtures.mkdir(parents=True)
    (fixtures / "kept.json").write_text("{}", encoding="utf-8")
    for name in ("benchmark/results", "benchmark/generated", ".sando", "notes"):
        path = package / name
        path.mkdir(parents=True)
        (path / "excluded.txt").write_text("excluded", encoding="utf-8")

    staging = _setup_impl._stage_bundle(package, bundle)

    assert (staging / "server/kept.txt").is_file()
    assert (staging / "scripts/kept.txt").is_file()
    assert (staging / "assets/kept.txt").is_file()
    assert (staging / "LICENSE").is_file()
    assert (staging / "tests/compat/fixtures/kept.json").is_file()
    assert (staging / "package.json").is_file()
    assert not (staging / "plugin.json").exists()
    assert not (staging / "benchmark").exists()
    assert not (staging / ".sando").exists()
    assert not (staging / "notes").exists()


def test_setup_is_idempotent_and_preserves_existing_skill(tmp_path):
    package = Path(__file__).parents[1]
    home = tmp_path / "home"
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    original = bin_dir / "codex"
    original.write_text("original", encoding="utf-8")
    calls = []

    install_setup(
        package,
        home,
        ["codex"],
        executable_paths={"codex": original},
        runner=calls.append,
    )
    first_skill = (home / ".codex/skills/session-handoff/SKILL.md").read_text(encoding="utf-8")

    result = install_setup(
        package,
        home,
        ["codex"],
        executable_paths={"codex": bin_dir / "codex"},
        runner=calls.append,
    )

    assert result["installed"] is True
    assert (home / ".codex/skills/session-handoff/SKILL.md").read_text(encoding="utf-8") == first_skill
    assert calls[1:] == [
        [str(bin_dir / "codex.session-handoff-original"), "mcp", "remove", "session-handoff"],
        [
            str(bin_dir / "codex.session-handoff-original"),
            "mcp",
            "add",
            "session-handoff",
            "--env",
            "SESSION_HANDOFF_CLIENT=codex",
            "--",
            "python3",
            str(home / ".local/share/session-handoff/plugin/server/handoff_mcp.py"),
        ],
    ]


def test_setup_refuses_to_overwrite_a_different_user_skill(tmp_path):
    package = Path(__file__).parents[1]
    skill = tmp_path / "home/.codex/skills/session-handoff/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("user-owned skill", encoding="utf-8")

    try:
        install_setup(
            package,
            tmp_path / "home",
            ["codex"],
            executable_paths={"codex": tmp_path / "home/.local/bin/codex"},
            runner=lambda _: None,
        )
    except SetupError as exc:
        assert "user-owned" in str(exc)
    else:
        raise AssertionError("setup must not overwrite an existing user skill")


def test_managed_launcher_forwards_host_help_flag(tmp_path):
    package = Path(__file__).parents[1]
    home = tmp_path / "home"
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    codex_config = home / ".codex/config.toml"
    codex_config.parent.mkdir(parents=True)
    codex_config.write_text('[mcp_servers.session-handoff]\ncommand = "python3"\n', encoding="utf-8")
    seen = tmp_path / "args.json"
    original = bin_dir / "codex"
    original.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(seen)!r}).write_text(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    original.chmod(0o755)
    runner = lambda _: None

    install_setup(
        package,
        home,
        ["codex"],
        executable_paths={"codex": original},
        runner=runner,
    )

    result = subprocess.run(
        [str(bin_dir / "codex"), "--help"],
        env={**os.environ, "HOME": str(home)},
        check=False,
    )

    assert result.returncode == 0
    args = json.loads(seen.read_text(encoding="utf-8"))
    assert args[-1] == "--help"
    assert args[0] == "-c"
    assert "mcp_servers.session-handoff.env.SESSION_HANDOFF_CONTROL=" in args[1]


def test_setup_refreshes_the_persistent_bundle_on_reinstall(tmp_path):
    package = Path(__file__).parents[1]
    home = tmp_path / "home"
    original = home / ".local/bin/codex"
    original.parent.mkdir(parents=True)
    original.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    original.chmod(0o755)
    calls = []

    install_setup(
        package,
        home,
        ["codex"],
        executable_paths={"codex": original},
        runner=calls.append,
    )
    bundle_entrypoint = home / ".local/share/session-handoff/plugin/bin/session-handoff"
    bundle_entrypoint.write_text("stale", encoding="utf-8")

    install_setup(
        package,
        home,
        ["codex"],
        executable_paths={"codex": home / ".local/bin/codex"},
        runner=calls.append,
    )

    assert bundle_entrypoint.read_text(encoding="utf-8") == (package / "bin/session-handoff").read_text(encoding="utf-8")
    assert calls[1][0].endswith("codex.session-handoff-original")
    assert calls[1][1:] == ["mcp", "remove", "session-handoff"]
    assert calls[2][0].endswith("codex.session-handoff-original")
    assert calls[2][1:4] == ["mcp", "add", "session-handoff"]
    assert calls[2][4:6] == ["--env", "SESSION_HANDOFF_CLIENT=codex"]


def test_setup_bundle_preserves_the_distributed_package_identity(tmp_path):
    package = Path(__file__).parents[1]
    home = tmp_path / "home"
    executable = home / ".local/bin/codex"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o755)

    install_setup(
        package,
        home,
        ["codex"],
        executable_paths={"codex": executable},
        runner=lambda _argv: None,
    )

    assert content_hash(home / ".local/share/session-handoff/plugin") == content_hash(package)


def test_setup_rolls_back_all_changes_when_mcp_registration_fails(tmp_path):
    package = Path(__file__).parents[1]
    home = tmp_path / "home"
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    originals = {}
    for client in ("codex", "claude"):
        original = bin_dir / client
        original.write_text(f"{client}-original", encoding="utf-8")
        original.chmod(0o755)
        originals[client] = original
    calls = []

    def runner(argv):
        calls.append(argv)
        if argv[0].endswith("claude"):
            raise RuntimeError("MCP unavailable")

    try:
        install_setup(
            package,
            home,
            ["codex", "claude"],
            executable_paths=originals,
            runner=runner,
        )
    except RuntimeError:
        pass
    else:
        raise AssertionError("setup failure must be propagated")

    assert originals["codex"].read_text(encoding="utf-8") == "codex-original"
    assert originals["claude"].read_text(encoding="utf-8") == "claude-original"
    assert not (bin_dir / "codex.session-handoff-original").exists()
    assert not (home / ".config/session-handoff/state.json").exists()
    assert not (home / ".codex/skills/session-handoff/SKILL.md").exists()
    assert not (home / ".claude/skills/session-handoff/SKILL.md").exists()


def test_setup_rollback_removes_a_prior_mcp_registration_before_launcher_move(tmp_path):
    package = Path(__file__).parents[1]
    home = tmp_path / "home"
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    originals = {}
    for client in ("codex", "claude"):
        original = bin_dir / client
        original.write_text(f"{client}-original", encoding="utf-8")
        original.chmod(0o755)
        originals[client] = original
    calls = []

    def runner(argv):
        calls.append(argv)
        if argv[0].endswith("claude") and argv[2] == "add":
            raise RuntimeError("MCP unavailable")

    try:
        install_setup(
            package,
            home,
            ["codex", "claude"],
            executable_paths=originals,
            runner=runner,
        )
    except RuntimeError:
        pass

    assert calls[-1] == [str(originals["codex"]), "mcp", "remove", "session-handoff"]


def test_setup_rollback_removes_mcp_using_the_original_executable(tmp_path, monkeypatch):
    package = Path(__file__).parents[1]
    home = tmp_path / "home"
    launcher = home / ".local/bin/codex"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("codex-original", encoding="utf-8")
    launcher.chmod(0o755)
    calls = []

    def fail_state(*_args, **_kwargs):
        raise OSError("state write failed")

    monkeypatch.setattr(_setup_impl, "_write_json", fail_state)
    try:
        install_setup(
            package,
            home,
            ["codex"],
            executable_paths={"codex": launcher},
            runner=calls.append,
        )
    except OSError:
        pass
    else:
        raise AssertionError("state failure must be propagated")

    assert calls[-1] == [str(launcher), "mcp", "remove", "session-handoff"]


def test_setup_can_add_a_second_client_after_the_first(tmp_path):
    package = Path(__file__).parents[1]
    home = tmp_path / "home"
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    codex = bin_dir / "codex"
    claude = bin_dir / "claude"
    codex.write_text("codex-original", encoding="utf-8")
    claude.write_text("claude-original", encoding="utf-8")
    codex.chmod(0o755)
    claude.chmod(0o755)
    calls = []

    install_setup(package, home, ["codex"], executable_paths={"codex": codex}, runner=calls.append)
    install_setup(
        package,
        home,
        ["codex", "claude"],
        executable_paths={"codex": codex, "claude": claude},
        runner=calls.append,
    )

    assert (bin_dir / "codex.session-handoff-original").read_text(encoding="utf-8") == "codex-original"
    assert (bin_dir / "claude.session-handoff-original").read_text(encoding="utf-8") == "claude-original"
    assert json.loads((home / ".config/session-handoff/state.json").read_text(encoding="utf-8"))["clients"] == ["codex", "claude"]
    assert len(calls) == 4
    assert calls[1][1:] == ["mcp", "remove", "session-handoff"]
    assert calls[2][1:4] == ["mcp", "add", "session-handoff"]
    assert calls[3][1:6] == ["mcp", "add", "--scope", "user", "session-handoff"]


def test_setup_reports_corrupt_state_as_a_setup_error(tmp_path):
    package = Path(__file__).parents[1]
    home = tmp_path / "home"
    state = home / ".config/session-handoff/state.json"
    state.parent.mkdir(parents=True)
    state.write_text("not-json", encoding="utf-8")

    try:
        install_setup(
            package,
            home,
            ["codex"],
            executable_paths={"codex": home / ".local/bin/codex"},
            runner=lambda _: None,
        )
    except SetupError as exc:
        assert "state" in str(exc)
    else:
        raise AssertionError("corrupt state must be actionable")


def test_setup_rejects_persisted_paths_outside_launcher_scope(tmp_path):
    package = Path(__file__).parents[1]
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    launcher = outside / "codex"
    backup = outside / "codex.session-handoff-original"
    outside.mkdir()
    launcher.write_text("outside launcher", encoding="utf-8")
    backup.write_text("outside backup", encoding="utf-8")
    state_path = home / ".config/session-handoff/state.json"
    state_path.parent.mkdir(parents=True)
    state_path.write_text(
        json.dumps(
            {
                "version": 2,
                "bundle": str(outside / "plugin"),
                "clients": ["codex"],
                "launchers": {"codex": str(launcher)},
                "backups": {"codex": str(backup)},
                "targets": {"codex": str(backup)},
                "skill_hashes": {"codex": "unused"},
            }
        ),
        encoding="utf-8",
    )

    try:
        install_setup(
            package,
            home,
            ["codex"],
            executable_paths={"codex": home / ".local/bin/codex"},
            runner=lambda _: None,
        )
    except SetupError:
        pass
    else:
        raise AssertionError("setup must reject persisted paths outside its scope")

    assert launcher.read_text(encoding="utf-8") == "outside launcher"
    assert backup.read_text(encoding="utf-8") == "outside backup"
    assert not (outside / "codex.session-handoff-active").exists()


def test_restore_rejects_persisted_paths_outside_launcher_scope(tmp_path):
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    launcher = outside / "codex"
    backup = outside / "codex.session-handoff-original"
    bundle = outside / "plugin"
    outside.mkdir()
    launcher.write_text(
        "#!/bin/sh\n"
        "exec python3 /safe/session-handoff run codex --executable /safe/codex \"$@\"\n",
        encoding="utf-8",
    )
    backup.write_text("outside backup", encoding="utf-8")
    bundle.mkdir()
    marker = bundle / "marker"
    marker.write_text("outside bundle", encoding="utf-8")
    state_path = home / ".config/session-handoff/state.json"
    state_path.parent.mkdir(parents=True)
    state_path.write_text(
        json.dumps(
            {
                "version": 2,
                "bundle": str(bundle),
                "clients": ["codex"],
                "launchers": {"codex": str(launcher)},
                "backups": {"codex": str(backup)},
                "targets": {"codex": str(backup)},
                "skill_hashes": {"codex": "unused"},
            }
        ),
        encoding="utf-8",
    )

    try:
        restore_setup(home, runner=lambda _: None)
    except SetupError:
        pass
    else:
        raise AssertionError("restore must reject persisted paths outside its scope")

    assert launcher.read_text(encoding="utf-8").startswith("#!/bin/sh\n")
    assert backup.read_text(encoding="utf-8") == "outside backup"
    assert marker.read_text(encoding="utf-8") == "outside bundle"


def test_setup_rewraps_a_client_symlink_replaced_by_an_update(tmp_path):
    package = Path(__file__).parents[1]
    home = tmp_path / "home"
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    first = tmp_path / "codex-v1"
    second = tmp_path / "codex-v2"
    first.write_text("v1", encoding="utf-8")
    second.write_text("v2", encoding="utf-8")
    launcher = bin_dir / "codex"
    launcher.symlink_to(first)
    calls = []

    install_setup(package, home, ["codex"], executable_paths={"codex": launcher}, runner=calls.append)
    launcher.unlink()
    launcher.symlink_to(second)
    install_setup(package, home, ["codex"], executable_paths={"codex": launcher}, runner=calls.append)

    content = launcher.read_text(encoding="utf-8")
    assert "session-handoff-active" in content
    assert (bin_dir / "codex.session-handoff-original").is_symlink()
    assert len(calls) == 3
    assert calls[1][1:] == ["mcp", "remove", "session-handoff"]
    assert calls[2][1:4] == ["mcp", "add", "session-handoff"]


def test_restore_setup_returns_the_original_launcher_and_removes_managed_files(tmp_path):
    package = Path(__file__).parents[1]
    home = tmp_path / "home"
    launcher = home / ".local/bin/codex"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("original", encoding="utf-8")
    launcher.chmod(0o755)
    calls = []

    install_setup(package, home, ["codex"], executable_paths={"codex": launcher}, runner=calls.append)
    result = restore_setup(home, runner=calls.append)

    assert result["restored"] is True
    assert launcher.read_text(encoding="utf-8") == "original"
    assert not (home / ".config/session-handoff/state.json").exists()
    assert not (home / ".local/share/session-handoff/plugin").exists()
    assert not (home / ".codex/skills/session-handoff/SKILL.md").exists()
    assert calls[-1] == [str(launcher.with_name("codex.session-handoff-original")), "mcp", "remove", "session-handoff"]


def test_restore_setup_removes_only_requested_client_and_preserves_shared_setup(tmp_path):
    package = Path(__file__).parents[1]
    home = tmp_path / "home"
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    executables = {}
    for client in ("codex", "claude"):
        executable = bin_dir / client
        executable.write_text(f"{client}-original", encoding="utf-8")
        executable.chmod(0o755)
        executables[client] = executable

    install_setup(
        package,
        home,
        ["codex", "claude"],
        executable_paths=executables,
        runner=lambda _argv: None,
    )
    state_path = home / ".config/session-handoff/state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["installation_id"] = "a" * 32
    state_path.write_text(json.dumps(state), encoding="utf-8")
    calls = []

    result = restore_setup(home, clients=["codex"], runner=calls.append)

    assert result == {
        "restored": True,
        "already_clean": False,
        "clients": ["codex"],
        "remaining_clients": ["claude"],
        "installation_id": None,
    }
    assert executables["codex"].read_text(encoding="utf-8") == "codex-original"
    assert "run claude" in executables["claude"].read_text(encoding="utf-8")
    assert not (home / ".codex/skills/session-handoff/SKILL.md").exists()
    assert (home / ".claude/skills/session-handoff/SKILL.md").is_file()
    assert (home / ".local/share/session-handoff/plugin").is_dir()
    remaining = json.loads(state_path.read_text(encoding="utf-8"))
    assert remaining["clients"] == ["claude"]
    assert remaining["installation_id"] == "a" * 32
    assert set(remaining["launchers"]) == {"claude"}
    assert calls == [
        [str(bin_dir / "codex.session-handoff-original"), "mcp", "remove", "session-handoff"]
    ]


def test_concurrent_install_setup_for_two_clients_does_not_clobber_state(tmp_path):
    # Without a lock around the read-modify-write of state.json, two
    # install_setup() calls racing for different clients each read an empty
    # "managed" list and each write back only their own single client: the
    # second writer clobbers the first's registration even though both
    # install_setup() calls reported success.
    package = Path(__file__).parents[1]
    home = tmp_path / "home"
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    codex, claude = bin_dir / "codex", bin_dir / "claude"
    codex.write_text("codex-original", encoding="utf-8")
    claude.write_text("claude-original", encoding="utf-8")
    codex.chmod(0o755)
    claude.chmod(0o755)

    codex_started = threading.Event()
    errors = []

    def slow_runner(_argv):
        codex_started.set()
        time.sleep(0.3)

    def run_codex():
        try:
            install_setup(package, home, ["codex"], executable_paths={"codex": codex}, runner=slow_runner)
        except Exception as exc:  # pragma: no cover - surfaced via `errors`
            errors.append(exc)

    def run_claude():
        try:
            install_setup(package, home, ["claude"], executable_paths={"claude": claude}, runner=lambda _argv: None)
        except Exception as exc:  # pragma: no cover - surfaced via `errors`
            errors.append(exc)

    codex_thread = threading.Thread(target=run_codex)
    codex_thread.start()
    assert codex_started.wait(timeout=5)
    claude_thread = threading.Thread(target=run_claude)
    claude_thread.start()
    codex_thread.join(timeout=5)
    claude_thread.join(timeout=5)

    assert errors == []
    state = json.loads((home / ".config/session-handoff/state.json").read_text(encoding="utf-8"))
    assert set(state["clients"]) == {"codex", "claude"}
