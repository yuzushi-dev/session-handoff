"""Codex plugin detection: config.toml parsing, plugin cache, MCP entry ownership."""

import json
import tomllib
from pathlib import Path

import pytest

import server.codex_plugin as codex_plugin
from server.codex_plugin import (
    codex_home,
    has_user_mcp_entry,
    plugin_active,
    read_config,
    user_mcp_state,
)

# The real state this was written against: the plugin table enabled, a user MCP entry
# that points into a session-handoff checkout, and unrelated tables around them.
GUMI_CONFIG = """\
model = "gpt-5.4"

[plugins."github@openai-curated"]
enabled = true

[plugins."session-handoff@yuzushi"]
enabled = true

[mcp_servers.session-handoff]
command = "python3"
args = ["/home/gumi/Documenti/session-handoff/server/handoff_mcp.py"]

[mcp_servers.session-handoff.env]
SESSION_HANDOFF_CLIENT = "codex"

[mcp_servers.tinyfish]
url = "https://agent.tinyfish.ai/mcp"

[marketplaces.yuzushi]
source_type = "git"
source = "https://github.com/yuzushi-dev/yuzushi-plugins.git"
"""


@pytest.fixture(params=["tomllib", "fallback"])
def toml_backend(request, monkeypatch):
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


def test_fallback_parser_agrees_with_tomllib():
    text = GUMI_CONFIG + (
        '[a."b.c"]\nlist = [1,\n  2, # comment\n]\ninline = {x = 1, y = "z"}\n'
        "[[items]]\nname = 'literal'\n[[items]]\nname = \"esc\\n\\u00e9\"\nflag = false\nratio = 1.5\n"
        'multi = """\nline"""\n'
    )
    assert codex_plugin._TomlParser(text).parse() == tomllib.loads(text)


@pytest.mark.parametrize("text", ['a = ', 'a = "open\n', "[unterminated\n", "a = 1\na = 2\n", "a = [1, 2\n"])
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
    write_config(home, '[plugins."session-handoff@yuzushi"]\nenabled = false\n')
    assert plugin_active(home) is False
    write_config(home, '[plugins."session-handoff@yuzushi"]\n')
    assert plugin_active(home) is False  # enabled must be literally true
    write_config(home, '[plugins."session-handoff@yuzushi"]\nenabled = true\n')
    (root / "server/handoff_mcp.py").unlink()
    assert plugin_active(home) is False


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


def test_user_mcp_state_on_the_real_gumi_state(tmp_path, toml_backend):
    home = tmp_path / "home"
    write_config(home, GUMI_CONFIG)
    cache_plugin(home)
    gumi_checkout = tmp_path / "Documenti/session-handoff"
    server = checkout(gumi_checkout)
    bundle_server = home / ".local/share/session-handoff/plugin/server/handoff_mcp.py"
    text = GUMI_CONFIG.replace("/home/gumi/Documenti/session-handoff", str(gumi_checkout))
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
