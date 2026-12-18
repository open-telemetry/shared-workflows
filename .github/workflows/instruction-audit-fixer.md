---
name: Instruction audit fixer
on:
  roles: all
  workflow_call:
    inputs:
      snapshot:
        required: true
        type: string
      repository:
        required: true
        type: string
      phase:
        required: true
        type: string
inlined-imports: true
timeout-minutes: 30
imports:
  - shared/instruction-audit-worker.md
permissions:
  contents: read
  copilot-requests: write
sandbox:
  agent:
    version: v0.29.24
    checksums-sha256: d6f68b0cd777e74f2aa4c12703c1c808996dd883f4f9822bc4e316d703ffbc74
engine:
  id: copilot
  model: gpt-6.3-astra
  args: [--reasoning-effort, high]
checkout:
  repository: ${{ inputs.repository }}
  ref: ${{ inputs.snapshot }}
  pull-request: false
---

Follow the task in `/tmp/gh-aw/agent/task.txt`.
Write the requested JSON to `/tmp/gh-aw/agent/result.json`, then call `noop`.
Do not write to GitHub.
