"""One-time user-scope setup for the Codex and Claude adapters."""

from __future__ import annotations

import json
import fcntl
import hashlib
import os
import shlex
import shutil
import secrets
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

try:
    from . import claude_plugin, codex_plugin
    from .claude_plugin import claude_config_dir
    from .codex_plugin import codex_home
except ImportError:  # Loaded as a top-level module by the onboarding fallback.
    import claude_plugin
    import codex_plugin
    from claude_plugin import claude_config_dir
    from codex_plugin import codex_home

CLIENTS = ("codex", "claude")
STATE_PATH = Path(".config/session-handoff/state.json")
NOTICE_MARKER_PATH = Path(".config/session-handoff/launcher-notice-v1")
BUNDLE_PATH = Path(".local/share/session-handoff/plugin")
BACKUP_SUFFIX = ".session-handoff-original"
BUNDLE_ENTRIES = (
    ".claude-plugin",
    ".codex-plugin",
    ".mcp.json",
    "mcp.json",
    "package.json",
    "README.md",
    "hooks",
    "types",
    "docs/telemetry.md",
    "docs/CHANGELOG-0.7.10.md",
    "docs/compatibility.md",
    "docs/compatibility-openai-mcp-apps.md",
    "requirements-codex-app-server.txt",
    "bin",
    "commands",
    "server",
    "skills",
    "scripts",
    "tests/compat/fixtures",
    "assets",
    "LICENSE",
    "SECURITY.md",
    "TERMS.md",
)
CODEX_REQUIRED_ENTRIES = BUNDLE_ENTRIES
CLAUDE_REQUIRED_ENTRIES = (
    ".claude-plugin",
    ".mcp.json",
    "package.json",
    "README.md",
    "hooks",
    "types",
    "bin",
    "commands",
    "server",
    "skills",
    "LICENSE",
)
# A client whose plugin is enabled gets the launcher only, so the reduced plugin
# payload of that client suffices: the launcher entries plus its plugin manifest.
# Once managed launcher-only, only the shared launcher runtime entries are needed
# from the persistent bundle (its manifest lives in its own plugin cache).
COMMON_LAUNCHER_ONLY_REQUIRED_ENTRIES = (
    "package.json",
    "bin",
    "server",
    "LICENSE",
)
CLAUDE_LAUNCHER_ONLY_REQUIRED_ENTRIES = (
    ".claude-plugin",
    *COMMON_LAUNCHER_ONLY_REQUIRED_ENTRIES,
)
CODEX_LAUNCHER_ONLY_REQUIRED_ENTRIES = (
    ".codex-plugin",
    *COMMON_LAUNCHER_ONLY_REQUIRED_ENTRIES,
)
LAUNCHER_ONLY_REQUIRED_ENTRIES = {
    "claude": CLAUDE_LAUNCHER_ONLY_REQUIRED_ENTRIES,
    "codex": CODEX_LAUNCHER_ONLY_REQUIRED_ENTRIES,
}
PAYLOAD_MARKER = "sessionHandoffPayload"
EXTERNAL_LAUNCHER_DIRS = (Path("/usr/bin"), Path("/usr/local/bin"))


class SetupError(ValueError):
    """A safe, actionable setup error."""


def _skill_path(home: Path, client: str) -> Path:
    if client == "claude":
        return claude_config_dir(home) / "skills/session-handoff/SKILL.md"
    return codex_home(home) / "skills/session-handoff/SKILL.md"


def _skill_cleanup_paths(home: Path, client: str) -> list[Path]:
    primary = _skill_path(home, client)
    paths = [primary]
    if client == "codex":
        # Versions <= 0.7.7 always wrote the Codex skill under <home>/.codex/skills
        # even when CODEX_HOME pointed elsewhere.
        legacy = home / ".codex/skills/session-handoff/SKILL.md"
        if legacy != primary:
            paths.append(legacy)
    return paths


def _plugin_active(client: str, home: Path) -> bool:
    module = claude_plugin if client == "claude" else codex_plugin
    return module.plugin_active(home)


def _user_mcp_state(client: str, home: Path, server: Path) -> str:
    module = claude_plugin if client == "claude" else codex_plugin
    return module.user_mcp_state(home, server)


def _user_mcp_entry(client: str, home: Path) -> dict[str, object] | None:
    module = claude_plugin if client == "claude" else codex_plugin
    return module.user_mcp_entry(home)


def _client_config_path(client: str, home: Path) -> Path:
    module = claude_plugin if client == "claude" else codex_plugin
    return module.config_path(home)


def _validate_clients(clients: list[str]) -> list[str]:
    selected = list(dict.fromkeys(clients))
    if not selected or any(client not in CLIENTS for client in selected):
        raise SetupError("clients must contain codex, claude, or both")
    return selected


