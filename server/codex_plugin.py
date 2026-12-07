"""Read-only probes of the user's Codex installation shared by setup and doctor.

Codex keeps its user configuration in ``$CODEX_HOME/config.toml`` (default
``~/.codex``).  A plugin shows up there as a ``[plugins."<name>@<marketplace>"]``
table and its files live under ``plugins/cache/<marketplace>/<name>/<version>/``.
Nothing in this module writes to the Codex home.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # Python 3.10: use the small fallback parser below.
    tomllib = None  # type: ignore[assignment]

PLUGIN_NAME = "session-handoff"
MCP_NAME = "session-handoff"
PACKAGE_NAME = "session-handoff"

_warned: set[str] = set()


def codex_home(home: Path | None = None) -> Path:
    """Return the Codex home, honoring ``CODEX_HOME`` (default ``<home>/.codex``)."""
    configured = os.environ.get("CODEX_HOME")
    if configured:
        return Path(configured).expanduser()
    return (home if home is not None else Path.home()) / ".codex"


def config_path(home: Path | None) -> Path:
    """Return the path to ``config.toml`` under the active Codex home."""
    return codex_home(home) / "config.toml"


def _config_path(home: Path | None) -> Path:
    return config_path(home)


# --------------------------------------------------------------- TOML fallback


class _TomlError(ValueError):
    pass


_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
_SPACE_DATETIME = re.compile(
    r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})?(?=$|[\s,\]}#])"
)
_SEMVER_DIR = re.compile(r"^v?(\d+)\.(\d+)(?:\.(\d+))?(?:-(.+))?$")
_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}


class _TomlParser:
    """Just enough TOML for ``config.toml``: tables, dotted keys, scalars, arrays, inline tables."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0

    def error(self, message: str) -> _TomlError:
        line = self.text.count("\n", 0, self.pos) + 1
        return _TomlError(f"{message} (line {line})")

    def peek(self) -> str:
        return self.text[self.pos : self.pos + 1]

    def skip_inline_space(self) -> None:
        while self.peek() in (" ", "\t"):
            self.pos += 1

    def skip_to_eol(self) -> None:
        self.skip_inline_space()
        if self.peek() == "#":
            while self.peek() not in ("", "\n"):
                self.pos += 1
        if self.peek() == "\r":
            self.pos += 1
        if self.peek() not in ("", "\n"):
            raise self.error("unexpected characters after value")

    def skip_blank(self) -> None:
        while True:
            self.skip_inline_space()
            char = self.peek()
            if char == "#":
                while self.peek() not in ("", "\n"):
                    self.pos += 1
            elif char in ("\n", "\r"):
                self.pos += 1
            else:
                return

    def parse(self) -> dict[str, Any]:
        root: dict[str, Any] = {}
        current = root
        while True:
            self.skip_blank()
            char = self.peek()
            if not char:
                return root
            if char == "[":
                array = self.text.startswith("[[", self.pos)
                self.pos += 2 if array else 1
                path = self.parse_key_path()
                closing = "]]" if array else "]"
                if not self.text.startswith(closing, self.pos):
                    raise self.error("unterminated table header")
                self.pos += len(closing)
                current = self.open_table(root, path, array)
            else:
                path = self.parse_key_path()
                self.skip_inline_space()
                if self.peek() != "=":
                    raise self.error("expected '='")
                self.pos += 1
                self.skip_inline_space()
                value = self.parse_value()
                target = current
                for part in path[:-1]:
                    nested = target.setdefault(part, {})
                    if not isinstance(nested, dict):
                        raise self.error("key conflicts with a value")
                    target = nested
                if path[-1] in target:
                    raise self.error("duplicate key")
                target[path[-1]] = value
            self.skip_to_eol()

    def open_table(self, root: dict[str, Any], path: list[str], array: bool) -> dict[str, Any]:
        target = root
        for index, part in enumerate(path):
            last = index == len(path) - 1
            existing = target.get(part)
            if last and array:
                if existing is None:
                    existing = target[part] = []
                if not isinstance(existing, list):
                    raise self.error("table conflicts with a value")
                table: dict[str, Any] = {}
                existing.append(table)
                return table
            if existing is None:
                existing = target[part] = {}
            if isinstance(existing, list) and existing and isinstance(existing[-1], dict):
                existing = existing[-1]
            if not isinstance(existing, dict):
                raise self.error("table conflicts with a value")
            target = existing
        return target

    def parse_key_path(self) -> list[str]:
        parts: list[str] = []
        while True:
            self.skip_inline_space()
            char = self.peek()
            if char in ('"', "'"):
                parts.append(self.parse_string())
            else:
                match = _BARE_KEY.match(self.text, self.pos)
                if not match:
                    raise self.error("invalid key")
                parts.append(match.group())
                self.pos = match.end()
            self.skip_inline_space()
            if self.peek() == ".":
                self.pos += 1
                continue
            return parts

    def parse_string(self) -> str:
        quote = self.peek()
        multi = self.text.startswith(quote * 3, self.pos)
        self.pos += 3 if multi else 1
        if multi:
            if self.text.startswith("\r\n", self.pos):
                self.pos += 2
            elif self.peek() == "\n":
                self.pos += 1
        out: list[str] = []
        while True:
            if self.pos >= len(self.text):
                raise self.error("unterminated string")
            char = self.text[self.pos]
            if multi and self.text.startswith(quote * 3, self.pos):
                run = 0
                while self.pos + run < len(self.text) and self.text[self.pos + run] == quote:
                    run += 1
                if run <= 5:
                    out.append(quote * (run - 3))
                    self.pos += run
                    return "".join(out)
                raise self.error("too many quotes in multiline string")
            if not multi and char == quote:
                self.pos += 1
                return "".join(out)
            if not multi and char == "\n":
                raise self.error("newline in string")
            if quote == '"' and char == "\\":
                self.pos += 1
                escape = self.peek()
                if escape in _ESCAPES:
                    out.append(_ESCAPES[escape])
                    self.pos += 1
                elif escape in ("u", "U"):
                    width = 4 if escape == "u" else 8
                    digits = self.text[self.pos + 1 : self.pos + 1 + width]
                    try:
                        out.append(chr(int(digits, 16)))
                    except ValueError as exc:
                        raise self.error("invalid unicode escape") from exc
                    self.pos += 1 + width
                elif multi and escape in ("\n", " ", "\t", "\r"):
                    while self.peek() in ("\n", " ", "\t", "\r"):
                        self.pos += 1
                else:
                    raise self.error("invalid escape")
                continue
            out.append(char)
            self.pos += 1

    def parse_value(self) -> Any:
        char = self.peek()
        if char in ('"', "'"):
            return self.parse_string()
        if char == "[":
            self.pos += 1
            items: list[Any] = []
            while True:
                self.skip_blank()
                if self.peek() == "]":
                    self.pos += 1
                    return items
                items.append(self.parse_value())
                self.skip_blank()
                if self.peek() == ",":
                    self.pos += 1
                elif self.peek() != "]":
                    raise self.error("expected ',' or ']'")
        if char == "{":
            self.pos += 1
            table: dict[str, Any] = {}
            while True:
                self.skip_inline_space()
                if self.peek() == "}":
                    self.pos += 1
                    return table
                path = self.parse_key_path()
                self.skip_inline_space()
                if self.peek() != "=":
                    raise self.error("expected '='")
                self.pos += 1
                self.skip_inline_space()
                value = self.parse_value()
                target = table
                for part in path[:-1]:
                    nested = target.setdefault(part, {})
                    if not isinstance(nested, dict):
                        raise self.error("key conflicts with a value")
                    target = nested
                if path[-1] in target:
                    raise self.error("duplicate key")
                target[path[-1]] = value
                self.skip_inline_space()
                if self.peek() == ",":
                    self.pos += 1
                elif self.peek() != "}":
                    raise self.error("expected ',' or '}'")
        datetime_match = _SPACE_DATETIME.match(self.text, self.pos)
        if datetime_match:
            self.pos = datetime_match.end()
            return datetime_match.group()
        match = re.compile(r"[^\s,\]}#]+").match(self.text, self.pos)
        if not match:
            raise self.error("missing value")
        token = match.group()
        self.pos = match.end()
        if token == "true":
            return True
        if token == "false":
            return False
        cleaned = token.replace("_", "")
        for convert in (lambda t: int(t, 0), float):
            try:
                return convert(cleaned)
            except ValueError:
                continue
        return token  # dates, times, inf, nan: not needed here, kept verbatim


