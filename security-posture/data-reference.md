# Security posture data reference

## Data branch layout (`otelbot/security-posture-data`)

- `snapshots/date=YYYY-MM-DD.json` - daily evaluated snapshots for every active
  public repository discovered in `open-telemetry` (30-day rolling retention;
  older files are pruned on each collector run).
- `history/streaks.json` - per-repository consecutive failure counts and
  30-day rolling OpenSSF Scorecard history.
- `report-data/latest.json` - latest evaluated dataset rendered by
  `security-posture/dashboard/`.
- `report-data/summary.json` - org-wide aggregate counts by status, level, and
  informational indicators.
- `report-data/summary.md` - Markdown summary table.

## Per-repository evaluated record

Each entry in `repositories` inside `latest.json` and daily snapshots includes:

- `repository`, `full_name`, `html_url`, `default_branch`
- `otel_security_present` (boolean)
- `declared_level`: `undeclared | baseline | standard | elevated`
- `observed_level`: highest level currently satisfied including `declared_level`
- `eligible_level`: highest level whose technical/attested checks pass (ignoring
  `declared_level`, so `undeclared` repos can see readiness)
- `dashboard_status`: `undeclared` (red) | `passing` (green) | `failing` (drift)
- `consecutive_failing_days`, `first_failing_date`
- `failing_check_ids`: list of check IDs failing for `declared_level`
- `checks`: array of `{id, level, title, status, detail, remediation}` where
  `status` is `pass | fail | unavailable | deferred`
- `informational`: `has_threat_model`, `has_security_insights`,
  `security_insights_version`, `security_insights_last_reviewed`, `has_zizmor`,
  `has_codeql`, `has_scorecard_workflow`, `has_renovate_or_dependabot`,
  `scorecard_latest`, `scorecard_rolling_median`, `scorecard_status`

## Prototype scope limits

- Vulnerability-handling SLA checks (`vulnerability_slas`) are marked
  `deferred` and do not affect `observed_level` or trigger downgrade PRs.
- Only repository-specific checks are evaluated; organization defaults inherited
  from `open-telemetry/.github/SECURITY.md` are not duplicated.
