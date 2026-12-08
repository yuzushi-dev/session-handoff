from __future__ import annotations

import os

import pytest

import server.handoff_mcp as handoff_mcp
from server import handoff_store as store

DOC = "## Goal\ncentral\n"
LEGACY = "\n".join(f"{h}\nx\n" for h in handoff_mcp.REQUIRED_SECTIONS)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, tmp_path):
    store._gitignore_checked.clear()
    monkeypatch.setenv("SESSION_HANDOFF_HOME", str(tmp_path / "telemetry"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


def _export(tmp_path, directory="handoffs", gitignore=None, name="ws"):
    ws = tmp_path / name
    ws.mkdir()
    if gitignore is not None:
        (ws / ".gitignore").write_bytes(gitignore if isinstance(gitignore, bytes) else gitignore.encode())
    rec = store.create_record(str(ws), "a.md", DOC)
    store.export_record(rec["ref"], str(ws), directory)
    return ws, rec


def test_adds_line_when_missing(tmp_path):
    ws, _ = _export(tmp_path, gitignore="node_modules/\n")
    assert (ws / ".gitignore").read_text() == "node_modules/\n# session-handoff local state\n/handoffs/\n"


def test_no_gitignore_creates_nothing(tmp_path):
    ws, _ = _export(tmp_path)
    assert not (ws / ".gitignore").exists()
    assert not (ws / "handoffs" / ".gitignore").exists()


@pytest.mark.parametrize("form", ["handoffs", "handoffs/", "/handoffs", "/handoffs/", "handoffs/*", "handoffs/**", "/handoffs/**"])
def test_equivalent_forms_not_duplicated(tmp_path, form):
    ws, _ = _export(tmp_path, gitignore=form + "\n")
    assert (ws / ".gitignore").read_text() == form + "\n"


def test_comment_does_not_count(tmp_path):
    ws, _ = _export(tmp_path, gitignore="# handoffs/\n")
    assert (ws / ".gitignore").read_text().endswith("/handoffs/\n")


@pytest.mark.parametrize("neg", ["!handoffs", "!handoffs/", "!/handoffs/"])
def test_negation_blocks_addition(tmp_path, neg):
    ws, _ = _export(tmp_path, gitignore=neg + "\n")
    assert (ws / ".gitignore").read_text() == neg + "\n"


def test_negation_after_equivalent_line(tmp_path):
    ws, _ = _export(tmp_path, gitignore="handoffs/\n!handoffs/\n")
    assert (ws / ".gitignore").read_text() == "handoffs/\n!handoffs/\n"


def test_missing_trailing_newline(tmp_path):
    ws, _ = _export(tmp_path, gitignore="dist")
    assert (ws / ".gitignore").read_text() == "dist\n# session-handoff local state\n/handoffs/\n"


def test_nested_directory_not_anchored_with_leading_slash(tmp_path):
    ws = tmp_path / "ws"; (ws / "docs").mkdir(parents=True); (ws / ".gitignore").write_text("x\n")
    rec = store.create_record(str(ws), "a.md", DOC)
    store.export_record(rec["ref"], str(ws), "docs/out")
    assert (ws / ".gitignore").read_text().endswith("docs/out/\n")


def test_ignored_parent_counts(tmp_path):
    ws = tmp_path / "ws"; (ws / "docs").mkdir(parents=True); (ws / ".gitignore").write_text("docs/\n")
    rec = store.create_record(str(ws), "a.md", DOC)
    store.export_record(rec["ref"], str(ws), "docs/out")
    assert (ws / ".gitignore").read_text() == "docs/\n"


def test_symlink_inside_repo_followed(tmp_path):
    ws = tmp_path / "ws"; ws.mkdir(); (ws / "real.ignore").write_text("a\n"); (ws / ".gitignore").symlink_to("real.ignore")
    rec = store.create_record(str(ws), "a.md", DOC)
    store.export_record(rec["ref"], str(ws), "handoffs")
    assert (ws / "real.ignore").read_text().endswith("/handoffs/\n")
    assert (ws / ".gitignore").is_symlink()


def test_symlink_outside_repo_untouched(tmp_path):
    outside = tmp_path / "outside.ignore"; outside.write_text("a\n")
    ws = tmp_path / "ws"; ws.mkdir(); (ws / ".gitignore").symlink_to(outside)
    rec = store.create_record(str(ws), "a.md", DOC)
    store.export_record(rec["ref"], str(ws), "handoffs")
    assert outside.read_text() == "a\n"


def test_dangling_symlink_creates_nothing(tmp_path):
    ws = tmp_path / "ws"; ws.mkdir(); (ws / ".gitignore").symlink_to("missing.ignore")
    rec = store.create_record(str(ws), "a.md", DOC)
    store.export_record(rec["ref"], str(ws), "handoffs")
    assert not (ws / "missing.ignore").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_read_only_gitignore_does_not_block_export(tmp_path):
    ws = tmp_path / "ws"; ws.mkdir(); gi = ws / ".gitignore"; gi.write_text("a\n"); gi.chmod(0o444)
    rec = store.create_record(str(ws), "a.md", DOC)
    result = store.export_record(rec["ref"], str(ws), "handoffs")
    assert (ws / "handoffs" / "document.md").is_file() and result["idempotent"] is False
    assert gi.read_text() == "a\n"


def test_idempotent_second_export_and_cache(tmp_path):
    ws, rec = _export(tmp_path, gitignore="a\n")
    store.export_record(rec["ref"], str(ws), "handoffs")
    store._gitignore_checked.clear()
    store.export_record(rec["ref"], str(ws), "handoffs")
    assert (ws / ".gitignore").read_text().count("/handoffs/") == 1


def test_checked_once_per_process_and_folder(tmp_path):
    ws, rec = _export(tmp_path, gitignore="a\n")
    (ws / ".gitignore").write_text("a\n")  # line removed by the user; same process does not re-check
    store.export_record(rec["ref"], str(ws), "handoffs")
    assert (ws / ".gitignore").read_text() == "a\n"


def test_outside_workspace_does_nothing(tmp_path):
    ws = tmp_path / "ws"; ws.mkdir(); (ws / ".gitignore").write_text("a\n")
    rec = store.create_record(str(ws), "a.md", DOC)
    with pytest.raises(store.HandoffStoreError):
        store.export_record(rec["ref"], str(ws), "../out")
    store.ensure_gitignored(ws, "../out")
    assert (ws / ".gitignore").read_text() == "a\n"


def test_legacy_only_handoffs_directory_is_ignored(tmp_path):
    ws = tmp_path / "ws"; ws.mkdir(); (ws / ".gitignore").write_text("a\n")
    handoff_mcp._create({"workspace": str(ws), "path": "docs/h.md", "content": LEGACY})
    assert (ws / "docs" / "h.md").is_file() and (ws / ".gitignore").read_text() == "a\n"
    handoff_mcp._create({"workspace": str(ws), "path": "top.md", "content": LEGACY})
    assert (ws / ".gitignore").read_text() == "a\n"
    handoff_mcp._create({"workspace": str(ws), "path": "handoffs/h.md", "content": LEGACY})
    assert (ws / ".gitignore").read_text() == "a\n# session-handoff local state\n/handoffs/\n"


def test_legacy_preexisting_handoffs_directory_gets_line(tmp_path):
    ws = tmp_path / "ws"; (ws / "handoffs").mkdir(parents=True); (ws / ".gitignore").write_text("a\n")
    handoff_mcp._create({"workspace": str(ws), "path": "handoffs/h.md", "content": LEGACY})
    assert (ws / ".gitignore").read_text() == "a\n# session-handoff local state\n/handoffs/\n"


def test_legacy_nested_handoffs_name_is_not_ignored(tmp_path):
    ws = tmp_path / "ws"; ws.mkdir(); (ws / ".gitignore").write_text("a\n")
    handoff_mcp._create({"workspace": str(ws), "path": "docs/handoffs/h.md", "content": LEGACY})
    handoff_mcp._create({"workspace": str(ws), "path": "handoffs.md", "content": LEGACY})
    assert (ws / ".gitignore").read_text() == "a\n"


@pytest.mark.parametrize("directory", ["x\n*", "out\n*\n#", "!.env", "a*b", "#x", "x\ny", "x\r*", "x\t*", " x", "x ", "a?b", "a[1]", "a\\b", "x\n!.env\n#"])
def test_unsafe_directory_name_never_written(tmp_path, directory):
    ws, _ = _export(tmp_path, directory=directory, gitignore="a\n")
    assert (ws / directory / "document.md").is_file()
    assert (ws / ".gitignore").read_text() == "a\n"


@pytest.mark.parametrize("relative", ["a/./b", "a//b", "./a", "a/..", " a/b", "a/ b", "a\x7fb"])
def test_unsafe_relative_paths_rejected(tmp_path, relative):
    ws = tmp_path / "ws"; ws.mkdir(); (ws / ".gitignore").write_text("a\n")
    store.ensure_gitignored(ws, relative)
    assert (ws / ".gitignore").read_text() == "a\n"


def test_symlink_loop_does_not_break_export(tmp_path):
    ws = tmp_path / "ws"; ws.mkdir(); (ws / ".gitignore").symlink_to(".gitignore")
    rec = store.create_record(str(ws), "a.md", DOC)
    result = store.export_record(rec["ref"], str(ws), "handoffs")
    assert result["idempotent"] is False and (ws / "handoffs" / "document.md").is_file()
    store._gitignore_checked.clear()
    assert store.export_record(rec["ref"], str(ws), "handoffs")["idempotent"] is True
    assert (ws / ".gitignore").is_symlink()


def test_symlink_loop_does_not_break_legacy_create(tmp_path):
    ws = tmp_path / "ws"; ws.mkdir(); (ws / ".gitignore").symlink_to(".gitignore")
    result = handoff_mcp._create({"workspace": str(ws), "path": "handoffs/h.md", "content": LEGACY})
    assert result["valid"] is True and (ws / "handoffs" / "h.md").is_file()


def test_legacy_without_gitignore_creates_nothing(tmp_path):
    ws = tmp_path / "ws"; ws.mkdir()
    handoff_mcp._create({"workspace": str(ws), "path": "handoffs/h.md", "content": LEGACY})
    assert not (ws / ".gitignore").exists()


@pytest.mark.parametrize("directory", ["x\n*", "out\n*\n#"])
def test_mcp_export_tool_with_unsafe_directory_succeeds(tmp_path, directory):
    ws = tmp_path / "ws"; ws.mkdir(); (ws / ".gitignore").write_text("a\n")
    rec = store.create_record(str(ws), "a.md", DOC)
    result = handoff_mcp._export({"ref": rec["ref"], "workspace": str(ws), "directory": directory})
    assert result["idempotent"] is False and (ws / ".gitignore").read_text() == "a\n"


def test_mcp_export_tool_with_symlink_loop_succeeds(tmp_path):
    ws = tmp_path / "ws"; ws.mkdir(); (ws / ".gitignore").symlink_to(".gitignore")
    rec = store.create_record(str(ws), "a.md", DOC)
    assert handoff_mcp._export({"ref": rec["ref"], "workspace": str(ws), "directory": "handoffs"})["idempotent"] is False
