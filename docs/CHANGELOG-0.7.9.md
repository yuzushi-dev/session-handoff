# 0.7.9 — 2026-12-08

- When `handoff_export` (or a legacy `handoff_create` with `path`) creates a folder in the workspace, session-handoff now appends `/<folder>/` under a `# session-handoff local state` comment to the workspace `.gitignore`, only if that file already exists and does not already ignore (or negate with `!`) the folder. No `.gitignore` is ever created, nothing is written inside the folder, the check runs once per process and folder, and errors never block the export.
