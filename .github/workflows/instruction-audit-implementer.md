---
name: Instruction audit follow-up implementer
on:
  roles: all
  workflow_call:
    inputs:
      snapshot:
        required: true
        type: string
      slot:
        required: true
        type: string
      phase:
        required: true
        type: string
inlined-imports: true
timeout-minutes: 30
concurrency:
  group: instruction-audit-worker-${{ github.run_id }}-${{ inputs.phase }}-${{ inputs.slot }}
  job-discriminator: ${{ inputs.slot }}
imports:
  - shared/instruction-audit-worker.md
  - shared/instruction-audit-development.md
permissions:
  contents: read
  copilot-requests: write
engine:
  id: copilot
  model: gpt-6.1-sol
  args: [--reasoning-effort, high]
pre-agent-steps:
  - name: Install the validated original fix for this slot
    env:
      AUDIT_SLOT: ${{ inputs.slot }}
    run: |
      [[ "$AUDIT_SLOT" =~ ^[1-4]$ ]]
      install "$RUNNER_TEMP/instruction-audit-tasks/$AUDIT_SLOT.patch" /tmp/gh-aw/agent/base.patch
      rm -f "$RUNNER_TEMP/instruction-audit-tasks/"{1,2,3,4}.patch
---

Follow the task in `/tmp/gh-aw/agent/task.txt` and the
repository's development guidance. Do not write to GitHub.

Write the requested JSON to `/tmp/gh-aw/agent/result.json`,
then call `noop`.
