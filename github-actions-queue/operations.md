# Operating the GitHub Actions queue collector

See the [data reference](./data-reference.md) for job records, runner categories,
and what the collector can miss.

## Data branch

When repairing `otelbot/github-actions-queue-data`, keep the job files, live
and backfill checkpoints, and report data together from the same accepted tree.
Follow the [shared snapshot recovery rules](../pull-request-dashboard/operations.md#data-branch-snapshots).

Check the run summary and the published data branch before treating a window
as complete. A quota pause or failed job lookup can leave work pending. Let the
next collection resume from the accepted checkpoint rather than resetting it
to retry a routine failure.

## GitHub Pages

Repository administrators must enable GitHub Pages once in the repository
settings and select **GitHub Actions** as the source. The deployment uses the
standard `github-pages` environment and needs no new GitHub App permission,
token, or secret.

## GitHub App

Use the private organization-owned GitHub App named
`OpenTelemetry Actions Telemetry`. Its homepage is
`https://github.com/open-telemetry/shared-workflows`, and it has no webhook or
event subscriptions.

The App requires only:

- Actions: read-only
- Metadata: read-only, granted automatically

Install it for **All repositories** so one installation token can read Actions
data across the organization and new repositories are covered automatically.
Do not grant write permissions to the App.

Store its credentials in the `protected` environment of `shared-workflows`:

- Variable `ACTIONS_TELEMETRY_CLIENT_ID`
- Secret `ACTIONS_TELEMETRY_PRIVATE_KEY`

## Local diagnosis

When running [the collector script](../.github/scripts/github-actions-queue/collect.py)
for diagnosis, use separate checkpoints and a temporary output directory. Keep
local output out of the checkout used to publish the data branch.
