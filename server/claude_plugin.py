"""Read-only probes of the user's Claude Code installation shared by setup and doctor."""

from __future__ import annotations

import json
import os
from pathlib import Path

PLUGIN_NAME = "session-handoff"
MCP_NAME = "session-handoff"


def _load_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def claude_config_dir(home: Path) -> Path:
    """Return the Claude Code config directory, honoring ``CLAUDE_CONFIG_DIR``."""
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured).expanduser() if configured else home / ".claude"


def _claude_json_path(home: Path) -> Path:
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    if configured:
        return Path(configured).expanduser() / ".claude.json"
    return home / ".claude.json"


def config_path(home: Path) -> Path:
    """Return the path to ``.claude.json`` for user-scope MCP entries."""
    return _claude_json_path(home)


def plugin_active(home: Path) -> bool:
    """True when the user-scope Claude plugin ``session-handoff@<marketplace>`` is active.

    The plugin already provides the MCP server and the skill, so a user-scope
    copy would duplicate every tool.  Only user-scope installs in
    ``installed_plugins.json`` (with an install path that still holds the
    server) qualify.  Consistent with Claude Code's default, a plugin present
    in ``installed_plugins.json`` is treated as enabled unless explicitly set
    to ``false`` in ``settings.json``'s ``enabledPlugins``.
    """
    config_dir = claude_config_dir(home)
    plugins = _load_json(config_dir / "plugins/installed_plugins.json").get("plugins")
    if not isinstance(plugins, dict):
        return False
    raw_enabled = _load_json(config_dir / "settings.json").get("enabledPlugins")
    enabled = raw_enabled if isinstance(raw_enabled, dict) else {}
    for key, installs in plugins.items():
        if not key.startswith(PLUGIN_NAME + "@") or enabled.get(key) is False:
            continue
        for install in installs if isinstance(installs, list) else []:
            if not isinstance(install, dict):
                continue
            scope = install.get("scope")
            if scope is not None and scope != "user":
                continue
            root = install.get("installPath")
            if isinstance(root, str) and (Path(root) / "server/handoff_mcp.py").is_file():
                return True
    return False


def has_user_mcp_entry(home: Path) -> bool:
    """True when user-scope ``mcpServers`` in ``.claude.json`` defines ``session-handoff``."""
    path = _claude_json_path(home)
    if not path.is_file():
        return False
    document = _load_json(path)
    servers = document.get("mcpServers")
    return isinstance(servers, dict) and servers.get(MCP_NAME) is not None


def user_mcp_entry(home: Path) -> dict | None:
    """Return a copy of user-scope ``mcpServers.session-handoff`` if present."""
    path = _claude_json_path(home)
    if not path.is_file():
        return None
    document = _load_json(path)
    servers = document.get("mcpServers")
    entry = servers.get(MCP_NAME) if isinstance(servers, dict) else None
    return dict(entry) if isinstance(entry, dict) else None


def user_mcp_state(home: Path, server: Path) -> str:
    """Classify the user-scope ``session-handoff`` MCP entry of ``~/.claude.json``.

    ``ours``: it launches this setup's bundle server; ``foreign``: something
    else; ``absent``: no entry; ``unknown``: the file cannot be read.
    """
    path = _claude_json_path(home)
    if not path.is_file():
        return "unknown"
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "unknown"
    servers = document.get("mcpServers") if isinstance(document, dict) else None
    entry = servers.get(MCP_NAME) if isinstance(servers, dict) else None
    if entry is None:
        return "absent"
    args = entry.get("args") if isinstance(entry, dict) else None
    if isinstance(args, list):
        try:
            resolved_server = server.resolve(strict=False)
        except (OSError, RuntimeError):
            resolved_server = server
        for arg in args:
            if not isinstance(arg, str):
                continue
            if arg == str(server):
                return "ours"
            try:
                if Path(arg).resolve(strict=False) == resolved_server:
                    return "ours"
            except (OSError, RuntimeError, ValueError):
                continue
    return "foreign"

