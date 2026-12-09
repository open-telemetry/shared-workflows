---
applyTo: "*/operations.md"
---

# Workflow operations

- Document operational constraints that aren't clear from the workflow YAML or scripts. Omit
  walkthroughs of routine behavior that the code already explains.
- State which actions require operator approval.
- State what must be verified in the live system before acting.
- State required ordering. For example, wait for the pull request dashboard's webhook bridge
  to deploy in paused mode before pausing dashboard execution in GitHub Actions.
- State what data must be preserved during recovery.
- State when a rollback is unsafe.