def _loads(text: str) -> dict[str, Any]:
    if tomllib is not None:
        return tomllib.loads(text)
    return _TomlParser(text).parse()


def _warn_once(path: Path, reason: str) -> None:
    key = f"{path}:{reason}"
    if key in _warned:
        return
    _warned.add(key)
    print(
        f"session-handoff: cannot read Codex config {path} ({reason}); "
        "treating the Codex plugin as inactive",
        file=sys.stderr,
    )


def read_config(home: Path | None) -> tuple[dict[str, Any] | None, str]:
    """Return ``(document, status)``; status is ``ok``, ``missing`` or ``unreadable``."""
    path = _config_path(home)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "missing"
    except (OSError, UnicodeDecodeError) as exc:
        _warn_once(path, exc.__class__.__name__)
        return None, "unreadable"
    try:
        document = _loads(text)
    except Exception as exc:  # tomllib.TOMLDecodeError is a ValueError; guard fallback bugs too
        _warn_once(path, f"invalid TOML: {exc}")
        return None, "unreadable"
    return document, "ok"


# ---------------------------------------------------------------------- probes


def _version_sort_key(version_dir: Path) -> tuple[int, tuple[int, int, int, int, str], float, str]:
    match = _SEMVER_DIR.match(version_dir.name)
    try:
        mtime = version_dir.stat().st_mtime
    except OSError:
        mtime = 0.0
    if match:
        major, minor, patch, pre = match.groups()
        return (
            1,
            (int(major), int(minor), int(patch or 0), 0 if pre else 1, pre or ""),
            mtime,
            version_dir.name,
        )
    return (0, (0, 0, 0, 0, ""), mtime, version_dir.name)


