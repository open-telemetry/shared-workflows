# Copilot review instructions

The collector assesses inline review findings on merged PRs in opted-in public OpenTelemetry repositories. A finding is addressed if the issue shown in the reviewed revision is gone at merge. The instruction generator uses addressed human findings as examples. The collector skips assessments for bot-authored PRs.

## Collect review evidence

Add an entry under `repositories` in [the opt-in list](../.github/scripts/copilot-review-instructions/repositories.json). Use the repository name without the `open-telemetry/` prefix. For example, a `repositories` object with one entry looks like this:

```json
{
  "semantic-conventions-conformance": {"publish_instructions": false}
}
```

Each entry requires a boolean `publish_instructions`. Use `false` to collect evidence and keep generated patches as Actions artifacts. Use `true` to also allow the bot to open or update draft PRs.

Collection starts at the configured UTC date, initially January 1, 2026, and runs at minute 43 of every hour or by dispatching [Collect evidence for Copilot review instructions](https://github.com/open-telemetry/shared-workflows/actions/workflows/copilot-review-instructions-collector.yml). Removing a repository stops collection without deleting its existing evidence.

Each run checks today and yesterday first, then fills up to three unconfirmed days per repo from newest to oldest. It uses any remaining backfill slots to retry days with rejected records, oldest attempt first. The run can make up to 180 GitHub API requests. GitHub API calls, Git evidence commands and model requests share a 25-minute deadline so completed work can be saved before the 45-minute Actions job timeout. Evidence is prepared on demand. There is no default cap on the number of PRs prepared or assessed; manual dispatch can cap preparation attempts, assessment attempts, or Copilot requests for that run.

Assessments prioritize the latest merges in each repo. After the first untried PR, the collector tries the oldest deferred PR. If more untried PRs are queued, that early retry gets up to five minutes. If its time runs out, the collector works through the untried PRs before resuming the retry with any time left. Resuming within the same run reuses completed steps and does not count against the PR attempt limits again. Invalid JSON and unknown classification or duplicate-link IDs get one retry. Large PRs are classified in batches of at most 25 threads, with a PR-wide pass to identify duplicate findings.

The snapshot saves accepted prepared evidence, but not partial model judgments. A retry in a later run starts the model assessment over, so an assessment that needs more time than a single run can give it will not complete.

Addressed assessments also have versioned fix-example sidecars keyed to the unchanged assessment and evidence digests. Each example stores the concrete change, original assessment citations, exact reviewed and merged paths and revisions, and either archived file contents or verified Git blob identities. Example collection does not rescore reviews. It gets up to five minutes before assessment work and uses any time left afterward. It saves each completed thread separately, so a later run resumes without reconstructing accepted examples. PRs interrupted by the deadline or a temporary Git failure move behind untried PRs on the next run.

Commits GitHub definitively no longer serves are saved as unverifiable unless archived snapshots still prove a change. If a verified Git diff is not UTF-8, the collector saves a file-change summary instead of a text excerpt. Rejected new examples stay pending without blocking other findings. A per-PR backfill error leaves that PR deferred and reports a run failure, but collection continues. Export reports and skips invalid local example sidecars, retaining any valid published copy and publishing other accepted progress.

Run summaries distinguish capture coverage for settled UTC days from assessment coverage for collected eligible PRs. They show assessment attempts and completions, Copilot request counts, the oldest pending PR's merge time and age by repository, and records withheld by publication checks. Coverage describes the collection result before publication; if a repository snapshot is rejected, the summary names the repository and the published snapshot retains its previous records.

The workflow owns the `otelbot/copilot-review-instructions-data` branch. Its first run loads a pinned snapshot of the previous archive as a seed. Subsequent runs read and replace the shared-workflows snapshot with a lease on its previous revision. Do not publish to the old archive or hand-edit the new branch. The archive stores public review text, code excerpts and validated outcomes so older assessments can still be used if the originals change. Newly published records go through the secret check; model explanations and intermediate judgments are not published.

Before saving or assessing evidence, the collector replaces literal URL credentials in code excerpts, root review comments and replies with placeholders. It recognizes HTTP and HTTPS schemes regardless of capitalization. It keeps already-redacted URLs distinguishable from URLs it redacted. The publication checks still apply to the resulting records and reject credentials the redactor cannot handle.

The collector warns and skips PR records and prepared evidence that fail the publication checks without failing the run for those records alone. It saves the rest of the batch and retries skipped PR records without marking their merge days complete. A repository's capture or author lookup error does not stop collection for other repositories. If a repository's combined metadata cannot be published, the run reports a failure, keeps that repository's previous snapshot, and publishes the other repositories' progress.

## Generate Copilot instructions

The generator consumes saved fix examples without looking up historical code in Git. The collector verifies changes against archived snapshots or exact review and merge revisions. It ranks verified cited renames alongside other changes. To verify an uncited rename, the reviewed and merged text files must exactly match the cited fix's before and after blobs. If Git verifies a change with no usable text excerpt, such as adding or removing an empty file, the saved example contains a file-change summary.

Generation covers the configured collection start through two UTC days before dispatch. It stops if any selected merge day is unconfirmed, eligible human reviews lack completed assessments, or an addressed finding lacks a verified fix example. The error distinguishes a missing example, including older snapshots awaiting backfill, from an unchanged cited pair or an attempted but unverifiable pair.

The generator treats checked-in Copilot instructions as repository guidance. It can retain a rule they explicitly state without finding the same rule in another source. It honors the existing `applyTo` patterns when it cites a scoped instruction. New requirements or broader coverage still need independent support from another repository guide or two addressed PRs.

The patch replaces the full set: `.github/copilot-instructions.md` and any `*.instructions.md` files under `.github/instructions/`. It deletes files the draft doesn't recreate, including hand-written ones. It leaves `AGENTS.md` unchanged. Review the deletions and carry over any rules you want to keep before applying or merging the patch.

Dispatch [Generate Copilot review instructions](https://github.com/open-telemetry/shared-workflows/actions/workflows/copilot-review-instructions.yml) with one input:

```sh
gh workflow run copilot-review-instructions.yml \
  --repo open-telemetry/shared-workflows -f repository=semantic-conventions-conformance
```

The target must be public and opted in to collection. The generator requires at least two paired examples from addressed human findings. GPT-6.2 Sol Max drafts and judges edits from Claude Opus 5.5 High. The drafting model names each path-scoped instruction file after what its rules govern, and reuses a current file's name when that file applies to the same paths. If a proposed name is invalid or duplicated, that file is named after its paths instead. The draft includes the path-scoped authoring guide. The run retains the patch and its citations for seven days.

Final writing, post-draft editing, and edit judgment follow the same bundled authoring guide that the patch includes. The guide is not collected as repository evidence. These stages also receive up to 24 KB of current workflow files to check whether PR CI already enforces a candidate requirement. Missing files and referenced check implementations are identified as limitations, not assumed to enforce rules.

Collection does not opt a repository in to bot PRs. Until `publish_instructions` is `true`, the run previews the publishing decision and makes no target writes. After enabling it, a nonempty patch against the current default-branch revision can open a draft from `opentelemetrybot`'s fork. The publisher rejects any patch that changes paths outside the Copilot instruction files. An existing managed draft can be updated if its head still matches the last generated commit. Publishing stops if another instruction PR is open, the bot branch has manual changes, or the most recently opened managed PR was closed without merging. The workflow requests Copilot review and reports a warning if the request cannot be confirmed. It does not merge.

If the bot pushes the draft branch but the PR write fails, retry the publish job. The bot uses a temporary ref on its fork to finish that exact update. Do not edit the recovery ref or the ownership marker in the PR body.

### Backfill examples locally

From `.github/scripts/copilot-review-instructions`, load a local snapshot copy and backfill an inclusive UTC merge-date window without model calls or publication:

```sh
python scorecard.py load-data --archive local/archive.sqlite3
python fix_examples.py --archive local/archive.sqlite3 --git-root local/git \
  --repo open-telemetry/semantic-conventions-conformance \
  --start 2026-10-15 --end 2026-11-15
```

Repeat the second command to resume. `--work-seconds` bounds each attempt, and `--repo` can be repeated. The JSON report lists unresolved thread URLs and distinguishes missing work from saved `unchanged` or `unverifiable` results. A paused or incomplete backfill exits nonzero. `--retry-unverifiable` explicitly retries saved unverifiable results; ordinary reruns leave them alone. Existing verdicts and prepared evidence stay unchanged.

Deploy the collector and generator together on `main`, then let the collector publish the new sidecars before generating instructions against older evidence. Local backfill never updates the live snapshot. Do not copy its database or hand-publish its records to the collector branch.

## Administrator setup

- Allow Actions to make [Copilot SDK requests billed to the organization](https://docs.github.com/en/copilot/how-tos/copilot-sdk/auth/server-to-server-tokens). No personal Copilot token is needed.
- Allow the `protected` environment to write the snapshot branch from `main`. Keep `main` protected from direct workflow pushes.
- Before enabling bot publishing, make `OPENTELEMETRYBOT_GITHUB_TOKEN` available to the `protected` environment. The token only goes to the publish step. The bot needs fork and PR permissions, not write access to target repositories. Confirm the review request with the bot on an opted-in pilot before expanding.

Run the scanner and generator tests locally from `.github/scripts/copilot-review-instructions`:

```sh
python -m unittest discover -p 'test_*.py'
```