def setup_plan(
    package_root: Path,
    home: Path,
    clients: list[str],
    *,
    executable_paths: dict[str, Path] | None = None,
) -> dict[str, object]:
    selected = _validate_clients(clients)
    paths = executable_paths or {
        client: Path(shutil.which(client) or "") for client in selected
    }
    return {
        "bundle": str(home / BUNDLE_PATH),
        "server": str(home / BUNDLE_PATH / "server/handoff_mcp.py"),
        "skills": {client: str(_skill_path(home, client)) for client in selected},
        "launchers": {client: str(paths[client]) for client in selected},
        "clients": selected,
        "launcher_only": _plugin_clients(home, selected),
    }


def launcher_outside_home(home: Path, launcher: Path, *, check_target: bool = True) -> Path | None:
    """The path that takes wrapping ``launcher`` outside ``home``, or None if it stays inside.

    Checked with resolve(): first the file setup replaces (the launcher name in its
    resolved directory: a symlinked launcher is moved aside, never followed), then,
    with ``check_target``, the launcher's fully resolved target. A path that cannot be
    resolved counts as outside and is returned as given.
    """
    try:
        root = home.resolve()
        written = launcher.parent.resolve() / launcher.name
        if not written.is_relative_to(root):
            return written
        target = launcher.resolve()
        if check_target and not target.is_relative_to(root):
            return target
        return None
    except (OSError, RuntimeError):
        return launcher


def _plugin_clients(home: Path, clients: list[str]) -> list[str]:
    """Clients whose MCP server and skill are already supplied by an enabled plugin.

    For them setup installs the launcher alone, so the tools are not registered twice.
    """
    return [client for client in clients if _plugin_active(client, home)]


def _client_list_state(state: dict[str, object], key: str, state_path: Path) -> list[str]:
    value = state.get(key, [])
    if not isinstance(value, list) or any(client not in CLIENTS for client in value):
        raise SetupError(f"invalid session-handoff state: {state_path}")
    return list(value)


def _launcher_only_state(state: dict[str, object], state_path: Path) -> list[str]:
    return _client_list_state(state, "launcher_only", state_path)


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(content, encoding="utf-8")
    os.replace(temporary, path)


def _write_json(path: Path, payload: dict[str, object]) -> None:
    _write_text(path, json.dumps(payload, indent=2) + "\n")


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def _load_state(path: Path) -> dict[str, object]:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SetupError(f"invalid session-handoff state: {path}") from exc
    if not isinstance(state, dict):
        raise SetupError(f"invalid session-handoff state: {path}")
    return state


def _validated_path(value: object, label: str) -> Path:
    if not isinstance(value, (str, Path)):
        raise SetupError(f"invalid session-handoff {label} path")
    path = Path(value)
    if not path.is_absolute():
        raise SetupError(f"invalid session-handoff {label} path")
    try:
        return Path(os.path.abspath(path))
    except (OSError, ValueError) as exc:
        raise SetupError(f"invalid session-handoff {label} path") from exc


def _validate_launcher(home: Path, client: str, value: object) -> Path:
    launcher = _validated_path(value, f"{client} launcher")
    if launcher.name != client:
        raise SetupError(f"invalid session-handoff {client} launcher path")
    try:
        parent = launcher.parent.resolve(strict=False)
        home_root = home.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise SetupError(f"invalid session-handoff {client} launcher path") from exc
    if not parent.is_relative_to(home_root) and parent not in EXTERNAL_LAUNCHER_DIRS:
        try:
            trusted_external = launcher.is_symlink() or bool(launcher.stat().st_mode & 0o111)
        except OSError:
            trusted_external = False
        if not trusted_external:
            raise SetupError(f"invalid session-handoff {client} launcher path")
    return launcher


def _validate_backup(launcher: Path, value: object) -> Path:
    backup = _validated_path(value, "backup")
    expected = launcher.with_name(launcher.name + BACKUP_SUFFIX)
    if backup != expected:
        raise SetupError(f"invalid session-handoff backup path: {backup}")
    return backup


def _validate_target(launcher: Path, backup: Path, value: object) -> Path:
    target = _validated_path(value, "target")
    active_prefix = launcher.name + ".session-handoff-active"
    if target == backup:
        return target
    if target.parent != launcher.parent or not (
        target.name == active_prefix
        or (
            target.name.startswith(active_prefix + "-")
            and target.name[len(active_prefix) + 1 :].isdigit()
        )
    ):
        raise SetupError(f"invalid session-handoff target path: {target}")
    return target


