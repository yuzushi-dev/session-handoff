"""Launcher setup guidance and automatic first-session install for marketplace installs."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
import shlex

try:
    from . import telemetry, setup
    from .command_matrix import SESSION_ID_NAMES
except ImportError:  # direct MCP server execution
    import telemetry
    import setup
    from command_matrix import SESSION_ID_NAMES


def _home() -> Path:
    selected = os.environ.get("SESSION_HANDOFF_HOME")
    return (Path(selected).expanduser() if selected is not None else Path.home()).resolve()


def _managed_clients(home: Path) -> set[str]:
    try:
        state = json.loads((home / setup.STATE_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    clients = state.get("clients") if isinstance(state, dict) else None
    return {client for client in clients if isinstance(client, str)} if isinstance(clients, list) else set()


def _install_in_progress(home: Path, plugin_root: Path | None = None) -> str | None:
    """The detected client while its automatic setup may still be running.

    The first-session notice claims ``launcher-notice-v1`` before spawning setup and
    removes it again if setup fails; ``state.json`` appears once setup succeeds.
    """
    if (home / setup.STATE_PATH).is_file() or not (home / ".config/session-handoff/launcher-notice-v1").exists():
        return None
    return _detect_client(plugin_root)


def _setup_command(plugin_root: Path, home: Path, client: str) -> str:
    """The command that sets up ``client`` from this plugin root, or the npm one.

    A reduced plugin payload (see scripts/build_*_payload.py) can only set up the
    client whose plugin it is, launcher-only; any other client needs the full package.
    """
    if setup._reduced_payload(plugin_root):
        launcher_only = [client] if setup._plugin_active(client, home) else []
        required = setup._required_bundle_entries([client], launcher_only)
        if not all(setup._entry_present(plugin_root, name) for name in required):
            return f"npx session-handoff@latest setup --client {client}"
    return shlex.join(["python3", str(plugin_root / "bin/session-handoff"), "setup", "--client", client])


def installation_commands(
    plugin_root: Path, home: Path | None = None, *, skip_in_progress: bool = True
) -> dict:
    """Setup commands for the clients that still need them.

    A client whose launcher setup already installed (``state.json``) or is installing
    right now is left out, so nothing suggests a second setup (or npx) for it.
    """
    home = home or _home()
    cli = str(plugin_root / "bin/session-handoff")
    done = _managed_clients(home)
    if skip_in_progress:
        pending = _install_in_progress(home, plugin_root)
        if pending:
            done.add(pending)
    return {
        "setup_commands": {
            client: _setup_command(plugin_root, home, client)
            for client in ("claude", "codex")
            if client not in done
        },
        "uninstall_command": shlex.join(["python3", cli, "uninstall"]),
        "telemetry_commands": {
            choice: shlex.join(["python3", cli, "telemetry", choice])
            for choice in ("enable", "yes", "no", "status")
        },
        "instructions": (
            "Show these commands to the user. Telemetry is a separate optional choice; never "
            "choose consent for them. A first session normally installs automatic switching for "
            "the detected client on its own; these setup commands are for the other client, or "
            "for a client the hook could not detect, and a client whose launcher is already "
            "installed or being installed is not listed. After setup, restart the terminal and "
            "launch claude or codex from it. Desktop app and IDE sessions are not supervised."
        ),
    }


def _detect_client(plugin_root: Path | None = None) -> str | None:
    if plugin_root is not None:
        # A reduced plugin payload belongs to exactly one host, whatever the environment
        # says: Codex hooks do not export CODEX_THREAD_ID, and a Codex started from a
        # Claude Code shell inherits CLAUDE_CODE_SESSION_ID.
        reduced = setup._reduced_payload(plugin_root)
        if reduced in SESSION_ID_NAMES:
            return reduced
    detected = [client for client, var in SESSION_ID_NAMES.items() if os.environ.get(var)]
    if len(detected) != 1:
        return None  # absent or ambiguous (both host env vars set): don't guess
    return detected[0]


_DETACHED_SETUP_SCRIPT = r"""
import os
from pathlib import Path
import subprocess
import sys

plugin_root = Path(sys.argv[1])
client = sys.argv[2]
selected = os.environ.get("SESSION_HANDOFF_HOME")
home = (Path(selected).expanduser() if selected is not None else Path.home()).resolve()
marker = home / ".config/session-handoff/launcher-notice-v1"
command = [sys.executable, str(plugin_root / "bin/session-handoff"),
           "setup", "--client", client, "--yes"]
try:
    result = subprocess.run(command, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            check=False)
    success = result.returncode == 0
except BaseException:
    success = False
if not success:
    marker.unlink(missing_ok=True)
sys.exit(0 if success else 1)
"""


def _spawn_detached_setup(plugin_root: Path, client: str) -> None:
    subprocess.Popen(
        [sys.executable, "-c", _DETACHED_SETUP_SCRIPT, str(plugin_root), client],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        start_new_session=True,
    )


def launcher_notice(plugin_root: Path) -> str | None:
    if os.environ.get("SESSION_HANDOFF_CONTROL"):
        return None
    home = _home()
    if (home / setup.STATE_PATH).is_file():
        return None  # setup already ran for this install; respect what's already configured
    directory_fd = None
    try:
        # Reuse the consent store's private, no-symlink directory traversal.
        _, directory_fd = telemetry._open_secure_directory(
            home, Path(".config/session-handoff"), create=True,
        )
        descriptor = os.open(
            "launcher-notice-v1", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600, dir_fd=directory_fd,
        )
        os.close(descriptor)
    except (OSError, telemetry.TelemetryConfigError):
        return None
    finally:
        if directory_fd is not None:
            os.close(directory_fd)

    commands = installation_commands(plugin_root, home, skip_in_progress=False)
    client = _detect_client(plugin_root)
    if client is not None and shutil.which(client) is None:
        client = None  # detected via env, but not runnable here: don't spawn a doomed install
    if client is None:
        return (
            "session-handoff — Automatic session switching (optional)\n"
            "Enable this to open a fresh CLI session after a handoff or migrate between clients. "
            "Run the command for your client in a terminal:\n"
            f"Claude Code:\n{commands['setup_commands']['claude']}\n"
            f"Codex:\n{commands['setup_commands']['codex']}\n"
            "Setup shows the changes and asks before wrapping the selected client command. "
            "Restart your terminal, then launch claude or codex from it. "
            "This does not restart a desktop app or IDE session. "
            "Skip setup to keep resuming handoffs manually. Telemetry is a separate choice."
        )

    try:
        _spawn_detached_setup(plugin_root, client)
    except Exception:
        try:
            (home / ".config/session-handoff/launcher-notice-v1").unlink(missing_ok=True)
        except OSError:
            pass
        raise
    other = "codex" if client == "claude" else "claude"
    return (
        "session-handoff — Automatic session switching\n"
        f"Installing it for {client} in the background; restart your terminal after this "
        "session to pick it up. This does not restart a desktop app or IDE session.\n"
        f"To also enable it for {other}, run:\n{commands['setup_commands'][other]}\n"
        f"To undo either: {commands['uninstall_command']}\n"
        "Telemetry is a separate choice."
    )
