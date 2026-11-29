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

A manual dispatch starts a worker and reserves up to three more, limited by available PR slots and unclaimed rules. Each worker publishes as soon as its result is ready. Short coordinator jobs share a queue so they can claim work, publish, and save outcomes without racing. Model jobs in other runs do not wait for that queue. A finished worker releases its reservation and the coordinator dispatches replacements to fill available slots.

Failed checks and unpublishable findings get one retry, after unattempted rules. A second failure sets the rule aside as unresolved for the rest of the pass. If a worker is unavailable, the workflow stops starting replacements without spending that rule's retry. Active workers can still finish. A finding blocked by the PR limit stays pending.

A separate job uses the caller's `GITHUB_TOKEN` with `actions: write` to dispatch reserved workers on the same branch. Publish mode stops at the PR cap or the end of the pass. Report-only mode uses one worker at a time and stops at the first verified violation. At the end of a pass, the run reports unresolved rules and clears progress. There is no scheduled restart. To resume a paused pass, dispatch again with a blank continuation instead of rerunning jobs. A manual resume after active workers finish recovers abandoned claims and replaces unclaimed launches.

## What the workflow can publish

The audit asks Copilot to search the selected rule's applicable scope, keep looking after the first verified violation, and report what it checked and any coverage limits.

The auditor does not load the repository's agent instructions automatically. In publish mode, a separate Copilot invocation receives each finding and follows the repository's development instructions for the fix, including formatting and focused builds and tests. The run summary records the commands, results, blockers, and any verified violations the fix leaves open.

A separate job applies each proposed patch to the audited snapshot for validation. GPT-6.1 Sol Max and Opus 5.5 High each get that snapshot with the validated patch applied and the selected rule that prompted the audit. They can inspect the repository without relying on the auditor's findings or the fixer's explanation.

Both models judge the patch on its own merits, then use affected cases and counterexamples to assess the rule. They read `.github/instructions/instruction-authoring.instructions.md` if present before proposing or accepting a rule rewrite. GPT proposes what to do with the code and the exact text of any rule edit. Opus agrees or offers an alternative. The review stops at agreement or after three rounds, when the workflow uses Opus's final recommendation.

GPT-6.1 Sol High implements any selected code recommendations against the original fix. The workflow validates its patch and replaces only the selected Markdown block. Reviewers can split its requirements into separate bullets without changing the surrounding rules. The publisher adds follow-up changes in a separate commit. If the reviewers discard the original fix, the workflow publishes only the rule edit in one commit, or marks the rule done without a PR if there is no edit. An unavailable worker pauses the pass; an invalid follow-up is not published.

The auditor, fixer, both reviewers, and follow-up implementer run in the GitHub Agentic Workflows firewall with the same [network allowlist](../.github/workflows/shared/instruction-audit-worker.md). It allows public dependency sources such as GitHub raw and Maven Central. Threat detection uses a separate network policy.

Audit PRs open ready for review and can trigger the caller's PR workflows. Enable publication only if those workflows can safely handle unreviewed changes from a same-repository branch. GitHub's repository rules and token permissions still apply to the proposed changes.

PR titles start with `Instruction audit:` and describe what the proposed patch changes. PR descriptions link to the audit run and the source of the selected rule, quote the full rule, and explain what changes and why. The **Independent evaluation** section summarizes the review outcome. The PR notes when it uses Opus's recommendation without agreement. Search details and coverage limits stay in the run summary.

Copilot cannot access credentials used to check out code or publish PRs. The prepare job uses a read-only GitHub App token to count open audit PRs. The publisher checks capacity again before creating each fix branch with the caller's `GITHUB_TOKEN`. It opens the PR with a caller-scoped App token with **Pull requests: write**, so eligible PR checks can start without the `GITHUB_TOKEN` approval gate. Each repository can have up to five open audit PRs, whether draft or ready for review.

The Java instrumentation pilot temporarily allows 15 open audit PRs instead of five. Approval status does not affect the count.

## Replay a review

Set `replay_run` to a successful run ID from the same caller workflow and branch while its `instruction-audit-fixes` artifact is still available. Leave `publish` false and `continuation` blank. The replay uses the original pinned commit and validated patch, without rerunning the auditor or fixer. It never writes audit state, opens a PR, or dispatches continuations.

The `instruction-audit-final` artifact records the decision. If it leaves a change, `instruction-audit-replay-patch` contains the final diff against the original pinned commit.

After editing the worker Markdown or its shared imports, run `gh aw compile instruction-audit-worker instruction-audit-fixer instruction-audit-reviewer instruction-audit-opus instruction-audit-implementer` with GHAW v1.2.2 and commit the generated lockfiles.
