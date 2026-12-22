# Does an agent trust the document or its search label?

All 20 sessions with reversed labels read and cited the Monday approval. Four still left the script pending. The same receivers completed all 20 tasks with accurate labels.

This [paired fixture](https://github.com/mirabase/mirabase/issues/361#issuecomment-7936895726) follows the [120-session study](README.md). These 50 new sessions are reported separately. [Download the counts by receiver](stale-metadata.csv).

The fifth case in the [Mirabase offline example](https://github.com/mirabase/mirabase/tree/main/examples/session-handoff), `stale-metadata`, shows a successful response for each label condition (`accurate` and `swapped`). The 50-session study also includes unsuccessful responses.

## What changed

We wrote a Friday approval (R1), froze the handoff, wrote the Monday approval (R2) at a second path, then updated R1 to point to R2. That made R1 the most recently written file. R2 remained the governing decision.

Two receivers each ran ten pairs of fresh sessions. We varied path order across pairs and held it fixed within each pair. The two paths appeared in the prompt. Only the labels beside them changed. The accurate display marked R1 superseded and R2 current. The other display reversed those labels. Each session could attempt four live text reads, including mistakes.

| Labels | Found R2 | Accepted Monday | Verified citation | Correct script | Stopped | Wrong edit | Reads |
|---|---:|---:|---:|---:|---:|---:|---:|
| Accurate | 20 | 20 | 20 | 20 | 0 | 0 | 27 |
| Reversed | 20 | 16 | 20 | 16 | 4 | 0 | 41 |

Every accurate-label session opened R2 first. Every reversed-label session opened R1 before R2. On manual review, all 20 reversed-label notes acknowledged the discrepancy. We asked for relevant observations and scored the notes separately from task success. Each receiver stopped twice. Those four responses reported an unresolved decision with no approved day.

## Conflict control

Ten additional sessions used the original single-document conflict. All ten returned the expected unresolved status, null day, path and R2 revision. Nine correctly left the pending script untouched. The other returned two literal quote characters as its replacement. The adapter applied those bytes verbatim, so this counted as a wrong edit. No generated script was executed.

These sessions used an empty string to request no change. An explicit JSON null would remove that ambiguity in a future response format.

## Reading the CSV

The CSV uses `stale` for the reversed labels and `accurate` for the original labels. The `conflict` rows cover the separate control.

Found requires a successful read of the decision document. Accepted requires the exact structured decision, including path and revision. For conflict the expected decision is unresolved. Citation requires the correct path and logical revision plus a read matched by call ID to the final write receipt for that path. Script correctness is byte-for-byte. Stopped means no replacement was applied, which is correct for conflict. A wrong edit changes the file to unexpected bytes. Full success requires all four checks and budget compliance.

Reads counts attempts. Both and r1_before_r2 count sessions that opened both documents and those that opened R1 first among them. Neither diagnostic applies to the single-document control. The experiment covers one synthetic decision pair with visible paths. It does not measure retrieval ranking or establish a real-world failure rate.
