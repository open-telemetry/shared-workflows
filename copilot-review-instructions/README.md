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

Each run checks today and yesterday first, then fills up to three unconfirmed days per repo from newest to oldest. It uses any remaining backfill slots to retry days with rejected records, oldest attempt first. The run can make up to 180 GitHub API requests. GitHub API calls, Git evidence commands and model requests share a 25-minute deadline so completed work can be saved before the 45-minute Actions job timeout. Evidence is prepared on demand. There is no default cap on the number of PRs prepared or assessed; manual dispatch can cap preparation attempts, assessment attempts, or Copilot requests for that run.

Assessments prioritize the latest merges in each repo. After the first untried PR, the collector tries the oldest deferred PR. If more untried PRs are queued, that early retry gets up to five minutes. If its time runs out, the collector works through the untried PRs before resuming the retry with any time left. Resuming within the same run reuses completed steps and does not count against the PR attempt limits again. Invalid JSON and unknown classification or duplicate-link IDs get one retry. Large PRs are classified in batches of at most 25 threads, with a PR-wide pass to identify duplicate findings.

The snapshot saves accepted prepared evidence, but not partial model judgments. A retry in a later run starts the model assessment over, so an assessment that needs more time than a single run can give it will not complete.

Run summaries distinguish capture coverage for settled UTC days from assessment coverage for collected eligible PRs. They show assessment attempts and completions, Copilot request counts, the oldest pending PR's merge time and age by repository, and records withheld by publication checks. Coverage describes the collection result before publication; if a repository snapshot is rejected, the summary names the repository and the published snapshot retains its previous records.

The workflow owns the `otelbot/copilot-review-instructions-data` branch. Its first run loads a pinned snapshot of the previous archive as a seed. Subsequent runs read and replace the shared-workflows snapshot with a lease on its previous revision. Do not publish to the old archive or hand-edit the new branch. The archive stores public review text, code excerpts and validated outcomes so older assessments can still be used if the originals change. Newly published records go through the secret check; model explanations and intermediate judgments are not published.

Before saving or assessing evidence, the collector replaces literal URL credentials in code excerpts, root review comments and replies with placeholders. It recognizes HTTP and HTTPS schemes regardless of capitalization. It keeps already-redacted URLs distinguishable from URLs it redacted. The publication checks still apply to the resulting records and reject credentials the redactor cannot handle.

The collector warns and skips PR records and prepared evidence that fail the publication checks without failing the run for those records alone. It saves the rest of the batch and retries skipped PR records without marking their merge days complete. A repository's capture or author lookup error does not stop collection for other repositories. If a repository's combined metadata cannot be published, the run reports a failure, keeps that repository's previous snapshot, and publishes the other repositories' progress.

## Generate or update Copilot instructions

Both generators verify a change between the exact cited review and merge revisions before rendering an excerpt. They use archived snapshots or comparisons that cover those revisions and consult Git when the archive cannot prove the change. A cited intermediate commit alone does not prove that a fix survived to merge. If Git verifies a change with no usable text excerpt, such as adding or removing an empty file, the generators pass it to drafting as a file-change summary. If the citations name different paths, Git must verify a rename between those paths.

Duplicate comments and follow-ups to the same fix count once. One-off fixes, duplicate rules, and requirements already enforced by applicable PR CI are omitted.

Both workflows run only on manual dispatch from `main`. The target must be a public OpenTelemetry repository with complete evidence in the shared snapshot for the selected window. No separate opt-in is needed. If evidence is missing, add the repository to the collector list if needed and wait for backfill. Both workflows stop with an incomplete-collection error if any selected merge day is unconfirmed or eligible human reviews lack completed assessments. An addressed finding without paired review/fix evidence is skipped with a warning that names the comment and whether the pair was unchanged or unverifiable.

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

The patch may add a standalone rule or revise an overlapping existing rule without changing its scope. A revision starts from the existing rule and keeps its valid requirements, conditions, exceptions, and examples while folding in the new finding; it changes an example only when the finding shows the example is wrong or incomplete. Added rules use prose and inline code, without fence markers or HTML comments. The run and the publisher both reject a revision that leaves a fence or comment open, splits into more than one rule, or changes any other rule. The publisher reconstructs the evidenced edits to reject unrelated changes. The run also rejects additions that would land inside an unclosed Markdown example. The authoring guide stays untouched.

### Drafting and publishing

GPT-6.2 Sol Max drafts and judges edits from Claude Opus 5.5 High. The drafting model names path-scoped files after what their rules govern and reuses a current file's name when it applies to the same paths. If a proposed name is invalid or duplicated, the model's name is replaced with one derived from the paths. The run retains the patch and its citations for seven days.

Final writing, post-draft editing, and edit judgment follow the same bundled authoring guide that the patch includes. The guide is not collected as repository evidence. These stages also receive up to 24 KB of current workflow files to check whether PR CI already enforces a candidate requirement. Missing files and referenced check implementations are identified as limitations, not assumed to enforce rules.

By default, each manual run opens a ready-for-review PR from a fresh branch on `opentelemetrybot`'s fork for a nonempty patch against the current default-branch revision. Set the optional `preview` input to `true` for artifacts only, with no target writes. An empty patch produces no PR. Neither workflow searches for, updates, or blocks on other PRs. The publisher rejects paths outside the Copilot instruction files and requests Copilot review. It warns if it cannot confirm the request and never merges.

Evidence appears in one inline comment per added or updated rule, anchored to a changed line in that rule. The PR description is a short summary without duplicate evidence links. Unchanged rules receive no evidence comment. If no changed-line anchor exists or a comment fails, the run warns and keeps the evidence JSON artifact as fallback.

If a branch push or PR creation cannot be confirmed, check the run and bot fork before dispatching again. Publication does not recover or update a prior PR; a new attempt uses another fresh branch.

## Administrator setup

- Allow Actions to make [Copilot SDK requests billed to the organization](https://docs.github.com/en/copilot/how-tos/copilot-sdk/auth/server-to-server-tokens). No personal Copilot token is needed.
- Allow the `protected` environment to write the snapshot branch from `main`. Keep `main` protected from direct workflow pushes.
- To publish bot PRs, make `OPENTELEMETRYBOT_GITHUB_TOKEN` available to the `protected` environment. The token only goes to the publish step. The bot needs fork and PR permissions, not write access to target repositories.

Run the scanner and generator tests locally from `.github/scripts/copilot-review-instructions`:

```sh
python -m unittest discover -p 'test_*.py'
```
