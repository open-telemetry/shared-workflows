# Security posture data branch

This branch stores collected public security posture snapshots and report data
for active public repositories in `open-telemetry`.

It is updated automatically by `.github/workflows/security-posture-collector.yml`
on the `main` branch of `open-telemetry/shared-workflows`. Do not edit this
branch by hand.

## Layout

- `snapshots/date=YYYY-MM-DD.json` - daily evaluated snapshots across all
  discovered public repositories (bounded to a rolling 30-day retention window;
  older snapshots are pruned automatically on each run).
- `history/streaks.json` - rolling consecutive failure streaks and Scorecard
  windows used to apply grace periods before proposing level downgrades.
- `report-data/latest.json` - latest evaluated dataset consumed by the static
  dashboard.
- `report-data/summary.json` - compact org-wide summary counts.
- `report-data/summary.md` - Markdown summary table suitable for workflow job
  summaries.

See `security-posture/data-reference.md` on `main` for the record schema.
