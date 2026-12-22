# Security posture

Tracks public security posture and commitment-level compliance across opted-in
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

To keep OpenTelemetry-specific configuration lightweight and avoid duplicating
industry standards, `.github/otel-security.yaml` **only** declares the schema
version and commitment level:

```yaml
schema_version: 1
commitment_level: undeclared # undeclared | baseline | standard | elevated
```

See [`schema/otel-security.schema.json`](./schema/otel-security.schema.json) for
the full schema.

### Complementary `.github/security-insights.yml` (OpenSSF Security Insights v2)

In addition to `.github/otel-security.yaml`, create a
`.github/security-insights.yml` file (OpenSSF Security Insights **v2**) to track
repository metadata using the open standard instead of duplicating it:

1. **Covered artifacts / scope (`repository.release.distribution-points`)** —
   explains which packages, binaries, or container images are published
   (`baseline`).
2. **Automated release pipeline (`repository.release.automated-pipeline: true`)
   and release / SBOM attestations (`repository.release.attestations`)** —
   declares verifiable SLSA provenance (`actions/attest` / `gh attestation
   verify`), SBOMs, or Cosign signatures (`standard`).
3. **Threat model link (`repository.security.assessments.self.evidence`)** —
   tracked alongside a top-level `THREAT_MODEL.md` file (informational).
4. **Independent release approval attestation (`repository.release.attestations`)** —
   declares verifiable two-person / independent release approval controls
   (`elevated`, with `approval`, `two-person`, or `two_person` in `name` or
   `predicate-uri`). `repository.documentation.governance` and `review-policy`
   links are also tracked as informational links.

> **Important v2.2.0 caveat on `header.project-si-source`:** Because child
> repositories inherit `project:` from
> [`open-telemetry/.github/security-insights.yml`](https://github.com/open-telemetry/.github/blob/main/security-insights.yml),
> child files **must omit the top-level `project:` block**. That means
> `project.documentation.*` (`release-process`, `signature-verification`) and
> `project.vulnerability-reporting.in-scope` / `out-of-scope` cannot be set per
> repository — only fields under `repository:` are available per repo.

Example `.github/security-insights.yml` (v2):

```yaml
header:
  schema-version: 2.2.0
  last-updated: '2026-12-18'
  last-reviewed: '2026-12-18'
  url: https://raw.githubusercontent.com/open-telemetry/<repo>/main/.github/security-insights.yml
  project-si-source: https://raw.githubusercontent.com/open-telemetry/.github/main/security-insights.yml
repository:
  url: https://github.com/open-telemetry/<repo>
  status: active
  accepts-change-request: true
  accepts-automated-change-request: true
  core-team:
    - name: <Maintainer Name>
      primary: true
  license:
    expression: Apache-2.0
    url: https://github.com/open-telemetry/<repo>/blob/main/LICENSE
  documentation:
    security-policy: https://github.com/open-telemetry/.github/blob/main/SECURITY.md
    governance: https://github.com/open-telemetry/<repo>/blob/main/RELEASING.md
    review-policy: https://github.com/open-telemetry/<repo>/blob/main/CONTRIBUTING.md
  release:
    automated-pipeline: true
    distribution-points:
      - uri: https://github.com/open-telemetry/<repo>/releases
        comment: GitHub Releases (binaries, archives, checksums)
    attestations:
      - name: SLSA Build Provenance
        predicate-uri: https://slsa.dev/provenance/v1
        location: https://github.com/open-telemetry/<repo>/attestations
        comment: Verify with `gh attestation verify <artifact> --repo open-telemetry/<repo>`
      - name: Release SBOM
        predicate-uri: https://spdx.dev/Document
        location: https://github.com/open-telemetry/<repo>/releases
        comment: SPDX SBOMs published alongside release artifacts
  security:
    assessments:
      self:
        name: Threat Model
        evidence: https://github.com/open-telemetry/<repo>/blob/main/THREAT_MODEL.md
        comment: Repository threat model and self-assessment
```

## Main branch required reviews statistic

The collector also reads active rulesets for each repository's default branch
(`GET /repos/{org}/{repo}/rules/branches/{default_branch}`) and records
`required_approving_review_count` as an informational statistic:

- `0` = **red**
- `1` = **yellow**
- `2+` = **green**

## What this workflow does in target repositories

By default, the workflow is **read-only** and opens no pull requests.

When PR publication is explicitly enabled (`publish_prs: true`), the workflow
uses `opentelemetrybot`'s fork to maintain at most one open PR per target
repository on branch `automation/security-commitment-level`:

- **Onboarding PR:** Adds `.github/otel-security.yaml` set to `undeclared`
  (with plain-language guidance and a copy-pasteable OpenSSF Security Insights
  v2 `.github/security-insights.yml` example) along with a checklist of current
  public check results.
- **Downgrade PR:** If a repository declared `baseline`, `standard`, or
  `elevated` fails verifiable checks for 14 consecutive days, proposes lowering
  `commitment_level` to the highest level currently met.
- **Auto-close:** Closes an open bot PR automatically if checks pass again.

Vulnerability-handling SLA metrics (time to acknowledge, triage, and mitigate)
are **not** included in this prototype.

## Further reading

- [Data reference](./data-reference.md) - data branch layout and record schema.
- [Operations guide](./operations.md) - GitHub App setup, secrets, and rollout controls.
