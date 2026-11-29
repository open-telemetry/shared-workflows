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
  job-discriminator: ${{ inputs.slot }}
imports:
  - shared/instruction-audit-worker.md
permissions:
  contents: read
  copilot-requests: write
engine:
  id: copilot
  model: gpt-6.1-sol
checkout:
  ref: ${{ inputs.snapshot }}
  pull-request: false
network:
  allowed:
    - defaults
    - github
    - bazel
    - dart
    - dotnet
    - elixir
    - go
    - java
    - kotlin
    - node
    - php
    - python
    - rust
    - swift
    - https://opentelemetry.io
---

Read `/tmp/gh-aw/agent/task.txt`. Fix the reported finding only. Follow the repository's normal development instructions for editing, formatting, building, and testing. Read any guides they reference for the affected paths.

Write the requested JSON to `/tmp/gh-aw/agent/result.json`, then call the `noop` safe output. Do not use credentials or interact with GitHub.
