# Incremental Copilot review instructions

This manual workflow adds or updates Copilot instruction rules from addressed human inline findings on PRs merged within an inclusive UTC date window. Each change must originate from at least one finding in that window and include paired reviewed and fixed code evidence. It does not mine older reviews.

The workflow shares the [existing collector and drafting pipeline](../copilot-review-instructions/) with the full generator. Current code, guides, and instructions establish generality, scope, and exceptions, but cannot originate an incremental change without an in-window human finding. One finding with comparable current code or guidance can support a rule. Independent findings can also establish a pattern. The generator skips one-off fixes, duplicate rules, and requirements already enforced by applicable PR CI.

## Enrollment

Add your public OpenTelemetry repository to [this workflow's opt-in list](../.github/scripts/copilot-review-instructions-incremental/repositories.json). Use the repository name without the owner. Each entry requires a boolean `publish_instructions`:

```json
{
  "repositories": {
    "semantic-conventions-conformance": {"publish_instructions": true}
  }
}
```

Use `true` to allow ready-for-review bot PRs. Use `false` to collect evidence and retain patches as artifacts only. Enrollment is independent of the full generator. The existing collector reads the union of both lists; no second collector or snapshot is created. Collection begins at the earliest configured `start` date across the lists. The incremental list initially has no enrolled repositories.

Follow the [shared administrator setup](../copilot-review-instructions/README.md#administrator-setup) before enabling publication.

## Dispatch

Dispatch [Update Copilot review instructions](https://github.com/open-telemetry/shared-workflows/actions/workflows/copilot-review-instructions-incremental.yml) from `main`:

```sh
gh workflow run copilot-review-instructions-incremental.yml \
  --repo open-telemetry/shared-workflows \
  -f repository=semantic-conventions-conformance \
  -f start=2026-10-01 -f end=2026-10-31
```

`start` and `end` are inclusive PR **merge dates**, not review publication dates. Use `YYYY-MM-DD` in UTC, no earlier than this workflow's configured `start`. Today and yesterday are unsettled and cannot be selected. Set the optional `preview` input to `true` to retain artifacts without publishing, even for a repository with publishing enabled.

The generator analyzes every eligible addressed human finding in the window. It stops with an incomplete-collection error if capture days are unconfirmed, eligible human reviews lack completed assessments, or an addressed finding lacks paired evidence. Wait for the existing collector to complete that window before retrying. A completed window with no useful supported changes produces an empty patch and no PR.

## What can change

The patch may add a standalone rule or replace an existing rule in place without changing its scope or losing valid requirements. It preserves unrelated text, headings, frontmatter, and existing instruction files. It cannot make standalone deletions, unrelated rewrites, scope changes, or replace the instruction-authoring guide. The publisher independently reconstructs the evidenced edits before accepting an incremental patch.

Both workflows use the same evidence standard, authoring guide, scope and CI checks, and publisher. Unlike incremental mode, the full workflow rebuilds the complete instruction set and may originate candidates from documented guidance without a review finding.

For a nonempty patch with publishing enabled, the bot opens a ready-for-review PR from a fresh branch on its fork. It does not inspect, update, or block on any previous PR. The description contains a short summary. Evidence appears only in one inline comment per added or updated rule on its changed lines. If anchoring or commenting fails, the run warns and retains the evidence artifact as fallback. Patches and exact citations remain in Actions artifacts for seven days. The workflow requests Copilot review and never merges.
