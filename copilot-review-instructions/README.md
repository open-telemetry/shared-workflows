# Copilot review instructions

Maintainers can align a public OpenTelemetry repository's Copilot instructions with the shared authoring guide, or update its guidance using review evidence from merged PRs.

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

Run either workflow manually from `main` in `open-telemetry/shared-workflows`. If you lack write access here, ask a maintainer to run it.

### Align existing instructions with the authoring guide

Run [Generate Copilot review instructions](https://github.com/open-telemetry/shared-workflows/actions/workflows/copilot-review-instructions.yml) with the repository name. Generate does not use PR history or require collector enrollment.

```sh
gh workflow run copilot-review-instructions.yml \
  --repo open-telemetry/shared-workflows --ref main \
  -f repository=semantic-conventions-conformance
```

Generate installs the bundled authoring guide and reorganizes, reformats, or deduplicates existing instructions. It does not add requirements. It can remove or narrow requirements that applicable PR checks demonstrably enforce, with citations to the checks. Only `.github/copilot-instructions.md` and `*.instructions.md` files under `.github/instructions/` can change. It leaves `AGENTS.md` untouched.

### Update rules from a merge-date window

Run [Update Copilot review instructions](https://github.com/open-telemetry/shared-workflows/actions/workflows/copilot-review-instructions-incremental.yml) with the repository name and inclusive UTC merge dates in `YYYY-MM-DD` format. Start no earlier than the configured collection date and exclude today and yesterday. Wait for [complete evidence](./operations.md#evidence-requirements) for the window. If an addressed finding lacks a verified before-and-after example, Update skips it and links to the archived review in an Actions warning.

Each proposed edit starts from a verified human finding. One finding can support a review rule if it identifies a repository-specific expectation that applies to future changes. For local requirements, Update can instead clarify existing documentation or add a nearby comment. Every edit must describe a realistic future violation, its consequence, and what a reader would do differently. Update skips stale, generic, already documented, or demonstrably enforced guidance.

```sh
gh workflow run copilot-review-instructions-incremental.yml \
  --repo open-telemetry/shared-workflows --ref main \
  -f repository=semantic-conventions-conformance -f start=2026-10-01 -f end=2026-10-31
```

Update includes useful docs and comments in the same PR, even when no instruction changes are needed. It leaves the authoring guide unchanged.

### Review the output

By default, a nonempty patch opens a ready-for-review PR from a new branch on `opentelemetrybot`'s fork. The workflow requests Copilot review and tries to post evidence citations as inline comments. Neither workflow updates an existing PR or merges one. An empty patch opens no PR. Set `preview` to `true` to get the patch and evidence as run artifacts without publishing a PR.

Both workflows name and link to the Actions run in the PR description. Update PRs use the title **Update review guidance based on merged PRs** and list the inclusive UTC merge dates. Their description includes one bullet per retained edit with the motivating review link, what went wrong, and what following the guidance changes. The same finding can support more than one edit, so its review link can appear in more than one bullet.

When a proposed doc or comment only explains a subtle mechanism or workaround, Update drops the edit and lists the spot under **May be simpler to change than to document**, with the evidence link. These notes do not create issues, other PRs, or implementation changes. If no edits remain, the notes stay in the evidence artifact and no PR opens.

If the models disagree, the PR history records Astra's last proposal followed by Opus's final selection. The PR diff and inline citations reflect only the final selection.

Check the proposed edits against the inline citations before merging. Citations cover the whole rule or edit when GitHub supports commenting on the full range. Otherwise they point to a changed line. Update citations also explain why the edit belongs there. Use the run's evidence artifact for details and any citations that were not posted. If publication was not confirmed, check the run and bot fork before dispatching again.

See the [operations guide](./operations.md) for administrator setup, evidence collection and reassessment, and troubleshooting.
