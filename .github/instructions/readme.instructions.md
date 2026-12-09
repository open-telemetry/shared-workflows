---
applyTo: "README.md,*/README.md"
---

# README content

## Repository README

- The root README introduces the repository and links to the shared workflows so readers can
  find the one they need.

## Workflow READMEs

- Explain what the workflow does.
- State who can use the workflow. For automatic collection, say which repositories are covered.
- Tell readers where to find the results.
- When setup is required, show the shortest working example. Include a `uses:` snippet with
  required inputs and secrets for a reusable workflow, or a minimal `repositories.json` entry
  for an opt-in workflow.
- State the permissions readers need to set up or use the workflow.
- Describe the settings users can change and their defaults.
- Call out actions the workflow takes in target repositories, such as posting comments or closing PRs.
- Keep behavior that changes what users should do, such as when a successful run has only queued
  work rather than finished it.
- Put implementation details, state formats, deployment, troubleshooting, and recovery in linked
  reference or operations docs, not the README.
