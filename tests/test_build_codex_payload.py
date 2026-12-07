import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("build_codex_payload", ROOT / "scripts/build_codex_payload.py")
payload = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(payload)
engine = payload.engine

# What the full checkout has and the Codex plugin must never receive.
EXCLUDED_PREFIXES = (
    "tests/", "benchmark/", "docs/", "ui/", "types/", "scripts/", ".github/", "node_modules/",
    "commands/", ".claude-plugin/", "assets/openai/",
)


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch):
    for key, value in {
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
    }.items():
        monkeypatch.setenv(key, value)


def _copy_source(destination: Path) -> Path:
    for name in payload.resolve_allowlist(ROOT):
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)
    (destination / "tests").mkdir()
    (destination / "tests/test_x.py").write_text("def test_x(): pass\n")
    (destination / "benchmark").mkdir()
    (destination / "benchmark/run.py").write_text("import nothing_here\n")
    (destination / "assets/screenshot-terminal.png").write_bytes(b"png")
    return destination


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = _copy_source(tmp_path / "src")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "source")
    return repo


def test_allowlist_is_minimal_and_complete():
    files = payload.resolve_allowlist(ROOT)
    for required in (
        ".codex-plugin/plugin.json", "package.json", "LICENSE", "bin/session-handoff",
        "hooks/hooks.json", "hooks/session-start.py", "hooks/user-prompt-submit.py",
        "server/handoff_mcp.py", "server/checkpoint.py", "server/compact_advisor.py",
        "server/setup.py", "server/onboarding.py", "server/session_switch.py", "server/version.py",
        "server/codex_plugin.py", "skills/session-handoff/SKILL.md", "assets/session-handoff-mark.png",
    ):
        assert required in files
    assert not any(name.startswith(EXCLUDED_PREFIXES) for name in files)
    assert not any(name.endswith((".mp4", ".gif", "screenshot-terminal.png")) for name in files)
    assert "README.md" not in files and ".mcp.json" not in files and "hooks/mod.tsx" not in files
    assert len(files) <= 40  # the full checkout is several hundred files


def test_the_manifest_has_no_screenshot_and_every_reference_resolves():
    manifest = json.loads((ROOT / ".codex-plugin/plugin.json").read_text())
    assert "screenshots" not in manifest["interface"]
    files = payload.resolve_allowlist(ROOT)
    assert engine.check_references(ROOT, files, payload.TARGET) == []
    # and so does every script the hooks run
    hooks = (ROOT / "hooks/hooks.json").read_text()
    for script in ("hooks/session-start.py", "server/checkpoint.py", "hooks/user-prompt-submit.py", "server/compact_advisor.py"):
        assert script in hooks and script in files


def test_build_reduces_package_json_and_marks_the_payload(tmp_path):
    source = _copy_source(tmp_path / "src")
    package = json.loads((source / "package.json").read_text())
    package.update({"scripts": {"postinstall": "x"}, "devDependencies": {"left-pad": "1"}, "dependencies": {"a": "1"}})
    (source / "package.json").write_text(json.dumps(package))
    out = tmp_path / "out"

    files = payload.build_payload(source, out)

    assert sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()) == files
    assert not (out / "tests").exists() and not (out / "benchmark").exists()
    assert not (out / "assets/screenshot-terminal.png").exists()
    reduced = json.loads((out / "package.json").read_text())
    assert reduced["sessionHandoffPayload"] == "codex"
    assert reduced["version"] == package["version"] and reduced["name"] == "session-handoff"
    for forbidden in ("scripts", "devDependencies", "dependencies", "optionalDependencies"):
        assert forbidden not in reduced
    assert set(reduced["files"]) == set(files) - {"package.json"}
    assert (out / "bin/session-handoff").stat().st_mode & 0o111


def test_claude_payload_carries_its_own_marker(tmp_path):
    out = tmp_path / "claude"
    engine.build_payload(ROOT, out)
    assert json.loads((out / "package.json").read_text())["sessionHandoffPayload"] == "claude"


def test_payload_runs_on_its_own_with_version_hash_and_doctor(tmp_path):
    out = tmp_path / "out"
    payload.build_payload(ROOT, out)
    version = json.loads((ROOT / "package.json").read_text())["version"]
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "from server.version import PACKAGE_VERSION; from server.compatibility import content_hash;"
        "import server.handoff_mcp, server.onboarding, server.setup, server.session_switch, server.checkpoint;"
        "from pathlib import Path; print(PACKAGE_VERSION, len(content_hash(Path(sys.argv[1]))))"
    )
    result = subprocess.run(["python3", "-I", "-c", code, str(out)], capture_output=True, text=True, check=True)
    assert result.stdout.split() == [version, "64"]