def _validate_state_paths(
    home: Path,
    clients: list[str],
    state: dict[str, object],
    *,
    fallback_launchers: dict[str, object] | None = None,
) -> tuple[dict[str, Path], dict[str, Path], dict[str, Path]]:
    expected_bundle = Path(os.path.abspath(home / BUNDLE_PATH))
    if "bundle" in state and _validated_path(state["bundle"], "bundle") != expected_bundle:
        raise SetupError(f"invalid session-handoff bundle path: {state['bundle']}")

    mappings = {
        name: state.get(name, {})
        for name in ("launchers", "backups", "targets")
    }
    if not all(isinstance(value, dict) for value in mappings.values()):
        raise SetupError("invalid session-handoff state paths")
    if any(
        client not in clients
        for mapping in mappings.values()
        for client in mapping
    ):
        raise SetupError("invalid session-handoff state paths")

    launchers: dict[str, Path] = {}
    backups: dict[str, Path] = {}
    targets: dict[str, Path] = {}
    for client in clients:
        if client in mappings["launchers"]:
            launcher_value = mappings["launchers"][client]
            launcher = _validate_launcher(home, client, launcher_value)
        elif fallback_launchers is not None and client in fallback_launchers:
            launcher_value = fallback_launchers[client]
            launcher = _validated_path(launcher_value, f"{client} launcher")
            if launcher.name != client:
                raise SetupError(f"invalid session-handoff {client} launcher path")
        else:
            raise SetupError(f"invalid session-handoff launcher path for {client}")
        backup_value = mappings["backups"].get(
            client,
            launcher.with_name(launcher.name + BACKUP_SUFFIX),
        )
        backup = _validate_backup(launcher, backup_value)
        target = _validate_target(
            launcher,
            backup,
            mappings["targets"].get(client, backup),
        )
        launchers[client], backups[client], targets[client] = launcher, backup, target
    return launchers, backups, targets


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_wrapper(path: Path, client: str) -> bool:
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return content.startswith("#!/bin/sh\n") and f" run {client} " in content


def _mcp_command(client: str, executable: Path, action: str) -> list[str]:
    command = [str(executable), "mcp", action]
    if client == "claude":
        command += ["--scope", "user"]
    return command + ["session-handoff"]


def _mcp_add_command(client: str, executable: Path, server: Path) -> list[str]:
    return _mcp_command(client, executable, "add") + [
        "--env",
        f"SESSION_HANDOFF_CLIENT={client}",
        "--",
        "python3",
        str(server),
    ]


def _mcp_restore_command(
    client: str,
    executable: Path,
    server: Path,
    original_entry: dict[str, object] | None,
) -> list[str]:
    if isinstance(original_entry, dict) and isinstance(original_entry.get("command"), str):
        command = _mcp_command(client, executable, "add")
        env_map = original_entry.get("env")
        if isinstance(env_map, dict):
            for key, value in env_map.items():
                if isinstance(key, str) and isinstance(value, str):
                    command += ["--env", f"{key}={value}"]
        command += ["--", original_entry["command"]]
        args = original_entry.get("args")
        if isinstance(args, list):
            command.extend(arg for arg in args if isinstance(arg, str))
        return command
    return _mcp_add_command(client, executable, server)


def _required_bundle_entries(
    clients: list[str],
    launcher_only: list[str] | None = None,
    *,
    include_manifest: bool = True,
) -> tuple[str, ...]:
    only = set(launcher_only or ())
    required: list[str] = []
    for client in clients:
        if client in only:
            entries = (
                LAUNCHER_ONLY_REQUIRED_ENTRIES[client]
                if include_manifest
                else COMMON_LAUNCHER_ONLY_REQUIRED_ENTRIES
            )
        elif client == "codex":
            entries = CODEX_REQUIRED_ENTRIES
        else:
            entries = CLAUDE_REQUIRED_ENTRIES
        for name in entries:
            if name not in required:
                required.append(name)
    return tuple(required)


def _entry_present(root: Path, name: str) -> bool:
    entry = root / name
    return entry.is_dir() or entry.is_file()


def _reduced_payload(package_root: Path) -> str | None:
    """Return ``"claude"`` or ``"codex"`` for a reduced plugin payload, else ``None``.

    Reduced payloads are generated per client (scripts/build_claude_payload.py,
    scripts/build_codex_payload.py) and carry a ``sessionHandoffPayload`` marker in
    package.json.  Payloads published before the marker existed are recognized by
    shipping exactly one of the two plugin manifests.
    """
    pkg_path = package_root / "package.json"
    if pkg_path.is_file():
        try:
            pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
            marker = pkg.get(PAYLOAD_MARKER) if isinstance(pkg, dict) else None
            if marker in ("claude", "codex"):
                return marker
        except (OSError, ValueError):
            pass
    has_claude = (package_root / ".claude-plugin").is_dir()
    has_codex = (package_root / ".codex-plugin").exists()
    if has_claude and not has_codex:
        return "claude"
    if has_codex and not has_claude:
        return "codex"
    return None


