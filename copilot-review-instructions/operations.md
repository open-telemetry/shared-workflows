# Operating the Copilot review instruction workflows

See the [README](./README.md) to enroll a repository or run Generate or Update.

## Evidence requirements

Before dispatching Update, confirm the published snapshot has complete capture for the selected UTC merge dates, required review roots, and current assessments for eligible human reviews. The [collector workflow](https://github.com/open-telemetry/shared-workflows/actions/workflows/copilot-review-instructions-collector.yml) reports coverage before publication. Check that the repository's snapshot was accepted; a rejected repository can still have its previous records on the branch. Generate does not read this snapshot.

Do not hand-edit `otelbot/copilot-review-instructions-data` or write to the previous archive to fill a gap. Reassess legacy evidence before dispatching. To investigate an addressed finding skipped for missing source verification, follow the archived review thread link in the Actions warning. Keep trace artifacts separate from the published snapshot.

Update includes up to 2,000 characters of the review comment and up to 2,000 characters per source quote. The collector uses the higher quote limit for new assessments without regenerating existing ones. Once the collector publishes a quote longer than 900 characters, keep the updated snapshot reader when rolling back the collector. Older readers reject that snapshot.

### Reassess a staged snapshot

Use `scorecard.py load-data` to load `archive.sqlite3` into a separate local directory. Pass that directory to `collect_hosted.py reassess --work` with the dates to check. Resume by rerunning only `reassess` against the same local copy. Use `--max-assessments 0` to check coverage without making model calls.

Check staged coverage before deploying evidence changes. Deploy the collector and Update together on `main`, then wait for the collector to publish current assessments before running Update for a historical window.

## Publication

Before merging a generated PR, check the changed rules against their citations. Use the evidence JSON artifact if citations did not appear in inline comments. The workflow keeps the patch, evidence JSON, and trace artifacts for up to 14 days. For an incremental update, also verify that unrelated rules and scopes remain intact.

Astra and Opus start in separate checkouts of the same pinned revision. They use Copilot's built-in file tools, without shell, network, or Git tools. The workflow builds the patches and passes each peer patch and its evidence as read-only files. If neither accepts a peer patch unchanged after three rounds, Opus must explicitly select or discard the final draft.

Malformed JSON, malformed citations, edits that do not match the captured patch, and unaccounted review findings share one repair attempt per turn. The model must keep the checkout unchanged and preserve its action when the original response parsed. The workflow rechecks the repaired response, including its evidence; another failure stops publication. SDK errors, timeouts, and public-data failures do not receive this repair attempt. The Actions summary reports model usage, and the run's trace artifact can help diagnose failed drafting.

Drafts, peer reviews, and evidence repairs share the generation job's 180-minute limit. There is no separate per-turn timeout.

The publisher applies each patch to the pinned commit, even if the default branch advances. When the models disagree and the selection is nonempty, the first commit records Astra's last proposal and the second replaces its tree with Opus's selection. The second patch is not applied on top of the first. Both patches must pass the publisher's checks because both are visible in Git history.

The agents inspect actual test assertions and PR check applicability as needed. Uninspected coverage remains unknown. Maintainers review docs and comment changes in Update, including any unintended executable changes. The publisher checks for public data but does not classify the patch as prose or comments.

If a branch push or PR creation cannot be confirmed, inspect the run, the bot fork, and the target's PRs before dispatching again. Another dispatch uses a fresh branch and won't recover a PR that already exists.

## Administrator setup

- Allow Actions to make [Copilot SDK requests billed to the organization](https://docs.github.com/en/copilot/how-tos/copilot-sdk/auth/server-to-server-tokens). No personal Copilot token is needed.
- Allow the `protected` environment to write the snapshot branch from `main`. Keep `main` protected from direct workflow pushes.
- To publish bot PRs, set `OPENTELEMETRYBOT_GITHUB_TOKEN` as an organization or repository Actions secret, or as a secret in the `protected` environment. Both manual workflows forward the secret to the reusable workflow. Only the protected publish job reads it and stops before checkout if it is missing. Preview runs and empty patches do not need the token. The bot needs fork and PR permissions, not write access to target repositories.
