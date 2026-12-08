import re
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("build_claude_payload", ROOT / "scripts/build_claude_payload.py")
payload = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(payload)


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch):
    for key, value in {
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
    }.items():
        monkeypatch.setenv(key, value)


def _copy_source(destination: Path) -> Path:
    """Copy the allowlisted files of the real tree, plus noise that must not ship."""
    for name in payload.resolve_allowlist(ROOT):
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)
    (destination / "tests").mkdir()
    (destination / "tests/test_x.py").write_text("def test_x(): pass\n")
    (destination / "benchmark").mkdir()
    (destination / "benchmark/run.py").write_text("import nothing_here\n")
    return destination


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = _copy_source(tmp_path / "src")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "source")
    return repo


def test_allowlist_is_minimal_and_complete():
    files = payload.resolve_allowlist(ROOT)
    for required in (
        ".claude-plugin/plugin.json", ".mcp.json", "package.json", "LICENSE",
        "bin/session-handoff", "commands/handoff.md", "hooks/hooks.json",
        "hooks/session-start.py", "server/handoff_mcp.py", "server/version.py",
        "skills/session-handoff/SKILL.md", "types/index.d.ts",
    ):
        assert required in files
    assert len(files) == 38
    assert not any(name.startswith(("tests/", "benchmark/", "docs/", "ui/", "assets/", "node_modules/")) for name in files)
    assert not any(name.endswith((".mp4", ".gif")) for name in files)


def test_build_copies_only_the_allowlist_and_reduces_package_json(tmp_path):
    source = _copy_source(tmp_path / "src")
    # Give the source package.json the fields that must NOT reach the payload.
    package = json.loads((source / "package.json").read_text())
    package.update({"scripts": {"postinstall": "x"}, "devDependencies": {"left-pad": "1"}, "dependencies": {"a": "1"}})
    (source / "package.json").write_text(json.dumps(package))
    out = tmp_path / "out"

    files = payload.build_payload(source, out)

    built = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
    assert built == files
    assert not (out / "tests").exists() and not (out / "benchmark").exists()
    reduced = json.loads((out / "package.json").read_text())
    assert reduced["version"] == package["version"]
    assert reduced["name"] == "session-handoff"
    for forbidden in ("scripts", "devDependencies", "dependencies", "optionalDependencies"):
        assert forbidden not in reduced
    assert "package.json" not in reduced["files"]
    assert set(reduced["files"]) == set(files) - {"package.json"}
    assert (out / "bin/session-handoff").stat().st_mode & 0o111


def test_payload_package_json_is_enough_for_runtime_version_and_hash(tmp_path):
    out = tmp_path / "out"
    payload.build_payload(ROOT, out)
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "from server.version import PACKAGE_VERSION; from server.compatibility import content_hash;"
        "from pathlib import Path; print(PACKAGE_VERSION, len(content_hash(Path(sys.argv[1]))))"
    )
    result = subprocess.run(["python3", "-c", code, str(out)], capture_output=True, text=True, check=True)
    version = json.loads((ROOT / "package.json").read_text())["version"]
    assert result.stdout.split() == [version, "64"]


