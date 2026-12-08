# Copilot review instructions

The hourly collector assesses inline review findings on merged PRs in opted-in public OpenTelemetry repositories. A finding is addressed if the issue shown in the reviewed revision is gone at merge. The collector skips assessments for bot-authored PRs. Two manual workflows use the shared evidence snapshot: **Generate** for onboarding or a full rebuild, and **Update** for incremental changes.

## Collect review evidence

Add the repository name, without the `open-telemetry/` prefix, to the `repositories` list in [the collector configuration](../.github/scripts/copilot-review-instructions/repositories.json):

```json
{
  "start": "2026-01-01",
  "repositories": ["semantic-conventions-conformance"]
}
```

This list controls collection and backfill only. Adding a repository does not schedule instruction updates or open any PRs.

Collection starts at the configured UTC date, initially January 1, 2026, and runs at minute 43 of every hour or by dispatching [Collect evidence for Copilot review instructions](https://github.com/open-telemetry/shared-workflows/actions/workflows/copilot-review-instructions-collector.yml). Removing a repository stops collection without deleting its existing evidence.

Each run checks today and yesterday first, then fills up to three unconfirmed days per repo from newest to oldest. It uses any remaining backfill slots to retry days with rejected records, oldest attempt first. The run can make up to 180 GitHub API requests, and individual GitHub API and Git commands still time out. Manual dispatch can cap preparation attempts, assessment attempts, or Copilot requests.

Assessments prioritize the latest merges in each repo. After the first untried PR, the collector tries the oldest deferred PR, then returns to untried PRs before trying the remaining deferred PRs. Invalid JSON and unknown classification or duplicate-link IDs get one retry. Large PRs are classified in batches of at most 25 threads, with a PR-wide pass to identify duplicate findings.

The collector stops starting capture requests and PR assessments 30 minutes after the collector script starts, including time spent loading the snapshot and capturing merges. It finishes any assessment already admitted, including evidence preparation, without a separate assessment or Copilot request timeout. It then packages the snapshot for the separate publish job. The GitHub-hosted runner limit still applies. If it stops the job before upload, the next run starts from the last published snapshot and repeats any unpublished work. Snapshots contain accepted prepared evidence and completed assessments, not intermediate model judgments.

The assessment model decides whether the issue is gone and selects a reviewed and merged excerpt in the same judgment. A rewritten or moved fix can qualify. A reverted fix does not. Git and archived snapshots establish where the quoted lines came from, not whether two implementations are equivalent. A fix commit can establish timing but is not required for an example.

If prepared evidence is insufficient, the model can request bounded read-only Git lookups. The collector saves the selected excerpts with their paths and exact revision links in the same record as the verdict. If the finding is addressed but no usable pair can be verified, the record explicitly has no example. A temporary lookup failure or exhausted budget leaves the PR pending for a later attempt instead.

Run summaries distinguish capture coverage for settled UTC days from assessment coverage for collected eligible PRs. They show assessment attempts and completions, Copilot request counts, the oldest pending PR by repository, and counts of verified and unverifiable human examples and unclear human findings. Coverage describes the collection result before publication; if a repository snapshot is rejected, the summary names the repository and the published snapshot retains its previous records.

The workflow owns the `otelbot/copilot-review-instructions-data` branch. Its first run loads a pinned snapshot of the previous archive as a seed. Subsequent runs read and replace the shared-workflows snapshot with a lease on its previous revision. Do not publish to the old archive or hand-edit the new branch. The archive stores public review text, code excerpts and validated outcomes so older assessments can still be used if the originals change. Newly published records go through the secret check; model explanations and intermediate judgments are not published.

Before saving or assessing evidence, the collector replaces literal URL credentials in code excerpts, root review comments and replies with placeholders. It recognizes HTTP and HTTPS schemes regardless of capitalization. It keeps already-redacted URLs distinguishable from URLs it redacted. The publication checks still apply to the resulting records and reject credentials the redactor cannot handle.

The collector warns and skips PR records and prepared evidence that fail the publication checks without failing the run for those records alone. It saves the rest of the batch and retries skipped PR records without marking their merge days complete. A repository's capture or author lookup error does not stop collection for other repositories. If a repository's combined metadata cannot be published, the run reports a failure, keeps that repository's previous snapshot, and publishes the other repositories' progress.

The collector logs the stage and session ID before each Copilot call. Its Actions summary reports usage by stage and model from the trace's root invocation spans. After success or failure, Actions uploads **copilot-review-instructions-collector-trace** for seven days if the runner is still available. The collector checks decoded prompts and responses for credentials before upload and keeps the trace separate from the published evidence snapshot.

## Generate or update Copilot instructions

Both generators reuse the source-verified review and fix excerpts saved with current assessments. They do not fetch historical code or ask the drafting model to reconstruct the fix.

Duplicate comments and follow-ups to the same fix count once. One-off fixes, duplicate rules, and requirements already enforced by applicable PR CI are omitted.

Both workflows run only on manual dispatch from `main`. The target must be a public OpenTelemetry repository covered by the shared snapshot for the selected window. If the collector has not captured that window, add the repository to the collection list if it is not already there and wait for backfill.

Both workflows stop if a selected merge day is unconfirmed, required review roots are missing, or eligible human reviews lack a current assessment. A legacy assessment requires reassessment.

If a current assessment finds that an eligible human review finding was addressed but cannot verify a before-and-after example, both workflows skip that finding and continue with the verified examples. The Actions warning links to the archived review thread so you can inspect the skipped finding.

The offline HTML review scorecard splits assessed, addressed human findings into two counts in the repository and finding-type tables: with and without a verified example. Both count as addressed because the assessment found the issue gone at merge. A verified example also needs exact before-and-after excerpts that show the change. Expand a nonzero count without a verified example to see the review threads, merge dates, and files.

### Reassess a staged snapshot

From `.github/scripts/copilot-review-instructions`, load a separate local copy and reassess an inclusive UTC merge-date window. Use the collector's Copilot SDK requirements and a token with Copilot access.

```sh
python scorecard.py load-data --archive local/archive.sqlite3
python collect_hosted.py reassess --work local --start 2026-10-15 --end 2026-11-15 \
  --max-assessments 25 --work-seconds 1500
```

Repeat only the reassess command to resume. It reuses archived PR inputs, prepared evidence, and checkpoints in that local database. Legacy verdicts are not reused for the new assessment. Each batch prints capture, assessment, and example coverage as JSON. Pass `--max-assessments 0` to report coverage without running the model.

Review staged coverage before deploying. Reassessment never writes the live snapshot. Deploy the collector and both generators together on `main`, then wait for the collector to publish current assessments before generating instructions for a historical window.

### Generate the initial set or rebuild it

Dispatch [Generate Copilot review instructions](https://github.com/open-telemetry/shared-workflows/actions/workflows/copilot-review-instructions.yml) with the repository name:

```sh
gh workflow run copilot-review-instructions.yml \
  --repo open-telemetry/shared-workflows -f repository=semantic-conventions-conformance
```

Generation covers the configured collection start through two UTC days before dispatch. The full generator can originate candidates from documented guidance without a review finding. It honors the `applyTo` patterns of checked-in rules. A review-backed rule needs either two independent findings or one finding with comparable current code in another file that shows the convention applies beyond the original fix.

The patch replaces `.github/copilot-instructions.md` and the `*.instructions.md` files under `.github/instructions/`, including the path-scoped authoring guide. It deletes files the draft doesn't recreate, including hand-written files. It leaves `AGENTS.md` unchanged. Review the deletions and carry over any rules you want to keep before merging.

### Update rules from a merge-date window

Dispatch [Update Copilot review instructions](https://github.com/open-telemetry/shared-workflows/actions/workflows/copilot-review-instructions-incremental.yml) with the repository name and inclusive UTC PR merge dates:

```sh
gh workflow run copilot-review-instructions-incremental.yml \
  --repo open-telemetry/shared-workflows -f repository=semantic-conventions-conformance \
  -f start=2026-10-01 -f end=2026-10-31
```

Use `YYYY-MM-DD`, no earlier than the configured collection start. Today and yesterday are unsettled because GitHub search indexing can lag. The updater does not mine reviews from PRs merged outside the window.

One addressed in-window finding can support a rule on its own if it identifies a requirement that applies beyond the original fix. The updater considers every such finding without requiring a second example. Current code, guides, and instructions help interpret findings, but cannot originate a rule. Without a quoted requirement from current guidance, the review and fix paths must support the proposed scope. A comparison alone cannot extend it.

The updater consolidates and edits candidates in size-bounded batches with their cited evidence. A final pass groups equivalent rules across batches using only rule text and scopes, without rewriting them or dropping distinct requirements. Citations from duplicate rules stay attached to the retained rule. A single candidate that cannot fit with its evidence, or a final set of rule summaries that exceeds the input budget, still stops the run explicitly.

The model returns complete contents and citations for the instruction files it proposes changing. Git computes the patch and leaves omitted files alone. The run and the publisher reject changes outside the allowed instruction paths and text that fails the public-data check. The authoring guide stays untouched. Review the PR diff to check that changes are supported by their citations and preserve unrelated rules, scopes, and Markdown formatting.

### Drafting and publishing

GPT-6.2 Sol Max drafts and judges edits from Claude Opus 5.5 High. In full generation, the drafting model names path-scoped files after what their rules govern and reuses a current file's name when it applies to the same paths. If a proposed name is invalid or duplicated, full generation uses a name derived from the paths. The run retains the patch and its citations for seven days.

Every draft captures the [Copilot OpenTelemetry trace](https://docs.github.com/en/copilot/reference/enterprise-administrators/opentelemetry-reference), including prompts and responses that pass the public-data check after decoding. In Actions, download **copilot-review-instructions-trace** from the run artifacts. It is kept for seven days and is separate from the patch handed to the publisher. The job log lists each call's stage, session ID, and wall-clock duration without prompt or response text. Find that session ID in the trace's `gen_ai.conversation.id` field.

The Actions job summary derives tokens and reported AI credits by stage and model from root invocation spans. It counts each span once, not again on its child model spans. Missing values are unavailable, and totals with missing or interrupted calls are partial. Each model call has its own timeout. Drafting uses the GitHub-hosted runner's six-hour job limit with no shorter overall deadline. The trace uploads after success or failure if the runner is still available. An in-flight call may have no exported span, and hard cancellation can prevent the upload.

Final writing, post-draft editing, and edit judgment follow the same bundled authoring guide that the patch includes. The guide is not collected as repository evidence. These stages also receive up to 24 KB of current workflow files to check whether PR CI already enforces a candidate requirement. Missing files and referenced check implementations are identified as limitations, not assumed to enforce rules.

By default, each manual run opens a ready-for-review PR from a fresh branch on `opentelemetrybot`'s fork for a nonempty patch against the current default-branch revision. Set the optional `preview` input to `true` for artifacts only, with no target writes. An empty patch produces no PR. Neither workflow searches for, updates, or blocks on other PRs. The publisher rejects paths outside the Copilot instruction files and requests Copilot review. It warns if it cannot confirm the request and never merges.

The publisher requests Copilot review before posting evidence comments. Citations that share a file and changed line appear in one inline comment, including when multiple candidates support the same rule. The PR description is a short summary without duplicate evidence links. Unchanged rules receive no evidence comment. If no changed-line anchor exists, a comment fails, or the request budget runs out, the run warns and keeps the evidence JSON artifact as fallback.

If a branch push or PR creation cannot be confirmed, check the run and bot fork before dispatching again. Publication does not recover or update a prior PR; a new attempt uses another fresh branch.

## Administrator setup

- Allow Actions to make [Copilot SDK requests billed to the organization](https://docs.github.com/en/copilot/how-tos/copilot-sdk/auth/server-to-server-tokens). No personal Copilot token is needed.
- Allow the `protected` environment to write the snapshot branch from `main`. Keep `main` protected from direct workflow pushes.
- To publish bot PRs, make `OPENTELEMETRYBOT_GITHUB_TOKEN` available to the `protected` environment. The token only goes to the publish step. The bot needs fork and PR permissions, not write access to target repositories.

Run the scanner and generator tests locally from `.github/scripts/copilot-review-instructions`:

```sh
python -m unittest discover -p 'test_*.py'
```