def _is_reduced_claude_payload(package_root: Path) -> bool:
    return _reduced_payload(package_root) == "claude"


def _stage_bundle(
    package_root: Path,
    bundle: Path,
    *,
    clients: list[str] | None = None,
    launcher_only: list[str] | None = None,
    managed_clients: list[str] | None = None,
    managed_launcher_only: list[str] | None = None,
) -> Path:
    # Validate by the entries each client needs, never by file count: an npm
    # install, a stray file or a smaller release with every required entry is fine.
    reduced = _reduced_payload(package_root)
    hint = (
        f"; this is the reduced {reduced} plugin payload, which only supports launcher-only "
        f"setup for {reduced} while its plugin is enabled. "
        "Run `npx session-handoff@latest setup` from the full package"
        if reduced
        else ""
    )
    if clients is not None:
        required = _required_bundle_entries(clients, launcher_only)
        missing = [name for name in required if not _entry_present(package_root, name)]
        if missing:
            raise SetupError(
                f"package at {package_root} is missing required files "
                f"({', '.join(missing)}){hint}"
            )
    if managed_clients:
        # Never replace a bundle that serves a managed client with a source that
        # lacks its entries; with no bundle on disk the source must carry them all.
        bundle_present = bundle.is_dir()
        managed_required = _required_bundle_entries(
            managed_clients, managed_launcher_only, include_manifest=False
        )
        missing_managed = [
            name
            for name in managed_required
            if (not bundle_present or _entry_present(bundle, name))
            and not _entry_present(package_root, name)
        ]
        if missing_managed:
            managed_label = ", ".join(managed_clients)
            raise SetupError(
                f"refusing to replace existing bundle for managed client(s) ({managed_label}): "
                f"package at {package_root} is missing required files "
                f"({', '.join(missing_managed)}){hint}"
            )
    bundle.parent.mkdir(parents=True, exist_ok=True)
    app_root = bundle.parent.lstat()
    if not stat.S_ISDIR(app_root.st_mode) or stat.S_ISLNK(app_root.st_mode) or app_root.st_uid != os.geteuid():
        raise SetupError(f"unsafe session-handoff data directory: {bundle.parent}")
    bundle.parent.chmod(0o700)
    staging = Path(tempfile.mkdtemp(prefix=f".{bundle.name}.staging-", dir=bundle.parent))
    try:
        for name in BUNDLE_ENTRIES:
            source = package_root / name
            target = staging / name
            if source.is_dir():
                shutil.copytree(
                    source,
                    target,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                )
            elif source.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
    except BaseException:
        _remove(staging)
        raise
    return staging


def _capture(path: Path) -> tuple[str, bytes | str, int] | None:
    if path.is_symlink():
        return ("symlink", os.readlink(path), 0)
    if path.is_file():
        return ("file", path.read_bytes(), path.stat().st_mode & 0o777)
    return None


def _restore(path: Path, snapshot: tuple[str, bytes | str, int] | None) -> None:
    _remove(path)
    if snapshot is None:
        return
    kind, value, mode = snapshot
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "symlink":
        path.symlink_to(value)
    else:
        path.write_bytes(value)
        path.chmod(mode)


def _capture_config_content(path: Path) -> tuple[bytes, int] | None:
    """Snapshot config file bytes and mode, following symlinks."""
    try:
        if not path.is_file():
            return None
        return (path.read_bytes(), path.stat().st_mode & 0o777)
    except OSError:
        return None


def _read_config_bytes(path: Path) -> bytes | None:
    try:
        if not path.is_file():
            return None
        return path.read_bytes()
    except OSError:
        return None


def _restore_config_in_place(path: Path, data: bytes, mode: int) -> None:
    """Restore config bytes; for symlinks rewrite the target in place without replacing the link."""
    if path.is_symlink():
        target = path.resolve(strict=False)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "wb") as stream:
            stream.write(data)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.rollback.tmp")
    try:
        temporary.write_bytes(data)
        temporary.chmod(mode)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _mark_notice_uninstalled(home: Path) -> None:
    marker = home / NOTICE_MARKER_PATH
    try:
        info = marker.lstat()
    except OSError:
        return
    if not stat.S_ISREG(info.st_mode):
        return
    try:
        descriptor = os.open(
            marker,
            os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
        )
    except OSError:
        return
    try:
        os.write(descriptor, b"uninstalled\n")
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _wrapper(client: str, supervisor: Path, executable: Path) -> str:
    return (
        "#!/bin/sh\n"
        f"exec python3 {shlex.quote(str(supervisor))} run {client} "
        f"--executable {shlex.quote(str(executable))} \"$@\"\n"
    )


def _run_default(argv: list[str]) -> None:
    subprocess.run(argv, check=True)


