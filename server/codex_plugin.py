"""Read-only probes of the user's Codex installation shared by setup and doctor.

Codex keeps its user configuration in ``$CODEX_HOME/config.toml`` (default
``~/.codex``).  A plugin shows up there as a ``[plugins."<name>@<marketplace>"]``
table and its files live under ``plugins/cache/<marketplace>/<name>/<version>/``.
Nothing in this module writes to the Codex home.
"""

from __future__ import annotations

from functools import cmp_to_key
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
_SEMVER_DIR = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_VERSION_DIR = re.compile(r"^[A-Za-z0-9.+_-]+$")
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


def _parse_semver(name: str) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]] | None:
    match = _SEMVER_DIR.fullmatch(name)
    if not match:
        return None
    major, minor, patch, pre, _build = match.groups()
    if pre is None:
        return (int(major), int(minor), int(patch), 1, ())
    pre_parts: list[tuple[int, int | str]] = []
    for part in pre.split("."):
        if part.isdigit():
            if len(part) > 1 and part.startswith("0"):
                return None
            pre_parts.append((0, int(part)))
        else:
            pre_parts.append((1, part))
    return (int(major), int(minor), int(patch), 0, tuple(pre_parts))


def _compare_version_names(a: str, b: str) -> int:
    """Reproduce Codex 0.173's version comparator: strict SemVer when both parse, else lexicographical."""
    va = _parse_semver(a)
    vb = _parse_semver(b)
    if va is not None and vb is not None and va != vb:
        return -1 if va < vb else 1
    if a != b:
        return -1 if a < b else 1
    return 0


def _is_valid_version_name(name: str) -> bool:
    """Match Codex 0.173's plugin version name check (ASCII letters/digits and `.`, `+`, `_`, `-`)."""
    return bool(name) and name not in {".", ".."} and _VERSION_DIR.fullmatch(name) is not None


def _cached_plugin_server(home: Path | None, marketplace: str) -> Path | None:
    if not marketplace or marketplace in {".", ".."} or "/" in marketplace or "\\" in marketplace:
        return None
    cache_root = codex_home(home) / "plugins/cache"
    try:
        resolved_cache = cache_root.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    base = cache_root / marketplace / PLUGIN_NAME
    try:
        if base.is_symlink() or not base.is_dir():
            return None
        resolved_base = base.resolve(strict=True)
        if not resolved_base.is_relative_to(resolved_cache):
            return None
        entries = sorted(base.iterdir(), key=lambda entry: entry.name)
    except (OSError, RuntimeError):
        return None
    versions: list[Path] = []
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir() or not _is_valid_version_name(entry.name):
            continue
        server = entry / "server/handoff_mcp.py"
        try:
            if not server.is_file():
                continue
            resolved_entry = entry.resolve(strict=True)
            resolved_server = server.resolve(strict=True)
            if not resolved_entry.is_relative_to(resolved_cache):
                continue
            if not resolved_server.is_relative_to(resolved_entry):
                continue
        except (OSError, RuntimeError):
            continue
        versions.append(entry)
    if not versions:
        return None
    for entry in versions:
        if entry.name == "local":
            return entry / "server/handoff_mcp.py"
    versions.sort(key=cmp_to_key(lambda a, b: _compare_version_names(a.name, b.name)))
    return versions[-1] / "server/handoff_mcp.py"


def _active_plugin_server_from_doc(home: Path | None, document: dict[str, Any] | None) -> Path | None:
    plugins = document.get("plugins") if isinstance(document, dict) else None
    if not isinstance(plugins, dict):
        return None
    marketplaces: list[str] = []
    for key, table in plugins.items():
        name, separator, marketplace = key.partition("@")
        if name != PLUGIN_NAME or not separator:
            continue
        if not isinstance(table, dict) or table.get("enabled") is False:
            continue
        marketplaces.append(marketplace)
    for marketplace in sorted(marketplaces):
        cached = _cached_plugin_server(home, marketplace)
        if cached is not None:
            return cached
    return None


