# Security posture

Tracks public security posture and commitment-level compliance across active
public repositories in `open-telemetry`, aligned with
[SIG Security Commitment Levels](https://github.com/open-telemetry/sig-security/blob/main/docs/security-commitments-level.md)
([proposal #3925](https://github.com/open-telemetry/community/issues/3925)).

## Coverage (opt-in pilot)

This workflow runs for repositories opted in via
[`.github/scripts/security-posture/repositories.json`](../.github/scripts/security-posture/repositories.json)
(starting with `opentelemetry-java-instrumentation`). Target repositories do not
need to add a workflow file; to opt a repository in, add its name to
`repositories.json`. You can also run a one-off scan for any public repository
via the `repositories` input on `workflow_dispatch`.

## Where to find results

- Daily evaluated snapshots and report files are committed to the
  [`otelbot/security-posture-data`](https://github.com/open-telemetry/shared-workflows/tree/otelbot/security-posture-data)
  branch (`report-data/latest.json`, `report-data/summary.json`, and
  `report-data/summary.md`).
- Each workflow run also writes the summary table to the GitHub Actions job
  summary and uploads the static dashboard bundle as a workflow artifact.

## Declaring your repository's commitment level

Every repository starts at `undeclared` (flagged red on the dashboard) until
maintainers explicitly opt into `baseline`, `standard`, or `elevated` by adding
`.github/otel-security.yaml`.

Minimal file (`undeclared`, suitable for meta/non-software repos or initial
enrollment):

```yaml
schema_version: 1
commitment_level: undeclared
```

Opting into `baseline` or `standard`:

```yaml
schema_version: 1
commitment_level: standard

scope:
  description: "Covers the stable API, SDK, and OTLP exporters published from this repository."
  excluded_artifacts:
    - "Experimental/0.x packages"

threat_model: "THREAT_MODEL.md"

attestations:
  attested_releases:
    status: "enabled" # enabled | not_applicable | disabled
    url: "RELEASING.md"
    notes: "Releases publish SLSA provenance and SBOM attestations verified via gh attestation verify."
  two_person_release_approval:
    enabled: false
    evidence: ""
```

`.github/otel-security.yaml` complements `.github/security-insights.yml`
(OpenSSF Security Insights v2.2.0) and avoids duplicating `SECURITY.md`, which
repositories inherit from `open-telemetry/.github/SECURITY.md`. See
[`schema/otel-security.schema.json`](./schema/otel-security.schema.json) for the
full schema.

## What this workflow does in target repositories

By default, the workflow is **read-only** and opens no pull requests.

When PR publication is explicitly enabled (`publish_prs: true`), the workflow
uses `opentelemetrybot`'s fork to maintain at most one open PR per target
repository on branch `automation/security-commitment-level`:

- **Onboarding PR:** Adds `.github/otel-security.yaml` set to `undeclared`
  (with commented-out configuration explaining `scope`, `threat_model`,
  `attested_releases`/SBOM expectations, and `two_person_release_approval`)
  along with a checklist of current public check results.
- **Downgrade PR:** If a repository declared `baseline`, `standard`, or
  `elevated` fails verifiable checks for 14 consecutive days, proposes lowering
  `commitment_level` to the highest level currently met.
- **Auto-close:** Closes an open bot PR automatically if checks pass again.

Vulnerability-handling SLA metrics (time to acknowledge, triage, and mitigate)
are **not** included in this prototype.

## Further reading

- [Data reference](./data-reference.md) - data branch layout and record schema.
- [Operations guide](./operations.md) - GitHub App setup, secrets, and rollout controls.
