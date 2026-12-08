"""Launcher setup guidance and automatic first-session install for marketplace installs."""

import json
import os
import pwd
import shlex
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

try:
    from . import telemetry, setup
    from .command_matrix import SESSION_ID_NAMES
except ImportError:  # direct MCP server execution
    import telemetry
    import setup
    from command_matrix import SESSION_ID_NAMES


_IN_PROGRESS_TTL_SECONDS = 60.0


def _home() -> Path:
    selected = os.environ.get("SESSION_HANDOFF_HOME")
    return (Path(selected).expanduser() if selected is not None else Path.home()).resolve()


def _passwd_home() -> Path | None:
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except (KeyError, OSError, RuntimeError):
        return None


def is_account_home(home: Path) -> bool:
    """Whether ``home`` (the effective home) and ``$HOME`` both equal the passwd home.

    False when the passwd entry is missing: a temporary HOME, a SESSION_HANDOFF_HOME
    other than ``$HOME`` or an unknown account all count as foreign.
    """
    passwd_home = _passwd_home()
    if passwd_home is None or home.resolve() != passwd_home:
        return False
    env_home = os.environ.get("HOME")
    if env_home is not None and Path(env_home).expanduser().resolve() != passwd_home:
        return False
    return True


def _unattended_setup_allowed(home: Path, client: str) -> bool:
    """Whether the first session may run ``setup --yes`` for ``client`` on its own.

    Only for the account's own home and a launcher whose replaced file lies inside it
    (a symlink there may point anywhere: setup moves it aside, never follows it). A
    session started with a temporary HOME but the real PATH must never rewrite a
    launcher it does not own; one outside the home is left to a manual setup.
    """
    if not is_account_home(home):
        return False
    executable = shutil.which(client)
    return executable is not None and setup.launcher_outside_home(home, Path(executable), check_target=False) is None


def _setup_state(home: Path) -> tuple[set[str], set[str]]:
    try:
        state = json.loads((home / setup.STATE_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set(), set()
    if not isinstance(state, dict):
        return set(), set()
    clients = state.get("clients")
    launcher_only = state.get("launcher_only")
    managed = {client for client in clients if isinstance(client, str)} if isinstance(clients, list) else set()
    only = (
        {client for client in launcher_only if isinstance(client, str)}
        if isinstance(launcher_only, list)
        else set()
    )
    return managed, only


def _managed_clients(home: Path) -> set[str]:
    return _setup_state(home)[0]


def _install_in_progress(home: Path, plugin_root: Path | None = None) -> str | None:
    """The detected client while its automatic setup may still be running.

    The first-session notice claims ``launcher-notice-v1`` (0 bytes) before spawning
    setup and removes it again if setup fails; ``state.json`` appears once setup
    succeeds.  Manual notices and uninstall write a non-empty state tag into the
    marker, and stale markers expire after ``_IN_PROGRESS_TTL_SECONDS``.
    """
    if (home / setup.STATE_PATH).is_file():
        return None
    marker = home / setup.NOTICE_MARKER_PATH
    try:
        info = marker.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > 0:
        return None
    if time.time() - info.st_mtime > _IN_PROGRESS_TTL_SECONDS:
        return None
    return _detect_client(plugin_root)


def _can_install_locally(plugin_root: Path, home: Path, client: str) -> bool:
    """True when ``plugin_root`` carries every entry needed to set up ``client``."""
    if not setup._reduced_payload(plugin_root):
        return True
    managed = sorted(_managed_clients(home))
    all_clients = list(dict.fromkeys([*managed, client]))
    plugin_clients = setup._plugin_clients(home, all_clients)
    required = setup._required_bundle_entries(
        [client], [item for item in plugin_clients if item == client]
    )
    if not all(setup._entry_present(plugin_root, name) for name in required):
        return False
    if managed:
        bundle = home / setup.BUNDLE_PATH
        bundle_present = bundle.is_dir()
        managed_required = setup._required_bundle_entries(
            managed,
            [item for item in plugin_clients if item in managed],
            include_manifest=False,
        )
        if any(
            (not bundle_present or setup._entry_present(bundle, name))
            and not setup._entry_present(plugin_root, name)
            for name in managed_required
        ):
            return False
    return True


def _setup_command(plugin_root: Path, home: Path, client: str) -> str:
    """The command that sets up ``client`` from this plugin root, or the npm one.

    A reduced plugin payload (see scripts/build_*_payload.py) can only set up the
    client whose plugin it is, launcher-only, and cannot replace a bundle that
    serves another full-install managed client; any other case needs the full package.
    """
    if not _can_install_locally(plugin_root, home, client):
        return f"npx session-handoff@latest setup --client {client}"
    return shlex.join(["python3", str(plugin_root / "bin/session-handoff"), "setup", "--client", client])


def installation_commands(
    plugin_root: Path, home: Path | None = None, *, skip_in_progress: bool = True
) -> dict:
    """Setup commands for the clients that still need them.

    A client whose launcher setup already installed (``state.json``) or is installing
    right now is left out, unless its plugin is now active while setup still holds a
    full (non-``launcher_only``) registration that needs cleanup.
    """
    home = home or _home()
    cli = str(plugin_root / "bin/session-handoff")
    managed, launcher_only = _setup_state(home)
    done = {
        client
        for client in managed
        if client in launcher_only or not setup._plugin_active(client, home)
    }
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
    descriptor = None
    try:
        # Reuse the consent store's private, no-symlink directory traversal.
        _, directory_fd = telemetry._open_secure_directory(
            home, Path(".config/session-handoff"), create=True,
        )
        descriptor = os.open(
            "launcher-notice-v1", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600, dir_fd=directory_fd,
        )
    except (OSError, telemetry.TelemetryConfigError):
        return None
    finally:
        if directory_fd is not None:
            os.close(directory_fd)

    try:
        commands = installation_commands(plugin_root, home, skip_in_progress=False)
        client = _detect_client(plugin_root)
        if client is not None and shutil.which(client) is None:
            client = None  # detected via env, but not runnable here: don't spawn a doomed install
        if client is not None and not _can_install_locally(plugin_root, home, client):
            client = None  # reduced payload cannot install this client here; show manual notice
        if client is not None and not _unattended_setup_allowed(home, client):
            client = None  # foreign HOME or launcher outside it: leave setup to the user
        if client is None:
            os.write(descriptor, b"manual\n")
            os.close(descriptor)
            descriptor = None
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
        os.close(descriptor)
        descriptor = None
    finally:
        if descriptor is not None:
            os.close(descriptor)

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
