import json
from pathlib import Path

from server.migration import MigrationError
from server.session_switch import CONTROL_PATH_ENV, SessionSupervisor, write_migration_request
from server import telemetry


class FakeProcess:
    def __init__(self, returncode=None):
        self.returncode = returncode

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = 143

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = 137


def test_supervisor_migrates_after_stopping_source_and_resumes_target(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        '[mcp_servers.session-handoff]\ncommand = "python3"\n', encoding="utf-8"
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    calls = []
    migrated = []

    def fake_migrate(source, target, source_session_id, workspace, **kwargs):
        migrated.append((source, target, source_session_id, workspace, kwargs))
        return {
            "session_id": "target-id",
            "warnings": [],
            "dropped_events": {},
        }

    def fake_popen(argv, **kwargs):
        calls.append((argv, kwargs))
        process = FakeProcess()
        if len(calls) == 1:
            control = Path(kwargs["env"][CONTROL_PATH_ENV])
            write_migration_request(
                str(control),
                control.with_name("token").read_text(encoding="utf-8"),
                str(tmp_path),
                "claude",
                "codex",
                "source-id",
            )
        else:
            process.returncode = 0
        return process

    supervisor = SessionSupervisor(
        "claude",
        [],
        popen=fake_popen,
        sleep=lambda _: None,
        temp_dir=tmp_path / "control",
        client_executables={"claude": "claude", "codex": "codex"},
        migrate=fake_migrate,
    )

    assert supervisor.run() == 0
    assert migrated[0][0:4] == ("claude", "codex", "source-id", str(tmp_path))
    assert calls[0][0] == ["claude"]
    assert calls[1][0][0] == "codex"
    assert calls[1][0][-2:] == ["resume", "target-id"]
    assert calls[1][1]["cwd"] == str(tmp_path)
    assert calls[0][1]["env"]["SESSION_HANDOFF_CLIENT"] == "claude"
    assert calls[1][1]["env"]["SESSION_HANDOFF_CLIENT"] == "codex"
    assert "mcp_servers.session-handoff.env.SESSION_HANDOFF_CLIENT=\"codex\"" in calls[1][0]


def test_source_resumed_after_failed_target_launch_is_recorded_as_started(tmp_path):
    """The resumed source can live for hours: its journal must not say "launching"."""
    calls = []
    phases_while_resumed = []
    control_dir = tmp_path / "control"

    class Resumed(FakeProcess):
        def poll(self):
            journal = json.loads((control_dir / "transition.json").read_text(encoding="utf-8"))
            phases_while_resumed.append(journal["phase"])
            return 0

    def fake_popen(argv, **kwargs):
        calls.append(argv)
        if len(calls) == 1:
            control = Path(kwargs["env"][CONTROL_PATH_ENV])
            write_migration_request(
                str(control),
                control.with_name("token").read_text(encoding="utf-8"),
                str(tmp_path),
                "codex",
                "claude",
                "source-id",
            )
            return FakeProcess()
        if len(calls) == 2:
            raise OSError("target cannot start")
        return Resumed()

    supervisor = SessionSupervisor(
        "codex",
        [],
        popen=fake_popen,
        sleep=lambda _: None,
        temp_dir=control_dir,
        client_executables={"codex": "codex", "claude": "claude"},
        migrate=lambda *args, **kwargs: {"session_id": "target-id"},
    )

    assert supervisor.run() == 0
    assert calls[2][-2:] == ["resume", "source-id"]
    assert phases_while_resumed == ["source_fallback_started"]


def _migrate_then(tmp_path, after_request, *, phases):
    """Request a codex->claude migration, then drive the launches that follow."""
    control_dir = tmp_path / "control"
    calls = []

    def fake_popen(argv, **kwargs):
        calls.append(argv)
        control = Path(kwargs["env"][CONTROL_PATH_ENV])
        token = control.with_name("token").read_text(encoding="utf-8")
        if len(calls) == 1:
            write_migration_request(
                str(control), token, str(tmp_path), "codex", "claude", "source-id"
            )
            return FakeProcess()
        return after_request(len(calls), control, token, control_dir)

    supervisor = SessionSupervisor(
        "codex",
        [],
        popen=fake_popen,
        sleep=lambda _: None,
        temp_dir=control_dir,
        client_executables={"codex": "codex", "claude": "claude"},
        migrate=lambda *args, **kwargs: {"session_id": "target-id"},
    )
    status = supervisor.run()
    journal = json.loads((control_dir / "transition.json").read_text(encoding="utf-8"))
    return status, calls, journal


class _Recording(FakeProcess):
    def __init__(self, control_dir, phases, returncode=0):
        super().__init__(returncode)
        self.control_dir = control_dir
        self.phases = phases

    def poll(self):
        journal = json.loads((self.control_dir / "transition.json").read_text(encoding="utf-8"))
        self.phases.append(journal)
        return self.returncode


def test_source_resumed_after_target_exits_non_zero_is_recorded_as_started(tmp_path):
    phases = []

    def launches(count, control, token, control_dir):
        if count == 2:
            return FakeProcess(1)
        return _Recording(control_dir, phases)

    status, calls, _ = _migrate_then(tmp_path, launches, phases=phases)

    assert status == 0
    assert calls[2][-2:] == ["resume", "source-id"]
    assert [journal["phase"] for journal in phases] == ["source_fallback_started"]


def test_migration_journal_names_the_migrated_session(tmp_path):
    phases = []

    status, _, _ = _migrate_then(
        tmp_path,
        lambda count, control, token, control_dir: _Recording(control_dir, phases),
        phases=phases,
    )

    assert status == 0
    assert phases[0]["phase"] == "target_started"
    assert (phases[0]["target_client"], phases[0]["target_session_id"]) == ("claude", "target-id")


def test_clean_exit_after_a_rejected_request_still_closes_the_journal(tmp_path):
    class RejectedThenExit(FakeProcess):
        def __init__(self, control, token):
            super().__init__()
            self.control, self.token, self.polls = control, token, 0

        def poll(self):
            self.polls += 1
            if self.polls == 1:
                # The active client is claude: a codex->claude request is rejected.
                write_migration_request(
                    str(self.control), self.token, str(tmp_path), "codex", "claude", "again"
                )
                return None
            return None if self.control.exists() else 0

    status, _, journal = _migrate_then(
        tmp_path,
        lambda count, control, token, control_dir: RejectedThenExit(control, token),
        phases=[],
    )

    assert status == 0
    assert journal["phase"] == "completed"


def test_managed_child_pins_identity_when_registration_is_envless(tmp_path):
    calls = []

    def fake_popen(argv, **kwargs):
        calls.append((argv, kwargs))
        return FakeProcess(0)

    supervisor = SessionSupervisor(
        "claude",
        [],
        popen=fake_popen,
        temp_dir=tmp_path / "control",
        executable="claude",
    )

    assert supervisor.run() == 0
    assert calls[0][1]["env"]["SESSION_HANDOFF_CLIENT"] == "claude"


def test_supervisor_attempts_startup_flush(monkeypatch):
    calls = []
    monkeypatch.setattr(telemetry, "session_start_flush", lambda: calls.append(True))
    SessionSupervisor("codex", [], popen=lambda *_args, **_kwargs: None)
    assert calls == [True]


def test_supervisor_resumes_source_when_migration_fails(tmp_path):
    calls = []

    def fake_migrate(*args, **kwargs):
        raise MigrationError("fixture failure")

    def fake_popen(argv, **kwargs):
        calls.append((argv, kwargs))
        process = FakeProcess()
        if len(calls) == 1:
            control = Path(kwargs["env"][CONTROL_PATH_ENV])
            write_migration_request(
                str(control),
                control.with_name("token").read_text(encoding="utf-8"),
                str(tmp_path),
                "codex",
                "claude",
                "source-id",
            )
        else:
            process.returncode = 0
        return process

    supervisor = SessionSupervisor(
        "codex",
        [],
        popen=fake_popen,
        sleep=lambda _: None,
        temp_dir=tmp_path / "control",
        client_executables={"codex": "codex", "claude": "claude"},
        migrate=fake_migrate,
    )

    assert supervisor.run() == 0
    assert calls[0][0][0] == "codex"
    assert calls[1][0][0] == "codex"
    assert calls[1][0][-2:] == ["resume", "source-id"]
    assert calls[1][1]["cwd"] == str(tmp_path)
