# Central instruction audit

The audit checks a public OpenTelemetry repository against its own Copilot instructions, one rule at a time. It reports findings in the Actions run summary and can open ready-for-review PRs for verified fixes from `opentelemetrybot`'s fork. Maintainers can edit the PRs. The audit does not approve or merge them, and target repositories do not install a workflow or give the bot write access.

## Opt in to hourly scans

Add a lowercase repository name without an owner prefix to [the audit's `repositories.json`](../.github/scripts/instruction-audit/repositories.json). Audit enrollment is separate from the Copilot review evidence collector.

```json
{
  "repositories": {
    "example-repo": {}
  }
}
```

| Setting | Default | What it controls |
| --- | --- | --- |
| `max_open_audit_prs` | `2` | Maximum open audit PRs for this repository. Must be a positive integer. |
| `max_audit_workers` | `4` | Maximum workers for this repository, further limited by available PR slots. Must be an integer from 1 to 10. |

## Run the audit

To audit any active public repository in the `open-telemetry` organization, dispatch from `main` in `open-telemetry/shared-workflows` with `continuation` left blank. If you lack write access here, ask a maintainer to run it.

A manual run can open fix PRs under the same per-repository cap as an hourly scan. It uses the same cursor and starts its own continuations, but it does not enroll the target for hourly scans. For an unenrolled repository, dispatch again to resume after a PR slot opens.

```sh
gh workflow run instruction-audit.yml --repo open-telemetry/shared-workflows \
  --ref main -f repository=example-repo
```

See the [operations guide](./operations.md) for publication setup, retries and recovery, and local development.