def test_the_mcp_server_answers_from_the_payload_without_the_ui_asset(tmp_path):
    out = tmp_path / "out"
    payload.build_payload(ROOT, out)
    assert not (out / "assets/openai/read-only.html").exists()
    home = tmp_path / "home"
    home.mkdir()
    requests = "\n".join(json.dumps(r) for r in (
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "resources/list"},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "codex_thread_status", "arguments": {}}},
    )) + "\n"
    env = {"HOME": str(home), "XDG_STATE_HOME": str(home / "s"), "XDG_DATA_HOME": str(home / "d"),
           "XDG_CONFIG_HOME": str(home / "c"), "PATH": "/usr/bin:/bin", "SESSION_HANDOFF_CLIENT": "codex"}
    result = subprocess.run(["python3", str(out / "server/handoff_mcp.py")], input=requests, env=env,
                            capture_output=True, text=True, timeout=30, check=True)
    replies = {reply["id"]: reply for reply in (json.loads(line) for line in result.stdout.splitlines() if line.strip())}
    tools = {tool["name"]: tool for tool in replies[2]["result"]["tools"]}
    assert {"handoff_create", "handoff_read", "handoff_migrate", "handoff_setup", "codex_thread_status"} <= set(tools)
    status_tool = tools["codex_thread_status"]
    assert "_meta" not in status_tool or "ui" not in status_tool["_meta"]
    assert replies[3]["result"] == {"resources": []}
    assert "error" not in replies[4] and replies[4]["result"].get("isError") is not True
    assert replies[4]["result"]["content"]


def test_build_fails_when_an_allowlisted_file_is_missing(tmp_path):
    source = _copy_source(tmp_path / "src")
    (source / "hooks/session-start.py").unlink()
    with pytest.raises(payload.PayloadError, match="hooks/session-start.py"):
        payload.build_payload(source, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_build_fails_when_a_manifest_or_hook_reference_is_missing(tmp_path):
    source = _copy_source(tmp_path / "src")
    manifest = json.loads((source / ".codex-plugin/plugin.json").read_text())
    manifest["interface"]["screenshots"] = ["./assets/screenshot-terminal.png"]
    (source / ".codex-plugin/plugin.json").write_text(json.dumps(manifest))
    with pytest.raises(payload.PayloadError, match=r"(?s)absent from the payload.*screenshot-terminal.png"):
        payload.build_payload(source, tmp_path / "out")

    source = _copy_source(tmp_path / "src2")
    hooks = (source / "hooks/hooks.json").read_text().replace("server/checkpoint.py", "server/ghost_hook.py")
    (source / "hooks/hooks.json").write_text(hooks)
    with pytest.raises(payload.PayloadError, match="ghost_hook.py"):
        payload.build_payload(source, tmp_path / "out2")


@pytest.mark.parametrize("line", ["from .ghost import thing", "import ghost_third_party", "def f():\n    import ghost_lazy"])
def test_import_check_flags_missing_modules(tmp_path, line):
    source = _copy_source(tmp_path / "src")
    (source / "server/extra.py").write_text(line + "\n")
    with pytest.raises(payload.PayloadError, match="absent from the payload"):
        payload.build_payload(source, tmp_path / "out")


def test_commit_branch_creates_an_orphan_codex_branch_and_a_local_tag(tmp_path):
    repo = _repo(tmp_path)
    head_before = _git(repo, "rev-parse", "HEAD")
    status_before = _git(repo, "status", "--porcelain")
    version = json.loads((repo / "package.json").read_text())["version"]

    assert payload.main(["--source", str(repo), "--commit-branch"]) == 0

    branch = _git(repo, "rev-parse", "refs/heads/codex-plugin")
    assert _git(repo, "rev-parse", f"refs/tags/codex-v{version}^{{commit}}") == branch
    assert _git(repo, "rev-parse", "HEAD") == head_before and _git(repo, "status", "--porcelain") == status_before
    assert _git(repo, "rev-list", "--parents", "-n1", branch).split() == [branch]
    message = _git(repo, "log", "-1", "--format=%B", branch)
    assert message.startswith("codex-plugin:") and "build_codex_payload.py" in message and head_before in message
    listed = _git(repo, "ls-tree", "-r", "--name-only", branch).splitlines()
    assert "tests/test_x.py" not in listed and "benchmark/run.py" not in listed
    assert "assets/screenshot-terminal.png" not in listed
    assert "100755" in _git(repo, "ls-tree", branch, "bin/session-handoff")
    assert json.loads(_git(repo, "show", f"{branch}:package.json"))["sessionHandoffPayload"] == "codex"
    assert not _git(repo, "branch", "--list", "claude-plugin")
    assert not _git(repo, "remote")  # nothing to push to, and the script never tries


def test_commit_branch_is_idempotent_and_refuses_a_misplaced_tag(tmp_path, capsys):
    repo = _repo(tmp_path)
    assert payload.main(["--source", str(repo), "--commit-branch"]) == 0
    first = _git(repo, "rev-parse", "codex-plugin")
    assert payload.main(["--source", str(repo), "--commit-branch"]) == 0
    assert _git(repo, "rev-parse", "codex-plugin") == first

    package = json.loads((repo / "package.json").read_text())
    package["version"] = "9.9.9"
    (repo / "package.json").write_text(json.dumps(package))
    _git(repo, "commit", "-q", "-am", "bump")
    _git(repo, "tag", "codex-v9.9.9", "HEAD")  # tag on the wrong commit
    assert payload.main(["--source", str(repo), "--commit-branch"]) == 1
    assert "already exists" in capsys.readouterr().err


def test_the_claude_entry_point_still_builds_the_claude_payload_and_target_flag_works(tmp_path):
    claude_spec = importlib.util.spec_from_file_location("bcp", ROOT / "scripts/build_claude_payload.py")
    claude = importlib.util.module_from_spec(claude_spec)
    claude_spec.loader.exec_module(claude)
    out = tmp_path / "via-flag"
    assert claude.main(["--source", str(ROOT), "--target", "codex", "--out", str(out)]) == 0
    assert (out / ".codex-plugin/plugin.json").is_file() and not (out / ".claude-plugin").exists()
