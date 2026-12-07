from html.parser import HTMLParser
from pathlib import Path

import pytest

from server import openai_ui


ROOT = Path(__file__).parents[1]


def test_resource_metadata_is_read_only_and_has_no_network_permissions():
    resource = openai_ui.list_ui_resources()["resources"][0]
    assert resource["uri"] == openai_ui.UI_RESOURCE_URI
    assert resource["mimeType"] == "text/html;profile=mcp-app"
    assert resource["_meta"]["ui"]["csp"] == {
        "connectDomains": [], "resourceDomains": [], "frameDomains": [],
    }
    assert "permissions" not in resource["_meta"]["ui"]
    assert openai_ui.ui_tool_meta() == {
        "ui": {"resourceUri": resource["uri"], "visibility": ["model"]},
    }


def test_resource_read_returns_committed_self_contained_asset():
    result = openai_ui.read_ui_resource(openai_ui.UI_RESOURCE_URI)
    content = result["contents"][0]
    assert content["uri"] == openai_ui.UI_RESOURCE_URI
    assert content["mimeType"] == "text/html;profile=mcp-app"
    assert content["text"] == (ROOT / "assets/openai/read-only.html").read_text()
    assert all(line == line.rstrip(" \t") for line in content["text"].splitlines())
    assert "ui/initialize" in content["text"]  # Official bridge is bundled.
    assert "ui/notifications/tool-result" in content["text"]
    assert content["_meta"] == openai_ui.list_ui_resources()["resources"][0]["_meta"]


@pytest.mark.parametrize("uri", [
    "file:///etc/passwd", "ui://session-handoff/openai/../read-only.html",
    "ui://session-handoff/openai/read-only.html?path=/etc/passwd", "", None,
])
def test_resource_read_rejects_every_non_allowlisted_uri(uri):
    with pytest.raises(ValueError, match="unknown UI resource"):
        openai_ui.read_ui_resource(uri)


class AssetParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.external = []
        self.script = False
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag in {"script", "link", "img", "iframe"}:
            self.external.extend(attributes[key] for key in ("src", "href") if key in attributes)
        self.script = tag == "script"

    def handle_endtag(self, tag):
        if tag == "script":
            self.script = False

    def handle_data(self, data):
        if self.script:
            self.scripts.append(data)


def test_packaged_asset_has_no_remote_runtime_dependencies():
    parser = AssetParser()
    parser.feed(openai_ui.read_ui_resource(openai_ui.UI_RESOURCE_URI)["contents"][0]["text"])
    assert parser.external == []
    assert parser.scripts


def test_bundled_bridge_preserves_upstream_license_notices():
    notices = (ROOT / "assets/openai/THIRD_PARTY_LICENSES.txt").read_text()
    for name in ("@modelcontextprotocol/ext-apps", "@modelcontextprotocol/client", "@modelcontextprotocol/core", "zod"):
        assert name in notices
    assert "Apache License" in notices
    assert "Copyright (c) 2025 Colin McDonnell" in notices


def test_resources_list_omits_ui_resource_when_asset_is_absent(tmp_path, monkeypatch):
    from server import handoff_mcp

    monkeypatch.setattr(openai_ui, "_ASSET", tmp_path / "missing-read-only.html")
    assert openai_ui.list_ui_resources() == {"resources": []}
    response = handoff_mcp.handle_request(
        {"jsonrpc": "2.0", "id": 42, "method": "resources/list", "params": {}}
    )
    assert response["result"] == {"resources": []}


def _run_mcp_stdio_session(server_script: Path) -> tuple[dict, dict, dict]:
    import json
    import subprocess
    import sys

    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "claude-code"}},
        },
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}},
    ]
    payload = "".join(json.dumps(req) + "\n" for req in requests)
    proc = subprocess.run(
        [sys.executable, str(server_script)],
        input=payload,
        text=True,
        capture_output=True,
        timeout=15,
        check=True,
    )
    responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert len(responses) == 3, f"expected 3 JSON-RPC responses, got {responses!r} (stderr={proc.stderr!r})"
    return responses[0], responses[1], responses[2]


def test_stdio_mcp_session_omits_ui_meta_and_resource_when_asset_absent(tmp_path):
    import json

    # Real stdio session against full repo (asset present).
    init_full, tools_full, resources_full = _run_mcp_stdio_session(ROOT / "server/handoff_mcp.py")
    assert "result" in init_full
    full_status = next(
        t for t in tools_full["result"]["tools"] if t["name"] == "codex_thread_status"
    )
    assert full_status["_meta"]["ui"]["resourceUri"] == openai_ui.UI_RESOURCE_URI
    assert len(resources_full["result"]["resources"]) == 1
    assert resources_full["result"]["resources"][0]["uri"] == openai_ui.UI_RESOURCE_URI

    # Real stdio session against a copy of the working tree without assets/.
    import shutil

    no_asset = tmp_path / "no-asset-payload"
    shutil.copytree(
        ROOT / "server",
        no_asset / "server",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copy2(ROOT / "package.json", no_asset / "package.json")
    assert not (no_asset / "assets/openai/read-only.html").exists()

    init_red, tools_red, resources_red = _run_mcp_stdio_session(no_asset / "server/handoff_mcp.py")
    assert "result" in init_red
    red_status = next(
        t for t in tools_red["result"]["tools"] if t["name"] == "codex_thread_status"
    )
    assert "_meta" not in red_status
    serialized = json.dumps(red_status)
    assert "resourceUri" not in serialized
    assert "ui://" not in serialized
    assert resources_red["result"] == {"resources": []}

