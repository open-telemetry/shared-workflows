# Copilot review instructions

The collector gathers review evidence from merged PRs in enrolled public OpenTelemetry repositories. Maintainers can use that evidence to generate or update Copilot review instructions in their repository.

## Collect review evidence

Add the repository name, without the `open-telemetry/` prefix, to [the collector's `repositories.json`](../.github/scripts/copilot-review-instructions/repositories.json):

```json
{
  "start": "2026-01-01",
  "repositories": ["semantic-conventions-conformance"]
}
```

Keep the configured UTC start date and the other repository entries. The hourly collector fills in evidence on or after that date. Enrollment does not schedule instruction updates or open PRs. Removing a repository stops collection but does not delete its evidence.

## Generate or update Copilot instructions

Run either workflow manually from `main` in `open-telemetry/shared-workflows`. If you lack write access here, ask a maintainer to run it. Wait for [complete evidence](./operations.md#evidence-requirements) for the selected window. The run stops if a day is unconfirmed, a required review root is missing, or an eligible human review lacks a current assessment.

If an addressed finding lacks a verified before-and-after example, the workflow skips it and continues. An Actions warning links to the archived review thread.

### Generate the initial set or rebuild it

Run [Generate Copilot review instructions](https://github.com/open-telemetry/shared-workflows/actions/workflows/copilot-review-instructions.yml) with the repository name. By default, it uses evidence from the configured collection start through two UTC days before dispatch. Set either optional `start` or `end` input to narrow the inclusive UTC merge-date window. Use `YYYY-MM-DD`; an omitted bound keeps its default.

```sh
gh workflow run copilot-review-instructions.yml \
  --repo open-telemetry/shared-workflows --ref main \
  -f repository=semantic-conventions-conformance -f start=2026-07-01
```

Generate replaces `.github/copilot-instructions.md` and the `*.instructions.md` files under `.github/instructions/`. It can delete hand-written files it does not recreate. Review the deletions and carry forward any rules you want to keep. It leaves `AGENTS.md` untouched.

### Update rules from a merge-date window

Run [Update Copilot review instructions](https://github.com/open-telemetry/shared-workflows/actions/workflows/copilot-review-instructions-incremental.yml) with the repository name and inclusive UTC merge dates in `YYYY-MM-DD` format. Start no earlier than the configured collection date and exclude today and yesterday. Update leaves instruction files it does not propose changing in place. Each addressed finding can support a durable review instruction, a small clarification in existing documentation, a nearby explanatory comment, or no change.

```sh
gh workflow run copilot-review-instructions-incremental.yml \
  --repo open-telemetry/shared-workflows --ref main \
  -f repository=semantic-conventions-conformance -f start=2026-10-01 -f end=2026-10-31
```

Update includes useful docs and comments in the same PR, even when no instruction changes are needed. The model prefers focused clarifications at existing homes. Maintainers review the resulting patch; the workflow does not enforce paragraph boundaries, comment syntax, or comment-only changes. If no edit is needed, it opens no PR.

### Review the output

By default, a nonempty patch opens a ready-for-review PR from a new branch on `opentelemetrybot`'s fork. The workflow requests Copilot review and tries to post evidence citations as inline comments. Neither workflow updates an existing PR or merges one. Set `preview` to `true` to get the patch and evidence as run artifacts without publishing a PR.

Check the proposed edits against the inline citations before merging. An incremental PR explains why each edit belongs in its chosen destination and links its originating review. Use the run's evidence artifact for detailed evidence and any citations that were not posted. If publication was not confirmed, check the run and bot fork before dispatching again.

See the [operations guide](./operations.md) for administrator setup, evidence collection and reassessment, and troubleshooting.
