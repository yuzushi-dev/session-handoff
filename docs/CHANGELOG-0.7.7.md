# 0.7.7 — 2026-12-07

Claude plugin payload and plugin-aware setup release.

- Add `scripts/build_claude_payload.py`. It builds the minimal Claude Code plugin payload (37 files, roughly 0.6 MB) from an explicit allowlist of files tracked in git at `HEAD`; untracked and gitignored files never ship. The payload's `package.json` is reduced to name, version, description, license, `bin` and the `files` list used by the content hash, with no scripts and no devDependencies. The build fails on a missing allowlisted file or on a Python import that points outside the payload. With `--commit-branch` it records the payload as one commit per version on a local orphan `claude-plugin` branch, with a local `claude-v<version>` tag, using git plumbing only and never pushing. See `docs/publishing.md`.
- When the UI asset `assets/openai/read-only.html` is absent (as in the reduced Claude payload), `resources/list` returns no resource and `codex_thread_status` in `tools/list` carries no `_meta.ui`. Both stay as before when the asset exists (Codex, npm).
- `setup --client claude` detects an active `session-handoff@<marketplace>` Claude plugin and then installs only the launcher, recording the client as `launcher_only` in `state.json`: no user-scope MCP server and no user skill, which the plugin already provides.
  - Detection honours `CLAUDE_CONFIG_DIR`, treats a missing `enabledPlugins` entry as enabled (only an explicit `false` disables it), and counts only user-scope installs (or entries without a `scope` field).
  - A user MCP server or skill left by an earlier setup is removed only when setup owns it: the skill by its recorded hash, the MCP server by resolved server path in the top-level `mcpServers` of `<config dir>/.claude.json`. An unreadable or missing `.claude.json` never triggers `mcp remove`.
  - `uninstall` skips MCP removal for a launcher-only client. Behaviour without the plugin, and for Codex, is unchanged.
- `doctor` counts an active Claude plugin as providing the skill and the MCP server, notes that project or local settings disabling the plugin cannot be detected at setup time, and reports `duplicate_mcp` from the user-scope `mcpServers` of `<config dir>/.claude.json` (a project `.mcp.json` is not a duplicate).
- Bundle staging checks the entries each client requires instead of file counts, so an npm install over a git checkout, a stray extra file or a release with fewer files all succeed. It refuses a source that lacks entries required by a selected or already-managed client (for example the reduced Claude payload while Codex is managed), names the missing entries, and suggests `npx session-handoff@latest setup` only when the source is the reduced Claude payload.

## Known issue

Claude Code's native updater can overwrite the session-handoff wrapper in `~/.local/bin/claude` with a link to the new version, so `claude` then starts without the supervisor (`session-handoff doctor` shows the Claude launcher as changed). Apply this workaround only after that has happened, that is when `~/.local/bin/claude` is a link into `~/.local/share/claude/versions/` and no longer the wrapper. Put a wrapper in a directory that comes earlier on `PATH` than `~/.local/bin`, calling the supervisor by its full path (a plugin-only install does not put `session-handoff` on `PATH`):

```sh
#!/bin/sh
exec python3 "$HOME/.local/share/session-handoff/plugin/bin/session-handoff" run claude --executable "$HOME/.local/bin/claude" "$@"
```

If `~/.local/bin/claude` is still the session-handoff wrapper, do not add this: the two supervisors would chain.
