# Central instruction audit

The audit checks a public OpenTelemetry repository against its own Copilot instructions, one rule at a time. It reports findings in the Actions run summary. With publication enabled, it can open ready-for-review fixes from `opentelemetrybot`'s fork with maintainer edits enabled. It does not approve or merge PRs. Target repositories do not install a workflow or give the bot write access.

## Opt in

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
| `publish_audit_fixes` | `false` | Set to `true` to let the audit open PRs for verified fixes. |
| `max_open_audit_prs` | `5` | Maximum open audit PRs for this repository. Must be a positive integer. |
| `max_audit_workers` | `5` | Maximum workers in publish mode. Must be an integer from 1 to 10. Audit-only mode runs one worker at a time. |

## Run the audit

The workflow scans enrolled repositories hourly. To start sooner, dispatch from `main` in `open-telemetry/shared-workflows` with `continuation` left blank. If you lack write access here, ask a maintainer to run it.

```sh
gh workflow run instruction-audit.yml --repo open-telemetry/shared-workflows \
  --ref main -f repository=example-repo
```

See the [operations guide](./operations.md) for publication setup, retries and recovery, and local development.
