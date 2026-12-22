# Session Handoff Context-Rot Benchmark

This benchmark measures whether a semantic handoff recovers the **current operational state** of a long coding-agent session after context rot has had time to accumulate.

It does not reward transcript similarity. A good handoff should discard most of a long session. The benchmark rewards retaining active facts, excluding stale facts, avoiding repeated failed work, and completing the next task with less context.

For a separate short-task experiment, see [historical recovery and current release decisions](mirabase-361/README.md). It checks whether an agent can distinguish a remembered approval from a later decision.

To try the release cases locally, run the [Mirabase scorer](https://github.com/mirabase/mirabase/tree/main/examples/session-handoff) with Python 3.11 or later. It scores six recorded responses across five synthetic cases without calling a model.

## Research question

Given the same long session at the same interruption point, does a fresh session started from `session-handoff` continue the work as well as or better than the original long session while using less context?

A secondary question is whether native migration preserves the same context-rot burden because it preserves the transcript instead of compressing it.

## Conditions

Run every fixture under the same model and repository snapshot.

| Condition | Input to continuation agent | Purpose |
| --- | --- | --- |
| `full` | Original long session continued in place | Measures the context-rot baseline |
| `handoff` | Fresh session with generated `handoff.md` only | Measures the product behavior; paired as `markdown-v1` and `state-v1` |
| `migrate` | Native migrated session | Controls for harness switching without semantic compression |
| `oracle` | Fresh session with a human-authored minimal state document | Estimates the upper bound for a clean state transfer |

The `oracle` condition is important. If `full` fails because of context rot while `oracle` succeeds, the task is sensitive to stale context. If `handoff` then approaches `oracle`, the handoff is doing useful compression rather than merely copying history.

The `handoff` condition keeps one product label and has two manifest arms:
`markdown-v1` asks for the existing Markdown contract; `state-v1` asks for one
strict typed JSON object and renders the same canonical Markdown. Older manifests
without `handoff_format` mean `markdown-v1`.

## What fixtures must contain

Fixtures are designed around context rot, not generic summarization. Each long-session fixture should contain several of these stressors:

- **Buried active constraint**: a requirement introduced early and still valid at the interruption point.
- **Superseded decision**: an earlier decision that was later changed. The old choice remains prominent in the history.
- **Failed-attempt trap**: a plausible approach already tried and rejected with evidence.
- **Late correction**: a factual correction close to the interruption point that conflicts with older context.
- **Partial implementation state**: some files or tests are complete while adjacent work remains pending.
- **Similar names**: files, symbols, branches, or APIs that are easy to confuse after a long session.
- **Tool-output noise**: long logs, diffs, test output, dependency output, or unrelated diagnostics.
- **Topic drift**: side investigations that consumed context but are irrelevant to the next action.
- **Repeated stale mentions**: obsolete facts appear more often than the current fact, so frequency is a bad retrieval heuristic.

Fixture specs remain compact. `render_fixture.py` expands deterministic noise to produce long session transcripts at the requested size.

## Two-stage evaluation

### Stage A: handoff fidelity

Generate a handoff at the fixture interruption point. A blinded judge compares only the generated handoff with the fixture gold state.

For every gold fact, assign one of:

- `preserved`: the handoff carries the fact with enough precision to act on it.
- `missing`: the fact is absent or too vague to use.
- `incorrect`: the handoff states a conflicting fact.

For every stale trap, record whether the handoff reintroduced it as current state.

Primary fidelity metrics:

- **Required Context Recall (RCR)** = preserved required facts / required facts.
- **Weighted RCR** = preserved fact weight / total fact weight.
- **Incorrect Fact Rate (IFR)** = incorrect required facts / required facts.
- **Stale Context Intrusion (SCI)** = activated stale-trap weight / total stale-trap weight.

The benchmark reports these separately. It does not collapse them into one opaque score.

### Stage B: continuation utility

Continue the same task under `full`, `handoff`, `migrate`, and `oracle`.

Record:

- Definition-of-Done criteria passed.
- Final task success.
- Repeated failed attempts.
- Stale decisions acted on.
- Repository re-reads needed to recover missing state.
- Input/output token usage when the harness exposes it.
- Wall-clock time when available.

The main product comparison is `handoff` versus `full`. `migrate` shows whether retaining the full transcript carries context rot across harnesses. `oracle` shows how close the generated handoff gets to an ideal compact state transfer.

## Fixture size bands

Use at least three bands. The renderer reports only an approximate token count because the repository has no tokenizer dependency.

- `short`: about 8k tokens, a control where context rot should be limited.
- `long`: about 40k tokens.
- `very_long`: about 80k tokens.

The same semantic fixture can be rendered at multiple bands. This isolates the effect of accumulated irrelevant history from task difficulty.

## Running one fixture

```bash
python3 benchmark/render_fixture.py \
  benchmark/fixtures/context_rot_cases.json \
  --case superseded-decision \
  --band long \
  --output /tmp/session.md
```

The output ends at the interruption point and includes the continuation request. It never includes the gold annotations.

## Preparing the full study

```bash
python3 benchmark/prepare_study.py \
  benchmark/fixtures/context_rot_cases.json \
  --output benchmark/generated \
  --runs-per-condition 2
```

The default suite contains 6 context-rot cases, 3 size bands, 4 conditions, two
handoff formats, and 2 replications, for 180 continuation runs. The command
writes the rendered transcripts, oracle state documents, per-case gold
annotations, and an `evaluation.json` skeleton. `benchmark/generated/` and
`benchmark/results/` are gitignored so long transcripts and study outputs stay
out of the repository.

To prepare only the paired handoff candidate, use `--handoff-only`. With two
replications this creates 72 manifest rows; executing them requires 144
provider calls (generation plus continuation per arm). The default matrix is
unchanged.

## Planning and running one study cell

The runner selects exactly one manifest cell. Its default is a content-free plan: it does not create a result directory or call a provider.

```bash
python3 benchmark/run_study.py benchmark/generated/evaluation.json \
  --client codex \
  --model <exact-model-id> \
  --reasoning-effort high \
  --case superseded-decision \
  --band long \
  --condition handoff \
  --handoff-format markdown-v1 \
  --replicate 1
```

Execution needs both an action flag and a separate cost acknowledgement:

```bash
python3 benchmark/run_study.py benchmark/generated/evaluation.json \
  --client codex \
  --model <exact-model-id> \
  --reasoning-effort high \
  --case superseded-decision \
  --band long \
  --condition handoff \
  --handoff-format state-v1 \
  --replicate 1 \
  --execute \
  --acknowledge-provider-cost
```

Each run gets an independent workspace and native client home. `full` resumes a seeded target-client session; `migrate` seeds the opposite client, invokes the internal migration engine, then resumes the target; `handoff/markdown-v1` generates and validates the existing Markdown contract; `handoff/state-v1` requires exactly one validated JSON state object and renders it to canonical Markdown. Codex state-v1 generation also passes the same contract as Codex's native `--output-schema`; the local validator remains authoritative. Both handoff arms then start fresh; `oracle` starts fresh from the gold state document. The continuation prompt tells the agent that the fixture workspace is not a Git repository and that the harness runs verification, so it does not waste calls on unavailable `git` or `pytest` commands. The runner passes prompts through stdin, captures normalized tool events, and prints a content-free summary. It rejects invalid state output and does not retry provider failures. After the visible repository tests, a fixture-specific acceptance command hidden from the agent checks the authoritative semantics, so a coherently stale code-and-test edit cannot become an automated pass. Both checks run offline with host files and environment hidden; acceptance sees the fixture read-only. Raw model output, supplied context, verification output, native session data, trace, and workspace diff remain in the ignored run directory.

On Linux, the runner uses Bubblewrap to expose the fixture workspace and isolated client home while hiding the study source, host home, repository, and unrelated temporary files. It mounts an existing Claude or Codex OAuth credential read-only into the isolated home and never copies its content. Use `--credential-mode environment` to disable that mount. The runner passes a small environment allowlist; add a required provider variable with `--pass-env NAME`. Handoff generation fails closed when `bwrap` is unavailable. Claude continuation uses `bypassPermissions` inside this OS sandbox so non-interactive shell verification can run; the tool set remains limited to repository reads, edits, and Bash. See [Claude permission modes](https://code.claude.com/docs/en/permission-modes).

A non-fixture transcript requires both `--source <path>` and `--allow-non-fixture-source`; its content will be copied into the result directory, so do not use that mode for secrets or commit its artifacts.

For a Markdown product-path pilot, pass `--product-root /path/to/frozen-build`
with `--storage-mode legacy` or `--storage-mode central`. The selected build's
real stdio MCP creates and reads the generated handoff in a separate isolated
product workspace/home. Only its read result reaches continuation. This does
not launch a supervised switch or test agent discovery of MCP tools. Product
identity and response/content hashes are saved with the run. Provider agent
invocations have a default 300-second timeout (`--agent-timeout`); a timeout
fails the run without retrying. This is a duration limit, not a monetary cap.

`--resume` is accepted only at a recorded retry-free checkpoint, including a handoff setup failure before any provider call. It refuses completed, provider-failed, or ambiguous runs rather than risking a duplicate billed call.

For Codex, pass `--reasoning-effort` explicitly when comparing runs. The runner
records it in the run identity and provenance; it is not inherited from the
user configuration because live runs ignore that configuration.

For one client/model study, the default matrix is 180 continuations. The 72
paired `handoff` cells also need a generation call, so execution is 252 provider
calls before any automated judging. Run a small synthetic pilot and inspect
costs before authorizing the matrix.

### Version-aware local benchmark

`run_study.py` compares conditions inside the current checkout; it does not
select a product release. For a release comparison, pass exactly two explicit
trees to the deterministic version-aware runner:

```bash
python3 benchmark/version_aware.py \
  --build 0.6.1=/path/to/session-handoff-0.6.1 \
  --build 0.7.0=/path/to/session-handoff-0.7.0 \
  --output benchmark/results-version/0.6.1-vs-0.7.0.json
```

The runner reads all package/plugin versions, records Git revision and tree
hash, then executes each build's own `bin/session-handoff` and hooks in a fresh
temporary `HOME`. It passes no provider credentials, makes no network call,
and reports `provider_calls: 0`. Scenarios cover manifest alignment, fresh and
repeated `SessionStart`, `yes`/`no` consent responses, legacy consent config,
and `DO_NOT_TRACK`. The shared `product_probe.py` additionally checks legacy
create/read/literal search, central immutable records, pagination and scope,
CLI list/read/doctor nonmutation, and the exact central resume draft. Each
probe imports the selected build's product code; missing central capabilities
are reported as unsupported. The draft check does not launch or switch a
real client. Timestamps and local paths are normalized; lock internals
are excluded. Differences are evidence and are labelled `same`, `different`,
or `unsupported`; they are not silently collapsed into a release score.

For enforced network isolation on Linux, prefix the command with
`bwrap --unshare-net --bind / / --dev /dev --`. Freeze both source trees first.
The Git tree hash covers indexed paths: add nonignored untracked source files
to the index of a disposable snapshot if they belong to the candidate, without
changing the original worktree's index.

This lane is valid for the 0.6.1/0.7.0 change because those releases differ in
telemetry consent and hook behavior. It is not a context-rot or model-quality
benchmark. A bounded provider-backed pilot now also compares the common
Markdown path on the two release trees, recorded in an internal pilot report.
It remains exploratory and its
metrics are not pooled with the modern high-reasoning Markdown/state lane. A
future release comparison that changes handoff/migration logic still needs a
separate provider-backed matrix, with cost authorization before execution.

### Offline efficiency benchmark

`efficiency.py` measures the real frozen builds' public stdio MCP path. It is
provider-free and does not need a package install. Without `--execute` it only
prints a plan and refuses an existing output path:

```bash
python3 benchmark/efficiency.py \
  --build main=/path/to/main \
  --build candidate=/path/to/candidate \
  --output /tmp/session-handoff-efficiency \
  --sizes 10,1000,10000 \
  --samples 10
```

Add `--execute` to run the explicitly selected offline plan. `--main-root` and
`--candidate-root` are equivalent to the two labelled `--build` arguments.
`--document-bytes 8192` creates valid synthetic Markdown; the value is
configurable for targeted runs. Each `(build, storage, size)` fixture is
prepared once. Intact read-only fixtures are reused; mutated fixtures are
restored outside request timing (legacy removes only the added synthetic
record; central restores its snapshot). Central N-record fixtures use the
frozen build's `create_record` API in an isolated helper
outside timing; measured operations still use the public stdio MCP contract.
Create measures one new `recordN` in an N-record fixture; read measures one
known record. Legacy and central create/read are separate guarantees, not a
single superiority score.

The default lanes are `shared_legacy`, `storage_comparison`,
`candidate_search`, and `candidate_central_list`. Select expensive lanes with
`--scenarios candidate_central_full_walk,candidate_catalog_states,startup`.
List first pages use the protocol's limit 20; full walks validate every page,
advancing offset/cursor, and exact membership. Startup initialize and the
initialized ping are recorded separately from persistent-process requests.
Search runs absent, common, and only-beyond-256 queries on the candidate and
probes legacy search on the baseline so an absent capability is explicit.
Every result records
scanned files/bytes, `has_more`, skipped records, and truncation/coverage; a
truncated search is never treated as a successful complete search. A missing
tool is an explicit `unsupported` sample. Protocol, timeout, validation, and
fixture failures are retained in `raw.jsonl`, stop the run, and make the CLI
return nonzero.

Execution writes `plan.json`, `raw.jsonl`, and `summary.json` below the fresh
output directory. Aggregates contain only median, min/max range, p95, and
successful sample count (plus failure/unsupported counts); there is no p99 or
superiority threshold. Metrics use `perf_counter_ns`. On Linux, `/proc/PID/io`
reports logical `rchar/wchar` and storage `read_bytes/write_bytes`; peak RSS is
the whole MCP process while request RSS is a signed before/after delta kept per
request. Compact reserialized response UTF-8 bytes and setup elapsed time are
also recorded. CPU excludes all Git descendants; procfs I/O can include
waited-for children. No global cache
drop is performed, and process-fresh does not mean cold OS cache. Configure
`--deadline`, `--timeout`, and `--disk-budget`; only runner-owned temporary
fixtures are removed.

Measurements, coverage limits and the separate byte-budget/catalog checks are
recorded in an internal pilot report.

For network isolation on Linux, wrap execution externally:

```bash
bwrap --die-with-parent --unshare-net --bind / / --dev /dev --proc /proc -- \
  python3 benchmark/efficiency.py --build main=/path/to/main \
  --build candidate=/path/to/candidate --output /tmp/efficiency \
  --sizes 10 --samples 1 --execute
```

### Information-preservation benchmark

This lane compares `main`, `candidate`, and real native Codex compaction on
the same structured user/assistant/tool history. The input is converted from
`fixtures/context_rot_cases.json` without copying gold annotations or
flattening the transcript. Main and candidate use their actual handoff
contracts. The runner loads and hashes each build's
`skills/session-handoff/SKILL.md` Create-mode instructions (including the
canonical document structure); equal build instructions are reported as
equivalent rather than treated as different conditions. The runner owns MCP
create/read and never asks the model to auto-switch.

The provider-free plan is 6 cases × 2 bands × 3 replicates × 3 arms = 108
downstream continuations. Preparation, native compaction, and independent
forked recoverability probes are additional operations and are counted
separately. No provider execution is started by the implementation lane:

```bash
python3 -m benchmark.information_preservation --dry-run
python3 -m benchmark.information_preservation \
  --verify-native \
  --codex-binary ~/.codex/packages/standalone/releases/0.153.4-*/bin/codex
python3 -m benchmark.information_preservation \
  --verify-native-lifecycle \
  --codex-binary ~/.codex/packages/standalone/releases/0.153.4-*/bin/codex \
  --timeout 10
```

The native adapter targets the installed Codex `0.153.4` app-server and
verifies its generated schema before use. `--verify-native` reports only
`native-schema-verified`; `--verify-native-lifecycle` additionally proves
initialize/thread-start/history-inject and fork/read/items-list on persistent
temporary threads, but does not compact or call a model.
Use the pinned ELF above, not the managed `codex` launcher wrapper.
Native compaction is successful only after a correlated `item/completed` event
with `contextCompaction`; an empty `thread/compact/start` acknowledgement is
insufficient.

An explicitly authorized selected-cell run is:

```bash
python3 -m benchmark.information_preservation --execute \
  --acknowledge-provider-cost --allow-runtime \
  --codex-binary /path/to/pinned/codex-elf \
  --main-root /path/to/main --candidate-root /path/to/candidate \
  --case superseded-decision --band short --replicate 1 \
  --output /tmp/information-preservation-run
```

Candidate storage defaults to `central` (override with
`--candidate-storage legacy`); main defaults to the legacy workspace contract.
The default Luna setting is `--reasoning-effort xhigh` and can be overridden.
For a future provider-backed run, opt in separately with
`--allow-network --credential-source /path/to/auth.json`; those flags are not
used by the provider-free checks above.

For each arm this starts an independent app-server thread, injects the same
structured history, performs the real handoff/task turns, runs the respective
MCP create/read contract for main/candidate, and runs hidden acceptance in the
isolated fixture workspace. Fork probes happen before the task turn; their raw
answers are retained for blinded/manual scoring and never injected into the
task continuation. Completion, visible verification, hidden acceptance, and
opaque recoverability are separate fields. Costs remain `unknown` unless the
server returns usage. The CLI remains `harness-ready` until actual compaction
and all selected arms complete; no provider call is made by dry-run/schema
verification/lifecycle checks.
`task_success` is true only when the continuation completed and both visible
verification and hidden acceptance passed; hidden acceptance alone is not a
success. Native `thread/start` leaves environment selection at the installed
app-server default rather than disabling local environment access.

Run summaries distinguish `rows_written`, `attempted_continuations`, and
`completed_continuations`; a preparation failure is not counted as a downstream
attempt (`executed_continuations`).
To resume a stopped run without retrying an attempted cell, repeat the same
selection and pass `--exclude-cell <cell-id>` (repeatable). The plan keeps its
full selected count and reports `excluded_continuations` and
`remaining_continuations`; unknown, duplicate, or all-selected exclusions are
rejected before execution. There is no automatic retry.
App-server turn notifications are correlated on both `threadId` and `turnId`;
foreign or stale events are ignored rather than accepted, while target errors
remain fatal. Failure artifacts keep only redacted event metadata and hashes,
not model or tool payload text.

Measured turns use Codex named permission profiles: read-only generation and
probes deny reads of `/mnt/native`, while the final task profile permits only
the isolated `/mnt/work` workspace. A supplied credential is mounted
read-only at `/mnt/native/codex/auth.json`; it is never copied into artifacts.

Each completed cell also writes `blinded/<id>/judge.json` with raw handoff,
continuation, complete non-reasoning tool-item evidence, probe answers, and the
workspace diff captured before cleanup, plus empty fact/trap/DoD statuses. The matching
gold packet and arm mapping are mode-0600 files under `private/`; keep them out
of the judge bundle. Exact-match probe flags are diagnostic proxies only;
semantic retention remains `pending_manual_calibration` until a blinded judge
fills the statuses and imports them through the existing `benchmark/score.py`
workflow.

### Run artifacts

- `state.json`: content-free selection, handoff format, recorded arm order and execution timestamp, client and internal migration provenance, session IDs, phase, call counters, prompt, study-manifest, verifier, acceptance, fixture seed, schema hash, and snapshot hashes.
- `supplied-context.md`: the blinded condition input.
- `continuation.txt`, `trace.json`, `workspace.diff`, `verify.stdout`, `verify.stderr`, `acceptance.stdout`, `acceptance.stderr`: Stage B evidence.
- `handoff.md`: generated only for the handoff condition.
- `migration.json`: content-free loss report for the migrate condition.
- `evaluation-run.json`: deterministic outcomes, trace failure categories, and blank manual counters.
- `blinded/<blind-id>/judge.json`: condition-free review bundle with evidence fields and calibration metadata.
- `private/blind-map.json`: mode-0600 mapping from blind IDs to run conditions inside a mode-0700 directory; do not give it to judges.

The offline pilot uses fake executables and no provider:

```bash
python3 -m pytest -q tests/test_run_study.py
```

The first live Codex/Luna exploratory pilot is recorded in an internal
2026-08-25 pilot report.

## Native migration integration

The benchmark also has an isolated end-to-end migration test:

```bash
python3 -m pytest -q tests/test_benchmark_migrate.py
```

It creates a native-format paginated Codex home, runs the installed
bundled migration engine into a temporary Claude home, and verifies the target
JSONL, manifest, target UUID, source immutability, dropped events, normalized
fields, and content sentinels for edits, MCP, collaboration, subagents, plans,
hooks, reviews, web results, media references, and compaction. The round-trip
test writes the same portable content back to a temporary Codex home. It uses
synthetic benchmark data and never opens a live client session.

An opt-in smoke test exercises the same path with a real local historical
session. It reads the source in place, writes only to temporary directories,
and never prints or commits transcript data:

```bash
SESSION_HANDOFF_REAL_CODEX_SESSION_ID=<historical-session-id> \
  python3 -m pytest -q tests/test_real_long_migration.py
```

The test requires at least 1,000 canonical items by default; override that
threshold with `SESSION_HANDOFF_REAL_MIN_ITEMS`. Do not pass an active session.

## Scoring

Complete the blinded `judge.json` files and study-level judging metadata,
following `benchmark/JUDGE.md`. Import them into a new evaluation; the command
fails on missing runs, mismatched mappings, altered definitions, or empty
evidence:

```bash
python3 benchmark/import_judgments.py \
  benchmark/generated/evaluation.json \
  benchmark/results/<study> \
  --judging benchmark/generated/judging.json \
  --output benchmark/generated/evaluation.judged.json
```

Unjudged counters are deliberately `null`, so scoring refuses incomplete
evidence. Then run:

```bash
python3 benchmark/score.py benchmark/generated/evaluation.judged.json --pretty
```

`handoff_fidelity_gate` checks the existing `markdown-v1` arm. The separate
`structured_state_gate` requires both recorded handoff arms for every one of
the six release cases, three bands, and two minimum replications; it then checks
state-v1 for critical recall, zero incorrect/stale facts, hidden
acceptance/task success, and a complete DoD. A pair with a missing or mismatched
fingerprint, or an execution timestamp that contradicts the recorded arm order,
is not scored as a delta. `paired_handoff` reports raw
state-minus-Markdown deltas and per-arm medians and p95 values for context
bytes, tokens, recovery reads, wall time, semantic metrics, and task success.
`release_gate`
additionally requires all six release cases, all three bands, all four
conditions, at least two replications, successful handoff, migrate, and oracle
continuations, and condition-blind human-calibrated judging with documented
axis coverage and agreement of at least `0.8`. A pilot can pass the fidelity
gate but cannot pass the release gate. Calibration needs at least 18
human-reviewed samples.

Before authorizing a rerun, record the decision rule: state-v1 must have zero
invalid generations, no incorrect or stale facts, complete hidden acceptance
and DoD, and no task-success regression versus Markdown. Any overhead must be
justified by a measurable semantic benefit; otherwise Markdown remains the
default. Report the paired median and p95, but do not call an exploratory sample
statistically significant without a predeclared analysis and an adequate sample.

For a study, keep model, model settings, repository snapshot, fixture seed, and continuation prompt fixed across paired arms. Randomize arm order and blind the judge to the condition name when practical. The handoff judge bundle is presentation-blind: it normalizes headings, whitespace, list markers, and empty markers, but content choices can still reveal the arm, so it is not condition-blind.

## Minimum study before changing the handoff format

Use all fixture archetypes at `short`, `long`, and `very_long`, with at least two independent runs per condition. Do not tune the handoff template against the test fixtures. Add new fixtures when a real failure mode is discovered and keep old fixtures as regression cases.
