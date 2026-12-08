"""Codex plugin detection: config.toml parsing, plugin cache, MCP entry ownership."""

import json
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None
from pathlib import Path

import pytest

import server.codex_plugin as codex_plugin
from server.codex_plugin import (
    active_plugin_server,
    codex_home,
    has_user_mcp_entry,
    plugin_active,
    read_config,
    text_has_plugin_table,
    text_has_user_mcp_transport,
    user_mcp_entry,
    user_mcp_state,
)

# The real state this was written against: the plugin table enabled, a user MCP entry
# that points into a session-handoff checkout, and unrelated tables around them.
USER_CHECKOUT_CONFIG = """\
model = "gpt-5.4"

[plugins."github@openai-curated"]
enabled = true

[plugins."session-handoff@yuzushi"]
enabled = true

[mcp_servers.session-handoff]
command = "python3"
args = ["/home/user/src/session-handoff/server/handoff_mcp.py"]

[mcp_servers.session-handoff.env]
SESSION_HANDOFF_CLIENT = "codex"

[mcp_servers.tinyfish]
url = "https://agent.tinyfish.ai/mcp"

[marketplaces.yuzushi]
source_type = "git"
source = "https://github.com/yuzushi-dev/yuzushi-plugins.git"
"""


requires_tomllib = pytest.mark.skipif(tomllib is None, reason="tomllib needs Python 3.11+")


@pytest.fixture(params=["tomllib", "fallback"])
def toml_backend(request, monkeypatch):
    if request.param == "tomllib" and tomllib is None:
        pytest.skip("tomllib needs Python 3.11+")
    if request.param == "fallback":
        monkeypatch.setattr(codex_plugin, "tomllib", None)
    return request.param


def write_config(home: Path, text: str) -> Path:
    path = home / ".codex/config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def cache_plugin(home: Path, marketplace: str = "yuzushi", version: str = "0.7.8") -> Path:
    root = home / ".codex/plugins/cache" / marketplace / "session-handoff" / version
    (root / "server").mkdir(parents=True, exist_ok=True)
    (root / "server/handoff_mcp.py").write_text("", encoding="utf-8")
    return root


def checkout(path: Path, name: str = "session-handoff") -> Path:
    (path / "server").mkdir(parents=True)
    (path / "server/handoff_mcp.py").write_text("", encoding="utf-8")
    (path / "package.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    return path / "server/handoff_mcp.py"


def test_codex_home_honors_codex_home_and_defaults_to_dot_codex(tmp_path, monkeypatch):
    assert codex_home(tmp_path) == tmp_path / ".codex"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "elsewhere"))
    assert codex_home(tmp_path) == tmp_path / "elsewhere"


@requires_tomllib
def test_fallback_parser_agrees_with_tomllib():
    text = USER_CHECKOUT_CONFIG + (
        '[a."b.c"]\nlist = [1,\n  2, # comment\n]\ninline = {x = 1, y = "z"}\n'
        "[[items]]\nname = 'literal'\n[[items]]\nname = \"esc\\n\\u00e9\"\nflag = false\nratio = 1.5\n"
        'multi = """\nline"""\n'
        'quoted4 = """x""""\n'
        'quoted5 = """x"""""\n'
    )
    assert codex_plugin._TomlParser(text).parse() == tomllib.loads(text)


