# Publishing session-handoff

Publishing runs only from the manually dispatched .github/workflows/publish.yml
workflow. The workflow checks out a v-prefixed tag, requires its commit to be
on main, requires a matching package.json version and an existing, non-draft
GitHub release, then runs npm pack --dry-run before publishing.

The workflow defaults to a dry run and the latest dist-tag. Set dry-run to
false only for an intentional release, and choose the npm dist-tag explicitly
for prereleases such as jev. It uses the canary-verified Node.js `24.22.1` release and npm
11.15 or newer. npm Trusted Publishing supplies the short-lived OIDC credential; the workflow
contains no npm token.

Configure the npm trusted publisher for package session-handoff, repository
yuzushi-dev/session-handoff, workflow filename publish.yml, and no environment.

The package metadata must contain this exact repository URL:
https://github.com/yuzushi-dev/session-handoff.git. Older release tags may
predate that metadata; their dry runs warn and remain validation-only. Future
published tags must include it.

To configure the npm side (once, with npm account proof of presence), run:

    npm trust github session-handoff --file publish.yml --repo yuzushi-dev/session-handoff --allow-publish --yes

To exercise validation from the main branch:

    gh workflow run publish.yml --ref main -f tag=v0.7.7 -f dry-run=true -f dist-tag=latest

The dry run validates and packs the release but does not exercise the OIDC
publish exchange. The first real publish requires the npm trusted-publisher
configuration and its account verification.

## Claude plugin payload

The Claude Code marketplace installs the whole referenced ref. The repository
carries benchmarks, tests, promo media, and npm scripts and devDependencies, so
the marketplace entry points at a generated payload instead of `main`.

`scripts/build_claude_payload.py` builds that payload from an explicit
allowlist of files tracked in git at `HEAD` (37 files, roughly 0.6 MB:
`.claude-plugin/`, `.mcp.json`, `hooks/`, `server/*.py`, `bin/session-handoff`,
the skill, the command, `types/`, `README.md`, `LICENSE`, and a reduced
`package.json` with only name, version, description, license, bin, and the
payload file list — no dependencies or scripts). Untracked and gitignored files
under `server/` are never included. The script fails when an allowlisted file
is missing or when a Python import in the payload points to a module that is
not in it. The source tree must have no uncommitted changes in allowlisted
files when it records a commit.

1. Release `main` as usual (version bump, changelog, tests).
2. Build and record the payload locally; nothing is pushed:

       python3 scripts/build_claude_payload.py --commit-branch claude-plugin

   This creates or advances the local orphan branch `claude-plugin` with one
   commit per version (the message cites the source sha) and the local tag
   `claude-v<version>`. Use `--out DIR` to also keep a copy of the tree, for
   example to run `claude plugin validate DIR`. Re-running with an unchanged
   payload adds no commit; an existing tag on a different commit is an error.
3. Publish, as an explicit release step by the maintainer:

       git push origin claude-plugin claude-v<version>

4. Point the marketplace entry at the tag and pin the commit `sha` together
   with `ref`, so each marketplace version is immutable and reproducible:

       "source": { "source": "github", "repo": "yuzushi-dev/session-handoff", "ref": "claude-v<version>", "sha": "<commit-sha>" }

Note: `session-handoff doctor` run from the Claude payload reports a different
`content_sha256` content hash than the full npm build. This is expected:
`content_hash()` hashes the files listed in `package.json`'s `files` field, and
the reduced Claude payload ships only the 37 Claude runtime files rather than
the full npm package.

Codex and npm keep installing from `main` and the npm package; only the Claude
marketplace uses the `claude-v<version>` ref.
