---
applyTo: "*/operations.md"
---

# Workflow operations

- Document operational constraints that aren't clear from the workflow YAML or scripts. Omit
  walkthroughs of routine behavior that the code already explains.
- Document one-time setup outside the repository, such as GitHub App permissions,
  environment secrets, and repository settings.
- If an action requires operator approval, say so.
- If something must be verified in the live system before acting, say what.
- If steps must happen in a particular order, state the order. For example, wait for the
  pull request dashboard's webhook bridge to deploy in paused mode before pausing dashboard
  execution in GitHub Actions.
- If recovery can lose data, state what must be preserved.
- If a rollback can be unsafe, state when.
