# Central instruction audit

The audit runs from `open-telemetry/shared-workflows`. It checks a public OpenTelemetry repository against its own Copilot instructions. With publication enabled, it can open ready-for-review fixes from `opentelemetrybot`'s fork. Target repositories do not install a workflow or grant the bot write access.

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

Dispatch from central `main`:

```shell
gh workflow run instruction-audit.yml --repo open-telemetry/shared-workflows \
  --ref main -f repository=opentelemetry-java-instrumentation
```

## Passes and recovery

The workflow pins each pass to the target's default-branch commit before starting any workers. Instructions come from `.github/copilot-instructions.md` and nested `.github/instructions/**/*.instructions.md` files. Rules retain their conditions, exceptions, and document context. Rules requiring an active edit or review are not retroactive audit criteria.

Audit-only mode runs one worker at a time and stops at the first finding. Publish mode defaults to five workers per target. Even with a higher `max_audit_workers`, free PR slots and unclaimed rule occurrences still limit how many workers can start. Each worker has its own workflow run and can audit, fix, or review without waiting for another worker's model jobs.

A check reports the verified violations of its selected rule. A separate fixer proposes a patch, formats it, and runs focused checks. Review requires GPT-6.2 Sol for moderation and one independent reviewer, and Claude Opus 5.5 for the other. If either model is unavailable, the review fails without switching models.

The reviewers work independently before seeing each other's suggestions. The review stops on agreement, or Opus must explicitly select the final patch after three rounds. The PR history keeps the original fixer commit, records Sol's last proposal if Opus breaks a tie, and ends at the reviewed tree. If review discards the entire patch, no PR opens.

An unavailable worker or a finding without a publishable patch gets one retry after unattempted rules. A second failure sets the rule aside for the rest of the pass. The run summaries show the result and retry decision. Hitting the PR cap leaves the rule eligible without spending its retry. If publication might have succeeded but wasn't confirmed, the rule waits for a manual resume instead.

Each target has a state branch in **shared-workflows**, named `otelbot/instruction-audit-state-<repository>`. This does not collide with the pilot's `otelbot/instruction-audit-state` ref. An idle `cursor.json` looks like this:

```json
{
  "anchor": {
    "path": ".github/instructions/example.instructions.md",
    "text": "- The last completed rule."
  },
  "sha": null,
  "offset": 0
}
```

`anchor` is the saved position between passes. The workflow resumes an older active cursor using its exact `sha` and `offset`. During a rolling pass, the versioned cursor also tracks worker reservations and rule outcomes by position in that pinned snapshot. This lets two rules with identical text finish independently. Audit-only findings retain the last preceding rule that can uniquely identify a position. A complete pass clears the anchor.

The hourly check fills free worker slots in saved publish-mode passes that have eligible rules. It does not start a new pass or run audit-only repositories. To refill sooner or resume a rule held for manual inspection, dispatch again with the same repository and leave `continuation` blank.

The workflow saves reservations before dispatching. Only one run can claim each reservation. If a launch was not confirmed, a reservation expires after 30 minutes. A claimed run is only released when GitHub reports that it finished. Rerunning jobs is intentionally disabled. To abandon a pass, stop and wait for its central runs first, then replace the cursor with the idle shape above, retaining its original anchor. Do the same before rolling back to a revision that cannot read the versioned cursor.

Publication uses a deterministic branch per snapshot and rule occurrence, identified by its path, text, and source line range. Identical rules at different locations get separate PRs; retries of the same occurrence reuse its PR. Cursor anchors remain `{path, text}`.

An ownership marker contains the published commit. If PR creation succeeded but saving progress failed, a later publication attempt recognizes the existing PR instead of duplicating it. A pass at capacity waits for a slot before trying that rule again. A manually changed PR or an orphaned branch without a confirmed PR stops publication for operator inspection. Do not delete or overwrite such branches until you establish whether GitHub accepted the preceding creation request. Closed PRs are not recreated.

## Publication boundary

Preparation, cursor writes, and continuation dispatch use narrowly scoped central `GITHUB_TOKEN` permissions. The GH-AW stages receive no bot credential and have no GitHub tools. They run with read-only repository access and `copilot-requests: write`. GH-AW threat detection checks out the pinned target commit to inspect patches in context. Separate jobs accept responses only after detection succeeds, apply patches to a fresh copy of the pinned snapshot, and reproduce the reviewed Git tree before publication.

Only the `protected` publication job receives `OPENTELEMETRYBOT_GITHUB_TOKEN`, following the instruction generator's identity and fork-parent checks. Git trees, commits, and branches are written to the bot fork, never the target. Only opening the PR writes to the target. The bot account needs access to its own forks and permission to propose public PRs, not membership or repository write access.

Claiming, publishing, settling, and hourly refill share a per-target job queue. The publisher checks the cap after preparing the Git objects, immediately before creating the fork branch and PR. It counts both same-repository pilot heads and bot-fork heads whose branch starts with `otelbot/instruction-audit-`. Other forks and unrelated PRs do not count. At capacity, no worker starts and a late cap failure leaves no new audit branch. A concurrently publishing pilot is outside the central lock; pause it before cutover.

Generated fixes are ready for review. The workflow does not approve, merge, or post review comments. Run summaries hold coverage and validation details. Generated PRs explain the final diff, quote the rule with a link to its audited lines, and explain any change to the instructions.

## Java cutover gates

Java remains enrolled for audit-only operation. Do not enable central publication or retire the pilot until these steps are complete:

1. Configure the protected environment and bot secret. Confirm central read-only auditing and continuation on `main`; the operational entry point rejects feature-branch runs.
2. Stop new pilot dispatches and wait for every pilot continuation and publication to finish. Record the pilot's state-branch commit and saved `<repository>.json` cursor. Copy its exact `{path, text}` anchor to central `cursor.json` as `anchor`, with `sha: null` and `offset: 0`. Keep the pilot state branch intact for rollback. Do not migrate a running continuation's ordinal into a new snapshot.
3. Before central dispatch, read back and compare the adopted anchor byte-for-byte, and confirm the next selected rule matches the intended position. Missing, rewritten, or ambiguous anchor text skips the remainder of that instruction file, as in the pilot.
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
