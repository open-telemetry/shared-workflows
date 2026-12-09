# Contributing to shared-workflows

Thanks for your interest in improving the OpenTelemetry shared workflows. This repository hosts GitHub Actions workflows that other OpenTelemetry repositories can use without copying any files — workflows execute from this repo.

There are two ways to contribute:

1. **[Propose](#proposing-a-new-shared-workflow)** a new shared workflow.
2. **[Use](#using-a-shared-workflow)** an existing shared workflow in your repo.

## Proposing a new shared workflow

New workflows are welcome, and anyone in the OpenTelemetry community can propose one. Start with an issue describing what the workflow does, which repos would benefit, and how it would be configured. Once there is rough consensus, open a pull request adding the workflow.

### Two shapes of shared workflow

Shared workflows in this repo come in two shapes. Pick the one that fits your use case:

- **Reusable workflow** — a workflow that other repos call directly via [`uses:`](https://docs.github.com/en/actions/using-workflows/reusing-workflows). The workflow runs in the *calling* repository's context. Example: [`zizmor.yml`](./.github/workflows/zizmor.yml).
- **Centrally-executed workflow** — a workflow that runs *from this repo* and accesses target repositories via the GitHub API. It can use an opt-in list like the [pull request dashboard](./pull-request-dashboard/) or discover eligible repositories automatically like the [GitHub Actions queue collector](./github-actions-queue/).

> Workflows that this repo runs only for its own checks (such as [`codeql.yml`](./.github/workflows/codeql.yml)) are **not** shared. They have no companion docs folder.

### Layout

> [GitHub Actions only discovers workflow files directly under `.github/workflows/`](https://docs.github.com/en/actions/writing-workflows/about-workflows). YAML files in subdirectories are silently ignored and will not run. **All workflow YAML must therefore live flat in `.github/workflows/`.**
>
> Each shared workflow gets a companion **docs folder at the repo root** for its consumer-facing `README.md`. If a single logical workflow ships multiple YAML files, group them by **filename prefix** (e.g. `pull-request-dashboard*.yml`).

#### Reusable workflow (`uses:`-style)

```
<workflow-name>/
  README.md                                # consumer docs (at repo root)

.github/workflows/
  <workflow-name>.yml                      # the reusable workflow (must live here)
```

Callers reference the workflow at its real location, e.g.:

```yaml
uses: open-telemetry/shared-workflows/.github/workflows/<workflow-name>.yml@<sha-or-tag>
```

#### Centrally-executed workflow

The consumer-facing `README.md` lives in a root folder named after the workflow. The scripts and workflow YAML files stay under `.github/`. For opt-in workflows, put `repositories.json` alongside the scripts.

```
<workflow-name>/
  README.md                          # consumer docs (at repo root)

.github/
  workflows/
    <workflow-name>.yml              # main YAML (one or more, prefix-grouped)
    <workflow-name>-<other>.yml      # sibling YAMLs for the same workflow
  scripts/
    <workflow-name>/
      repositories.json              # only for opt-in workflows
      <workflow scripts...>          # flat, no scripts/ subfolder
```

Each opt-in workflow must have its own `repositories.json`. Adding a repository to that list does not enroll it in any other workflow.

### The workflow's README

Write the workflow README for the people who use the workflow, and link to separate docs for maintainer detail. See [`.github/instructions/readme.instructions.md`](.github/instructions/readme.instructions.md) for what a README must cover.

### Code ownership

To be listed as a code owner of a workflow, you must be an **approver or maintainer of an existing OpenTelemetry SIG**. This keeps every shared workflow accountable to an active part of the project. See the [OpenTelemetry membership guide](https://github.com/open-telemetry/community/blob/main/guides/contributor/membership.md) for the definitions of approver and maintainer.

If you are not yet an approver or maintainer, you can still propose and contribute a workflow — you will just need a SIG approver or maintainer to co-own it. In the same pull request, add `CODEOWNERS` entries for all of the workflow's paths. For example, for a centrally-executed workflow:

```
<workflow-name>/**                       @open-telemetry/<sig>-approvers @co-owner
.github/scripts/<workflow-name>/**       @open-telemetry/<sig>-approvers @co-owner
.github/workflows/<workflow-name>.yml    @open-telemetry/<sig>-approvers @co-owner
.github/workflows/<workflow-name>-*.yml  @open-telemetry/<sig>-approvers @co-owner
```

### Adding your workflow to the catalog

When you add a new workflow, also add a row to the workflows table in the [main README](./README.md) so people can find it.

## Using a shared workflow

Find the workflow in the [catalog](./README.md#workflows) and follow its README to call it or opt in. Workflows marked **Automatic** need no setup in the target repository.

## Release process

Releases are cut by maintainers and approvers. Each release is an annotated semver tag (`vMAJOR.MINOR.PATCH`) plus a GitHub Release with auto-generated notes. Consumers that pin a shared workflow to a tag (`uses: ...@<sha-or-tag>`) pick up changes by moving to a newer release.

### Cutting a release

1. Make sure everything you want in the release has merged to `main`.
2. Run the [Release workflow](https://github.com/open-telemetry/shared-workflows/actions/workflows/release.yml) from the `main` branch (the workflow refuses to run from any other ref) and choose the semver bump:
   - `patch` — backwards-compatible fixes.
   - `minor` — new workflows or backwards-compatible features. This is the default.
   - `major` — breaking changes to a workflow's inputs, secrets, or behavior.
3. The workflow computes the next version from the latest `v*.*.*` tag, pushes an annotated tag at the current `main` commit, and publishes a GitHub Release marked as latest.

Release notes are generated from merged pull requests, so write clear PR titles. Bot authors (Dependabot, Renovate, GitHub Actions) are excluded via [`.github/release.yml`](./.github/release.yml).

## Maintainers and reviews

Pull requests are reviewed by the maintainers and approvers listed in the [README](./README.md). All paths currently default to `@open-telemetry/shared-workflows-approvers` via [`CODEOWNERS`](./.github/CODEOWNERS). To add or change ownership of a specific workflow, open a pull request updating `CODEOWNERS` with the workflow's paths and the SIG-affiliated owners.

## Getting help

If you are unsure where to start, open an issue describing what you are trying to do, and a maintainer will help point you in the right direction.