@contextmanager
def _setup_lock(home: Path):
    """Serialize install_setup/restore_setup for one home: concurrent calls
    (e.g. an automatic and a manual setup started around the same time) must
    not interleave their read-modify-write of state.json and the launchers."""
    lock_dir = home / STATE_PATH.parent
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / "setup.lock"
    if lock_path.is_symlink():
        raise SetupError(f"refusing to lock through a symlink: {lock_path}")
    # Only lock *acquisition* is wrapped: a failure here is ours to translate.
    # Once acquired, the caller's own body runs unwrapped below, so whatever
    # it raises (SetupError, a raw OSError, anything) propagates unchanged.
    try:
        descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        raise SetupError(f"could not lock session-handoff setup: {lock_path}") from exc
    with os.fdopen(descriptor, "r+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def install_setup(
    package_root: Path,
    home: Path,
    clients: list[str],
    *,
    executable_paths: dict[str, Path],
    runner: Callable[[list[str]], None] = _run_default,
) -> dict[str, object]:
    """Install the persistent plugin bundle and user-scoped client adapters."""

    with _setup_lock(home):

        selected = _validate_clients(clients)
        state_path = home / STATE_PATH
        previous_state = state_path.read_bytes() if state_path.is_file() else None
        state = _load_state(state_path) if previous_state is not None else {}
        managed = state.get("clients", [])
        if not isinstance(managed, list) or any(client not in CLIENTS for client in managed):
            raise SetupError(f"invalid session-handoff state: {state_path}")
        managed = list(dict.fromkeys(managed))
        previous_launcher_only = _launcher_only_state(state, state_path)
        previous_orphans = _client_list_state(state, "mcp_orphans", state_path)
        all_clients = list(dict.fromkeys([*managed, *selected]))
        new_clients = [client for client in all_clients if client not in managed]
        plugin_clients = _plugin_clients(home, all_clients)
        need_skill = any(client not in plugin_clients for client in all_clients)
        skill_source = package_root / "skills/session-handoff/SKILL.md"
        if need_skill and not skill_source.is_file():
            raise SetupError(f"plugin skill not found: {skill_source}")
        skill_content = skill_source.read_text(encoding="utf-8") if skill_source.is_file() else ""
        skill_hashes = state.get("skill_hashes", {})
        if not isinstance(skill_hashes, dict):
            raise SetupError(f"invalid session-handoff state: {state_path}")
        launchers, backups, targets = _validate_state_paths(
            home,
            all_clients,
            state,
            fallback_launchers={
                client: executable_paths[client]
                for client in selected
                if client in executable_paths
            },
        )
        plan = setup_plan(package_root, home, all_clients, executable_paths=launchers)
        bundle = Path(plan["bundle"])
        server = Path(plan["server"])
        supervisor = bundle / "bin/session-handoff"

        # Preflight all user-owned files before changing anything.
        for client in all_clients:
            skill = Path(plan["skills"][client])
            if (
                client not in plugin_clients
                and skill.exists()
                and skill.read_text(encoding="utf-8") != skill_content
                and not (client in managed and skill_hashes.get(client) == _digest(skill.read_text(encoding="utf-8")))
            ):
                raise SetupError(f"refusing to overwrite user-owned skill: {skill}")
            launcher, backup, target = launchers[client], backups[client], targets[client]
            executable = launcher
            if not executable.is_file() and not executable.is_symlink():
                if not (client in managed and backup.is_file()):
                    raise SetupError(f"client executable not found: {executable}")
            if client in new_clients and backup.exists():
                raise SetupError(f"launcher backup already exists: {backup}")
            if not launcher.parent.exists() or not os.access(launcher.parent, os.W_OK):
                raise SetupError(f"launcher directory is not writable: {launcher.parent}")
            if (
                client in managed
                and not (launcher.exists() or launcher.is_symlink())
                and not target.exists()
            ):
                raise SetupError(f"managed launcher is missing: {launcher}")

        staging: Path | None = _stage_bundle(
            package_root,
            bundle,
            clients=selected,
            launcher_only=[client for client in plugin_clients if client in selected],
            managed_clients=managed,
            managed_launcher_only=[client for client in plugin_clients if client in managed],
        )
        old_bundle: Path | None = None
        skill_changes: list[tuple[Path, tuple[str, bytes | str, int] | None]] = []
        launcher_changes: list[tuple[Path, Path | None, tuple[str, bytes | str, int] | None]] = []
        registered: list[tuple[str, Path]] = []
        orphaned: list[str] = []
        removed_registrations: list[dict[str, object]] = []
        try:
            if bundle.exists():
                old_bundle = Path(tempfile.mkdtemp(prefix=f".{bundle.name}.rollback-", dir=bundle.parent))
                old_bundle.rmdir()
                os.replace(bundle, old_bundle)
            os.replace(staging, bundle)
            staging = None

            for client in all_clients:
                skill = Path(plan["skills"][client])
                if client in plugin_clients:
                    # The plugin ships the skill: drop only our own earlier copy.
                    for candidate in _skill_cleanup_paths(home, client):
                        if candidate.is_file() and skill_hashes.get(client) == _digest(
                            candidate.read_text(encoding="utf-8")
                        ):
                            skill_changes.append((candidate, _capture(candidate)))
                            _remove(candidate)
                    continue
                snapshot = _capture(skill)
                if snapshot is not None and skill.read_text(encoding="utf-8") == skill_content:
                    continue
                skill_changes.append((skill, snapshot))
                _write_text(skill, skill_content)

            for client in all_clients:
                executable = targets[client] if client in managed else launchers[client]
                registered_before = client in managed and (
                    client not in previous_launcher_only or client in previous_orphans
                )
                if client in plugin_clients:
                    # The plugin ships the MCP server: remove only our own earlier
                    # user entry, matched by server path; never when foreign or unknown.
                    if registered_before and _user_mcp_state(client, home, server) == "ours":
                        original_entry = _user_mcp_entry(client, home)
                        cfg_path = _client_config_path(client, home)
                        cfg_before = _capture_config_content(cfg_path)
                        command = _mcp_command(client, executable, "remove")
                        try:
                            runner(command)
                        except (OSError, subprocess.CalledProcessError) as exc:
                            # The entry stays next to the plugin's server: say so, and keep
                            # it tracked so the next setup retries and uninstall removes it.
                            orphaned.append(client)
                            print(
                                f"warning: could not remove the earlier {client} MCP server "
                                f"'session-handoff' registered by setup ({exc}); it stays "
                                f"registered next to the {client} plugin and duplicates its "
                                f"tools. Remove it with: {shlex.join(command)}",
                                file=sys.stderr,
                            )
                        else:
                            cfg_after = _read_config_bytes(cfg_path)
                            removed_registrations.append(
                                {
                                    "client": client,
                                    "executable": executable,
                                    "original_entry": original_entry,
                                    "cfg_path": cfg_path,
                                    "cfg_before": cfg_before,
                                    "disk_modified": cfg_before is not None and cfg_after != cfg_before[0],
                                    "cfg_expected": cfg_after,
                                }
                            )
                    continue
                removal_record: dict[str, object] | None = None
                if registered_before:
                    original_entry = _user_mcp_entry(client, home)
                    cfg_path = _client_config_path(client, home)
                    cfg_before = _capture_config_content(cfg_path)
                    runner(_mcp_command(client, executable, "remove"))
                    cfg_after = _read_config_bytes(cfg_path)
                    removal_record = {
                        "client": client,
                        "executable": executable,
                        "original_entry": original_entry,
                        "cfg_path": cfg_path,
                        "cfg_before": cfg_before,
                        "disk_modified": cfg_before is not None and cfg_after != cfg_before[0],
                        "cfg_expected": cfg_after,
                    }
                    removed_registrations.append(removal_record)
                runner(_mcp_add_command(client, executable, server))
                if removal_record is not None:
                    removal_record["cfg_expected"] = _read_config_bytes(removal_record["cfg_path"])
                registered.append((client, executable))

            for client in all_clients:
                launcher, backup, target = launchers[client], backups[client], targets[client]
                snapshot = _capture(launcher)
                moved_to: Path | None = None
                if client in new_clients:
                    os.replace(launcher, backup)
                    target = backup
                    targets[client] = target
                    moved_to = backup
                elif not _is_wrapper(launcher, client):
                    if launcher.exists() or launcher.is_symlink():
                        if target.exists():
                            active = launcher.with_name(launcher.name + ".session-handoff-active")
                            suffix = 1
                            while active.exists():
                                active = launcher.with_name(
                                    f"{launcher.name}.session-handoff-active-{suffix}"
                                )
                                suffix += 1
                            target = active
                            targets[client] = target
                        os.replace(launcher, target)
                        moved_to = target
                    elif not target.exists():
                        raise SetupError(f"managed launcher is missing: {launcher}")
                launcher_changes.append((launcher, moved_to, snapshot))
                _write_text(launcher, _wrapper(client, supervisor, target))
                launcher.chmod(0o755)

            new_state = {
                "version": 2,
                "bundle": str(bundle),
                "clients": all_clients,
                "backups": {client: str(backups[client]) for client in all_clients},
                "launchers": {client: str(launchers[client]) for client in all_clients},
                "targets": {client: str(targets[client]) for client in all_clients},
                "skill_hashes": {
                    client: _digest(skill_content)
                    for client in all_clients
                    if client not in plugin_clients
                },
                "launcher_only": list(plugin_clients),
                "mcp_orphans": orphaned,
            }
            for key in ("installation_id", "lifecycle_registration_day_utc", "lifecycle_registered", "status_observed_day_utc", "status_observed_version"):
                if key in state:
                    new_state[key] = state[key]
            _write_json(state_path, new_state)
        except BaseException:
            for launcher, moved_to, snapshot in reversed(launcher_changes):
                _remove(launcher)
                if moved_to is not None and moved_to.exists():
                    os.replace(moved_to, launcher)
                else:
                    _restore(launcher, snapshot)
            restorable_configs: dict[str, tuple[Path, tuple[bytes, int]]] = {}
            for record in removed_registrations:
                client_name = record["client"]
                cfg_path = record["cfg_path"]
                cfg_before = record["cfg_before"]
                if (
                    record["disk_modified"]
                    and isinstance(cfg_path, Path)
                    and isinstance(cfg_before, tuple)
                    and _read_config_bytes(cfg_path) == record["cfg_expected"]
                ):
                    restorable_configs[str(client_name)] = (cfg_path, cfg_before)
            for client, executable in reversed(registered):
                if client in restorable_configs:
                    continue
                try:
                    runner(_mcp_command(client, executable, "remove"))
                except (OSError, subprocess.CalledProcessError, RuntimeError):
                    pass
            for record in reversed(removed_registrations):
                client = str(record["client"])
                executable = record["executable"]
                original_entry = record["original_entry"]
                try:
                    if client in restorable_configs:
                        restore_path, (data, mode) = restorable_configs[client]
                        _restore_config_in_place(restore_path, data, mode)
                    else:
                        runner(_mcp_restore_command(client, executable, server, original_entry))
                except (OSError, subprocess.CalledProcessError, RuntimeError):
                    pass
            for skill, snapshot in reversed(skill_changes):
                _restore(skill, snapshot)
            _remove(bundle)
            if old_bundle is not None and old_bundle.exists():
                os.replace(old_bundle, bundle)
            if staging is not None and staging.exists():
                _remove(staging)
            if previous_state is None:
                _remove(state_path)
            else:
                state_path.write_bytes(previous_state)
            raise
        else:
            if old_bundle is not None and old_bundle.exists():
                _remove(old_bundle)
            return {
                "installed": True,
                "already_configured": not new_clients,
                "clients": all_clients,
            }


