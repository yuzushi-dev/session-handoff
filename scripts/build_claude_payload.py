#!/usr/bin/env python3
"""Build the minimal Claude Code plugin payload from an explicit allowlist.

The Claude marketplace installs whatever the referenced ref contains.  The full
repository is tens of megabytes (benchmarks, tests, promo media) and carries
npm scripts and devDependencies.  This script copies only the git-tracked files
the Claude plugin reads at runtime (with a reduced ``package.json`` that has no
dependencies or scripts) and, with ``--commit-branch``, records them as one
commit per version on a local orphan branch plus a local ``claude-v<version>``
tag.  It never pushes.

The same engine builds the Codex payload (``--target codex``, or
``scripts/build_codex_payload.py``): orphan branch ``codex-plugin``, tag
``codex-v<version>``.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import NamedTuple



class Target(NamedTuple):
    """What differs between the client payloads."""

    name: str  # also the ``sessionHandoffPayload`` marker and the tag prefix
    label: str
    allowlist: tuple[str, ...]
    manifest: str  # plugin manifest whose relative references must resolve in the payload
    branch: str

    @property
    def script(self) -> str:
        return f"scripts/build_{self.name}_payload.py"


# Explicit allowlist, relative to the source root.  Entries containing "*" are
# globs and must match at least one file; every other entry must exist.
ALLOWLIST = (
    ".claude-plugin/plugin.json",
    ".mcp.json",
    "package.json",  # replaced by a reduced copy, see reduced_package_json()
    "LICENSE",
    "README.md",
    "bin/session-handoff",
    "commands/handoff.md",
    "hooks/hooks.json",
    "hooks/claude-mod.json",
    "hooks/mod.tsx",
    "hooks/session-start.py",
    "hooks/user-prompt-submit.py",
    "server/*.py",
    "skills/session-handoff/SKILL.md",
    "types/index.d.ts",
)

# The Codex plugin reads: its manifest (which declares the MCP server inline), the
# skill, the lifecycle hooks and the scripts hooks.json runs (all of server/*.py
# stays together because the modules import each other), plus the launcher that
# setup installs.  No README, docs, tests, benchmark, UI bundle, screenshot,
# Claude manifest, commands or Claude mod.
CODEX_ALLOWLIST = (
    ".codex-plugin/plugin.json",
    "package.json",  # replaced by a reduced copy, see reduced_package_json()
    "LICENSE",
    "assets/session-handoff-mark.png",
    "bin/session-handoff",
    "hooks/hooks.json",
    "hooks/session-start.py",
    "hooks/user-prompt-submit.py",
    "server/*.py",
    "skills/session-handoff/SKILL.md",
)

CLAUDE = Target("claude", "Claude Code", ALLOWLIST, ".claude-plugin/plugin.json", "claude-plugin")
CODEX = Target("codex", "Codex", CODEX_ALLOWLIST, ".codex-plugin/plugin.json", "codex-plugin")
TARGETS = {target.name: target for target in (CLAUDE, CODEX)}

# package.json fields read at runtime: server/version.py ("version"),
# server/command_matrix.py ("version") and server/compatibility.py ("files").
# "bin" and the descriptive fields stay for tooling.  No scripts, dependencies
# or devDependencies, so Claude has nothing to install.
PACKAGE_FIELDS = ("name", "version", "description", "license", "bin")
# Added to the reduced package.json; server/setup.py recognizes the payload by it.
PAYLOAD_MARKER = "sessionHandoffPayload"

BRANCH_DEFAULT = CLAUDE.branch
VERSION_RE = re.compile(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?\Z")


class PayloadError(Exception):
    """A build failure with a message safe to show to the user."""


def _is_git_repo(root: Path) -> bool:
    top = _git(root, "rev-parse", "--show-toplevel", check=False)
    if not top:
        return False
    try:
        return Path(top).resolve() == root.resolve()
    except OSError:
        return False


def _match_glob(path: str, pattern: str) -> bool:
    path_parts = path.split("/")
    pattern_parts = pattern.split("/")
    if len(path_parts) != len(pattern_parts):
        return False
    return all(fnmatch.fnmatchcase(p, pat) for p, pat in zip(path_parts, pattern_parts))


def _head_tracked_files(root: Path) -> list[str]:
    output = _git(root, "ls-tree", "-r", "--name-only", "HEAD")
    return [line for line in output.splitlines() if line]


def _extract_head_files(root: Path, files: list[str], destination: Path) -> None:
    result = subprocess.run(
        ["git", "-C", str(root), "archive", "--format=tar", "HEAD", "--", *files],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise PayloadError(
            f"git archive HEAD failed: {result.stderr.decode('utf-8', errors='replace').strip()}"
        )
    with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:") as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            target = destination / member.name
            target.parent.mkdir(parents=True, exist_ok=True)
            extracted = archive.extractfile(member)
            if extracted is None:
                continue
            target.write_bytes(extracted.read())
            target.chmod(member.mode & 0o777)


def resolve_allowlist(root: Path, target: Target = CLAUDE) -> list[str]:
    files: list[str] = []
    if _is_git_repo(root):
        tracked = _head_tracked_files(root)
        tracked_set = set(tracked)
        for entry in target.allowlist:
            if any(ch in entry for ch in "*?["):
                matches = sorted(name for name in tracked if _match_glob(name, entry))
                if not matches:
                    raise PayloadError(f"allowlist pattern matches nothing: {entry}")
                files.extend(matches)
            else:
                if entry not in tracked_set:
                    raise PayloadError(f"allowlisted file is missing: {entry}")
                files.append(entry)
        return sorted(dict.fromkeys(files))

    for entry in target.allowlist:
        if any(ch in entry for ch in "*?["):
            matches = sorted(
                p.relative_to(root).as_posix() for p in root.glob(entry) if p.is_file()
            )
            if not matches:
                raise PayloadError(f"allowlist pattern matches nothing: {entry}")
            files.extend(matches)
        else:
            if not (root / entry).is_file():
                raise PayloadError(f"allowlisted file is missing: {entry}")
            files.append(entry)
    return sorted(dict.fromkeys(files))


def reduced_package_json(source: dict, files: list[str], target: Target = CLAUDE) -> dict:
    version = source.get("version")
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise PayloadError(f"invalid package.json version: {version!r}")
    reduced = {key: source[key] for key in PACKAGE_FIELDS if key in source}
    reduced[PAYLOAD_MARKER] = target.name
    # compatibility.content_hash() hashes the files named here; list the payload.
    reduced["files"] = [name for name in files if name != "package.json"]
    return reduced


def _stdlib() -> frozenset[str]:
    # tomllib joined the standard library in 3.11; the code that imports it keeps a
    # 3.10 fallback, so the payload check must accept it when it runs on 3.10 too.
    return frozenset(sys.stdlib_module_names) | {"__future__", "tomllib"}


def check_imports(root: Path, files: list[str]) -> list[str]:
    """Return unresolved imports for the python files of the payload.

    Static ``ast.walk`` over every Python file (lazy imports and
    ``try/except ImportError`` fallbacks included).  Relative imports and the
    ``server.*`` package must resolve inside the payload; ``import x`` is also
    accepted when ``server/x.py`` exists (direct-script fallback); anything else
    must be standard library.
    """
    payload = set(files)
    server_modules = {
        Path(name).stem for name in payload if name.startswith("server/") and name.endswith(".py")
    }
    stdlib = _stdlib()
    init_text = ""
    if "server/__init__.py" in payload:
        init_text = (root / "server/__init__.py").read_text(encoding="utf-8")
    problems: list[str] = []

    def module_ok(name: str) -> bool:
        head = name.split(".")[0]
        if head in stdlib:
            return True
        if head == "server":
            rest = name.split(".")[1:]
            return not rest or rest[0] in server_modules
        return head in server_modules

    for name in sorted(payload):
        is_python = name.endswith(".py") or name == "bin/session-handoff"
        if not is_python:
            continue
        try:
            tree = ast.parse((root / name).read_text(encoding="utf-8"), filename=name)
        except SyntaxError as exc:
            problems.append(f"{name}: syntax error: {exc.msg}")
            continue
        in_server = name.startswith("server/")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if not module_ok(alias.name):
                        problems.append(f"{name}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    if not in_server or node.level > 1:
                        problems.append(f"{name}:{node.lineno}: relative import outside server/")
                    elif node.module:
                        if node.module.split(".")[0] not in server_modules:
                            problems.append(f"{name}:{node.lineno}: from .{node.module}")
                    else:
                        for alias in node.names:
                            if alias.name not in server_modules and alias.name not in init_text:
                                problems.append(f"{name}:{node.lineno}: from . import {alias.name}")
                elif node.module:
                    if not module_ok(node.module):
                        problems.append(f"{name}:{node.lineno}: from {node.module}")
                    elif node.module == "server":
                        for alias in node.names:
                            if alias.name not in server_modules and alias.name not in init_text:
                                problems.append(f"{name}:{node.lineno}: from server import {alias.name}")
    return problems


_HOOK_PATH_RE = re.compile(r"\}/([A-Za-z0-9_./-]+)")


def _manifest_references(value: object) -> list[str]:
    if isinstance(value, str):
        return [value[2:]] if value.startswith("./") else []
    if isinstance(value, dict):
        return [ref for item in value.values() for ref in _manifest_references(item)]
    if isinstance(value, list):
        return [ref for item in value for ref in _manifest_references(item)]
    return []


def check_references(root: Path, files: list[str], target: Target) -> list[str]:
    """Return files the payload points at but does not contain.

    Covers the relative paths of the plugin manifest (skills, hooks, icons, ...)
    and the scripts run by ``hooks/hooks.json`` through ``${PLUGIN_ROOT}/...``.
    """
    payload = set(files)

    def present(reference: str) -> bool:
        reference = reference.rstrip("/")
        return reference in payload or any(name.startswith(reference + "/") for name in payload)

    problems: list[str] = []
    manifest_path = root / target.manifest
    if target.manifest in payload and manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            return [f"{target.manifest}: invalid JSON: {exc}"]
        for reference in _manifest_references(manifest):
            if not present(reference):
                problems.append(f"{target.manifest}: missing ./{reference}")
    hooks_path = root / "hooks/hooks.json"
    if "hooks/hooks.json" in payload and hooks_path.is_file():
        for reference in _HOOK_PATH_RE.findall(hooks_path.read_text(encoding="utf-8")):
            if not present(reference):
                problems.append(f"hooks/hooks.json: missing {reference}")
    return problems


REPO_SLUG = "yuzushi-dev/session-handoff"
_REL_LINK_RE = re.compile(
    r'(?P<md_img>!\[[^\]]*\]\()(?P<md_img_url>[^)\s]+)'
    r'|(?P<md>\]\()(?P<md_url>[^)\s]+)'
    r'|(?P<attr>\b(?P<attr_name>src|href)=")(?P<attr_url>[^"]+)'
)


def absolutize_readme_links(text: str, payload_files: set[str], version: str) -> str:
    """Point relative README links/images at the tagged GitHub tree.

    The payload ships only the README, not the docs, assets or demo media it
    links to.  Links to files that are not in the payload become absolute URLs
    (``blob`` for links, ``raw.githubusercontent.com`` for images) pinned to the
    ``v<version>`` tag; links to payload files and anchors/URLs are left alone.
    """

    def rewrite(url: str, image: bool) -> str:
        if re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", url) or url.startswith(("#", "/")):
            return url
        path, sep, fragment = url.partition("#")
        path = path[2:] if path.startswith("./") else path
        if not path or path in payload_files:
            return url
        base = (
            f"https://raw.githubusercontent.com/{REPO_SLUG}/v{version}/"
            if image
            else f"https://github.com/{REPO_SLUG}/blob/v{version}/"
        )
        return base + path + sep + fragment

    def sub(match: re.Match[str]) -> str:
        if match.group("md_img"):
            return match.group("md_img") + rewrite(match.group("md_img_url"), True)
        if match.group("md"):
            return match.group("md") + rewrite(match.group("md_url"), False)
        image = match.group("attr_name") == "src"
        return match.group("attr") + rewrite(match.group("attr_url"), image)

    return _REL_LINK_RE.sub(sub, text)


def build_payload(root: Path, out: Path, target: Target = CLAUDE) -> list[str]:
    """Copy the allowlisted tree into ``out`` (must be absent or empty).

    When ``root`` is a git repository, files are resolved and extracted strictly
    from git ``HEAD`` so untracked, gitignored, or uncommitted working-tree
    files can never ship.
    """
    root = root.resolve()
    files = resolve_allowlist(root, target)
    from_git = _is_git_repo(root)
    scratch: tempfile.TemporaryDirectory[str] | None = None
    try:
        if from_git:
            scratch = tempfile.TemporaryDirectory(prefix="claude-payload-head-")
            source_tree = Path(scratch.name)
            _extract_head_files(root, files, source_tree)
        else:
            source_tree = root
        problems = check_imports(source_tree, files)
        if problems:
            raise PayloadError(
                "payload imports point to modules absent from the payload:\n  "
                + "\n  ".join(problems)
            )
        problems = check_references(source_tree, files, target)
        if problems:
            raise PayloadError(
                "payload references files absent from the payload:\n  " + "\n  ".join(problems)
            )
        try:
            package = json.loads((source_tree / "package.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PayloadError(f"cannot read package.json: {exc}") from exc
        reduced = reduced_package_json(package, files, target)
        if out.exists():
            if not out.is_dir() or any(out.iterdir()):
                raise PayloadError(f"output directory must be empty: {out}")
        out.mkdir(parents=True, exist_ok=True)
        for name in files:
            destination = out / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            if name == "package.json":
                destination.write_text(json.dumps(reduced, indent=2) + "\n", encoding="utf-8")
            elif name == "README.md":
                text = (source_tree / name).read_text(encoding="utf-8")
                destination.write_text(
                    absolutize_readme_links(text, set(files), reduced["version"]), encoding="utf-8"
                )
            else:
                shutil.copy2(source_tree / name, destination)
        return files
    finally:
        if scratch is not None:
            scratch.cleanup()


def _git(root: Path, *args: str, env: dict[str, str] | None = None, check: bool = True) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    if check and result.returncode != 0:
        raise PayloadError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip() if result.returncode == 0 else ""


def commit_branch(
    root: Path, payload: Path, files: list[str], branch: str, tag: str | None, target: Target = CLAUDE
) -> dict[str, str]:
    """Record the payload as a commit on a local orphan branch, with plumbing only.

    No checkout and no push: the working tree and HEAD of ``root`` are untouched.
    """
    root = root.resolve()
    git_dir = Path(_git(root, "rev-parse", "--absolute-git-dir"))
    source_sha = _git(root, "rev-parse", "HEAD")
    head_tracked = set(_head_tracked_files(root))
    untracked = [name for name in files if name not in head_tracked]
    if untracked:
        raise PayloadError("refusing to commit untracked files to payload:\n  " + "\n  ".join(untracked))
    tracked_dirty = _git(root, "status", "--porcelain", "--", *files)
    if tracked_dirty:
        raise PayloadError("allowlisted files have uncommitted changes; commit first:\n" + tracked_dirty)
    version = json.loads((payload / "package.json").read_text(encoding="utf-8"))["version"]
    tag = tag or f"{target.name}-v{version}"
    ref = f"refs/heads/{branch}"

    with tempfile.TemporaryDirectory(prefix="payload-index-") as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        for name in files:
            path = payload / name
            blob = _git(root, "hash-object", "-w", "--", str(path))
            mode = "100755" if os.access(path, os.X_OK) else "100644"
            _git(root, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{name}", env=env)
        tree = _git(root, "write-tree", env=env)

    parent = _git(root, "rev-parse", "--verify", "--quiet", ref, check=False)
    commit = parent
    if not parent or _git(root, "rev-parse", f"{parent}^{{tree}}") != tree:
        message = (
            f"{target.name}-plugin: session-handoff {version}\n\n"
            f"Minimal {target.label} payload generated by {target.script}\n"
            f"from source commit {source_sha}.\n"
        )
        args = ["commit-tree", tree, "-m", message]
        if parent:
            args[2:2] = ["-p", parent]
        commit = _git(root, *args)
        _git(root, "update-ref", "-m", f"build_{target.name}_payload {version}", ref, commit, *([parent] if parent else [""]))
    existing = _git(root, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}", check=False)
    if existing and existing != commit:
        raise PayloadError(f"tag {tag} already exists at {existing[:12]}, not at the payload commit {commit[:12]}")
    if not existing:
        _git(root, "tag", tag, commit)
    return {"branch": branch, "commit": commit, "tag": tag, "source": source_sha, "tree": tree, "git_dir": str(git_dir)}


def main(argv: list[str] | None = None, target: Target | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=f"Build the minimal {target.label} plugin payload from an explicit allowlist."
        if target
        else __doc__.splitlines()[0]
    )
    if target is None:
        parser.add_argument("--target", choices=sorted(TARGETS), default=CLAUDE.name,
                            help="Client payload to build (default claude).")
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--out", type=Path, help="Empty or absent directory to build the payload in.")
    parser.add_argument("--commit-branch", nargs="?", const="", metavar="BRANCH",
                        help="Also commit the payload to a local orphan branch "
                             "(default claude-plugin, or codex-plugin for the Codex target).")
    parser.add_argument("--tag", metavar="TAG", help="Local tag for the commit (default <target>-v<version>).")
    args = parser.parse_args(argv)
    if target is None:
        target = TARGETS[args.target]
    if args.commit_branch == "":
        args.commit_branch = target.branch
    if args.out is None and not args.commit_branch:
        parser.error("give --out and/or --commit-branch")
    if args.tag and not args.commit_branch:
        parser.error("--tag requires --commit-branch")
    scratch: tempfile.TemporaryDirectory | None = None
    try:
        out = args.out
        if out is None:
            scratch = tempfile.TemporaryDirectory(prefix=f"{target.name}-payload-")
            out = Path(scratch.name) / "payload"
        files = build_payload(args.source, out, target)
        size = sum((out / name).stat().st_size for name in files)
        print(f"payload: {len(files)} files, {size} bytes -> {out}")
        if args.commit_branch:
            info = commit_branch(args.source, out, files, args.commit_branch, args.tag, target)
            print(f"branch {info['branch']} -> {info['commit']} (source {info['source']})")
            print(f"local tag {info['tag']} (not pushed)")
        return 0
    except PayloadError as exc:
        print(f"build_{target.name}_payload: {exc}", file=sys.stderr)
        return 1
    finally:
        if scratch is not None:
            scratch.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
