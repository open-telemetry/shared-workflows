# Central instruction audit

## Conformance staging pilot

The `trask-instruction-audit-pilot` branch runs centrally against only `open-telemetry/semantic-conventions-conformance`. It publishes ready-for-review PRs from `opentelemetrybot`'s fork, with at most three open audit PRs. The default worker limit is further bounded by free PR slots. Copilot PR review is managed separately by the target repository's dashboard. The publisher uses the inherited `OPENTELEMETRYBOT_GITHUB_TOKEN` without an Actions environment. Production environment policies are unchanged.

GitHub runs schedules only from the default branch. Start or resume the pilot manually with:

```shell
gh workflow run instruction-audit.yml --repo open-telemetry/shared-workflows \
  --ref trask-instruction-audit-pilot -f repository=semantic-conventions-conformance
```

Continuations stay on the pilot branch. At the PR cap, work pauses; dispatch again after a slot becomes available. Progress lives in `otelbot/instruction-audit-state-semantic-conventions-conformance` in shared-workflows. The general production documentation below describes the `main` configuration, not the staging overrides.

## Production configuration

The audit runs from `open-telemetry/shared-workflows`. It checks a public OpenTelemetry repository against its own Copilot instructions. With publication enabled, it can open ready-for-review fixes from `opentelemetrybot`'s fork with maintainer edits enabled. Target repositories do not install a workflow or grant the bot write access.