def restore_setup(
    home: Path,
    *,
    clients: list[str] | None = None,
    runner: Callable[[list[str]], None] = _run_default,
) -> dict[str, object]:
    """Restore selected launchers, preserving shared files while clients remain."""

    with _setup_lock(home):

        state_path = home / STATE_PATH
        if not state_path.is_file():
            return {"restored": False, "already_clean": True}
        state = _load_state(state_path)
        managed_clients = state.get("clients", [])
        skill_hashes = state.get("skill_hashes", {})
        if (
            not isinstance(managed_clients, list)
            or any(client not in CLIENTS for client in managed_clients)
            or not isinstance(skill_hashes, dict)
        ):
            raise SetupError(f"invalid session-handoff state: {state_path}")
        launcher_only = _launcher_only_state(state, state_path)
        orphans = _client_list_state(state, "mcp_orphans", state_path)
        selected = list(managed_clients) if clients is None else _validate_clients(clients)
        unmanaged = [client for client in selected if client not in managed_clients]
        if unmanaged:
            raise SetupError("client is not managed: " + ", ".join(unmanaged))
        remaining = [client for client in managed_clients if client not in selected]

        launchers, backups, targets = _validate_state_paths(home, managed_clients, state)
        restore_plan: list[tuple[str, Path, Path, Path]] = []
        for client in selected:
            launcher, backup, target = launchers[client], backups[client], targets[client]
            if not _is_wrapper(launcher, client):
                raise SetupError(f"managed launcher changed externally: {launcher}")
            if not (target.exists() or target.is_symlink() or backup.exists() or backup.is_symlink()):
                raise SetupError(f"original launcher is missing: {backup}")
            restore_plan.append((client, launcher, backup, target))

        server = Path(os.path.abspath(home / BUNDLE_PATH)) / "server/handoff_mcp.py"
        for client, launcher, backup, target in restore_plan:
            if client in launcher_only and client not in orphans:
                continue  # the plugin owns the MCP server; setup holds no registration
            if client in orphans and _user_mcp_state(client, home, server) != "ours":
                continue  # already removed manually, replaced by a foreign entry, or unreadable
            try:
                runner(_mcp_command(client, target if target.exists() else backup, "remove"))
            except (OSError, subprocess.CalledProcessError):
                raise SetupError(f"could not remove MCP registration for {client}")

        for client, launcher, backup, target in restore_plan:
            _remove(launcher)
            os.replace(target if target.exists() or target.is_symlink() else backup, launcher)
            if target != backup:
                _remove(backup)

        for client in selected:
            for skill in _skill_cleanup_paths(home, client):
                if skill.is_file() and skill_hashes.get(client) == _digest(
                    skill.read_text(encoding="utf-8")
                ):
                    _remove(skill)
        if remaining:
            state["clients"] = remaining
            for key in ("launchers", "backups", "targets", "skill_hashes"):
                mapping = state.get(key, {})
                state[key] = {
                    client: mapping[client]
                    for client in remaining
                    if isinstance(mapping, dict) and client in mapping
                }
            state["launcher_only"] = [client for client in launcher_only if client in remaining]
            state["mcp_orphans"] = [client for client in orphans if client in remaining]
            _write_json(state_path, state)
        else:
            bundle = Path(os.path.abspath(home / BUNDLE_PATH))
            _remove(bundle)
            _remove(state_path)
            _mark_notice_uninstalled(home)
        return {
            "restored": True,
            "already_clean": False,
            "clients": selected,
            "remaining_clients": remaining,
            "installation_id": None if remaining else state.get("installation_id"),
        }


