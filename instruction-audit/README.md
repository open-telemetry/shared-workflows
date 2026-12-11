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

See the [operations guide](./operations.md) for publication setup, retries and recovery, and local development.