Audit enrollment is independent of the review-evidence collector and instruction generator. Configure [the audit's own `repositories.json`](../.github/scripts/instruction-audit/repositories.json):

```json
{
  "repositories": {
    "opentelemetry-java-instrumentation": {
      "publish_audit_fixes": false,
      "max_open_audit_prs": 5,
      "max_audit_workers": 5
    }
  }
}
```

All settings are optional and default to the values above. Set `max_open_audit_prs` to a positive integer and `max_audit_workers` to an integer from 1 to 10. Repository names must be lowercase, without the owner. There are no per-repository schedule, model, or path settings. Java is enrolled for audit-only operation; publication is disabled.

To scan a repository now instead of waiting for the hourly scan, dispatch from central `main`:

```shell
gh workflow run instruction-audit.yml --repo open-telemetry/shared-workflows \
  --ref main -f repository=opentelemetry-java-instrumentation
```

## Passes and recovery

Each worker selects a rule at the target's current default-branch commit and pins that commit for its check, fix, and review. Instructions come from `.github/copilot-instructions.md` and nested `.github/instructions/**/*.instructions.md` files. Rules retain their conditions, exceptions, and document context. Rules requiring an active edit or review are not retroactive audit criteria.

Audit-only mode runs one worker at a time and does not immediately dispatch another worker after a finding or an unavailable check. A reported finding counts as checked. An unavailable check stays eligible for the next scan. Publish mode defaults to five workers per target. Even with a higher `max_audit_workers`, free PR slots and unclaimed rule occurrences still limit how many workers can start. Each worker has its own workflow run and can audit, fix, or review without waiting for another worker's model jobs.

A check reports the verified violations of its selected rule. A separate fixer proposes a patch, formats it, and runs focused checks. Review requires GPT-6.2 Sol for moderation and one independent reviewer, and Claude Opus 5.5 for the other. If either model is unavailable, the review fails without switching models.

The reviewers work independently before seeing each other's suggestions. The review stops on agreement, or Opus must explicitly select the final patch after three rounds. The PR history keeps the original fixer commit, records Sol's last proposal if Opus breaks a tie, and ends at the reviewed tree. If review discards the entire patch, no PR opens.

In publish mode, an unavailable check or a finding without a publishable patch gets one retry after unattempted rules. A second failure sets the rule aside for the rest of the pass. The run summaries show the result and retry decision. Hitting the PR cap leaves the rule eligible without spending its retry.

Each target has a state branch in **shared-workflows**, named `otelbot/instruction-audit-state-<repository>`. This does not collide with the pilot's `otelbot/instruction-audit-state` ref. An uninitialized or manually reset `cursor.json` looks like this:

```json
{}
```

The cursor keeps outcomes by instruction file, exact rule text, and occurrence among identical rules in that file. Moving a rule within its file, changing code, or changing only `applyTo` or governing context does not reopen a completed check. Outcomes for unchanged rules persist after all current rules are handled. Removed or replaced rules no longer count toward coverage; adding one back after a scan drops its old outcome makes it eligible again.

The hourly scan covers every enrolled repository in either mode. A manual dispatch with `continuation` left blank runs the same scan for the selected repository. Either scan starts a fresh pass if the cursor is empty or uses the legacy offset format. Neither scan resets saved progress.

The workflow saves reservations before dispatching. Only one run can claim each reservation. If a launch was not confirmed, a reservation expires after 30 minutes. The scan only releases an unsettled claim when GitHub reports that its run finished. Rerunning jobs is intentionally disabled. To recheck all rules, for example after a scope change, stop and wait for the central runs, replace the cursor with `{}`, then wait for the hourly scan or dispatch manually. Do not reset the cursor to clear an unconfirmed publication. Before rolling back, use the empty cursor shape expected by the revision you are restoring.

Publication uses a deterministic branch per snapshot and rule occurrence, identified by its path, text, and source line range. Identical rules at different locations get separate PRs; retries of the same occurrence on that snapshot reuse its PR.

The publisher records the pending publication before creating the bot branch. Other publishers defer until GitHub confirms the PR or a scan resolves the hold. After the worker settles or its run finishes, a scan checks the original branch and PR even if the rule was edited or removed, and even at the PR cap. A matching open or closed PR with a valid ownership marker counts as handled. If neither the PR nor the branch exists, a rule still in the latest instructions can run again. A PR that fails the ownership checks, an orphaned branch, or a failed lookup keeps new publication on hold. Do not delete or overwrite a branch until you establish whether GitHub accepted the preceding creation request.

## Publication boundary

Preparation, cursor writes, and continuation dispatch use narrowly scoped central `GITHUB_TOKEN` permissions. The GH-AW stages receive no bot credential and have no GitHub tools. They run with read-only repository access and `copilot-requests: write`. GH-AW threat detection checks out the pinned target commit to inspect patches in context. Separate jobs accept responses only after detection succeeds, apply patches to a fresh copy of the pinned snapshot, and reproduce the reviewed Git tree before publication.

Only the `protected` publication job receives `OPENTELEMETRYBOT_GITHUB_TOKEN`, following the instruction generator's identity and fork-parent checks. Git trees, commits, and branches are written to the bot fork, never the target. Only opening the PR writes to the target. The bot account needs access to its own forks and permission to propose public PRs, not membership or repository write access.

Claiming, publishing, settling, and hourly refill share a per-target job queue. The publisher checks the cap after preparing the Git objects, immediately before creating the fork branch and PR. It counts both same-repository pilot heads and bot-fork heads whose branch starts with `otelbot/instruction-audit-`. Other forks and unrelated PRs do not count. At capacity, no worker starts and a late cap failure leaves no new audit branch. A concurrently publishing pilot is outside the central lock; pause it before cutover.

Generated fixes are ready for review. The workflow does not approve, merge, or post review comments. Run summaries hold coverage and validation details. Generated PRs explain the final diff, quote the rule with a link to its audited lines, and explain any change to the instructions.

## Java cutover gates

Java remains enrolled for audit-only operation. Do not enable central publication or retire the pilot until these steps are complete:

1. Configure the protected environment and bot secret. Confirm central read-only auditing and continuation on `main`; the operational entry point rejects feature-branch runs.
2. Stop new pilot dispatches and wait for every pilot continuation and publication to finish. Keep the pilot state branch intact for rollback.
3. Before central dispatch, confirm existing central runs are done. Keep central progress, or manually reset the central cursor to check all rules again. Do not copy the pilot cursor.
4. With maintainer agreement, enable publication and inspect the first real ready-for-review PR from `opentelemetrybot`'s fork. Verify required checks start, whether GitHub requests maintainer approval, and whether secret-dependent or fork-gated jobs are skipped. Approve a run only after reviewing its code. Do not switch to `pull_request_target` or expose secrets to fork code to bypass this gate.

On November 25, 2026, Java's Actions approval policy reported `first_time_contributors_new_to_github`, and its default workflow permission was `read`. Its main PR build subscribes to `pull_request` opened, synchronize, and reopened events without excluding forks. These settings alone do not prove the bot's first fork PR will run all required checks.

## Development

The review driver and runner setup come from the Java pilot. Central runs do not use the pilot caller, replay mode, or temporary Java PR cap.

```shell
python -m unittest discover -s .github/scripts/instruction-audit -p 'test_*.py'
node --test .github/scripts/instruction-audit/test_review.cjs
gh aw compile instruction-audit-worker instruction-audit-fixer instruction-audit-reviewer
```

Compile the Markdown stages with **gh-aw v1.2.2** and commit the generated locks and action lock. The compiler warns about target checkout before host setup. Host steps must not execute target scripts; keep target builds and tests inside the worker sandbox. If you change how the parser numbers or orders rules, version the active cursor so a worker cannot settle a different rule at the same position.