def active_plugin_server(home: Path | None) -> Path | None:
    """Return the cached ``server/handoff_mcp.py`` of an active Codex plugin, if any.

    Consistent with Codex 0.173:
    - a ``[plugins."session-handoff@<marketplace>"]`` table is enabled unless ``enabled = false``,
    - enabled marketplaces are checked in ascending marketplace-name order,
    - inside a marketplace's cache, ``local`` wins first, then strict SemVer / lexicographical max,
    - symlink version directories and symlinks resolving outside the cache are ignored.
    """
    document, _status = read_config(home)
    return _active_plugin_server_from_doc(home, document)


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


class _TomlTransportScanner:
    """Tolerant textual scanner for ``mcp_servers.session-handoff`` with ``command`` or ``url``.

    Used when ``tomllib`` rejects ``config.toml`` (for example, TOML 1.1 features
    accepted by Codex 0.173 such as multiline inline tables with trailing commas or
    ``\\e`` escapes).
    """

    _TARGET = ("mcp_servers", MCP_NAME)
    _TRANSPORT_KEYS = {("mcp_servers", MCP_NAME, "command"), ("mcp_servers", MCP_NAME, "url")}

    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0
        self.length = len(text)

    def _peek(self) -> str:
        return self.text[self.pos : self.pos + 1]

    def _skip_inline(self) -> None:
        while self.pos < self.length and self.text[self.pos] in (" ", "\t"):
            self.pos += 1

    def _skip_comment(self) -> None:
        if self._peek() == "#":
            nl = self.text.find("\n", self.pos)
            self.pos = self.length if nl == -1 else nl

    def _skip_blank(self) -> None:
        while self.pos < self.length:
            ch = self.text[self.pos]
            if ch in (" ", "\t", "\r", "\n"):
                self.pos += 1
            elif ch == "#":
                self._skip_comment()
            else:
                return

    def _skip_to_next_line(self) -> None:
        nl = self.text.find("\n", self.pos)
        self.pos = self.length if nl == -1 else nl + 1

    def _read_string(self) -> str | None:
        quote = self._peek()
        if quote not in ('"', "'"):
            return None
        multi = self.text.startswith(quote * 3, self.pos)
        self.pos += 3 if multi else 1
        out: list[str] = []
        while self.pos < self.length:
            ch = self.text[self.pos]
            if multi and self.text.startswith(quote * 3, self.pos):
                run = 0
                while self.pos + run < self.length and self.text[self.pos + run] == quote:
                    run += 1
                self.pos += run
                if run > 3:
                    out.append(quote * (run - 3))
                return "".join(out)
            if not multi and ch == quote:
                self.pos += 1
                return "".join(out)
            if not multi and ch == "\n":
                return None
            if quote == '"' and ch == "\\":
                self.pos += 1
                if self.pos < self.length:
                    esc = self.text[self.pos]
                    out.append(_ESCAPES.get(esc, esc))
                    self.pos += 1
                continue
            out.append(ch)
            self.pos += 1
        return None

    def _read_key_path(self) -> list[str] | None:
        parts: list[str] = []
        while True:
            self._skip_inline()
            ch = self._peek()
            if ch in ('"', "'"):
                part = self._read_string()
                if part is None:
                    return None
                parts.append(part)
            else:
                match = _BARE_KEY.match(self.text, self.pos)
                if not match:
                    return None
                parts.append(match.group())
                self.pos = match.end()
            self._skip_inline()
            if self._peek() == ".":
                self.pos += 1
                continue
            return parts

    def _skip_value(self) -> None:
        self._skip_inline()
        ch = self._peek()
        if ch in ('"', "'"):
            self._read_string()
            return
        if ch in ("[", "{"):
            close = "]" if ch == "[" else "}"
            self.pos += 1
            while self.pos < self.length:
                self._skip_blank()
                if self._peek() == close:
                    self.pos += 1
                    return
                if self._peek() in ('"', "'"):
                    self._read_string()
                elif self._peek() in ("[", "{"):
                    self._skip_value()
                else:
                    self.pos += 1
            return
        while self.pos < self.length and self.text[self.pos] not in ("\n", "\r", "#", ",", "]", "}"):
            self.pos += 1

    def _inline_table_has_transport(self) -> bool:
        if self._peek() != "{":
            return False
        self.pos += 1
        while self.pos < self.length:
            self._skip_blank()
            if self._peek() == "}":
                self.pos += 1
                return False
            key_path = self._read_key_path()
            if not key_path:
                while self.pos < self.length and self.text[self.pos] not in (",", "}", "\n"):
                    self.pos += 1
                if self._peek() == ",":
                    self.pos += 1
                continue
            self._skip_blank()
            if self._peek() != "=":
                continue
            self.pos += 1
            self._skip_blank()
            if key_path == ["command"] or key_path == ["url"]:
                return True
            self._skip_value()
            self._skip_blank()
            if self._peek() == ",":
                self.pos += 1
        return False

    def has_transport(self) -> bool:
        current_table: tuple[str, ...] = ()
        while self.pos < self.length:
            self._skip_blank()
            if self.pos >= self.length:
                return False
            ch = self._peek()
            if ch == "[":
                is_array = self.text.startswith("[[", self.pos)
                self.pos += 2 if is_array else 1
                path = self._read_key_path()
                closing = "]]" if is_array else "]"
                if path and self.text.startswith(closing, self.pos):
                    self.pos += len(closing)
                    current_table = () if is_array else tuple(path)
                self._skip_to_next_line()
                continue
            key_path = self._read_key_path()
            if not key_path:
                self._skip_to_next_line()
                continue
            self._skip_inline()
            if self._peek() != "=":
                self._skip_to_next_line()
                continue
            self.pos += 1
            self._skip_inline()
            full_path = current_table + tuple(key_path)
            if full_path in self._TRANSPORT_KEYS:
                return True
            if full_path == self._TARGET and self._peek() == "{":
                if self._inline_table_has_transport():
                    return True
            else:
                self._skip_value()
            self._skip_inline()
            self._skip_comment()
            if self._peek() == "\r":
                self.pos += 1
            if self._peek() == "\n":
                self.pos += 1
        return False


    def _at_false_literal(self) -> bool:
        if not self.text.startswith("false", self.pos):
            return False
        end = self.pos + len("false")
        return end >= self.length or self.text[end] in " \t\r\n#"

    def has_plugin_table(self) -> bool:
        """True when a ``[plugins."session-handoff@..."]`` header exists without ``enabled = false``."""
        in_table = False
        disabled = False
        while self.pos < self.length:
            self._skip_blank()
            if self.pos >= self.length:
                break
            ch = self._peek()
            if ch == "[":
                if in_table and not disabled:
                    return True
                in_table = False
                disabled = False
                is_array = self.text.startswith("[[", self.pos)
                self.pos += 2 if is_array else 1
                path = self._read_key_path()
                closing = "]]" if is_array else "]"
                if (
                    not is_array
                    and path
                    and self.text.startswith(closing, self.pos)
                    and len(path) == 2
                    and path[0] == "plugins"
                    and path[1].startswith(f"{PLUGIN_NAME}@")
                    and len(path[1]) > len(PLUGIN_NAME) + 1
                ):
                    in_table = True
                self._skip_to_next_line()
                continue
            key_path = self._read_key_path()
            if not key_path:
                self._skip_to_next_line()
                continue
            self._skip_inline()
            if self._peek() != "=":
                self._skip_to_next_line()
                continue
            self.pos += 1
            self._skip_inline()
            if in_table and key_path == ["enabled"] and self._at_false_literal():
                disabled = True
            self._skip_value()
            self._skip_inline()
            self._skip_comment()
            if self._peek() == "\r":
                self.pos += 1
            if self._peek() == "\n":
                self.pos += 1
        return in_table and not disabled


def text_has_user_mcp_transport(text: str) -> bool:
    """Textual fallback for ``[mcp_servers.session-handoff]`` with ``command`` or ``url``."""
    return _TomlTransportScanner(text).has_transport()


def config_text_has_user_mcp_transport(home: Path | None) -> bool:
    """True when ``config.toml`` textually defines ``mcp_servers.session-handoff`` with ``command`` or ``url``."""
    try:
        text = _config_path(home).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return text_has_user_mcp_transport(text)


def text_has_plugin_table(text: str) -> bool:
    """Textual fallback for a ``[plugins."session-handoff@<marketplace>"]`` table header not set to ``enabled = false``."""
    return _TomlTransportScanner(text).has_plugin_table()


def config_text_has_plugin_table(home: Path | None) -> bool:
    """True when ``config.toml`` textually defines a ``[plugins."session-handoff@..."]`` table not set to ``enabled = false``."""
    try:
        text = _config_path(home).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return text_has_plugin_table(text)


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