def test_build_fails_when_an_allowlisted_file_is_missing(tmp_path):
    source = _copy_source(tmp_path / "src")
    (source / "hooks/session-start.py").unlink()
    with pytest.raises(payload.PayloadError, match="hooks/session-start.py"):
        payload.build_payload(source, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_build_fails_when_a_glob_matches_nothing(tmp_path):
    source = _copy_source(tmp_path / "src")
    shutil.rmtree(source / "server")
    with pytest.raises(payload.PayloadError):
        payload.resolve_allowlist(source)


def test_import_check_passes_on_the_real_tree():
    files = payload.resolve_allowlist(ROOT)
    assert payload.check_imports(ROOT, files) == []


@pytest.mark.parametrize(
    "line",
    [
        "from .ghost import thing",
        "from . import ghost",
        "from server.ghost import thing",
        "import ghost_third_party",
        "def f():\n    import ghost_lazy",
        "try:\n    from .telemetry import x\nexcept ImportError:\n    import ghost_fallback",
    ],
)
def test_import_check_flags_missing_modules(tmp_path, line):
    source = _copy_source(tmp_path / "src")
    (source / "server/extra.py").write_text(line + "\n")
    (source / "server/__init__.py").write_text("")
    with pytest.raises(payload.PayloadError, match="absent from the payload"):
        payload.build_payload(source, tmp_path / "out")


def test_import_check_accepts_payload_and_stdlib_modules(tmp_path):
    source = _copy_source(tmp_path / "src")
    (source / "server/extra.py").write_text(
        "import json\nfrom pathlib import Path\nfrom . import version\n"
        "from .version import PACKAGE_VERSION\nfrom server import version as v\n"
        "try:\n    from . import telemetry\nexcept ImportError:\n    import telemetry\n"
    )
    payload.build_payload(source, tmp_path / "out")


def test_build_refuses_a_non_empty_output_directory(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep").write_text("x")
    with pytest.raises(payload.PayloadError, match="empty"):
        payload.build_payload(ROOT, out)


def test_commit_branch_creates_an_orphan_branch_and_a_local_tag(tmp_path):
    repo = _repo(tmp_path)
    head_before = _git(repo, "rev-parse", "HEAD")
    status_before = _git(repo, "status", "--porcelain")
    version = json.loads((repo / "package.json").read_text())["version"]

    code = payload.main(["--source", str(repo), "--commit-branch", "claude-plugin"])

    assert code == 0
    branch = _git(repo, "rev-parse", "refs/heads/claude-plugin")
    assert _git(repo, "rev-parse", f"refs/tags/claude-v{version}^{{commit}}") == branch
    assert _git(repo, "rev-parse", "HEAD") == head_before  # no checkout, main untouched
    assert _git(repo, "status", "--porcelain") == status_before
    assert _git(repo, "rev-list", "--parents", "-n1", branch).split() == [branch]  # orphan: no parent
    assert head_before in _git(repo, "log", "-1", "--format=%B", branch)
    listed = _git(repo, "ls-tree", "-r", "--name-only", branch).splitlines()
    assert "tests/test_x.py" not in listed and "benchmark/run.py" not in listed
    assert "bin/session-handoff" in listed and "package.json" in listed
    assert "100755" in _git(repo, "ls-tree", branch, "bin/session-handoff")
    assert "scripts" not in json.loads(_git(repo, "show", f"{branch}:package.json"))


def test_commit_branch_is_idempotent_and_chains_versions(tmp_path):
    repo = _repo(tmp_path)
    assert payload.main(["--source", str(repo), "--commit-branch"]) == 0
    first = _git(repo, "rev-parse", "claude-plugin")
    assert payload.main(["--source", str(repo), "--commit-branch"]) == 0
    assert _git(repo, "rev-parse", "claude-plugin") == first  # same tree: no new commit

    package = json.loads((repo / "package.json").read_text())
    package["version"] = "9.9.9"
    (repo / "package.json").write_text(json.dumps(package))
    _git(repo, "commit", "-q", "-am", "bump")
    assert payload.main(["--source", str(repo), "--commit-branch"]) == 0
    second = _git(repo, "rev-parse", "claude-plugin")
    assert second != first
    assert _git(repo, "rev-parse", f"{second}^") == first
    assert _git(repo, "rev-parse", "refs/tags/claude-v9.9.9^{commit}") == second
    assert _git(repo, "rev-parse", f"refs/tags/claude-v{json.loads(_git(repo, 'show', f'{first}:package.json'))['version']}^{{commit}}") == first


def test_commit_branch_refuses_dirty_allowlisted_files_and_tag_conflicts(tmp_path, capsys):
    repo = _repo(tmp_path)
    (repo / "commands/handoff.md").write_text("changed\n")
    assert payload.main(["--source", str(repo), "--commit-branch"]) == 1
    assert "uncommitted" in capsys.readouterr().err
    _git(repo, "checkout", "--", "commands/handoff.md")

    version = json.loads((repo / "package.json").read_text())["version"]
    _git(repo, "tag", f"claude-v{version}", "HEAD")  # tag on the wrong commit
    assert payload.main(["--source", str(repo), "--commit-branch"]) == 1
    assert "already exists" in capsys.readouterr().err


def test_build_and_commit_exclude_untracked_and_gitignored_server_files(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".gitignore").write_text("server/ignored_local.py\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore local server module")

    (repo / "server/untracked_scratch.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "server/ignored_local.py").write_text("SECRET = 2\n", encoding="utf-8")

    out = tmp_path / "out"
    files = payload.build_payload(repo, out)

    assert "server/untracked_scratch.py" not in files
    assert "server/ignored_local.py" not in files
    assert not (out / "server/untracked_scratch.py").exists()
    assert not (out / "server/ignored_local.py").exists()

    assert payload.main(["--source", str(repo), "--commit-branch", "claude-plugin"]) == 0
    listed = _git(repo, "ls-tree", "-r", "--name-only", "claude-plugin").splitlines()
    assert "server/untracked_scratch.py" not in listed
    assert "server/ignored_local.py" not in listed



def test_payload_readme_links_to_missing_files_become_absolute(tmp_path):
    source = _copy_source(tmp_path / "src")
    (source / "README.md").write_text(
        '<img src="assets/mark.png" width="9">\n'
        '<a href="promo.mp4">demo</a>\n'
        "![shot](./assets/shot.gif)\n"
        "[docs](docs/compatibility.md#matrix) [lic](LICENSE) [web](https://example.com/x)"
        " [anchor](#top) [abs](/root.md)\n"
    )
    out = tmp_path / "out"
    payload.build_payload(source, out)
    version = json.loads((out / "package.json").read_text())["version"]
    raw = f"https://raw.githubusercontent.com/yuzushi-dev/session-handoff/v{version}/"
    blob = f"https://github.com/yuzushi-dev/session-handoff/blob/v{version}/"
    text = (out / "README.md").read_text()
    assert f'src="{raw}assets/mark.png"' in text
    assert f'href="{blob}promo.mp4"' in text
    assert f"]({raw}assets/shot.gif)" in text
    assert f"]({blob}docs/compatibility.md#matrix)" in text
    for untouched in ("[lic](LICENSE)", "(https://example.com/x)", "(#top)", "(/root.md)"):
        assert untouched in text


def test_real_readme_has_no_relative_links_left_in_the_payload(tmp_path):
    out = tmp_path / "out"
    payload.build_payload(ROOT, out)
    text = (out / "README.md").read_text()
    leftovers = re.findall(r'(?:\]\(|(?:src|href)=")(?![A-Za-z][A-Za-z0-9+.-]*:|#|/)([^)"\s]+)', text)
    shipped = {p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()}
    assert [name for name in leftovers if name.partition("#")[0] not in shipped] == []
