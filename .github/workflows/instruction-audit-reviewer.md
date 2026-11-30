---
name: Instruction audit independent review
on:
  roles: all
  workflow_call:
    inputs:
      slot:
        required: true
        type: string
      phase:
        required: true
        type: string
      snapshot:
        required: true
        type: string
inlined-imports: true
timeout-minutes: 120
concurrency:
  group: instruction-audit-worker-${{ github.run_id }}-${{ inputs.phase }}-${{ inputs.slot }}
  job-discriminator: ${{ format('{0}-{1}', github.run_id, inputs.slot) }}
imports:
  - shared/instruction-audit-worker.md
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
  args: [--reasoning-effort, max]
  driver: .instruction-audit-review.cjs
  env:
    BASH_ENV: ${{ env.INSTRUCTION_AUDIT_SHELL_INIT }}
checkout: false
pre-agent-steps:
  - name: Preserve the installed SDK outside the checkout
    run: mv -T -- "$GITHUB_WORKSPACE/node_modules" "$RUNNER_TEMP/gh-aw/node_modules"
  - name: Check out the trusted review driver
    uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
    with:
      repository: ${{ job.workflow_repository }}
      ref: ${{ job.workflow_sha }}
      persist-credentials: false
  - name: Stage the review driver outside the audited checkout
    run: |
      install -D .github/scripts/instruction-audit/review.cjs "$RUNNER_TEMP/gh-aw/instruction-audit-review.cjs"
      rm -f /tmp/gh-aw/base/snapshot.tar
  - name: Check out the audited commit
    uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
    with:
      ref: ${{ inputs.snapshot }}
      persist-credentials: false
  - name: Stage the validated fix
    id: stage_fix
    env:
      AUDIT_SLOT: ${{ inputs.slot }}
      AUDIT_SNAPSHOT: ${{ inputs.snapshot }}
    run: |
      [[ "$AUDIT_SLOT" =~ ^[1-4]$ && "$AUDIT_SNAPSHOT" =~ ^[0-9a-f]{40}$ ]]
      [[ "$(git rev-parse HEAD)" == "$AUDIT_SNAPSHOT" ]]
      ln -sT "$RUNNER_TEMP/gh-aw/instruction-audit-review.cjs" .instruction-audit-review.cjs
      patch="$RUNNER_TEMP/instruction-audit-tasks/$AUDIT_SLOT.patch"
      git apply --index "$patch"
      read -r digest _ < <(sha256sum -- "$patch")
      echo "sha256=$digest" >> "$GITHUB_OUTPUT"
post-steps:
  - name: Verify the patches sent to threat detection
    env:
      AUDIT_SLOT: ${{ inputs.slot }}
      FIX_SHA256: ${{ steps.stage_fix.outputs.sha256 }}
    run: |
      python3 - <<'PY'
      import hashlib
      import json
      import os
      from pathlib import Path

      root = Path("/tmp/gh-aw")
      result = root / "agent/result.json"
      patch = root / "aw-instruction-audit-review.patch"
      if result.resolve() != result or patch.is_symlink() or result.stat().st_size > 4194304:
          raise SystemExit("Invalid review output paths or size")
      review = json.loads(result.read_bytes())
      expected = review["patch"].encode()
      if expected:
          if not patch.is_file() or patch.stat().st_size != len(expected) or patch.read_bytes() != expected:
              raise SystemExit("Selected review patch does not match the detection input")
          original = Path(os.environ["RUNNER_TEMP"]) / "instruction-audit-tasks" / (os.environ["AUDIT_SLOT"] + ".patch")
          if original.resolve() != original or not original.is_file() or original.stat().st_size > 2097152:
              raise SystemExit("Invalid original fix patch")
          fix = original.read_bytes()
          if hashlib.sha256(fix).hexdigest() != os.environ["FIX_SHA256"]:
              raise SystemExit("Original fix patch changed during review")
          if fix != expected:
              with (root / "aw-instruction-audit-fix.patch").open("xb") as output:
                  output.write(fix)
          if "sol" in review:
              sol = review["sol"]["patch"].encode()
              if len(sol) > 2097152:
                  raise SystemExit("Sol's proposal exceeds the patch size limit")
              if sol and sol not in (fix, expected):
                  with (root / "aw-instruction-audit-sol.patch").open("xb") as output:
                      output.write(sol)
      elif patch.exists():
          raise SystemExit("Empty review unexpectedly produced a detection patch")
      PY
---

Moderate one instruction-audit candidate. You have the base commit, the saved pre-review code diff, and the original rule text and path. Do not act as a third reviewer or publish anything yourself.

Start two general-purpose subagents in parallel, one using GPT-6.2 Sol and one using Claude Opus 5.5. Both can edit and test in their own worktrees. If the Sol reviewer cannot start on 6.2, try Sol 6.1 and record the fallback. If either reviewer cannot complete the review, report the blocker.

Round 1: Give both reviewers identical starting trees and include the original rule verbatim in a separate "Rule under review" block. Do not show them previous verdicts or each other's work. Ask both:

We're applying this rule in part to evaluate the rule itself. Is this a good change overall? What, if anything, would you change?

Have each reviewer make the code and rule changes it recommends, run focused tests, and save its diff and actual test results. A rule-only change is valid.

Rounds 2 and 3: Give the same reviewers each other's drafts. Have Sol start the conversation. They can accept a change, try a counterpatch, or ask for a test that would settle a claim. Let them message each other directly. If direct messaging is unavailable, relay their messages verbatim and report that you did.

Stop after the first passes if both approve the same diff. In later turns, stop as soon as one reviewer accepts the peer's proposed diff unchanged. If they agree on a combination, have one reviewer assemble and test it and the other review that exact revision. If they still disagree on Opus's last turn in round 3, have Opus explicitly select or produce the final patch, or decide that nothing should ship. Record why. Do not treat the last edit as a decision.

Return the selected revision, how it was chosen, and the checks run on it. For a nonempty Opus tie-break, also save the exact Sol proposal that Opus received in round 3. If the patch is empty, the review is incomplete, or a required check fails, return the reason instead of a publishable patch.
