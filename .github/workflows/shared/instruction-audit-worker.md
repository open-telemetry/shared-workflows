---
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
  noop:
    report-as-issue: false
pre-agent-steps:
  - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
    with:
      name: instruction-audit-${{ inputs.phase }}-task
      path: ${{ runner.temp }}/instruction-audit-tasks
  - name: Install the task for this slot
    env:
      AUDIT_SLOT: ${{ inputs.slot }}
    run: |
      [[ "$AUDIT_SLOT" =~ ^[1-4]$ ]]
      install -D "$RUNNER_TEMP/instruction-audit-tasks/$AUDIT_SLOT.txt" /tmp/gh-aw/agent/task.txt
      rm -f "$RUNNER_TEMP/instruction-audit-tasks/"{1,2,3,4}.txt
  - name: Stage audit build environment setup
    if: inputs.phase == 'fix' || inputs.phase == 'review'
    run: |
      setup="$RUNNER_TEMP/gh-aw/instruction-audit-env.sh"
      cat > "$setup" <<'BASH'
      if [[ ${AWF_CHROOT_ENABLED:-} != true || $EUID -eq 0 ]]; then
        return
      fi
      unset BASH_ENV

      # Work around AWF's root-owned Gradle home: https://github.com/github/gh-aw-firewall/issues/12415
      default_gradle_home="${AWF_CHROOT_IDENTITY_HOME:-$HOME}/.gradle"
      if [[ -f "$GITHUB_WORKSPACE/gradlew" && -z ${GRADLE_USER_HOME:-} &&
            -f "$default_gradle_home/gradle.properties" && ! -w "$default_gradle_home" ]]; then
        GRADLE_USER_HOME=$(mktemp -d) || exit 1
        cp -- "$default_gradle_home/gradle.properties" "$GRADLE_USER_HOME/" || exit 1
        export GRADLE_USER_HOME
      fi
      unset default_gradle_home
      BASH
      printf 'INSTRUCTION_AUDIT_SHELL_INIT=%s\n' "$setup" >> "$GITHUB_ENV"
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
      name: instruction-audit-${{ inputs.phase }}-result-${{ inputs.slot }}
      path: /tmp/gh-aw/agent/result.json
      if-no-files-found: error
      retention-days: 1
jobs:
  audit-status:
    needs: [activation, agent, detection]
    detection-gate: status-only
    if: ${{ !cancelled() }}
    runs-on: ubuntu-slim
    timeout-minutes: 5
    permissions: {}
    steps:
      - name: Record the worker outcome
        env:
          AUDIT_UNAVAILABLE: >-
            ${{ needs.activation.result != 'success' ||
                needs.agent.result == 'skipped' }}
        run: |
          if [[ "$AUDIT_UNAVAILABLE" == true ]]; then
            echo unavailable > worker-status.txt
          else
            echo available > worker-status.txt
          fi
      - uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: instruction-audit-${{ inputs.phase }}-status-${{ inputs.slot }}
          path: worker-status.txt
          if-no-files-found: error
          retention-days: 1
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
          name: instruction-audit-${{ inputs.phase }}-accepted-${{ inputs.slot }}
          path: worker-accepted.txt
          if-no-files-found: error
          retention-days: 1
---
