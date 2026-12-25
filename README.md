<p align="center">

  <img src="https://raw.githubusercontent.com/yuzushi-dev/session-handoff/v0.7.10/assets/session-handoff-mark.png" alt="session-handoff logo" width="96">

</p>

# session-handoff

For the native Hermes Agent edition, see [Hermes Handoff](https://github.com/yuzushi-dev/hermes-handoff). This repository is the Claude Code/Codex edition.

[![HOL Guard Score](https://img.shields.io/badge/HOL%20Guard%20Score-98%2F100-brightgreen)](https://github.com/yuzushi-dev/session-handoff/actions/workflows/hol-plugin-scanner.yml)
[![HOL Plugin Scanner](https://github.com/yuzushi-dev/session-handoff/actions/workflows/hol-plugin-scanner.yml/badge.svg?branch=main)](https://github.com/yuzushi-dev/session-handoff/actions/workflows/hol-plugin-scanner.yml)

**Handoff and migration plugin for Claude Code and Codex. Start a clean session with your decisions and pending work carried over, or migrate the supported portable conversation history to the other client instead.**

<p align="center">
  <a href="https://raw.githubusercontent.com/yuzushi-dev/session-handoff/main/session-handoff-promo.mp4">
    <img src="https://raw.githubusercontent.com/yuzushi-dev/session-handoff/v0.7.10/session-handoff-promo.gif" alt="Session Handoff demo: validated handoff and native migration" width="960">
  </a>
</p>

**Claude Code**:

```text
/session-handoff the next task is to run full pre-release suite
```

**Codex**:

```text
$session-handoff the next task is to refactor the benchmarking tool
```

Or migrate the supported portable conversation history to the other client instead:

**Claude Code**:

```text
/session-handoff migrate codex
```

**Codex**:

```text
$session-handoff migrate claude
```

## Measured recovery


| Harness     | Benchmark result          | session-handoff | Native compact |
| ----------- | ------------------------- | ---------------: | --------------: |
| Codex       | Critical facts recovered  | **37/37**       | 37/37          |
| Codex       | Task success (valid runs) | **9/9**         | 9/9            |
| Claude Code | Critical facts recovered  | **6/6**         | 6/6            |
| Claude Code | Task success (valid runs) | **1/1**         | 1/1            |


Zero critical facts lost in either pilot: session-handoff matched native compact on
critical-fact recovery and task success, while starting from a fresh session. Measured
September 8, 2026, with Luna xhigh. Codex: ten synthetic case/context-length combinations.
Claude Code: one paired comparison on `compound-rot/long`. Each fact had to be recoverable in
both probe answers, assessed for meaning, and recorded in internal pilot reports.

Mirabase includes an [offline example](https://github.com/mirabase/mirabase/tree/main/examples/session-handoff) based on our
[release decision studies](https://github.com/yuzushi-dev/session-handoff/blob/v0.7.10/benchmark/mirabase-361/README.md). It checks whether an agent
follows the latest decision when an approval changes after a handoff.

## Install

Requirements: Linux or macOS (tested on Linux; macOS validation is pending), Python 3.10 or
newer, and Claude Code, Codex, or both. Git is needed for the marketplace install; Node.js and
npm are needed only for the npm alternative below. Supported Node.js ranges are
`>=22.23.4 <23`, `>=24.22.1 <25`, or `>=26.12.1 <27`; these release floors reject both
published eMudhra certificate-chain canaries. Your Claude Code or Codex installation may have
its own separate dependencies.

The [yuzushi-plugins](https://github.com/yuzushi-dev/yuzushi-plugins) marketplace installs the
plugin from GitHub, on Python; it does not install or require Node/npm.

**Claude Code** — run in the session:

```text
/plugin marketplace add yuzushi-dev/yuzushi-plugins
/plugin install session-handoff@yuzushi
```

**Codex**:

```bash
codex plugin marketplace add yuzushi-dev/yuzushi-plugins
codex plugin add session-handoff@yuzushi
```

Start a new session with the plugin and its hooks enabled in a client that supports plugin
hooks, and approve the hook trust request if prompted. The first session installs only the
automatic session-switching launcher for that client, in the background, and a notice confirms
it. The MCP server and the skill come from the plugin itself, so setup registers and copies
neither; restart your terminal afterward
and launch `claude` or `codex` from it for supervision to take effect. Use the manual command the
notice shows to also enable switching for your other client. Telemetry is a separate, one-time
choice — reply in chat with exactly `session-handoff telemetry yes` or `session-handoff telemetry
no`; it stays off without an explicit yes. If the notice never appeared or your client does not
show plugin hooks, ask "Show session-handoff setup and telemetry commands" — the read-only
`handoff_setup` tool finds its own installation and returns the exact commands, so there is no
path to look up. Supervision covers `claude`/`codex` CLI processes, not a desktop app or IDE
session. Setup itself never enables telemetry, and running it again is safe.

Choose one install path, not both. Install with npm instead of the plugin if you'd rather not
use the marketplace (also needs Python 3.10+):

```bash
npx session-handoff@latest setup
```

Add `--client claude` or `--client codex` to select one client, and `--yes` for non-interactive
setup (it still does not grant telemetry consent). With npm, setup also registers the MCP server
and copies the skill; with the plugin already enabled it only wraps the launcher (see below).
Restart your terminal and client afterward.
`--client NAME --launcher PATH` wraps that executable instead of the one found on PATH. When
`HOME` or `SESSION_HANDOFF_HOME` is not your account's home directory, `--yes` refuses a launcher
found outside that home: pass it with `--launcher`, or run setup without `--yes`.

## What you get

- **Ref-first handoff records.** `handoff_create` stores an immutable record outside the
workspace and returns a `handoff://<project-uuid>/<handoff-uuid>` reference; a clean
repository needs no project file or dependency to use it.
- **Automatic session switching.** Once set up, the managed launcher can open the fresh session
for you after a handoff; migration between Claude Code and Codex works the same way.
- **Compaction recovery, kept separate.** A fail-open `PreCompact` hook writes a small redacted
checkpoint before compaction and reinjects only a pointer to it — recovery evidence, not a
semantic handoff.
- **Codex thread status, read-only.** `codex_thread_status` uses only the host-bound thread on
  that call; unsupported fields stay unavailable. The MCP App is optional, and the text result
  remains available in Codex CLI. The Codex plugin payload leaves out the MCP App HTML
  (`assets/openai/read-only.html`); `codex_thread_status` works without it.
- **Secrets redacted before storage.** The MCP server redacts common credential forms in every
handoff, on top of the model being told never to copy secrets into one.
- **Doctor without spending a turn.** `session-handoff doctor --human` reports client and
central-store readiness without starting a model session.
- **Telemetry off until you say yes.** No collection happens without an explicit choice; see
[docs/telemetry.md](https://github.com/yuzushi-dev/session-handoff/blob/v0.7.10/docs/telemetry.md) for the full inventory and controls.
  Explicit consent v3 includes a random per-home ID for registration, daily/version
  observations, and successful managed uninstalls; the registry retains first/last
  observation and last version while the service operates. Existing v1/v2 consent
  remains scoped to anonymous aggregates or lifecycle counts until explicitly renewed.
  Local purge stops future updates but cannot erase records already received by the server.

## Architecture in brief

```
host (Claude Code | Codex)
        │  session start / first use
        ▼
   skill + MCP server ──► central handoff store (ref-first, immutable)
        │                          ▲
        │                          └── handoff_read / handoff_list / handoff_search
        ▼
  managed launcher ──► auto-switch to a fresh session, or migrate to the other client
        │
        ▼
PreCompact hook ──► local recovery checkpoint (redacted, pointer-only reinjection)
```

The managed bundle carries `hooks/`, `server/` (MCP server and migration engine), `skills/`,
`bin/`, and `commands/`, copied once into a persistent per-user location by setup.

Release notes: [docs/CHANGELOG-0.7.10.md](https://github.com/yuzushi-dev/session-handoff/blob/v0.7.10/docs/CHANGELOG-0.7.10.md).

---

<details>
<summary><b>Reference: first use and create mode</b></summary>

After restarting the client:

Claude Code:

```text
/session-handoff
```

Codex:

```text
$session-handoff
```

Use `migrate claude` or `migrate codex` to preserve supported portable conversation history while changing clients.
A normal handoff starts a clean session and keeps the implementation state in the handoff file.

Create mode is central and ref-first: `handoff_create(name="next.md", workspace=...)` stores an
immutable record outside the workspace and returns its `handoff://<project-uuid>/<handoff-uuid>`
reference. If the MCP server is unavailable, use the explicit legacy fallback
`handoff_create(path="handoffs/next.md", workspace=...)`; that is the mode that writes a
workspace file.

When `handoff_export` creates a folder in the workspace, or a legacy `handoff_create(path=...)`
writes into the root `handoffs/` folder, session-handoff appends that folder to the workspace
`.gitignore` under a `# session-handoff local state` comment. This happens only if a `.gitignore`
already exists and does not already ignore the folder; none is ever created. Legacy `path`
writes never ignore any other folder, and folder names containing control characters,
`* ? [ ] \ ! #`, edge spaces or `.`/`..` segments are skipped. A failure never blocks the export.

</details>

<details>
<summary><b>Reference: compaction recovery checkpoint</b></summary>

Before Claude Code or Codex compacts a session, the plugin writes a small recovery
checkpoint under `~/.local/state/session-handoff/checkpoints/`. After
`SessionStart(source=compact)` it injects only a pointer to that file. The checkpoint contains
redacted Git state and a local lifecycle event log; it is recovery evidence, not a semantic
summary, and manual `$session-handoff` remains the semantic handoff path. If the optional
checkpoint scorer is explicitly configured, its tool summary may make a model call; the default
checkpoint path is deterministic. Lifecycle events
record only hook names, IDs, paths, timestamps, and byte counts; they never contain prompts or
tool payloads.

The checkpoint hook is fail-open: a write or Git-read failure does not block compaction. Do not
treat its transcript path or Git output as secret-free project content; verify the live
repository and transcript before acting.

After managed setup, check it without starting a model session:

```bash
python3 "$HOME/.local/share/session-handoff/plugin/bin/session-handoff" doctor --pretty
python3 "$HOME/.local/share/session-handoff/plugin/bin/session-handoff" doctor --human
```

The default doctor output is machine-readable JSON. `--human` adds a compact read-only summary
of client readiness plus central data/state/catalog health; an absent store is reported
separately from an unsafe or corrupt one. Doctor does not create or repair the store.
Local readiness and compatibility evidence are separate: an installed client with no matching
live evidence remains unverified. See the [compatibility matrix](https://github.com/yuzushi-dev/session-handoff/blob/v0.7.10/docs/compatibility.md) for
which client versions have been verified, receipt generation, and remaining checks.

**Plugin channel.** The marketplace does not install this repository's main branch. Two generated
payloads, built by `scripts/build_claude_payload.py` and `scripts/build_codex_payload.py` from an
explicit allowlist of tracked files, live on the branches `claude-plugin` and `codex-plugin`,
one commit per version, tagged `claude-v<version>` and `codex-v<version>`. The marketplace pins
those tags. Neither payload ships the MCP App HTML, and the Codex payload has no README. In the Claude payload
the README's relative links point to the tagged GitHub tree.

</details>

<details>
<summary><b>Reference: setup recovery and uninstall</b></summary>

If a Codex update replaces the managed launcher while it is supervised, the supervisor restores
it when Codex exits and keeps the updated executable as its target. Claude version updates are
reconciled to the newest validated executable in its native versions directory. An installer run
outside a supervised session cannot be repaired automatically; rerun setup afterward for the
affected client.

Interrupted switches retain their phase under `$XDG_STATE_HOME/session-handoff/supervisors`
(or `~/.local/state/session-handoff/supervisors`).

If the new session had already started (`target_started`, `source_fallback_started`) and its
launcher is gone, for example because the terminal was closed, the next launch starts normally.
It replays nothing, prints the handoff or session reference and the journal path before and
after the client runs, then marks the journal `abandoned`. The handoff prompt may not have been
submitted in that lost session.

When the outcome is unknown (`claimed`, `target_launching`, `converting`,
`source_fallback_launching`, or a migration stopped at `source_stopped`), the launcher refuses
and reports the journal path. Inspect the recorded phase and session reference, then resume
manually with the saved original client executable. A handoff stopped at `source_stopped` is
recovered automatically.

Run the setup command for the client you want to configure, or both commands for both clients.
The client executable must already be on `PATH`. Without the plugin (the npm path), setup installs
a persistent user-scoped bundle, registers the MCP server and skill, and saves the original
launcher as `*.session-handoff-original` before wrapping it. With the client's plugin enabled,
setup is launcher-only (state `launcher_only`): it wraps the launcher the same way but runs no
`mcp add` and copies no skill, and it removes an earlier MCP entry or skill copy only when
session-handoff itself created it. `doctor` flags a leftover duplicate as `duplicate_mcp` or
`duplicate_skill`.

Without chat hooks, run the returned `telemetry enable` command in a terminal to review the
consent prompt. If a choice is already pending, it prints the Python commands to answer yes or
no.

To remove the managed setup:

```bash
python3 "$HOME/.local/share/session-handoff/plugin/bin/session-handoff" uninstall
```

Use `uninstall --client codex` or `uninstall --client claude` to remove one client. The shared
bundle and registrations for the other managed client remain available.

This restores the saved client launchers and removes the managed bundle and registrations.
Central projects and records under XDG data, bindings under XDG state, checkpoints, and saved
legacy handoffs are preserved. The command prints the exact `Central data`, `Central state`, and
`Checkpoints` paths.

</details>