def test_fallback_parser_handles_space_datetimes_and_read_config_guards_all_errors(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(codex_plugin, "tomllib", None)
    text = (
        'created = 1979-05-27 07:32:00\n'
        'updated = 1979-05-27 07:32:00.5Z\n'
        'quoted = """x""""\n'
        '[plugins."session-handoff@yuzushi"]\n'
    )
    parsed = codex_plugin._TomlParser(text).parse()
    assert parsed["created"] == "1979-05-27 07:32:00"
    assert parsed["updated"] == "1979-05-27 07:32:00.5Z"
    assert parsed["quoted"] == 'x"'

    home = tmp_path / "home"
    write_config(home, text)
    cache_plugin(home)
    assert plugin_active(home) is True

    # Inline table dotted-key collision raises ValueError (not uncaught TypeError)
    with pytest.raises(ValueError):
        codex_plugin._TomlParser("a = { b = 1, b.c = 2 }\n").parse()

    # And even an unexpected parser exception becomes unreadable rather than a traceback
    home2 = tmp_path / "home2"
    write_config(home2, "a = { b = 1, b.c = 2 }\n")
    assert read_config(home2) == (None, "unreadable")
    assert "inactive" in capsys.readouterr().err

    monkeypatch.setattr(codex_plugin, "_loads", lambda _t: (_ for _ in ()).throw(TypeError("boom")))
    home3 = tmp_path / "home3"
    write_config(home3, "ok = true\n")
    assert read_config(home3) == (None, "unreadable")
    assert "inactive" in capsys.readouterr().err


@requires_tomllib
@pytest.mark.parametrize(
    "text",
    ['a = ', 'a = "open\n', "[unterminated\n", "a = 1\na = 2\n", "a = [1, 2\n", "a = { b = 1, b.c = 2 }\n", 'a = """x""""""\n'],
)
def test_fallback_parser_rejects_what_tomllib_rejects(text):
    with pytest.raises(ValueError):
        tomllib.loads(text)
    with pytest.raises(ValueError):
        codex_plugin._TomlParser(text).parse()


def test_plugin_active_needs_an_enabled_table_and_the_cached_server(tmp_path, toml_backend):
    home = tmp_path / "home"
    assert plugin_active(home) is False  # no config at all
    write_config(home, '[plugins."session-handoff@yuzushi"]\nenabled = true\n')
    assert plugin_active(home) is False  # enabled but nothing cached
    root = cache_plugin(home)
    assert plugin_active(home) is True
    assert active_plugin_server(home) == root / "server/handoff_mcp.py"
    write_config(home, '[plugins."session-handoff@yuzushi"]\nenabled = false\n')
    assert plugin_active(home) is False
    assert active_plugin_server(home) is None
    # Consistent with Codex, omitting `enabled` keeps the plugin active; only `enabled = false` disables.
    write_config(home, '[plugins."session-handoff@yuzushi"]\n')
    assert plugin_active(home) is True
    assert active_plugin_server(home) == root / "server/handoff_mcp.py"
    write_config(home, '[plugins."session-handoff@yuzushi"]\nenabled = true\n')
    (root / "server/handoff_mcp.py").unlink()
    assert plugin_active(home) is False


def test_active_plugin_server_picks_the_highest_cached_version(tmp_path, toml_backend):
    home = tmp_path / "home"
    write_config(home, '[plugins."session-handoff@yuzushi"]\n')
    cache_plugin(home, version="0.7.8")
    v9 = cache_plugin(home, version="0.7.9")
    assert active_plugin_server(home) == v9 / "server/handoff_mcp.py"
    v10 = cache_plugin(home, version="0.10.0")
    assert active_plugin_server(home) == v10 / "server/handoff_mcp.py"


def test_user_mcp_entry_returns_command_args_and_env(tmp_path, toml_backend):
    home = tmp_path / "home"
    assert user_mcp_entry(home) is None
    write_config(home, USER_CHECKOUT_CONFIG)
    entry = user_mcp_entry(home)
    assert entry == {
        "command": "python3",
        "args": ["/home/user/src/session-handoff/server/handoff_mcp.py"],
        "env": {"SESSION_HANDOFF_CLIENT": "codex"},
    }


def test_plugin_active_accepts_any_marketplace_but_only_its_own_cache(tmp_path, toml_backend):
    home = tmp_path / "home"
    write_config(home, '[plugins."session-handoff@mine"]\nenabled = true\n')
    cache_plugin(home, marketplace="yuzushi")
    assert plugin_active(home) is False  # cached under another marketplace
    cache_plugin(home, marketplace="mine", version="1.0.0")
    assert plugin_active(home) is True
    write_config(home, '[plugins."other-plugin@mine"]\nenabled = true\n')
    assert plugin_active(home) is False


@pytest.mark.parametrize("marketplace", ["..", "a/b", ""])
def test_plugin_active_rejects_marketplace_names_that_escape_the_cache(tmp_path, marketplace):
    home = tmp_path / "home"
    write_config(home, f'[plugins."session-handoff@{marketplace}"]\nenabled = true\n')
    cache_plugin(home, marketplace="yuzushi")
    (home / ".codex/plugins/cache/session-handoff/0.1/server").mkdir(parents=True)
    (home / ".codex/plugins/cache/session-handoff/0.1/server/handoff_mcp.py").write_text("")
    assert plugin_active(home) is False


def test_plugin_active_honors_codex_home(tmp_path, monkeypatch, toml_backend):
    home, custom = tmp_path / "home", tmp_path / "custom-codex"
    monkeypatch.setenv("CODEX_HOME", str(custom))
    config = custom / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[plugins."session-handoff@yuzushi"]\nenabled = true\n', encoding="utf-8")
    root = custom / "plugins/cache/yuzushi/session-handoff/0.7.8/server"
    root.mkdir(parents=True)
    (root / "handoff_mcp.py").write_text("")
    assert plugin_active(home) is True
    write_config(home, '[plugins."session-handoff@yuzushi"]\nenabled = false\n')  # the decoy is ignored
    assert plugin_active(home) is True


def test_unreadable_config_means_not_active_with_a_warning(tmp_path, capsys, toml_backend):
    home = tmp_path / "home"
    path = write_config(home, '[plugins."session-handoff@yuzushi"\nenabled = true\n')
    cache_plugin(home)

    assert plugin_active(home) is False

    err = capsys.readouterr().err
    assert str(path) in err and "inactive" in err
    assert read_config(home) == (None, "unreadable")


def test_a_directory_in_place_of_config_is_unreadable_not_a_crash(tmp_path, capsys):
    home = tmp_path / "home"
    (home / ".codex/config.toml").mkdir(parents=True)
    assert plugin_active(home) is False
    assert "inactive" in capsys.readouterr().err


def test_user_mcp_state_on_a_checkout_registered_state(tmp_path, toml_backend):
    home = tmp_path / "home"
    write_config(home, USER_CHECKOUT_CONFIG)
    cache_plugin(home)
    user_checkout = tmp_path / "src/session-handoff"
    server = checkout(user_checkout)
    bundle_server = home / ".local/share/session-handoff/plugin/server/handoff_mcp.py"
    text = USER_CHECKOUT_CONFIG.replace("/home/user/src/session-handoff", str(user_checkout))
    write_config(home, text)

    assert plugin_active(home) is True
    assert has_user_mcp_entry(home) is True
    assert user_mcp_state(home, bundle_server) == "ours"  # a recognizable checkout
    assert server.is_file()


def test_user_mcp_state_classifies_every_case(tmp_path, toml_backend):
    home = tmp_path / "home"
    bundle_server = home / ".local/share/session-handoff/plugin/server/handoff_mcp.py"
    assert user_mcp_state(home, bundle_server) == "absent"  # no config yet
    assert has_user_mcp_entry(home) is False

    write_config(home, '[mcp_servers.tinyfish]\nurl = "https://x"\n')
    assert user_mcp_state(home, bundle_server) == "absent"

    write_config(home, f'[mcp_servers.session-handoff]\ncommand = "python3"\nargs = ["{bundle_server}"]\n')
    assert user_mcp_state(home, bundle_server) == "ours"  # the managed bundle, even when absent on disk

    write_config(home, '[mcp_servers.session-handoff]\ncommand = "other"\nargs = ["x", "--serve"]\n')
    assert user_mcp_state(home, bundle_server) == "foreign"
    assert has_user_mcp_entry(home) is True

    write_config(home, '[mcp_servers.session-handoff]\nurl = "https://example.com/mcp"\n')
    assert user_mcp_state(home, bundle_server) == "foreign"

    write_config(home, "[mcp_servers.session-handoff\n")
    assert user_mcp_state(home, bundle_server) == "unknown"


def test_user_mcp_state_only_trusts_absolute_paths_into_a_session_handoff_checkout(tmp_path, toml_backend):
    home = tmp_path / "home"
    bundle_server = home / ".local/share/session-handoff/plugin/server/handoff_mcp.py"
    other = checkout(tmp_path / "other-project", name="something-else")
    unnamed = tmp_path / "bare/server"
    unnamed.mkdir(parents=True)
    (unnamed / "handoff_mcp.py").write_text("")
    for argument in (str(other), str(unnamed / "handoff_mcp.py"), "server/handoff_mcp.py"):
        write_config(home, f'[mcp_servers.session-handoff]\ncommand = "python3"\nargs = ["{argument}"]\n')
        assert user_mcp_state(home, bundle_server) == "foreign", argument


def test_user_mcp_state_resolves_a_symlinked_home(tmp_path):
    real, link = tmp_path / "real_home", tmp_path / "link_home"
    real.mkdir()
    link.symlink_to(real)
    write_config(real, f'[mcp_servers.session-handoff]\ncommand = "python3"\nargs = ["{real}/.local/share/session-handoff/plugin/server/handoff_mcp.py"]\n')
    assert user_mcp_state(link, link / ".local/share/session-handoff/plugin/server/handoff_mcp.py") == "ours"


def test_active_plugin_server_follows_codex_marketplace_version_and_symlink_rules(tmp_path):
    # (a) First enabled marketplace by name wins regardless of version.
    h1 = tmp_path / "mp1"
    write_config(
        h1,
        '[plugins."session-handoff@shtest"]\nenabled = true\n'
        '[plugins."session-handoff@other"]\nenabled = true\n',
    )
    cache_plugin(h1, marketplace="shtest", version="0.7.8")
    other = cache_plugin(h1, marketplace="other", version="0.5.0")
    assert active_plugin_server(h1) == other / "server/handoff_mcp.py"

    h2 = tmp_path / "mp2"
    write_config(
        h2,
        '[plugins."session-handoff@zzz"]\nenabled = true\n'
        '[plugins."session-handoff@shtest"]\nenabled = true\n',
    )
    shtest = cache_plugin(h2, marketplace="shtest", version="0.7.8")
    cache_plugin(h2, marketplace="zzz", version="0.9.0")
    assert active_plugin_server(h2) == shtest / "server/handoff_mcp.py"

    # Uncached earlier marketplace falls through to the next enabled cached marketplace.
    h3 = tmp_path / "mp3"
    write_config(
        h3,
        '[plugins."session-handoff@aaa"]\nenabled = true\n'
        '[plugins."session-handoff@zzz"]\nenabled = true\n',
    )
    zzz = cache_plugin(h3, marketplace="zzz", version="0.7.8")
    assert active_plugin_server(h3) == zzz / "server/handoff_mcp.py"

    # (b) Inside a marketplace: `local` beats everything; otherwise strict SemVer when both
    # parse as SemVer, else lexicographical string order (matching Codex 0.173).
    h4 = tmp_path / "local"
    write_config(h4, '[plugins."session-handoff@mp"]\nenabled = true\n')
    cache_plugin(h4, marketplace="mp", version="0.7.8")
    cache_plugin(h4, marketplace="mp", version="zzz")
    local_root = cache_plugin(h4, marketplace="mp", version="local")
    assert active_plugin_server(h4) == local_root / "server/handoff_mcp.py"

    h5 = tmp_path / "nonsemver"
    write_config(h5, '[plugins."session-handoff@mp"]\nenabled = true\n')
    cache_plugin(h5, marketplace="mp", version="0.7.8")
    abc = cache_plugin(h5, marketplace="mp", version="abc1234")
    assert active_plugin_server(h5) == abc / "server/handoff_mcp.py"
    zzz_v = cache_plugin(h5, marketplace="mp", version="zzz")
    assert active_plugin_server(h5) == zzz_v / "server/handoff_mcp.py"

    h6 = tmp_path / "semver_mixed"
    write_config(h6, '[plugins."session-handoff@mp"]\nenabled = true\n')
    cache_plugin(h6, marketplace="mp", version="2.0.0")
    v10 = cache_plugin(h6, marketplace="mp", version="10.0.0")
    cache_plugin(h6, marketplace="mp", version="1.0.0-alpha.2")
    cache_plugin(h6, marketplace="mp", version="1.0.0-alpha.10")
    assert active_plugin_server(h6) == v10 / "server/handoff_mcp.py"

    # (c) Symlinks (version dir or escaping server file) are ignored.
    h7 = tmp_path / "symlink"
    write_config(h7, '[plugins."session-handoff@mp"]\nenabled = true\n')
    outside = tmp_path / "outside-plugin"
    (outside / "server").mkdir(parents=True)
    (outside / "server/handoff_mcp.py").write_text("", encoding="utf-8")
    v78 = cache_plugin(h7, marketplace="mp", version="0.7.8")
    base = h7 / ".codex/plugins/cache/mp/session-handoff"
    (base / "9.9.9").symlink_to(outside)
    (base / "local").symlink_to(outside)
    escaping = base / "9.9.8/server"
    escaping.mkdir(parents=True)
    (escaping / "handoff_mcp.py").symlink_to(outside / "server/handoff_mcp.py")
    assert active_plugin_server(h7) == v78 / "server/handoff_mcp.py"

    # Only an escaping symlink present -> plugin is NOT active.
    h8 = tmp_path / "symlink_only"
    write_config(h8, '[plugins."session-handoff@mp"]\nenabled = true\n')
    base8 = h8 / ".codex/plugins/cache/mp/session-handoff"
    base8.mkdir(parents=True)
    (base8 / "9.9.9").symlink_to(outside)
    assert active_plugin_server(h8) is None
    assert plugin_active(h8) is False


def test_active_plugin_server_ignores_version_symlink_pointing_inside_cache(tmp_path):
    """A: a version directory that is a symlink pointing inside the cache must be ignored."""
    home = tmp_path / "in_cache_symlink"
    write_config(home, '[plugins."session-handoff@mp"]\nenabled = true\n')
    v78 = cache_plugin(home, marketplace="mp", version="0.7.8")
    base = home / ".codex/plugins/cache/mp/session-handoff"
    (base / "9.9.9").symlink_to(v78)
    (base / "local").symlink_to(v78)
    assert active_plugin_server(home) == v78 / "server/handoff_mcp.py"

    # When the only entry under this marketplace is an in-cache symlink, plugin is inactive.
    home2 = tmp_path / "in_cache_symlink_only"
    write_config(home2, '[plugins."session-handoff@mp"]\nenabled = true\n')
    other_cached = cache_plugin(home2, marketplace="other", version="0.7.8")
    base2 = home2 / ".codex/plugins/cache/mp/session-handoff"
    base2.mkdir(parents=True)
    (base2 / "0.7.8").symlink_to(other_cached)
    assert active_plugin_server(home2) is None
    assert plugin_active(home2) is False


def test_active_plugin_server_ignores_invalid_codex_version_directory_names(tmp_path):
    """D: ignore version directory names Codex 0.173 rejects (only ASCII alnum and . + _ -)."""
    home = tmp_path / "invalid_names"
    write_config(home, '[plugins."session-handoff@mp"]\nenabled = true\n')
    v78 = cache_plugin(home, marketplace="mp", version="0.7.8")
    for bad in ("0.7.9 copy", "0.7.9\u00e9", "0.7.9@1", "0.7.9~1", "z bad"):
        cache_plugin(home, marketplace="mp", version=bad)
    assert active_plugin_server(home) == v78 / "server/handoff_mcp.py"

    # Valid Codex version characters (ASCII letters, digits, '.', '+', '_', '-') are accepted.
    valid = cache_plugin(home, marketplace="mp", version="0.7.9+build_1-rc.2")
    assert active_plugin_server(home) == valid / "server/handoff_mcp.py"

    # When only an invalid version directory name exists, plugin is inactive.
    home2 = tmp_path / "invalid_only"
    write_config(home2, '[plugins."session-handoff@mp"]\nenabled = true\n')
    cache_plugin(home2, marketplace="mp", version="0.7.9 copy")
    assert active_plugin_server(home2) is None
    assert plugin_active(home2) is False


def test_active_plugin_server_rejects_version_directory_with_trailing_newline(tmp_path):
    """G1: `$` with `.match` accepted `0.7.9\\n`; Codex 0.173 rejects it and picks `0.7.8`."""
    from server.codex_plugin import _parse_semver

    home = tmp_path / "newline"
    write_config(home, '[plugins."session-handoff@mp"]\nenabled = true\n')
    v78 = cache_plugin(home, marketplace="mp", version="0.7.8")
    cache_plugin(home, marketplace="mp", version="0.7.9\n")
    assert active_plugin_server(home) == v78 / "server/handoff_mcp.py"
    assert _parse_semver("0.7.9\n") is None
    assert _parse_semver("0.7.9") is not None

    # Only the newline directory exists -> plugin inactive.
    home2 = tmp_path / "newline_only"
    write_config(home2, '[plugins."session-handoff@mp"]\nenabled = true\n')
    cache_plugin(home2, marketplace="mp", version="0.7.9\n")
    assert active_plugin_server(home2) is None
    assert plugin_active(home2) is False


def test_text_has_plugin_table_detects_plugin_headers_and_ignores_false_positives():
    assert text_has_plugin_table('[plugins."session-handoff@yuzushi"]\nenabled = true\n') is True
    assert text_has_plugin_table("[plugins.'session-handoff@mp']\n") is True
    assert text_has_plugin_table(
        '[mcp_servers.other]\nenv = {\n  A = "1",\n}\n[ plugins . "session-handoff@yuzushi" ]\n'
    ) is True
    assert text_has_plugin_table('[plugins."other@yuzushi"]\nenabled = true\n') is False
    assert text_has_plugin_table('# [plugins."session-handoff@yuzushi"]\n') is False
    assert text_has_plugin_table('desc = """\n[plugins."session-handoff@yuzushi"]\n"""\n') is False
    assert text_has_plugin_table('[plugins."session-handoff@"]\n') is False
    # G2: a table disabled with `enabled = false` does not count; another enabled one still does.
    assert text_has_plugin_table('[plugins."session-handoff@yuzushi"]\nenabled = false\n') is False
    assert text_has_plugin_table(
        '[plugins."session-handoff@yuzushi"]\nenabled = false # off\n[mcp_servers.other]\nenv = {\n  A = "1",\n}\n'
    ) is False
    assert text_has_plugin_table(
        '[plugins."session-handoff@a"]\nenabled = false\n[plugins."session-handoff@b"]\nenabled = true\n'
    ) is True
    assert text_has_plugin_table('[plugins."session-handoff@yuzushi"]\nenabled = falsey\n') is True
    assert text_has_plugin_table('[plugins."session-handoff@yuzushi"]\nx.enabled = false\n') is True


def test_text_has_user_mcp_transport_handles_toml_1_1_and_ignores_false_positives():
    # TOML 1.1 multiline inline table with trailing comma, no session-handoff entry.
    toml11_no_entry = (
        '[plugins."session-handoff@yuzushi"]\nenabled = true\n'
        '[mcp_servers.other]\ncommand = "x"\nenv = {\n  A = "1",\n}\n'
    )
    assert text_has_user_mcp_transport(toml11_no_entry) is False

    # TOML 1.1 \e escape, no session-handoff entry.
    assert text_has_user_mcp_transport('banner = "\\e[32mok\\e[0m"\n') is False

    # TOML 1.1 with user command / url entries.
    assert text_has_user_mcp_transport(
        toml11_no_entry + '[mcp_servers.session-handoff]\ncommand = "python3"\n'
    ) is True
    assert text_has_user_mcp_transport(
        toml11_no_entry + '[mcp_servers."session-handoff"]\nurl = "https://x/mcp"\n'
    ) is True
    assert text_has_user_mcp_transport(
        '[mcp_servers]\nsession-handoff = {\n  command = "python3",\n}\n'
    ) is True
    assert text_has_user_mcp_transport('mcp_servers.session-handoff.url = "https://x"\n') is True

    # Comments, subtables, nested inline tables, and multiline strings must NOT false-positive.
    assert text_has_user_mcp_transport('# [mcp_servers.session-handoff]\n# command = "python3"\n') is False
    assert text_has_user_mcp_transport('[mcp_servers.session-handoff.env]\ncommand = "python3"\n') is False
    assert text_has_user_mcp_transport('[mcp_servers.session-handoff]\nenv = { command = "python3", url = "x" }\n') is False
    assert text_has_user_mcp_transport('desc = """\n[mcp_servers.session-handoff]\ncommand = "python3"\n"""\n') is False
    assert text_has_user_mcp_transport('[mcp_servers.session-handoff]\nenabled = true\n[mcp_servers.other]\ncommand = "x"\n') is False


def test_conftest_isolates_xdg_environment_variables(tmp_path_factory):
    import os
    base = str(tmp_path_factory.getbasetemp())
    for var in ("HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CONFIG_HOME"):
        assert os.environ.get(var, "").startswith(base), var
