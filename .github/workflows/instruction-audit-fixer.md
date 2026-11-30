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
sandbox:
  agent:
    version: v0.29.21
    checksums-sha256: 322c4b494c42174384f2879ab536c62e1291500396b0f16e3400105e4b4c770d
engine:
  id: copilot
  model: gpt-6.1-sol
  env:
    BASH_ENV: ${{ env.INSTRUCTION_AUDIT_SHELL_INIT }}
---

Follow the task in `/tmp/gh-aw/agent/task.txt`.
Write the requested JSON to `/tmp/gh-aw/agent/result.json`, then call `noop`.
Do not write to GitHub.
