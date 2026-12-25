import contextlib
import io
import json
import os
import re
import shlex
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

from server.session_switch import (
    CONTROL_PATH_ENV,
    CONTROL_TOKEN_ENV,
    SessionSupervisor,
    _reconcile_claude_target,
    _operation_event,
    _fresh_session_args,
    _telemetry_notice,
    handoff_prompt,
    write_migration_request,
    write_switch_request,
    _read_switch_request,
)
import server.session_switch as session_switch
import server.telemetry as telemetry
from server import handoff_store


@pytest.mark.parametrize(
    ("path", "ref", "expected"),
    [
        (
            "handoffs/feature.md",
            None,
            'Resume task: call handoff_read(workspace="/workspace", path="handoffs/feature.md") and proceed with the next steps. Do not create a new handoff.',
        ),
        (
            None,
            "handoff://project/id",
            'Resume task: call handoff_read(workspace="/workspace", ref="handoff://project/id") and proceed with the next steps. Do not create a new handoff.',
        ),
    ],
)
def test_handoff_prompt_has_exact_resume_copy(path, ref, expected):
    prompt = handoff_prompt("/workspace", path, ref)

    assert prompt == expected
    assert "\n" not in prompt


def test_handoff_prompt_escapes_values_without_newlines():
    prompt = handoff_prompt('workspace\\root\n"quoted"', 'legacy\n"name"')

    assert prompt == (
        'Resume task: call handoff_read(workspace="workspace\\\\root\\n\\"quoted\\"", '
        'path="legacy\\n\\"name\\"") and proceed with the next steps. '
        'Do not create a new handoff.'
    )
    assert "\n" not in prompt


def test_draft_relaunch_removes_non_interactive_client_modes():
    assert _fresh_session_args(
        "codex",
        ["exec", "--ephemeral", "--json", "original prompt"],
        interactive=True,
    ) == []
    assert _fresh_session_args(
        "codex",
        ["exec", "review", "--uncommitted"],
        interactive=True,
    ) == []
    assert _fresh_session_args(
        "codex",
        ["review", "--uncommitted"],
        interactive=True,
    ) == []
    assert _fresh_session_args(
        "codex",
        ["fork", "session-id"],
        interactive=True,
    ) == []
    assert _fresh_session_args(
        "codex",
        ["--profile", "exec", "--cd", "e"],
        interactive=True,
    ) == ["--profile", "exec", "--cd", "e"]
    assert _fresh_session_args(
        "claude",
        ["-p", "--output-format", "json", "--json-schema", "schema.json", "original prompt"],
        interactive=True,
    ) == []


def test_supervisor_prefills_relaunch_without_submitting_prompt(tmp_path):
    handoff = tmp_path / "handoffs" / "feature.md"
    handoff.parent.mkdir()
    handoff.write_text("handoff", encoding="utf-8")
    result = tmp_path / "result.json"
    host = tmp_path / "fake_host.py"
    host.write_text(
        "import json\n"
        "import os\n"
        "import sys\n"
        "import time\n"
        "import tty\n"
        "from pathlib import Path\n"
        "time.sleep(0.5)\n"
        "tty.setraw(sys.stdin.fileno())\n"
        "draft = os.read(sys.stdin.fileno(), 4096).decode()\n"
        "Path(sys.argv[1]).write_text(json.dumps({\n"
        "    'argv': sys.argv[1:],\n"
        "    'draft': draft,\n"
        "}), encoding='utf-8')\n",
        encoding="utf-8",
    )

    class InitialProcess:
        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 143

        def kill(self):
            pass

    def fake_popen(argv, **kwargs):
        control = Path(kwargs["env"][CONTROL_PATH_ENV])
        write_switch_request(
            str(control),
            control.with_name("token").read_text(encoding="utf-8"),
            str(tmp_path),
            "handoffs/feature.md",
        )
        return InitialProcess()

    supervisor = SessionSupervisor(
        "claude",
        [str(host), str(result)],
        popen=fake_popen,
        sleep=lambda seconds: time.sleep(seconds),
        temp_dir=tmp_path / "control",
        executable=sys.executable,
        draft=True,
    )

    assert supervisor.run() == 0
    payload = json.loads(result.read_text(encoding="utf-8"))
    assert payload["argv"] == [str(result)]
    assert payload["draft"] == handoff_prompt(str(tmp_path), "handoffs/feature.md")


def test_write_switch_request_is_consumed_by_supervisor(tmp_path):
    handoff = tmp_path / "handoffs" / "feature.md"
    handoff.parent.mkdir()
    handoff.write_text("## Goal\nContinue\n", encoding="utf-8")

    calls = []

    class FakeProcess:
        def __init__(self, argv):
            self.argv = argv
            self.returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = 143

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.returncode = 137

    def fake_popen(argv, **kwargs):
        calls.append((argv, kwargs))
        process = FakeProcess(argv)
        if len(calls) == 1:
            write_switch_request(
                kwargs["env"][CONTROL_PATH_ENV],
                Path(kwargs["env"][CONTROL_PATH_ENV]).with_name("token").read_text(encoding="utf-8"),
                str(tmp_path),
                "handoffs/feature.md",
            )
        else:
            process.returncode = 0
        return process

    supervisor = SessionSupervisor(
        "claude",
        ["--plugin-dir", "/plugin"],
        popen=fake_popen,
        sleep=lambda _: None,
        temp_dir=tmp_path / "control",
        executable="claude",
        draft=False,
    )

    assert supervisor.run() == 0
    assert calls[0][0] == ["claude", "--plugin-dir", "/plugin"]
    assert calls[1][0][:3] == ["claude", "--plugin-dir", "/plugin"]
    assert calls[1][0][-1] == handoff_prompt(str(tmp_path), "handoffs/feature.md")


def test_write_switch_request_rejects_invalid_handoff(tmp_path):
    control = tmp_path / "request.json"
    token = "token"

    try:
        write_switch_request(str(control), token, str(tmp_path), "missing.md")
    except ValueError as exc:
        assert "handoff file" in str(exc)
    else:
        raise AssertionError("missing handoff must not trigger a session switch")


def test_write_switch_request_accepts_only_numeric_telemetry_summary(tmp_path):
    handoff = tmp_path / "handoff.md"
    handoff.write_text("handoff", encoding="utf-8")
    control = tmp_path / "request.json"

    write_switch_request(
        str(control),
        "token",
        str(tmp_path),
        "handoff.md",
        telemetry_summary={"handoff_bytes": 12, "redacted_count": 1},
    )

    assert json.loads(control.read_text(encoding="utf-8"))["telemetry"] == {
        "handoff_bytes": 12,
        "redacted_count": 1,
    }

    with pytest.raises(ValueError, match="numeric"):
        write_switch_request(
            str(control),
            "token",
            str(tmp_path),
            "handoff.md",
            telemetry_summary={"path": "/sensitive/path"},
        )