def _cached_plugin_server(home: Path | None, marketplace: str) -> Path | None:
    if not marketplace or marketplace in {".", ".."} or "/" in marketplace or "\\" in marketplace:
        return None
    base = codex_home(home) / "plugins/cache" / marketplace / PLUGIN_NAME
    try:
        versions = [
            entry
            for entry in base.iterdir()
            if entry.is_dir() and (entry / "server/handoff_mcp.py").is_file()
        ]
    except OSError:
        return None
    if not versions:
        return None
    best = max(versions, key=_version_sort_key)
    return best / "server/handoff_mcp.py"


def active_plugin_server(home: Path | None) -> Path | None:
    """Return the cached ``server/handoff_mcp.py`` of an active Codex plugin, if any.

    Consistent with Codex, a ``[plugins."session-handoff@<marketplace>"]`` table is
    treated as enabled unless ``enabled = false`` is set explicitly.
    """
    document, _status = read_config(home)
    plugins = document.get("plugins") if isinstance(document, dict) else None
    if not isinstance(plugins, dict):
        return None
    candidates: list[Path] = []
    for key, table in plugins.items():
        name, separator, marketplace = key.partition("@")
        if name != PLUGIN_NAME or not separator:
            continue
        if not isinstance(table, dict) or table.get("enabled") is False:
            continue
        cached = _cached_plugin_server(home, marketplace)
        if cached is not None:
            candidates.append(cached)
    if not candidates:
        return None
    return max(candidates, key=lambda server: _version_sort_key(server.parent.parent))


def plugin_active(home: Path | None) -> bool:
    """True when ``session-handoff@<marketplace>`` is enabled and its files are cached.

    The plugin already provides the MCP server and the skill, so a user-level
    ``[mcp_servers.session-handoff]`` entry or skill would duplicate every tool.
    Consistent with Codex, omitting ``enabled`` counts as enabled; only
    ``enabled = false`` disables the plugin. An unreadable ``config.toml`` counts
    as not active (with a warning on stderr).
    """
    return active_plugin_server(home) is not None


def user_mcp_entry(home: Path | None) -> dict[str, Any] | None:
    """Return a copy of ``[mcp_servers.session-handoff]`` from ``config.toml`` if present."""
    document, _status = read_config(home)
    servers = document.get("mcp_servers") if isinstance(document, dict) else None
    entry = servers.get(MCP_NAME) if isinstance(servers, dict) else None
    return dict(entry) if isinstance(entry, dict) else None


def has_user_mcp_entry(home: Path | None) -> bool:
    """True when ``config.toml`` defines ``[mcp_servers.session-handoff]``."""
    document, _status = read_config(home)
    servers = document.get("mcp_servers") if isinstance(document, dict) else None
    return isinstance(servers, dict) and servers.get(MCP_NAME) is not None


def _is_session_handoff_checkout(root: Path) -> bool:
    try:
        package = json.loads((root / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(package, dict) and package.get("name") == PACKAGE_NAME


def _points_at_our_server(value: str, server: Path) -> bool:
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        return False
    if str(candidate) == str(server):
        return True
    try:
        if candidate.resolve(strict=False) == server.resolve(strict=False):
            return True
    except (OSError, RuntimeError, ValueError):
        pass
    return (
        candidate.name == "handoff_mcp.py"
        and candidate.parent.name == "server"
        and _is_session_handoff_checkout(candidate.parent.parent)
    )


def user_mcp_state(home: Path | None, server: Path) -> str:
    """Classify ``[mcp_servers.session-handoff]`` of the Codex ``config.toml``.

    ``ours``: it launches this setup's bundle server or a recognizable
    session-handoff checkout; ``foreign``: anything else; ``absent``: no entry;
    ``unknown``: the file cannot be read.
    """
    document, status = read_config(home)
    if status == "missing":
        return "absent"
    if document is None:
        return "unknown"
    servers = document.get("mcp_servers")
    entry = servers.get(MCP_NAME) if isinstance(servers, dict) else None
    if entry is None:
        return "absent"
    if not isinstance(entry, dict):
        return "foreign"
    values: list[str] = []
    command = entry.get("command")
    if isinstance(command, str):
        values.append(command)
    args = entry.get("args")
    if isinstance(args, list):
        values.extend(arg for arg in args if isinstance(arg, str))
    return "ours" if any(_points_at_our_server(value, server) for value in values) else "foreign"