def ensure_installation_id(home: Path) -> str | None:
    """Create the per-home lifecycle ID only after explicit v2 consent."""
    with _setup_lock(home):
        state_path = home / STATE_PATH
        if not state_path.is_file():
            return None
        state = _load_state(state_path)
        value = state.get("installation_id")
        if isinstance(value, str) and len(value) == 32 and all(char in "0123456789abcdef" for char in value):
            return value
        value = secrets.token_hex(16)
        state["installation_id"] = value
        _write_json(state_path, state)
        return value


def status_observation_due(home: Path, plugin_version: str, day_utc: str) -> bool:
    state_path = home / STATE_PATH
    if not state_path.is_file():
        return False
    state = _load_state(state_path)
    return state.get("status_observed_day_utc") != day_utc or state.get("status_observed_version") != plugin_version


def mark_status_observed(home: Path, day_utc: str, plugin_version: str, installation_id: str) -> None:
    with _setup_lock(home):
        state_path = home / STATE_PATH
        if not state_path.is_file():
            return
        state = _load_state(state_path)
        if state.get("installation_id") != installation_id:
            return
        state["status_observed_day_utc"] = day_utc
        state["status_observed_version"] = plugin_version
        _write_json(state_path, state)


def lifecycle_registered(home: Path) -> bool:
    state_path = home / STATE_PATH
    if not state_path.is_file():
        return False
    return _load_state(state_path).get("lifecycle_registered") is True


