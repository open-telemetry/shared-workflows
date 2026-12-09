# Operating the central instruction audit

See the [README](./README.md) to enroll a repository or run an audit.

## Recovery

A rule that fails twice is set aside for the rest of the pass. Check the run summary to see whether a failed rule will be retried. Do not rerun an old workflow job. A code change or scope-only instruction change does not reopen an already checked rule.

Before any cursor reset, stop new central dispatches and wait for all runs that can write the cursor to finish. Check `cursor.json` on `otelbot/instruction-audit-state-<repository>` in **shared-workflows**. Do not reset it while `recovery` contains a publication hold.

If a publication is unconfirmed, check the original run, the bot fork's branch, and any matching open or closed PR for the audit's ownership marker. If the outcome is still uncertain, leave the hold in place. Do not delete or overwrite the branch until you establish whether GitHub accepted the creation request.

Once no holds remain, replace `cursor.json` with `{}` to recheck all rules, then resume with the hourly scan or a manual dispatch. A rollback to a revision that uses cursor version 6 cannot read version 7. Drain active runs and resolve publication holds before replacing the cursor with one the rollback revision can read.

## Publication boundary

Keep `OPENTELEMETRYBOT_GITHUB_TOKEN` in the `protected` publication job only. Keep the bot's write access on its own forks. It needs permission to open public PRs, not write access to the targets.

Keep target builds and tests inside the worker sandbox. Host steps must not execute target scripts.

## Java cutover gates

Java is enrolled with a five-PR cap. The first hourly scan after this cutover can open fix PRs without a separate opt-in. Complete these steps in order:

1. Before merging the cutover, confirm that protected publication is configured and central auditing and continuation work on `main`.
2. Stop new pilot dispatches and wait for every pilot continuation and publication to finish. The central publication cap does not coordinate with a running pilot. Keep the pilot state branch intact for rollback.
3. With maintainer agreement, merge the cutover. The next scan upgrades the central cursor once older claimed workers finish. It keeps publication recovery records but rechecks previously report-only rules because their outcomes do not distinguish clean checks from findings. Do not copy the pilot cursor.
4. Inspect the first ready-for-review PR from `opentelemetrybot`'s fork. Verify required checks start, whether GitHub requests maintainer approval, and whether secret-dependent or fork-gated jobs are skipped. Approve a run only after reviewing its code. Do not switch to `pull_request_target` or expose secrets to fork code to bypass this gate.

## Development

Compile the worker and fixer with gh-aw v1.2.2 and the reviewer with v1.4.0. Commit the generated workflow locks and keep both setup pins in the [shared action lock](../.github/aw/actions-lock.json).

If you change how the parser numbers or orders rules, version the active cursor so a worker cannot settle a different rule at the same position.
