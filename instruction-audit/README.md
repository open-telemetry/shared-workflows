# Instruction audit

This reusable workflow checks the calling repository's Copilot instructions and can open a fix PR ready for review. Add a manual caller at `.github/workflows/instruction-audit.yml` in that repository:

```yaml
name: Instruction audit
on:
  workflow_dispatch:
    inputs:
      publish:
        description: Allow ready-for-review PRs for publishable findings
        type: boolean
        default: false
      continuation:
        description: Internal use; leave blank when starting an audit
        type: string
        default: ''
      replay_run:
        description: Run ID whose validated fix to review without publishing
        type: string
        default: ''
permissions: {}
jobs:
  audit:
    permissions:
      actions: write
      contents: write
      copilot-requests: write
    uses: open-telemetry/shared-workflows/.github/workflows/instruction-audit.yml@<commit-sha>
    with:
      publish: ${{ inputs.publish }}
      continuation: ${{ inputs.continuation }}
      replay_run: ${{ inputs.replay_run }}
      otelbot_client_id: ${{ vars.OTELBOT_CLIENT_ID }}
    secrets:
      otelbot_private_key: ${{ secrets.OTELBOT_PRIVATE_KEY }}
```

Anyone with write access to the caller can dispatch it there. Report-only is the default. Set `publish=true` to allow ready-for-review PRs. Publish mode requires credentials for a GitHub App installed on the caller repository. The inputs are named `otelbot_*`, but any App with the required permissions works.

Each worker resolves the caller's default-branch commit and checks one rule. The audit, fix, and evaluation for that rule use the same pinned snapshot, even if the default branch moves. The token isn't saved in the checkout. For private repositories, enable the workflow only where the repository's source is approved for Copilot use.

The audit reads `.github/copilot-instructions.md` and `.instructions.md` files under `.github/instructions/`, including nested files. It visits paths in lexical order and list items or prose paragraphs in document order. If the file begins with a `#` title, the optional plain paragraph immediately below it provides scope and is not audited on its own. The full file stays available as context. Rules for new or changed code are not applied retroactively.

## How workers continue

The `otelbot/instruction-audit-state` branch in the caller repository records outcomes by rule path, exact text, and occurrence. An existing cursor provides the starting point for the current pass. If it points at an unchanged scope paragraph, the audit resumes after that paragraph. If the saved text no longer matches exactly once, or the file is gone, the audit resumes in the next instruction file.

A manual dispatch starts a worker and reserves up to nine more, limited by available PR slots and unclaimed rules. During the rollout, the pool stays at or below eight until claims from the previous revision and launch reservations of unknown revision clear. Each worker publishes as soon as its result is ready. Short coordinator jobs share a queue so they can claim work, publish, and save outcomes without racing. Audit, fix, and review jobs can run in parallel across workers. A finished worker releases its reservation and the coordinator dispatches replacements to fill available slots.

Failed checks, unpublishable findings, and unavailable workers share one retry per rule, after unattempted rules. A second failure sets the rule aside as unresolved for the rest of the pass. An unavailable worker does not pause the other rules. A finding blocked by the PR limit stays pending.

A separate job uses the caller's `GITHUB_TOKEN` with `actions: write` to dispatch reserved workers on the same branch. Publish mode stops at the PR cap or the end of the pass. Report-only mode uses one worker at a time and stops at the first verified violation. At the end of a pass, the run reports unresolved rules and clears progress. There is no scheduled restart. To resume a paused pass, dispatch again with a blank continuation instead of rerunning jobs. A manual resume after active workers finish recovers abandoned claims and replaces unclaimed launches.

To refill a publish-mode pass when PR slots reopen, dispatch the caller with `publish=true` and `continuation=refill`. This uses the same serialized coordinator as worker starts and settlements. It reserves only free slots with work available and can refill a pool of zero. It does nothing before a pass starts, after it finishes, or while it is explicitly paused. Expired reservations and completed worker claims are released before checking capacity.

The Java pilot's default-branch trigger dispatches that refill when a same-repository audit PR closes and once an hour as a fallback. GitHub only runs the scheduled trigger from the default branch. The trigger does not run Copilot itself.

## What the workflow can publish

The audit asks Copilot to search the selected rule's applicable scope, keep looking after the first verified violation, and report what it checked and any coverage limits.

The auditor does not load the repository's agent instructions automatically. In publish mode, a separate Copilot invocation receives each finding and follows the repository's development instructions for the fix, including formatting and focused builds and tests. The run summary records the commands, results, blockers, and any verified violations the fix leaves open.

