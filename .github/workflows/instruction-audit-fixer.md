---
name: Instruction audit fixer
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
  job-discriminator: ${{ format('{0}-{1}', github.run_id, inputs.slot) }}
imports:
  - shared/instruction-audit-worker.md
  - shared/instruction-audit-development.md
permissions:
  contents: read
  copilot-requests: write
engine:
  id: copilot
  model: gpt-6.1-sol
---

Follow the task in `/tmp/gh-aw/agent/task.txt`.
Write the requested JSON to `/tmp/gh-aw/agent/result.json`, then call `noop`.
Do not write to GitHub.