def test_supervisor_without_request_returns_child_status(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        '[mcp_servers.session-handoff]\ncommand = "python3"\n', encoding="utf-8"
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    calls = []

    class Process:
        def poll(self):
            return 7

    def fake_popen(argv, **kwargs):
        calls.append(argv)
        return Process()

    supervisor = SessionSupervisor(
        "codex",
        [],
        popen=fake_popen,
        sleep=lambda _: None,
        temp_dir=tmp_path / "control",
        executable="codex",
    )

    assert supervisor.run() == 7
    assert calls[0][0] == "codex"
    assert calls[0][1] == "-c"
    assert "mcp_servers.session-handoff.env.SESSION_HANDOFF_CONTROL=" in calls[0][2]


def test_supervisor_repairs_codex_launcher_replaced_by_updater(tmp_path):
    launcher = tmp_path / "bin/codex"
    active = tmp_path / "bin/codex.session-handoff-active"
    replacement = tmp_path / "bin/codex-0.151.0"
    launcher.parent.mkdir()
    replacement.write_bytes(b"\x7fELF new codex")
    active.symlink_to(replacement)
    launcher.write_text(
        "#!/bin/sh\n"
        f"exec python3 /session-handoff run codex --executable {active} \"$@\"\n",
        encoding="utf-8",
    )

    class Process:
        def __init__(self):
            self.polls = 0

        def poll(self):
            self.polls += 1
            if self.polls == 1:
                launcher.unlink()
                launcher.symlink_to(replacement)
                return None
            return 17

    process = Process()
    supervisor = SessionSupervisor(
        "codex",
        [],
        popen=lambda *args, **kwargs: process,
        sleep=lambda _: None,
        temp_dir=tmp_path / "control",
        executable=str(active),
    )

    assert supervisor.run() == 17
    assert not launcher.is_symlink()
    assert "session-handoff run codex" in launcher.read_text(encoding="utf-8")


def test_supervisor_does_not_mutate_intact_codex_launcher(tmp_path):
    launcher = tmp_path / "bin/codex"
    active = tmp_path / "bin/codex.session-handoff-active"
    launcher.parent.mkdir()
    active.write_text("codex", encoding="utf-8")
    launcher.write_text(
        "#!/bin/sh\nexec python3 /session-handoff run codex --executable "
        f"{active} \"$@\"\n",
        encoding="utf-8",
    )
    original = launcher.read_bytes()

    class Process:
        def poll(self):
            return 0

    supervisor = SessionSupervisor(
        "codex", [], popen=lambda *args, **kwargs: Process(), sleep=lambda _: None,
        temp_dir=tmp_path / "control", executable=str(active),
    )

    assert supervisor.run() == 0
    assert launcher.read_bytes() == original


def test_supervisor_repairs_claude_launcher_replaced_by_updater(tmp_path):
    launcher = tmp_path / "bin/claude"
    active = tmp_path / "bin/claude.session-handoff-active"
    replacement = tmp_path / "bin/claude-1.0"
    launcher.parent.mkdir()
    replacement.write_bytes(b"\x7fELF new claude")
    active.symlink_to(replacement)
    launcher.write_text(
        "#!/bin/sh\nexec python3 /session-handoff run claude --executable "
        f"{active} \"$@\"\n",
        encoding="utf-8",
    )

    class Process:
        def __init__(self):
            self.done = False

        def poll(self):
            if not self.done:
                self.done = True
                launcher.unlink()
                launcher.symlink_to(replacement)
                return None
            return 19

    supervisor = SessionSupervisor(
        "claude", [], popen=lambda *args, **kwargs: Process(), sleep=lambda _: None,
        temp_dir=tmp_path / "control", executable=str(active),
    )

    assert supervisor.run() == 19
    assert not launcher.is_symlink()
    assert "session-handoff run claude" in launcher.read_text(encoding="utf-8")


def test_supervisor_reconciles_claude_version_target_after_update(tmp_path):
    versions = tmp_path / ".local/share/claude/versions"
    versions.mkdir(parents=True)
    old = versions / "2.1.233"
    newest = versions / "2.1.251"
    old.write_text("#!/bin/sh\nprintf '%s\\n' '2.1.233 (Claude Code)'\n", encoding="utf-8")
    newest.write_text("#!/bin/sh\nprintf '%s\\n' '2.1.251 (Claude Code)'\n", encoding="utf-8")
    old.chmod(0o755)
    newest.chmod(0o755)
    target = tmp_path / "bin/claude.session-handoff-original"
    launcher = tmp_path / "bin/claude"
    target.parent.mkdir(exist_ok=True)
    target.symlink_to(old)
    launcher.write_text(
        "#!/bin/sh\nexec python3 /session-handoff run claude --executable "
        f"{target} \"$@\"\n",
        encoding="utf-8",
    )

    class Process:
        def poll(self):
            return 0

    supervisor = SessionSupervisor(
        "claude", [], popen=lambda *args, **kwargs: Process(), sleep=lambda _: None,
        temp_dir=tmp_path / "control", executable=str(target),
    )

    assert supervisor.run() == 0
    assert target.resolve() == newest


def test_claude_target_validation_stops_at_newest_valid_candidate(monkeypatch, tmp_path):
    versions = tmp_path / ".local/share/claude/versions"
    versions.mkdir(parents=True)
    old = versions / "2.1.233"
    newest = versions / "2.1.251"
    next_newest = versions / "2.1.250"
    for path in (old, newest, next_newest):
        path.write_text("#!/bin/sh\n", encoding="utf-8")
        path.chmod(0o755)
    target = tmp_path / "bin/claude.session-handoff-original"
    launcher = tmp_path / "bin/claude"
    target.parent.mkdir(exist_ok=True)
    target.symlink_to(old)
    wrapper = "#!/bin/sh\nexec python3 /session-handoff run claude\n"
    launcher.write_text(wrapper, encoding="utf-8")
    calls = []

    def run(argv, **kwargs):
        calls.append(argv[0])
        return type("Result", (), {"stdout": "2.1.251 (Claude Code)"})()

    monkeypatch.setattr(session_switch.subprocess, "run", run)
    _reconcile_claude_target(str(target), launcher, wrapper)

    assert calls == [str(newest)]
    assert target.resolve() == newest


def test_supervisor_keeps_exit_code_when_launcher_repair_fails(monkeypatch, tmp_path, capsys):
    launcher = tmp_path / "bin/codex"
    active = tmp_path / "bin/codex.session-handoff-active"
    replacement = tmp_path / "bin/codex-0.151.0"
    launcher.parent.mkdir()
    replacement.write_text("new codex", encoding="utf-8")
    active.symlink_to(replacement)
    launcher.write_text(
        "#!/bin/sh\nexec python3 /session-handoff run codex --executable "
        f"{active} \"$@\"\n",
        encoding="utf-8",
    )

    class Process:
        def __init__(self):
            self.done = False

        def poll(self):
            if not self.done:
                self.done = True
                launcher.unlink()
                launcher.symlink_to(replacement)
                return None
            return 23

    monkeypatch.setattr(session_switch.os, "replace", lambda *args: (_ for _ in ()).throw(OSError("locked")))
    supervisor = SessionSupervisor(
        "codex", [], popen=lambda *args, **kwargs: Process(), sleep=lambda _: None,
        temp_dir=tmp_path / "control", executable=str(active),
    )

    assert supervisor.run() == 23
    assert launcher.is_symlink()
    assert "launcher repair failed" in capsys.readouterr().err


def test_supervisor_records_handoff_success_after_target_terminal_state(monkeypatch, tmp_path):
    handoff = tmp_path / "handoff.md"
    handoff.write_text("handoff", encoding="utf-8")
    summaries = []
    monkeypatch.setattr(session_switch, "record_terminal_outcome", summaries.append)
    calls = []

    class Process:
        def __init__(self):
            self.returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = 143

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.returncode = 137

    def fake_popen(argv, **kwargs):
        calls.append(argv)
        process = Process()
        if len(calls) == 1:
            control = Path(kwargs["env"][CONTROL_PATH_ENV])
            write_switch_request(
                str(control),
                control.with_name("token").read_text(encoding="utf-8"),
                str(tmp_path),
                handoff.name,
                telemetry_summary={"handoff_bytes": 42, "redacted_count": 2},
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
        executable="codex",
        draft=False,
    )

    assert supervisor.run() == 0
    assert len(summaries) == 1
    assert summaries[0] == {
        "operation": "handoff",
        "source_client": "codex",
        "target_client": "codex",
        "result": "success",
        "failure_stage": "none",
        "handoff_bytes": 42,
        "redacted_count": 2,
        "dropped_events": 0,
        "normalized_fields": 0,
        "duration_seconds": summaries[0]["duration_seconds"],
    }
    assert summaries[0]["duration_seconds"] >= 0


def test_supervisor_consumes_repeated_switch_request_once(tmp_path):
    handoff = tmp_path / "handoff.md"
    handoff.write_text("handoff", encoding="utf-8")
    calls = []
    request_text = None

    class Process:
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

    def fake_popen(argv, **kwargs):
        nonlocal request_text
        calls.append(argv)
        control = Path(kwargs["env"][CONTROL_PATH_ENV])
        if len(calls) == 1:
            write_switch_request(
                str(control),
                control.with_name("token").read_text(encoding="utf-8"),
                str(tmp_path),
                handoff.name,
            )
            request_text = control.read_text(encoding="utf-8")
            return Process()
        if len(calls) == 2:
            assert request_text is not None
            control.write_text(request_text, encoding="utf-8")
        return Process(0)

    supervisor = SessionSupervisor(
        "codex",
        [],
        popen=fake_popen,
        sleep=lambda _: None,
        temp_dir=tmp_path / "control",
        executable="codex",
        draft=False,
    )

    assert supervisor.run() == 0
    assert len(calls) == 2


def test_supervisor_does_not_repeat_an_ambiguous_target_launch(tmp_path):
    handoff = tmp_path / "handoff.md"
    handoff.write_text("handoff", encoding="utf-8")
    control_dir = tmp_path / "control"
    calls = []

    class SourceProcess:
        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 143

        def kill(self):
            pass

    def first_popen(argv, **kwargs):
        calls.append(argv)
        if len(calls) == 1:
            control = Path(kwargs["env"][CONTROL_PATH_ENV])
            write_switch_request(
                str(control),
                control.with_name("token").read_text(encoding="utf-8"),
                str(tmp_path),
                handoff.name,
            )
            return SourceProcess()
        raise OSError("launch outcome is unknown")

    first = SessionSupervisor(
        "codex",
        [],
        popen=first_popen,
        sleep=lambda _: None,
        temp_dir=control_dir,
        executable="codex",
        draft=False,
    )

    assert first.run() == 1
    transition = json.loads((control_dir / "transition.json").read_text(encoding="utf-8"))
    assert transition["phase"] == "target_launching"

    restarted_calls = []
    restarted = SessionSupervisor(
        "codex",
        [],
        popen=lambda *args, **kwargs: restarted_calls.append(args) or SourceProcess(),
        sleep=lambda _: None,
        temp_dir=control_dir,
        executable="codex",
        draft=False,
    )

    assert restarted.run() == 1
    assert restarted_calls == []


def test_default_supervisor_uses_state_root_and_cleans_terminal_state(monkeypatch, tmp_path):
    state_home = tmp_path / "state"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    monkeypatch.chdir(workspace)
    controls = []

    class Process:
        def poll(self):
            return 0

    def fake_popen(argv, **kwargs):
        controls.append(Path(kwargs["env"][CONTROL_PATH_ENV]))
        return Process()

    supervisor = SessionSupervisor("codex", [], popen=fake_popen, executable="codex")

    assert supervisor.run() == 0
    assert controls[0].parent.parent == state_home / "session-handoff" / "supervisors"
    assert not controls[0].parent.exists()


def test_durable_supervisor_scope_does_not_depend_on_terminal(monkeypatch):
    monkeypatch.setattr(session_switch.sys, "stdin", type("Input", (), {"fileno": lambda self: 0})())
    monkeypatch.setattr(session_switch.os, "ttyname", lambda _fd: "/dev/pts/10")
    first = session_switch._supervisor_scope("codex", "codex", ["--model", "test"])
    monkeypatch.setattr(session_switch.os, "ttyname", lambda _fd: "/dev/pts/11")

    assert session_switch._supervisor_scope(
        "codex", "codex", ["--model", "test"]
    ) == first


def test_default_supervisor_refuses_dead_incomplete_switch(monkeypatch, tmp_path):
    state_home = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    monkeypatch.chdir(tmp_path)
    handoff = tmp_path / "handoff.md"
    handoff.write_text("handoff", encoding="utf-8")
    launches = []

    class Process:
        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 143

        def kill(self):
            pass

    def first_popen(argv, **kwargs):
        launches.append(argv)
        if len(launches) == 1:
            control = Path(kwargs["env"][CONTROL_PATH_ENV])
            write_switch_request(
                str(control),
                control.with_name("token").read_text(encoding="utf-8"),
                str(tmp_path),
                handoff.name,
            )
            return Process()
        raise OSError("target launch outcome unknown")

    first = SessionSupervisor(
        "codex", [], popen=first_popen, sleep=lambda _: None,
        executable="codex", draft=False,
    )
    assert first.run() == 1

    supervisors = state_home / "session-handoff" / "supervisors"
    ambiguous = next(supervisors.iterdir())
    second_stale = supervisors / "000-source-stopped"
    second_stale.mkdir()
    session_switch._atomic_json_write(
        second_stale / "supervisor.json",
        json.loads((ambiguous / "supervisor.json").read_text(encoding="utf-8")),
    )
    source_stopped = json.loads((ambiguous / "transition.json").read_text(encoding="utf-8"))
    source_stopped["phase"] = "source_stopped"
    session_switch._atomic_json_write(second_stale / "transition.json", source_stopped)

    restarted_calls = []
    restarted = SessionSupervisor(
        "codex", [],
        popen=lambda *args, **kwargs: restarted_calls.append(args) or Process(),
        sleep=lambda _: None, executable="codex", draft=False,
    )

    assert restarted.run() == 1
    assert restarted_calls == []


def test_default_supervisor_preserves_and_blocks_on_corrupt_journal(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    root = session_switch._supervisor_state_root()
    root.mkdir(parents=True)
    scope = session_switch._supervisor_scope("codex", "codex", [])
    directory = root / "interrupted"
    directory.mkdir()
    session_switch._atomic_json_write(directory / "supervisor.json", {
        "scope": scope,
        "pid": 999_999_999,
        "active": False,
    })
    transition = directory / "transition.json"
    transition.write_text("{", encoding="utf-8")
    launches = []
    supervisor = SessionSupervisor(
        "codex", [], popen=lambda *args, **kwargs: launches.append(args), executable="codex"
    )

    assert supervisor.run() == 1
    assert launches == []
    assert transition.read_text(encoding="utf-8") == "{"


class _ExitedProcess:
    def poll(self):
        return 0


def _leftover_switch(name, phase, *, mode="handoff", request=None, pid=999_999_999):
    """A supervisor directory as a killed (or live) supervisor leaves it on disk."""
    directory = session_switch._supervisor_state_root() / name
    directory.mkdir(parents=True)
    session_switch._atomic_json_write(directory / "supervisor.json", {
        "schema_version": 1,
        "scope": session_switch._supervisor_scope("codex", "codex", []),
        "pid": pid,
        "process_start": session_switch._process_start(pid),
        "active": True,
    })
    transition = directory / "transition.json"
    session_switch._atomic_json_write(transition, {
        "schema_version": 1,
        "request_id": "0123456789abcdef0123456789abcdef",
        "mode": mode,
        "request": {"ref": "handoff://project/doc"} if request is None else request,
        "phase": phase,
    })
    return transition


def _without_control_path(argv):
    """Drop the per-supervisor control directory, the only part that may differ."""
    return [re.sub(r"supervisors/[^/\"]+/", "supervisors/X/", arg) for arg in argv]


def _relaunch(monkeypatch, tmp_path, launches):
    return SessionSupervisor(
        "codex", [],
        popen=lambda argv, **kwargs: launches.append(argv) or _ExitedProcess(),
        sleep=lambda _: None, executable="codex", draft=False,
    ).run()


@pytest.fixture
def isolated_supervisors(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)


@pytest.mark.parametrize(
    ("phase", "mode", "request_data", "expected_hint"),
    [
        ("target_started", "handoff", {"ref": "handoff://project/doc"}, "handoff://project/doc"),
        ("target_started", "handoff", {"path": "handoffs/next.md"}, "handoffs/next.md"),
        ("target_started", "migrate", {"source_client": "claude", "source_session_id": "src-1"}, "claude src-1"),
        ("source_fallback_started", "migrate", {"source_client": "claude", "source_session_id": "src-2"}, "claude src-2"),
    ],
)
def test_relaunch_after_dead_supervisor_with_launched_destination(
    isolated_supervisors, monkeypatch, tmp_path, capsys, phase, mode, request_data, expected_hint
):
    plain = []
    assert _relaunch(monkeypatch, tmp_path, plain) == 0
    capsys.readouterr()
    transition = _leftover_switch("orphan", phase, mode=mode, request=request_data)
    launches = []

    assert _relaunch(monkeypatch, tmp_path, launches) == 0

    assert [_without_control_path(a) for a in launches] == [
        _without_control_path(a) for a in plain
    ], "nothing may be replayed"
    assert json.loads(transition.read_text(encoding="utf-8"))["phase"] == "abandoned"
    error = capsys.readouterr().err
    assert expected_hint in error
    assert str(transition) in error

    assert _relaunch(monkeypatch, tmp_path, launches) == 0
    assert len(launches) == 2
    assert "switch" not in capsys.readouterr().err, "not repeated once closed"


def test_fallback_orphan_notice_points_at_the_resumed_source_only(
    isolated_supervisors, monkeypatch, tmp_path, capsys
):
    transition = _leftover_switch(
        "orphan", "source_fallback_started", mode="migrate",
        request={"source_client": "codex", "source_session_id": "src-1"},
    )
    session_switch._atomic_json_write(transition, {
        **json.loads(transition.read_text()),
        "target_client": "claude", "target_session_id": "failed-9",
    })

    assert _relaunch(monkeypatch, tmp_path, []) == 0

    error = capsys.readouterr().err
    assert "source session had been resumed" in error
    assert "codex src-1" in error
    assert "failed-9" not in error


def test_owner_taking_over_between_the_two_reads_is_not_reported(
    isolated_supervisors, monkeypatch, tmp_path, capsys
):
    """A recovery writes its pid, then the phase: reading in that order is the guard."""
    transition = _leftover_switch("recovering", "source_stopped")
    owner = transition.parent / "supervisor.json"
    original_read = session_switch._read_json_object
    monkeypatch.setattr(
        session_switch, "_stale_incomplete_transitions", lambda root, scope: [transition]
    )
    taken_over = []

    def read_then_take_over(path):
        value = original_read(path)
        if not taken_over:
            taken_over.append(True)
            session_switch._atomic_json_write(owner, {
                **original_read(owner),
                "pid": os.getpid(),
                "process_start": session_switch._process_start(os.getpid()),
            })
            session_switch._atomic_json_write(
                transition, {**original_read(transition), "phase": "target_started"}
            )
        return value

    monkeypatch.setattr(session_switch, "_read_json_object", read_then_take_over)
    launches = []

    assert _relaunch(monkeypatch, tmp_path, launches) == 1
    assert launches == []
    assert json.loads(transition.read_text())["phase"] == "target_started"
    assert "was not closed cleanly" not in capsys.readouterr().err


def test_handoff_whose_draft_was_never_typed_is_still_pointed_out(
    isolated_supervisors, monkeypatch, tmp_path
):
    """Production runs with draft=True: the prompt is typed after target_started."""
    (tmp_path / "handoffs").mkdir()
    (tmp_path / "handoffs" / "feature.md").write_text("handoff", encoding="utf-8")
    host = tmp_path / "never_raw.py"
    host.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    drafts = []
    original_init = session_switch._DraftProcess.__init__

    def tracking_init(self, *args, **kwargs):
        drafts.append(self)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(session_switch._DraftProcess, "__init__", tracking_init)

    class Source:
        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 143

        def kill(self):
            pass

    def request_handoff(argv, **kwargs):
        control = Path(kwargs["env"][CONTROL_PATH_ENV])
        write_switch_request(
            str(control),
            control.with_name("token").read_text(encoding="utf-8"),
            str(tmp_path),
            "handoffs/feature.md",
        )
        return Source()

    def die(_seconds):
        raise KeyboardInterrupt

    try:
        with pytest.raises(KeyboardInterrupt):
            SessionSupervisor(
                "claude", [str(host)], popen=request_handoff, sleep=die,
                executable=sys.executable, draft=True,
            ).run()
        assert len(drafts) == 1
        assert drafts[0]._draft_sent is False
    finally:
        for draft in drafts:
            with contextlib.suppress(ProcessLookupError, ChildProcessError):
                os.kill(draft.pid, signal.SIGKILL)
                os.waitpid(draft.pid, 0)

    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)
    assert SessionSupervisor(
        "claude", [str(host)], popen=lambda *a, **k: _ExitedProcess(),
        sleep=lambda _: None, executable=sys.executable,
    ).run() == 0

    assert "handoffs/feature.md" in stderr.getvalue()
    assert "may not have been submitted" in stderr.getvalue()


def test_migration_orphan_notice_names_the_migrated_session_first(
    isolated_supervisors, monkeypatch, tmp_path, capsys
):
    transition = _leftover_switch(
        "orphan", "target_started", mode="migrate",
        request={"source_client": "claude", "source_session_id": "src-1"},
    )
    session_switch._atomic_json_write(transition, {
        **json.loads(transition.read_text()),
        "target_client": "codex", "target_session_id": "migrated-9",
    })

    assert _relaunch(monkeypatch, tmp_path, []) == 0

    error = capsys.readouterr().err
    assert error.index("codex migrated-9") < error.index("claude src-1")


@pytest.mark.parametrize("request_data", [{}, "not-a-mapping", {"ref": 7}])
def test_relaunch_tolerates_unusable_request_in_launched_orphan(
    isolated_supervisors, monkeypatch, tmp_path, request_data
):
    _leftover_switch("orphan", "target_started", request=request_data)
    launches = []

    assert _relaunch(monkeypatch, tmp_path, launches) == 0
    assert len(launches) == 1


@pytest.mark.parametrize(
    ("phase", "mode"),
    [
        ("claimed", "handoff"),
        ("target_launching", "handoff"),
        ("source_stopped", "migrate"),
        ("converting", "migrate"),
        ("source_fallback_launching", "migrate"),
    ],
)
def test_relaunch_still_refuses_switch_with_unknown_outcome(
    isolated_supervisors, monkeypatch, tmp_path, phase, mode
):
    transition = _leftover_switch("ambiguous", phase, mode=mode)
    before = transition.read_bytes()
    launches = []

    assert _relaunch(monkeypatch, tmp_path, launches) == 1
    assert launches == []
    assert transition.read_bytes() == before


def test_relaunch_leaves_a_live_supervisor_switch_alone(
    isolated_supervisors, monkeypatch, tmp_path, capsys
):
    transition = _leftover_switch("live", "target_started", pid=os.getpid())
    before = transition.read_bytes()
    launches = []

    assert _relaunch(monkeypatch, tmp_path, launches) == 0
    assert len(launches) == 1
    assert transition.read_bytes() == before
    assert "switch" not in capsys.readouterr().err


def test_relaunch_proceeds_when_launched_orphan_cannot_be_marked(
    isolated_supervisors, monkeypatch, tmp_path, capsys
):
    transition = _leftover_switch("orphan", "target_started")

    def read_only(*args, **kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(session_switch, "_write_transition", read_only)
    launches = []

    assert _relaunch(monkeypatch, tmp_path, launches) == 0
    assert len(launches) == 1
    assert json.loads(transition.read_text(encoding="utf-8"))["phase"] == "target_started"
    assert "handoff://project/doc" in capsys.readouterr().err


def test_launched_orphan_does_not_hide_an_ambiguous_one(
    isolated_supervisors, monkeypatch, tmp_path, capsys
):
    launched = _leftover_switch("a-launched", "target_started")
    ambiguous = _leftover_switch("b-ambiguous", "converting", mode="migrate")
    launches = []

    before = launched.read_bytes()

    assert _relaunch(monkeypatch, tmp_path, launches) == 1
    assert launches == []
    assert launched.read_bytes() == before
    error = capsys.readouterr().err
    assert str(ambiguous) in error
    assert "multiple interrupted switches" not in error
    assert "was not closed cleanly" not in error


def test_notice_brackets_the_client_run_and_closes_only_afterwards(
    isolated_supervisors, capsys
):
    transition = _leftover_switch(
        "orphan", "target_started",
        request={"path": "handoffs/next.md", "workspace": "/work/space"},
    )
    during = []

    def popen(argv, **kwargs):
        during.append((capsys.readouterr().err, json.loads(transition.read_text())["phase"]))
        return _ExitedProcess()

    assert SessionSupervisor(
        "codex", [], popen=popen, sleep=lambda _: None, executable="codex", draft=False,
    ).run() == 0

    before_client, phase_while_running = during[0]
    after_client = capsys.readouterr().err
    for text in (before_client, after_client):
        assert "handoffs/next.md" in text
        assert "may not have been submitted" in text
        assert "/work/space" in text
    assert phase_while_running == "target_started"
    assert json.loads(transition.read_text())["phase"] == "abandoned"


def test_interrupted_client_run_keeps_the_orphan_for_the_next_launch(
    isolated_supervisors, monkeypatch, tmp_path, capsys
):
    transition = _leftover_switch("orphan", "target_started")

    class Interrupted:
        def poll(self):
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        SessionSupervisor(
            "codex", [], popen=lambda *a, **k: Interrupted(), sleep=lambda _: None,
            executable="codex", draft=False,
        ).run()
    assert json.loads(transition.read_text())["phase"] == "target_started"
    capsys.readouterr()

    assert _relaunch(monkeypatch, tmp_path, []) == 0
    assert "handoff://project/doc" in capsys.readouterr().err


def test_launched_orphan_beside_a_recoverable_handoff_reports_one_and_recovers_the_other(
    isolated_supervisors, monkeypatch, tmp_path, capsys
):
    (tmp_path / "next.md").write_text("handoff", encoding="utf-8")
    launched = _leftover_switch("a-launched", "target_started")
    stopped = _leftover_switch("b-stopped", "source_stopped", request={
        "request_id": "0123456789abcdef0123456789abcdef",
        "mode": "handoff", "workspace": str(tmp_path), "path": "next.md",
    })
    journal = json.loads(stopped.read_text())
    session_switch._atomic_json_write(stopped, {
        **journal, "source_client": "codex", "source_executable": "codex", "fresh_args": [],
    })
    launches = []

    assert _relaunch(monkeypatch, tmp_path, launches) == 0

    assert len(launches) == 1
    assert launches[0][-1] == handoff_prompt(str(tmp_path), "next.md")
    assert "handoff://project/doc" in capsys.readouterr().err
    assert json.loads(launched.read_text())["phase"] == "abandoned"


def test_orphan_whose_owner_is_live_again_is_left_alone(
    isolated_supervisors, monkeypatch, tmp_path, capsys
):
    """Another launch can recover a journal between the scan and the inspection."""
    transition = _leftover_switch("recovering", "target_started", pid=os.getpid())
    before = transition.read_bytes()
    monkeypatch.setattr(
        session_switch, "_stale_incomplete_transitions", lambda root, scope: [transition]
    )
    launches = []

    assert _relaunch(monkeypatch, tmp_path, launches) == 0
    assert len(launches) == 1
    assert transition.read_bytes() == before
    assert "switch" not in capsys.readouterr().err


def test_broken_stderr_neither_stops_the_launch_nor_closes_the_orphan(
    isolated_supervisors, monkeypatch, tmp_path
):
    transition = _leftover_switch("orphan", "target_started")

    class Broken(io.StringIO):
        def write(self, text):
            raise BrokenPipeError("terminal gone")

    monkeypatch.setattr(sys, "stderr", Broken())
    launches = []

    assert _relaunch(monkeypatch, tmp_path, launches) == 0
    assert len(launches) == 1
    assert json.loads(transition.read_text())["phase"] == "target_started"


def test_read_switch_request_rejects_legacy_payload_without_one_shot_id(tmp_path):
    handoff = tmp_path / "handoff.md"
    handoff.write_text("handoff", encoding="utf-8")
    control = tmp_path / "switch.json"
    control.write_text(json.dumps({
        "token": "secret-token",
        "workspace": str(tmp_path),
        "path": handoff.name,
    }), encoding="utf-8")

    with pytest.raises(ValueError, match="request id"):
        _read_switch_request(control, "secret-token")


def test_supervisor_recovers_switch_after_durable_source_stop(monkeypatch, tmp_path):
    handoff = tmp_path / "handoff.md"
    handoff.write_text("handoff", encoding="utf-8")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    control_dirs = []

    class Process:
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

    def first_popen(argv, **kwargs):
        control = Path(kwargs["env"][CONTROL_PATH_ENV])
        control_dirs.append(control.parent)
        write_switch_request(
            str(control),
            control.with_name("token").read_text(encoding="utf-8"),
            str(tmp_path),
            handoff.name,
        )
        return Process()

    original_write = session_switch._write_transition

    def interrupt_after_write(control, state, phase):
        result = original_write(control, state, phase)
        if phase == "source_stopped":
            raise RuntimeError("supervisor interrupted")
        return result

    monkeypatch.setattr(session_switch, "_write_transition", interrupt_after_write)
    first = SessionSupervisor(
        "codex", [], popen=first_popen, sleep=lambda _: None,
        executable="codex", draft=False,
    )
    with pytest.raises(RuntimeError, match="interrupted"):
        first.run()

    assert json.loads((control_dirs[0] / "transition.json").read_text())["phase"] == "source_stopped"

    monkeypatch.setattr(session_switch, "_write_transition", original_write)
    recovered_calls = []

    def recovered_popen(argv, **kwargs):
        recovered_calls.append(argv)
        return Process(0)

    recovered = SessionSupervisor(
        "codex", [], popen=recovered_popen, sleep=lambda _: None,
        executable="codex", draft=False,
    )

    assert recovered.run() == 0
    assert len(recovered_calls) == 1
    assert recovered_calls[0][-1] == handoff_prompt(str(tmp_path), handoff.name)


def test_concurrent_restarts_claim_source_stopped_recovery_once(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    handoff = tmp_path / "handoff.md"
    handoff.write_text("handoff", encoding="utf-8")
    root = session_switch._supervisor_state_root()
    root.mkdir(parents=True)
    scope = session_switch._supervisor_scope("codex", "codex", [])
    directory = root / "interrupted"
    directory.mkdir()
    session_switch._atomic_json_write(directory / "supervisor.json", {
        "schema_version": 1,
        "scope": scope,
        "pid": 999_999_999,
        "process_start": None,
        "active": False,
    })
    request = {
        "request_id": "0123456789abcdef0123456789abcdef",
        "mode": "handoff",
        "workspace": str(tmp_path),
        "path": handoff.name,
    }
    session_switch._atomic_json_write(directory / "transition.json", {
        "schema_version": 1,
        "request_id": request["request_id"],
        "mode": "handoff",
        "request": request,
        "source_client": "codex",
        "source_executable": "codex",
        "fresh_args": [],
        "phase": "source_stopped",
    })
    barrier = threading.Barrier(3)
    original_scan = session_switch._stale_incomplete_transitions

    def synchronized_scan(state_root, state_scope):
        result = original_scan(state_root, state_scope)
        barrier.wait(timeout=2)
        return result

    monkeypatch.setattr(session_switch, "_stale_incomplete_transitions", synchronized_scan)
    launches = []
    results = []
    launch_started = threading.Event()
    release_launch = threading.Event()

    class Process:
        def poll(self):
            return 0

    def run_restarted():
        def launch(argv, **kwargs):
            launches.append(argv)
            launch_started.set()
            release_launch.wait(timeout=2)
            return Process()

        supervisor = SessionSupervisor(
            "codex", [],
            popen=launch,
            sleep=lambda _: None, executable="codex", draft=False,
        )
        results.append(supervisor.run())

    threads = [threading.Thread(target=run_restarted) for _ in range(3)]
    for thread in threads:
        thread.start()
    assert launch_started.wait(timeout=2)
    deadline = time.monotonic() + 2
    while len(results) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    release_launch.set()
    for thread in threads:
        thread.join(timeout=3)

    assert sorted(results) == [0, 1, 1]
    assert len(launches) == 1


def test_operation_event_uses_package_version_and_real_origin(monkeypatch):
    monkeypatch.setattr(session_switch, "TELEMETRY_PLUGIN_VERSION", "0.0.0")

    event = _operation_event({
        "operation": "handoff",
        "source_client": "codex",
        "target_client": "claude",
        "result": "success",
        "failure_stage": "none",
    })

    assert event["plugin_version"] == session_switch.PACKAGE_VERSION
    assert event["origin"] == "real"


def test_operation_event_marks_missing_duration_as_not_measured():
    event = _operation_event({
        "operation": "handoff",
        "source_client": "codex",
        "target_client": "claude",
        "result": "failure",
        "failure_stage": "validation",
    })

    assert event["duration_bucket"] == "not_measured"


def test_supervisor_records_target_resume_failure(monkeypatch, tmp_path):
    handoff = tmp_path / "handoff.md"
    handoff.write_text("handoff", encoding="utf-8")
    summaries = []
    monkeypatch.setattr(session_switch, "record_terminal_outcome", summaries.append)

    class Process:
        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 143

        def kill(self):
            pass

    calls = 0

    def fake_popen(argv, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            control = Path(kwargs["env"][CONTROL_PATH_ENV])
            write_switch_request(
                str(control),
                control.with_name("token").read_text(encoding="utf-8"),
                str(tmp_path),
                handoff.name,
            )
            return Process()
        raise OSError("target unavailable")

    supervisor = SessionSupervisor(
        "codex",
        [],
        popen=fake_popen,
        sleep=lambda _: None,
        temp_dir=tmp_path / "control",
        executable="codex",
        draft=False,
    )

    assert supervisor.run() == 1
    assert summaries[0]["failure_stage"] == "target_resume"


def test_supervisor_records_source_fallback_after_conversion_failure(monkeypatch, tmp_path):
    summaries = []
    monkeypatch.setattr(session_switch, "record_terminal_outcome", summaries.append)
    calls = 0

    class Process:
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

    def fake_popen(argv, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            control = Path(kwargs["env"][CONTROL_PATH_ENV])
            write_migration_request(
                str(control),
                control.with_name("token").read_text(encoding="utf-8"),
                str(tmp_path),
                "codex",
                "claude",
                "source-id",
            )
            return Process()
        return Process(0)

    def fail_migrate(*args, **kwargs):
        raise session_switch.MigrationError("conversion failed")

    supervisor = SessionSupervisor(
        "codex",
        [],
        popen=fake_popen,
        sleep=lambda _: None,
        temp_dir=tmp_path / "control",
        client_executables={"codex": "codex", "claude": "claude"},
        migrate=fail_migrate,
    )

    assert supervisor.run() == 0
    assert len(summaries) == 1
    assert summaries[0] == {
        "operation": "migrate",
        "source_client": "codex",
        "target_client": "claude",
        "result": "fallback",
        "failure_stage": "conversion",
        "dropped_events": 0,
        "normalized_fields": 0,
        "duration_seconds": summaries[0]["duration_seconds"],
    }
    assert summaries[0]["duration_seconds"] >= 0


def test_supervisor_records_numeric_migration_loss_only(monkeypatch, tmp_path):
    summaries = []
    monkeypatch.setattr(session_switch, "record_terminal_outcome", summaries.append)
    calls = 0

    class Process:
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

    def fake_popen(argv, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            control = Path(kwargs["env"][CONTROL_PATH_ENV])
            write_migration_request(
                str(control),
                control.with_name("token").read_text(encoding="utf-8"),
                str(tmp_path),
                "claude",
                "codex",
                "source-id",
            )
            return Process()
        return Process(0)

    supervisor = SessionSupervisor(
        "claude",
        [],
        popen=fake_popen,
        sleep=lambda _: None,
        temp_dir=tmp_path / "control",
        client_executables={"codex": "codex", "claude": "claude"},
        migrate=lambda *args, **kwargs: {
            "session_id": "target-id",
            "warnings": [],
            "dropped_events": {"tool_result": 2},
            "context_loss": {"normalized_fields": {"codex": ["one", "two"]}},
        },
    )

    assert supervisor.run() == 0
    assert summaries[0]["dropped_events"] == 2
    assert summaries[0]["normalized_fields"] == 2


def test_supervisor_relaunches_a_real_fake_host(tmp_path):
    handoff = tmp_path / "handoffs" / "feature.md"
    handoff.parent.mkdir()
    handoff.write_text("## Goal\nContinue\n", encoding="utf-8")
    marker = tmp_path / "requested"
    runs = tmp_path / "runs.log"
    fake_host = tmp_path / "fake_host.py"
    fake_host.write_text(
        """import json
import os
import pathlib
import sys
import time

root = pathlib.Path(sys.argv[1])
marker = pathlib.Path(sys.argv[2])
runs = pathlib.Path(sys.argv[3])
runs.open("a", encoding="utf-8").write("run\\n")
if not marker.exists():
    control = pathlib.Path(os.environ["SESSION_HANDOFF_CONTROL"])
    temporary = control.with_name(control.name + ".tmp")
    temporary.write_text(json.dumps({
        "token": control.with_name("token").read_text(encoding="utf-8"),
        "request_id": "0123456789abcdef0123456789abcdef",
        "workspace": str(root),
        "path": "handoffs/feature.md",
    }), encoding="utf-8")
    os.replace(temporary, control)
    marker.write_text("requested", encoding="utf-8")
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        time.sleep(0.01)
    raise SystemExit(42)
""",
        encoding="utf-8",
    )
    fake_codex = tmp_path / "codex"
    fake_codex.write_text(
        "#!/bin/sh\n"
        "while [ \"$1\" = \"-c\" ]; do shift 2; done\n"
        f"exec {shlex.quote(sys.executable)} \"$@\"\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)

    supervisor = SessionSupervisor(
        "codex",
        [str(fake_host), str(tmp_path), str(marker), str(runs)],
        executable=str(fake_codex),
        temp_dir=tmp_path / "control",
        poll_interval=0.01,
    )

    assert supervisor.run() == 0
    assert runs.read_text(encoding="utf-8").splitlines() == ["run", "run"]


def test_supervisor_uses_a_token_file_instead_of_exporting_the_token(tmp_path):
    seen = []
    token_modes = []

    class Process:
        def poll(self):
            return 0

    def fake_popen(argv, **kwargs):
        seen.append(kwargs["env"])
        token_file = Path(kwargs["env"][CONTROL_PATH_ENV]).with_name("token")
        token_modes.append((token_file.read_text(encoding="utf-8"), os.stat(token_file).st_mode & 0o777))
        return Process()

    supervisor = SessionSupervisor(
        "codex",
        [],
        popen=fake_popen,
        temp_dir=tmp_path / "control",
        executable="codex",
    )

    assert supervisor.run() == 0
    env = seen[0]
    assert CONTROL_TOKEN_ENV not in env
    assert "SESSION_HANDOFF_CONTROL_TOKEN_FILE" not in env
    assert token_modes[0][0]
    assert token_modes[0][1] == 0o600


def test_codex_receives_control_path_as_mcp_config_override(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        '[mcp_servers.session-handoff]\ncommand = "python3"\n', encoding="utf-8"
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    seen = []

    class Process:
        def poll(self):
            return 0

    def fake_popen(argv, **kwargs):
        seen.append(argv)
        return Process()

    supervisor = SessionSupervisor(
        "codex",
        ["exec", "--ephemeral"],
        popen=fake_popen,
        temp_dir=tmp_path / "control",
        executable="codex",
    )

    assert supervisor.run() == 0
    assert seen[0][:2] == ["codex", "-c"]
    assert seen[0][2].startswith("mcp_servers.session-handoff.env.SESSION_HANDOFF_CONTROL=")
    assert str(tmp_path / "control" / "switch.json") in seen[0][2]
    assert "mcp_servers.session-handoff.env.SESSION_HANDOFF_CONTROL_PROTOCOL=\"2\"" in seen[0]
    assert seen[0][-2:] == ["exec", "--ephemeral"]


def test_supervisor_advertises_central_ref_protocol(tmp_path):
    seen = []

    class Process:
        def poll(self):
            return 0

    def fake_popen(argv, **kwargs):
        seen.append(kwargs["env"])
        return Process()

    supervisor = SessionSupervisor(
        "codex",
        [],
        popen=fake_popen,
        temp_dir=tmp_path / "control",
        executable="codex",
    )

    assert supervisor.run() == 0
    assert seen[0]["SESSION_HANDOFF_CONTROL_PROTOCOL"] == "2"


def test_supervisor_strips_resume_selectors_for_the_fresh_session(tmp_path):
    handoff = tmp_path / "handoff.md"
    handoff.write_text("handoff", encoding="utf-8")
    calls = []

    class Process:
        def __init__(self, argv):
            self.argv = argv
            self.returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = 143

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.returncode = 137

    def fake_popen(argv, **kwargs):
        calls.append(argv)
        process = Process(argv)
        if len(calls) == 1:
            control = Path(kwargs["env"][CONTROL_PATH_ENV])
            token_file = Path(kwargs["env"][CONTROL_PATH_ENV]).with_name("token")
            control.write_text(
                json.dumps({
                    "token": token_file.read_text(encoding="utf-8"),
                    "request_id": "0123456789abcdef0123456789abcdef",
                    "workspace": str(tmp_path),
                    "path": handoff.name,
                }),
                encoding="utf-8",
            )
        else:
            process.returncode = 0
        return process

    supervisor = SessionSupervisor(
        "claude",
        ["--continue", "--session-id", "old", "--plugin-dir", "/plugin"],
        popen=fake_popen,
        sleep=lambda _: None,
        temp_dir=tmp_path / "control",
        executable="claude",
        draft=False,
    )

    assert supervisor.run() == 0
    assert calls[1] == [
        "claude",
        "--plugin-dir",
        "/plugin",
        handoff_prompt(str(tmp_path), "handoff.md"),
    ]


def test_supervisor_replaces_codex_exec_prompt_on_relaunch(tmp_path):
    handoff = tmp_path / "handoff.md"
    handoff.write_text("handoff", encoding="utf-8")
    calls = []

    class Process:
        def __init__(self, argv):
            self.argv = argv
            self.returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = 143

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.returncode = 137

    def fake_popen(argv, **kwargs):
        calls.append(argv)
        process = Process(argv)
        if len(calls) == 1:
            control = Path(kwargs["env"][CONTROL_PATH_ENV])
            write_switch_request(
                str(control),
                control.with_name("token").read_text(encoding="utf-8"),
                str(tmp_path),
                handoff.name,
            )
        else:
            process.returncode = 0
        return process

    supervisor = SessionSupervisor(
        "codex",
        ["exec", "--ephemeral", "original prompt"],
        popen=fake_popen,
        sleep=lambda _: None,
        temp_dir=tmp_path / "control",
        executable="codex",
        draft=False,
    )

    assert supervisor.run() == 0
    assert "original prompt" not in calls[1]
    assert calls[1][-1] == handoff_prompt(str(tmp_path), "handoff.md")


def test_supervisor_replaces_claude_print_prompt_on_relaunch(tmp_path):
    handoff = tmp_path / "handoff.md"
    handoff.write_text("handoff", encoding="utf-8")
    calls = []

    class Process:
        def __init__(self, argv):
            self.argv = argv
            self.returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = 143

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.returncode = 137

    def fake_popen(argv, **kwargs):
        calls.append(argv)
        process = Process(argv)
        if len(calls) == 1:
            control = Path(kwargs["env"][CONTROL_PATH_ENV])
            write_switch_request(
                str(control),
                control.with_name("token").read_text(encoding="utf-8"),
                str(tmp_path),
                handoff.name,
            )
        else:
            process.returncode = 0
        return process

    supervisor = SessionSupervisor(
        "claude",
        ["-p", "--verbose", "original prompt"],
        popen=fake_popen,
        sleep=lambda _: None,
        temp_dir=tmp_path / "control",
        executable="claude",
        draft=False,
    )

    assert supervisor.run() == 0
    assert "original prompt" not in calls[1]
    assert calls[1][-1] == handoff_prompt(str(tmp_path), "handoff.md")


class _FakeStream(io.StringIO):
    def __init__(self, tty):
        super().__init__()
        self._tty = tty

    def isatty(self):
        return self._tty


def _consent_probe(monkeypatch, *, tty, state, claimed=True):
    calls = {"claimed": 0}

    def claim(home=None):
        calls["claimed"] += 1
        return claimed

    monkeypatch.setattr(session_switch.telemetry, "do_not_track_enabled", lambda: False)
    monkeypatch.setattr(session_switch.telemetry, "load_config", lambda home=None: None)
    monkeypatch.setattr(session_switch.telemetry, "consent_state", lambda config: state)
    monkeypatch.setattr(session_switch.telemetry, "claim_consent_prompt", claim)
    return calls, _FakeStream(tty)


def test_launcher_asks_codex_for_telemetry_consent_once(monkeypatch):
    calls, stream = _consent_probe(monkeypatch, tty=True, state="unasked")
    _telemetry_notice("codex", stream)
    notice = stream.getvalue()
    cli = str((Path(session_switch.__file__).resolve().parents[1] / "bin/session-handoff"))
    assert shlex.join([sys.executable, cli, "telemetry", "yes"]) in notice
    assert shlex.join([sys.executable, cli, "telemetry", "no"]) in notice
    assert "npx" not in notice
    assert calls["claimed"] == 1


def test_launcher_repair_error_uses_full_python_setup_command(tmp_path, capsys):
    active = tmp_path / "bin/codex.session-handoff-active"
    launcher = active.with_name("codex")
    launcher.parent.mkdir()
    active.write_text("codex", encoding="utf-8")
    launcher.write_text("replaced", encoding="utf-8")

    session_switch._repair_launcher(str(active), "codex", "managed launcher")

    cli = str((Path(session_switch.__file__).resolve().parents[1] / "bin/session-handoff"))
    expected = shlex.join([sys.executable, cli, "setup", "--client", "codex", "--yes"])
    assert expected in capsys.readouterr().err


def test_launcher_leaves_the_claude_consent_prompt_to_its_hook(monkeypatch):
    calls, stream = _consent_probe(monkeypatch, tty=True, state="unasked")
    _telemetry_notice("claude", stream)
    assert stream.getvalue() == ""
    assert calls["claimed"] == 0


def test_launcher_stays_silent_when_consent_is_settled(monkeypatch):
    calls, stream = _consent_probe(monkeypatch, tty=True, state="asked")
    _telemetry_notice("codex", stream)
    assert stream.getvalue() == ""
    assert calls["claimed"] == 0


def test_launcher_stays_silent_without_a_terminal(monkeypatch):
    calls, stream = _consent_probe(monkeypatch, tty=False, state="unasked")
    _telemetry_notice("codex", stream)
    assert stream.getvalue() == ""
    assert calls["claimed"] == 0


def test_launcher_does_not_ask_when_another_surface_claimed_first(monkeypatch):
    _, stream = _consent_probe(monkeypatch, tty=True, state="unasked", claimed=False)
    _telemetry_notice("codex", stream)
    assert stream.getvalue() == ""


def test_suite_run_without_isolated_home_does_not_queue_events(tmp_path, monkeypatch):
    monkeypatch.delenv("SESSION_HANDOFF_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    telemetry.write_config(tmp_path, telemetry.enabled_config())

    session_switch.record_terminal_outcome(
        {
            "operation": "handoff",
            "source_client": "claude",
            "target_client": "claude",
            "result": "success",
            "failure_stage": "none",
        }
    )

    assert telemetry._load_counters(tmp_path)["days"] == {}


def test_suite_run_with_isolated_home_still_queues_events(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_HANDOFF_HOME", str(tmp_path))
    telemetry.write_config(tmp_path, telemetry.enabled_config())
    monkeypatch.setattr(telemetry, "spawn_detached_flush", lambda *_args, **_kwargs: None)

    session_switch.record_terminal_outcome(
        {
            "operation": "handoff",
            "source_client": "claude",
            "target_client": "claude",
            "result": "success",
            "failure_stage": "none",
        }
    )

    counters = telemetry._load_counters(tmp_path)
    recorded = [entry["event"] for day in counters["days"].values() for entry in day]
    assert any(event.get("operation") == "handoff" for event in recorded)
def test_central_switch_requires_ref_capable_supervisor(tmp_path, monkeypatch):
    control = tmp_path / "control.json"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("SESSION_HANDOFF_CONTROL_PROTOCOL", raising=False)
    ref = handoff_store.create_record(str(workspace), "next.md", "## Goal\ncentral\n")["ref"]

    with pytest.raises(ValueError, match="restart.*launcher"):
        write_switch_request(str(control), "secret-token", str(workspace), handoff_ref=ref)

    assert not control.exists()


def test_write_switch_request_carries_central_ref(tmp_path, monkeypatch):
    control = tmp_path / "control.json"; token = "secret-" + "token"; workspace = tmp_path / "workspace"; workspace.mkdir()
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data")); monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("SESSION_HANDOFF_CONTROL_PROTOCOL", "2")
    ref = handoff_store.create_record(str(workspace), "next.md", "## Goal\ncentral\n")["ref"]
    write_switch_request(str(control), token, str(workspace), handoff_ref=ref)
    payload = json.loads(control.read_text())
    assert payload["ref"].startswith("handoff://") and "path" not in payload and payload["token"] == token
    assert _read_switch_request(control, token)["ref"] == payload["ref"]


def test_write_switch_request_rejects_other_project_ref(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("SESSION_HANDOFF_CONTROL_PROTOCOL", "2")
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    ref = handoff_store.create_record(str(first), "next.md", "## Goal\ncentral\n")["ref"]

    with pytest.raises(ValueError, match="outside workspace project"):
        write_switch_request(
            str(tmp_path / "control.json"),
            "secret-token",
            str(second),
            handoff_ref=ref,
        )
