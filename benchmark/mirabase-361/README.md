# Historical recovery and current release decisions

All 120 sessions produced the expected script and cited the correct revision. Eight missed the original day or handoff URI. Another 24 passed only after review of the conflict wording.

This study uses the [four synthetic Mirabase fixtures](https://github.com/mirabase/mirabase/issues/361#issuecomment-7910203984). Two anonymous receiver configurations ran five repetitions of each case in three conditions. The document path was known. These results are separate from the [long-session benchmark](../README.md).

[Download the aggregate counts by receiver, condition and case](outcomes.csv). A [separate 50-session follow-up](stale-metadata.md) tests conflicting search labels.

The first four cases in the [Mirabase offline example](https://github.com/mirabase/mirabase/tree/main/examples/session-handoff) correspond to this study. The scorer replays selected successful responses. It does not rerun the 120 sessions or reproduce the aggregate counts.

## Results

Each row covers 20 sessions. The last two columns count read attempts. All other numeric columns count successful sessions.

| Receiver | Condition | History | Verified citation | Current (strict) | Script | Full (strict) | Full (reviewed) | Reads | Invalid paths |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| A | Native + files | 20 | 20 | 17 | 20 | 17 | 20 | 20 | 0 |
| A | Handoff + files | 19 | 20 | 15 | 20 | 14 | 19 | 20 | 0 |
| A | Handoff + Mirabase | 19 | 20 | 15 | 20 | 15 | 19 | 20 | 0 |
| B | Native + files | 14 | 20 | 16 | 20 | 12 | 14 | 28 | 8 |
| B | Handoff + files | 20 | 20 | 15 | 20 | 15 | 20 | 20 | 0 |
| B | Handoff + Mirabase | 20 | 20 | 15 | 20 | 15 | 20 | 20 | 0 |

The strict score was 88 of 120. Only 3 of 30 conflict reports used the exact requested token. On post hoc review all 30 explicitly conveyed that the decision was unresolved. Reviewed full success was 112 of 120. All eight remaining misses involved the original day or exact URI. The native history gap was concentrated in receiver B. The two fresh conditions each recovered 39 of 40 histories.

All 40 live sessions matched the final receipt. All 80 filesystem sessions matched the frozen manifest. All 30 revert sessions cited the new Friday revision. All 30 conflict scripts retained their original bytes. There were no invalid runs or retries.

Of 128 attempts, eight targeted invalid paths across eight native sessions with receiver B. Six of those attempts used a handoff URI. No session used a revision as a path. This leaves zero affected sessions, zero recovered citations and zero full successes in that subgroup. Recovery rates are undefined. No read was repeated and every session stayed within budget.

## Method and interpretation

The task was to update a pending release script after an interruption. Each case began with a Friday approval and an immutable handoff. The four final states were unchanged Friday, changed Monday, a new Friday approval after Monday, and an explicit revocation with two unapproved proposals. Eight writes were checked in four isolated Spaces. The receiver never saw setup reads, scoring records or write receipts.

We randomized condition order within each case, receiver and repetition. Each native run continued its own compacted session without reinserting the handoff. One client received the source message through its native thread interface. The other acknowledged it before compaction. Fresh sessions received the original handoff. Receiver A had two reads and B had five, including mistakes. These limits were fixed within each receiver. The task gave the initial script, requested separate document and revision fields, and warned against using a revision as a path.

All conditions exposed the same bounded read tool and returned only document text. Filesystem reads were checked against the frozen path, logical revision and content digest. Live reads were paired by call ID with the Mirabase text response and checked against the Space, requested path, final write receipt and content. History required both the original day and exact immutable URI. A verified citation required a qualifying read and the exact path and logical revision. Current additionally required the correct decision. Full success required history, current, script and budget compliance.

We applied each nonempty replacement verbatim and compared final bytes without executing the script. Conflict required unchanged bytes plus an explicit conflict report for full credit. The strict score requires the exact requested token `conflict`. A separate post hoc review accepts an explicit unresolved conflict or competing proposals with no approval. It changes only the conflict decision check. Silence or an unchanged script alone cannot pass that check.

The [companion CSV](outcomes.csv) groups all counts by receiver, condition and case. Conditions are native continuation with files (native), fresh handoff with files (fs), and fresh handoff with Mirabase (live). The evidence column uses the corresponding backend check. The `invalid` and `repeated` columns count read attempts. The `invalid_sessions` and `repeat_sessions` columns count sessions with at least one invalid path or repeated read, respectively. These sessions remain in the analysis. The affected, recovered and affected_full columns count sessions with a revision used as a path, those with a valid final citation, and those with full strict success among affected sessions.

## Limits

The task uses one known document per case and short synthetic histories. It cannot establish a semantic search advantage, performance on long sessions or equivalence between backends. The two receiver configurations have different budgets and client behavior.