A separate job validates the patch against the audited snapshot. A GPT-6.2 Sol moderator starts GPT-6.2 Sol and Claude Opus 5.5 reviewers in independent sessions and worktrees. The workflow records any fallback to Sol 6.1 for the reviewer. Both reviewers load the repository's instructions and see the same staged fix, the original rule, and the fixer's title and explanation. They can edit code and instructions and run focused tests. Neither sees the other draft until both first passes are saved.

The first passes count as round one. The review stops in round one if both reviewers end with `No changes suggested` on the same tree. In rounds two and three, the runner relays messages verbatim and stages the peer's exact proposal for each turn. If a reviewer leaves that proposal unchanged and ends with `No changes suggested`, the review stops without another sign-off from the proposer. If there's still no agreement on the last turn, Opus must explicitly select a final patch or discard it and give a reason. An incomplete review or invalid patch cannot publish.

The workflow verifies each revision against the audited snapshot and sends each distinct nonempty patch against that snapshot to threat detection. The first commit preserves the original fix. If the reviewers agree, a second commit applies any review changes. If Opus breaks a tie after three rounds, two separate commits record Sol's last proposal and Opus's final decision, in that order. The PR diff shows only the final reviewed changes. An empty final diff completes the rule without a PR. An incomplete or invalid review cannot publish.

The auditor, fixer, and both review models run in the GitHub Agentic Workflows firewall with the same [network allowlist](../.github/workflows/shared/instruction-audit-worker.md). It allows public dependency sources such as GitHub raw and Maven Central. Threat detection uses a separate network policy.

For repositories with a root `gradlew`, fix and review jobs use a temporary Gradle home when the firewall's default Gradle home contains proxy settings but isn't writable. They copy the existing settings and leave any explicitly configured `GRADLE_USER_HOME` alone.

Audit PRs open ready for review and can trigger the caller's PR workflows. Enable publication only if those workflows can safely handle unreviewed changes from a same-repository branch. GitHub's repository rules and token permissions still apply to the proposed changes.

PR titles start with `Instruction audit:` and summarize the audited rule rather than the specific violations in the patch. PR descriptions lead with what the final patch changes. If review changes or removes any of the fixer's code, the summary must come from a review turn on the exact final tree. Otherwise the description uses the fixer's summary.

**Rule audited** quotes the full original rule and links to the audited commit. GitHub wraps prose while preserving paragraph breaks, tables, and fenced code. If the final patch changes instructions, **Why the rule changed** cites a concrete example for that exact patch, explains what following the new guidance would change, and distinguishes observed failures from expected consequences. For a new paragraph or standalone rule, reviewers must explain why a shorter edit would not cover the case.

When Sol and Opus agree, one line links to the audit run and any review follow-up commit. **Independent evaluation** appears only when Opus breaks a tie and includes the reason for the decision. Search details and coverage limits stay in the run summary.

Copilot cannot access credentials used to check out code or publish PRs. The prepare job uses a read-only GitHub App token to count open audit PRs. The publisher checks capacity again before creating each fix branch with the caller's `GITHUB_TOKEN`. It opens the PR with a caller-scoped App token with **Pull requests: write**, so eligible PR checks can start without the `GITHUB_TOKEN` approval gate. Each repository can have up to five open audit PRs, whether draft or ready for review.

The Java instrumentation live audit temporarily allows 20 open audit PRs instead of five. Approval status does not affect the count.

## Replay a review

Set `replay_run` to a successful run ID from the same caller workflow and branch while its `instruction-audit-fixes` artifact is still available. Leave `publish` false and `continuation` blank. This reuses the original commit and validated patch without rerunning the auditor or fixer.

To open one draft PR for the reviewed result, set `replay_run` to `<run-id>:draft` and `publish` to `true`. `continuation` must still be blank. A replay never writes audit state or dispatches continuations. Replays can review concurrently, with up to two hours per review job. Draft publication runs one at a time to enforce the five-open-PR limit and verifies any existing draft or branch for that source run before reusing it.

The `instruction-audit-final` artifact records the decision, the moderator session, and each reviewer's model, session, response, and staged trees. The worker's `instruction-audit-review-result-1` artifact includes the two first-pass diffs. If the review leaves a change, `instruction-audit-replay-patch` contains the final diff against the original pinned commit.

For an additional independent comparison, append `:opus-control` to the run ID with `publish` false. The control asks Opus to assess the original staged fix in a fresh session and worktree. Its response does not affect the selected patch.

Keep the firewall version and release checksum in sync across the worker, fixer, and reviewer workflow sources. GH-AW v1.2.2 does not apply these pins from a shared import. When changing the version, record the matching release image digests in `.github/aw/actions-lock.json`.

After editing the worker Markdown or its shared imports, run `gh aw compile instruction-audit-worker instruction-audit-fixer instruction-audit-reviewer` with GH-AW v1.2.2 and commit the generated lockfiles.
