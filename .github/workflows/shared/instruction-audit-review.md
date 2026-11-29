---
pre-agent-steps:
  - name: Remove the base instruction snapshot from the review environment
    run: rm -f /tmp/gh-aw/base/snapshot.tar
  - name: Check out the audited snapshot for suggestions
    if: startsWith(inputs.phase, 'suggestions-')
    uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
    with:
      ref: ${{ inputs.snapshot }}
      persist-credentials: false
  - name: Apply the validated fix for review
    if: startsWith(inputs.phase, 'suggestions-')
    env:
      AUDIT_SLOT: ${{ inputs.slot }}
      AUDIT_SNAPSHOT: ${{ inputs.snapshot }}
    run: |
      [[ "$AUDIT_SLOT" =~ ^[1-4]$ && "$AUDIT_SNAPSHOT" =~ ^[0-9a-f]{40}$ ]]
      [[ "$(git rev-parse HEAD)" == "$AUDIT_SNAPSHOT" ]]
      git apply --index "$RUNNER_TEMP/instruction-audit-tasks/$AUDIT_SLOT.patch"
---
