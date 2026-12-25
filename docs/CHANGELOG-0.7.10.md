# 0.7.10 — 2026-12-25

- Closing the terminal after a handoff no longer blocks later launches. When the destination session had already started (`target_started`, or `source_fallback_started` after the source session was resumed) and its launcher died without closing the journal, the next launch from the same directory refused with `an interrupted switch has durable state at …`. It now starts normally, prints the handoff or session reference and the journal path before and after the client runs, then marks the journal `abandoned`. The handoff prompt may not have been submitted in the lost session. Switches with an unknown outcome still refuse to launch.
- Migration journals now record the destination client and session id.
