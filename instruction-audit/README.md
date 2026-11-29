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

A separate job applies each proposed patch to the audited snapshot for validation. A GPT-6.1 Sol reviewer at max reasoning receives the resulting diff and the selected rule, but not the audit finding or the fixer's explanation. The rule explains why the change was proposed; the reviewer judges whether the change is useful regardless of compliance. The publisher requires an evaluation, but the evaluation is not an approval gate.

After the evaluation, GPT-6.1 Sol Max proposes improvements to the PR and the selected rule. It negotiates those recommendations with Opus 5.5 High. GPT-6.1 Sol High implements the selected recommendations against the original fix. If the implementation changes the rule, GPT-6.1 Sol Max and Opus 5.5 High review the exact wording in a second negotiation. Each negotiation stops at agreement or after three rounds. If they still disagree, the workflow uses Opus's final recommendation. An unavailable worker pauses the pass; an invalid follow-up is not published.

The workflow validates the implementation against the original fix and applies any final wording only to the selected Markdown block. When there are changes, the publisher adds them in a follow-up commit on the same PR.

GitHub Agentic Workflows runs Copilot in the firewall with shell access. Network access includes `defaults`, `github`, `opentelemetry.io`, and the ecosystem bundles for OpenTelemetry projects: `bazel` for C++, `dart`, `dotnet`, `elixir`, `go`, `java`, `kotlin`, `node`, `php`, `python`, `ruby`, `rust`, and `swift`.

Audit PRs open ready for review and can trigger the caller's PR workflows. Enable publication only if those workflows can safely handle unreviewed changes from a same-repository branch. GitHub's repository rules and token permissions still apply to the proposed changes.

PR titles start with `Instruction audit:` and describe what the proposed patch changes. PR descriptions link to the audit run and the source of the selected rule, quote the full rule, and explain what changes and why. They end with a short **Independent evaluation** section that says no changes were recommended or links to the follow-up commit and summarizes it. The PR notes when it uses Opus's recommendation without agreement. The full evaluation, search details, and coverage limits stay in the run summary.

Copilot cannot access the checkout or publication credentials. The prepare job uses a read-only GitHub App token to count open audit PRs. The publisher checks capacity again before creating each fix branch with the caller's `GITHUB_TOKEN`. It opens the PR with a caller-scoped App token with **Pull requests: write**, so eligible PR checks can start without the `GITHUB_TOKEN` approval gate. Each repository can have up to five open audit PRs, whether draft or ready for review.

The Java instrumentation pilot temporarily allows 15 open audit PRs instead of five. Approval status does not affect the count.

After editing the worker Markdown or its shared imports, run `gh aw compile instruction-audit-worker instruction-audit-fixer instruction-audit-reviewer instruction-audit-opus instruction-audit-implementer` with GHAW v1.2.2 and commit the generated lockfiles.
