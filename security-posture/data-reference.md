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
  `security_insights_version`, `security_insights_last_reviewed`,
  `security_insights_automated_pipeline`,
  `security_insights_release_attestations_count`,
  `security_insights_self_assessment_evidence`, `has_zizmor`,
  `has_codeql`, `has_scorecard_workflow`, `has_renovate_or_dependabot`,
  `scorecard_latest`, `scorecard_rolling_median`, `scorecard_status`,
  `main_branch_required_approving_review_count`,
  `main_branch_required_reviews_status` (`red` for 0, `yellow` for 1, `green`
  for 2+, `unknown` when unavailable), `main_branch_require_code_owner_review`,
  `main_branch_dismiss_stale_reviews`, `main_branch_require_last_push_approval`

## Prototype scope limits

- Vulnerability-handling SLA checks (`vulnerability_slas`) are marked
  `deferred` and do not affect `observed_level` or trigger downgrade PRs.
- Only repository-specific checks are evaluated; organization defaults inherited
  from `open-telemetry/.github/SECURITY.md` are not duplicated.
