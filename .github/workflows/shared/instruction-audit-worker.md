---
concurrency:
  group: instruction-audit-stage-${{ github.run_id }}-${{ inputs.phase }}
  job-discriminator: ${{ github.run_id }}
tools:
  github: false
  edit:
  bash: [":*"]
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
safe-outputs:
  create-issue: false
  report-failure-as-issue: false
  report-failed-jobs: false
  report-missing-tool: false
  report-missing-data: false
  report-incomplete:
    create-issue: false
  threat-detection:
    report-as-issue: false
    steps:
      - name: Check out the audited commit for threat detection
        if: needs.agent.outputs.has_patch == 'true'
        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          repository: ${{ inputs.repository }}
          ref: ${{ inputs.snapshot }}
          persist-credentials: false
      - name: Verify the threat detection checkout
        if: needs.agent.outputs.has_patch == 'true'
        env:
          AUDIT_SNAPSHOT: ${{ inputs.snapshot }}
        run: |
          if [[ "$(git rev-parse HEAD)" != "$AUDIT_SNAPSHOT" ]]; then
            echo "::error::Threat detection checkout does not match the audited commit"
            exit 1
          fi
  noop:
    report-as-issue: false
pre-agent-steps:
  - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
    with:
      name: instruction-audit-${{ inputs.phase }}-task
      path: ${{ runner.temp }}/instruction-audit-tasks
  - name: Install the selected task
    run: install -D "$RUNNER_TEMP/instruction-audit-tasks/task.txt" /tmp/gh-aw/agent/task.txt
post-steps:
  - name: Check the result artifact
    run: |
      result=/tmp/gh-aw/agent/result.json
      if [[ ! -f "$result" || "$(realpath -- "$result")" != "$result" || "$(stat -c %s -- "$result")" -gt 4194304 ]]; then
        echo "::error::Missing or invalid worker result"
        exit 1
      fi
  - uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
    with:
      name: instruction-audit-${{ inputs.phase }}-result
      path: /tmp/gh-aw/agent/result.json
      if-no-files-found: error
      retention-days: 1
jobs:
  audit-accepted:
    needs: [agent, detection]
    if: ${{ needs.agent.result == 'success' }}
    runs-on: ubuntu-slim
    timeout-minutes: 5
    permissions: {}
    steps:
      - run: echo accepted > worker-accepted.txt
      - uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: instruction-audit-${{ inputs.phase }}-accepted
          path: worker-accepted.txt
          if-no-files-found: error
          retention-days: 1
---