def mark_lifecycle_registered(home: Path, day_utc: str, installation_id: str) -> None:
    with _setup_lock(home):
        state_path = home / STATE_PATH
        if not state_path.is_file():
            return
        state = _load_state(state_path)
        if state.get("installation_id") != installation_id:
            return
        state["lifecycle_registered"] = True
        state["lifecycle_registration_day_utc"] = day_utc
        _write_json(state_path, state)


def clear_installation_id(home: Path) -> None:
    with _setup_lock(home):
        state_path = home / STATE_PATH
        if not state_path.is_file():
            return
        state = _load_state(state_path)
        had_id = "installation_id" in state
        had_day = "lifecycle_registration_day_utc" in state
        had_marker = "lifecycle_registered" in state
        had_status_day = "status_observed_day_utc" in state
        had_status_version = "status_observed_version" in state
        state.pop("installation_id", None)
        state.pop("lifecycle_registration_day_utc", None)
        state.pop("lifecycle_registered", None)
        state.pop("status_observed_day_utc", None)
        state.pop("status_observed_version", None)
        if had_id or had_day or had_marker or had_status_day or had_status_version:
            _write_json(state_path, state)


def render_plan(plan: dict[str, object]) -> str:
    lines = ["Session Handoff setup", "", "Changes:" ]
    lines.append(f"- persistent plugin: {plan['bundle']}")
    for client in plan["clients"]:
        if client not in plan.get("launcher_only", []):
            lines.append(f"- {client} skill: {plan['skills'][client]}")
        lines.append(f"- {client} managed launcher: {plan['launchers'][client]}")
    for client in plan.get("launcher_only", []):
        lines.append(
            f"- {client.capitalize()} plugin session-handoff detected: only the launcher is installed "
            "(no user MCP server, no user skill; any earlier copy made by setup is removed)"
        )
    if set(plan["clients"]) - set(plan.get("launcher_only", [])):
        lines.append("- user-scoped MCP server: session-handoff")
    lines.append("")
    lines.append("Existing launchers are backed up as *.session-handoff-original.")
    return "\n".join(lines)
