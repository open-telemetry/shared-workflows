# Using the pull request dashboard

## Dashboard columns

The dashboard groups open PRs by who should act next. Non-draft sections show the longest-waiting PRs first. Drafts have their own section below the action tables, with Reviewers, CI, and Conflicts columns and a Draft age measured from the latest conversion to draft.

When a PR the dashboard recorded as a draft is marked ready for review, it stays in **Draft pull requests** until the dashboard has a routing result. After the initial backfill, other non-draft PRs without a routing result appear under **Unknown**.

Each section title shows its total PR count (for example, `Waiting on reviewers (47)`), including PRs omitted to fit the issue body limit.

| Column | What it shows |
| --- | --- |
| PR | The PR number and title, plus any matching labels configured in `labels_to_display`. Native GitHub stack members also have a linked `Stack 2/3` badge. |
| Author | The effective author. For Copilot-authored PRs, the dashboard uses the human assignee or first-commit committer when it can identify one. The badge shows the first match: 🤖 bot, 🛠️ approver or maintainer, 🔭 other organization member, 🆕 first-time contributor. The last two badges use GitHub's author association and do not apply to a recovered human author. |
| Reviewers | People who have engaged with the PR. The dashboard excludes the effective author even when assigned or requested for review. See the badges below. |
| CI | Status of required checks: ✅ passing, ⏳ pending, ❌ failing, or `?` unavailable. Optional checks do not affect this column. |
| Conflicts | ✅ no conflicts, ❌ has conflicts, or `?` unknown. A confirmed conflict stays visible for the same head and base branch until GitHub confirms it is clear. |
| Age | How long the PR has waited on its current next-action owner. It usually starts at the oldest pending action for that party, not when the PR opened. |

### Reviewer badges

| Badge | Meaning |
| --- | --- |
| ✅ | Active approval that counts toward `required_approvals`. |
| ✔️ | Active approval from outside the configured approver teams. It does not count toward `required_approvals`. |
| 💬 | Unresolved inline feedback, even if it no longer needs author action. |
| 📌 | Top-level feedback that still needs author action. |
| 🔴 | Changes requested. This badge alone does not affect routing. A later approval or dismissal clears it. GitHub decides whether the review blocks merge. |
| ⏳ | A pending human re-review or a pending Copilot review. When the dashboard can request a missing Copilot review that holds the handoff, it can show this badge before GitHub lists Copilot as requested. |

Badges can appear together. Copilot appears only for unresolved inline feedback or a pending review, not just because it reviewed the PR. `otelbot ⏳` means the one-time dashboard review is holding the PR before handoff.

A human re-review request suspends that reviewer's prior approval until the requested review arrives, even if GitHub still accepts it for merging. If that leaves too few active approvals, the dashboard waits on reviewers.

### Wait time and display limits

When there is no pending thread to date a wait from, the dashboard uses the latest activity from the other party, then recent PR activity or creation time. `/dashboard route:reviewers` starts the reviewer wait at the command's timestamp. Refreshes and pushes do not restart it while the handoff stays active. A human re-review request after the command starts a new reviewer wait at the request time.

Labels display in GitHub's order with duplicates removed. A label badge links to the repository's open PRs with that label. If the label color is unavailable, the dashboard renders a text link. The setting does not filter PRs or change their routing.

The dashboard trims complete rows to fit GitHub's 65,536-character issue body limit. It drops stack reference tables and their badges first, then drafts, unknown PRs, transient GitHub failures, PRs waiting on authors, PRs waiting on reviewers, and finally PRs waiting on maintainers. Within each action section it keeps the longest-waiting entries. The dashboard reports how many PR rows it omitted. Trimming only affects the issue body, not routing, comments, or notifications.

### Native PR stacks

The collapsible **PR stack reference** below drafts shows one table per active native GitHub stack. Select a stack badge to jump to its table. The dashboard uses GitHub's stack membership, not branch-name conventions. Badge positions count from the base and include merged or closed layers that remain in the stack. Reference tables show only open PRs, tip first, with the same positions as the badges.

Open layers show their existing wait status or Draft. Reviewer and required-check facts come from the dashboard's accepted results for routed PRs and read-only GitHub data for other open layers. Drafts use the same facts in both tables. Read-only collection does not classify top-level feedback as needing author action or request reviews. Unknown facts show `?`; a blank Reviewers cell means collection succeeded with no reviewers to display.

If GitHub's native stack metadata is unavailable, the dashboard still publishes its regular tables without stack badges or references. Stack display and draft metadata do not change routing, reminders, or other PR actions.

## Review feedback lifecycle

Inline review threads and top-level feedback have different lifecycles. Top-level feedback means a standalone PR comment or a submitted review summary.

| Feedback | What puts it with the author | What an author reply does | When it clears |
| --- | --- | --- | --- |
| Inline | A current, unresolved thread asks the author to do something. Author-only threads do not count unless someone else joins. | A reply explaining the outcome resumes approval-based routing. A promise of work to come leaves it with the author. | When GitHub marks the thread resolved or outdated. A completed reply does not resolve it. |
| Top-level | The comment or review summary identifies a concrete next step for the author on this PR. Empty summaries do not count. | Reply in a later standalone PR comment. Answer, clarify, decide, or say what you did. | An explicit reply giving an outcome clears the action and removes 📌. A commitment to do more work leaves the action open. |

Informational comments, optional suggestions, and ambiguous feedback do not by themselves put a PR with its author. Human and Copilot feedback follow the same rules. Reviewers should use inline threads when they need explicit resolution on GitHub.

A completed reply can send an approved PR to maintainers before a reviewer confirms the author's response. The inline thread remains visible, so maintainers can still defer to the reviewer. See the [rationale for top-level feedback](../.github/scripts/pull-request-dashboard/rationale.md#top-level-feedback).

## Live PR status comment

The status comment shows **Waiting on** and **Next step**. When the author needs to act, it links to relevant checks and feedback. It shows up to 20 feedback links. Draft PRs wait for the author to mark them ready for review. Targeted updates start after the first full dashboard run.

Failing required checks put a PR with its human author even when review feedback is still open. A code scanning tool required by the base branch ruleset counts as a required check, including a neutral result that cannot determine the alerts the PR introduced. Optional check failures only appear when they match `non_blocking_check_patterns`. On the author route, they are shown alongside a required failure, never as the only check failure. On other routes, they can be shown separately.

A conflict is a merge blocker, not an assignment to the author. It appears in the dashboard's Conflicts column, not in the live PR status comment. Conflicts block new automatic Copilot requests and clear the handoff clock without resetting an existing Copilot dispatch deadline.

The dashboard does not ask unattended automation to act on a PR. It can ask the human it identifies on a Copilot-authored PR to act. Known maintenance bots route to maintainers after one approval.

## Copilot review gate

On branches listed in `require_clean_copilot_review_branches`, the dashboard normally waits for a Copilot review of the current head before handing off to reviewers or maintainers. It requests a missing or stale review when the PR is eligible. Failing required checks and merge conflicts block automatic requests; pending checks do not. A completed review of the current head satisfies the gate. Any findings still follow the normal feedback rules.

For PRs opened by Renovate or Dependabot, one completed Copilot review satisfies the gate for the whole PR. The dashboard does not request another review after a push or wait for one. You can still request a fresh review on GitHub. Required checks, human approvals, and review findings follow the usual rules.

The dashboard may retry once after a generic Copilot error on the same head. A second error releases the gate for that head. A quota notice is not a completed review. Without fallback credentials, the dashboard releases an idle gate after a quota notice. With a fallback requester, it can retry and keep waiting under the normal rules.

If GitHub accepts the request for the expected head, Copilot has two hours from when the dashboard sends it. If the send has an ambiguous outcome, such as a GraphQL error or a response for a different head, the dashboard waits 15 minutes from the send. If delivery stops before recording an outcome, it waits 15 minutes from the reservation made before sending. A pending Copilot request blocks duplicate sends but does not change any deadline.

At the first refresh at or after the deadline, the dashboard stops waiting without retrying the same commit on silence alone. Pending required checks keep their separate four-hour handoff limit. Neither timeout overrides GitHub's merge requirements or feedback that still needs author action.

## One-time dashboard review

On branches listed in `pre_handoff_review_branches`, an extra review runs before the first handoff to reviewers or maintainers. It waits for required checks, author actions, and any configured Copilot review gate. It skips PRs that already reached reviewers and does not reset on a push, draft conversion, or reopen. `/dashboard route:reviewers` bypasses it.

In a repository with a nonempty `pre_handoff_review_branches` list, a member of an `approver_teams` team can post `/dashboard review` in a top-level comment on any open PR, including drafts and PRs targeting other branches. Approvers can use it on their own PRs. Authorship alone does not grant permission.

Anyone with permission to dispatch workflows in `shared-workflows` can run **Pull request dashboard review** from `main` and supply the PR URL:

```sh
gh workflow run pull-request-dashboard-review.yml -R open-telemetry/shared-workflows \
  --ref main -f pr_url=https://github.com/open-telemetry/opentelemetry-java-instrumentation/pull/123
```

Direct dispatch works on any open PR in a public OpenTelemetry repository with `otelbot` installed. It does not require dashboard opt-in or target-repository approver membership. Neither manual entry point consumes the automatic review.

The dashboard pins the PR head and target branch commits when it dispatches the review. **Run workflow** pins both when the review job starts. The review compares those commits from their merge base and reads guidance from the pinned target. A later push does not change the snapshot.

GPT-6.1 Sol and Claude Opus 5.5 independently review the diff for correctness and worthwhile simplifications. They exchange findings, with one extra round for unresolved candidates. Both must approve the same finding and its location on a changed line. The dashboard omits disagreements.

Each response gets one chance to correct a formatting error or an invalid comment location. If the correction fails validation, the dashboard reports an incomplete review instead of posting findings.

`otelbot[bot]` posts verified findings against the reviewed commit. Findings follow the same discussion rules as Copilot feedback. A clean or failed review, or one that has not reported after four hours, lets normal routing continue. The target must be a public OpenTelemetry repository with `otelbot` installed. The setting takes effect when the repository's processor release supports dashboard reviews.

## Routing overrides

The PR author or a member of an `approver_teams` team can post a top-level comment with either command:

- `/dashboard route:author` puts the PR with a human author who can act, even if it already has enough approvals. It keeps existing feedback. Normal routing resumes after a new head or a completed author reply, which can count even if the thread was resolved before the refresh. A promise of more work does not end the handoff. Use `/dashboard route:reviewers` to hand it back without a reply.
- `/dashboard route:reviewers` hands the PR to reviewers or maintainers based on approvals, without waiting for discussion, required checks, Copilot review, or merge conflicts. It does not bypass GitHub's merge protections or prevent Copilot requests when the PR is eligible. It retires older top-level feedback without resolving inline threads. The handoff survives pushes. Only newer actionable human review feedback ends it automatically; bot feedback and informational comments do not.

The newest authorized routing command takes precedence. When a handoff ends, normal routing resumes without restoring an older command.

## Author reminders and stale closure

PRs whose live GitHub author has REST `type: "Bot"` are always excluded from author reminders, stale warnings, and automatic closure. No option or dependency label is required. Regular user accounts used for automation are not automatically excluded.

Adding `never stale` or `never-stale` suppresses stale warnings and automatic closure in every state. Matching is case-insensitive. These labels do not suppress the friendly author reminder, and no policy accepts a custom exemption-label list.

When a PR has waited on its author for the configured interval, two business days by default, the dashboard posts one reminder linking to the current blockers. The clock counts Monday through Friday in UTC. Weekends pause it, but holidays do not. For example, a wait starting Friday at noon UTC reaches two business days on Tuesday at noon UTC.

When the author wait ends, the dashboard marks the reminder outdated. If the PR later returns to the author, a new interval begins. Hourly runs send a due reminder when they next refresh the PR.

With `author_stale.close_after_days` enabled and no separate warning configured, a PR still waiting on its author can close after that many calendar days from the later of the delivered reminder or the live REST PR `updated_at`. Updates recorded there count even when they come from bots or edits. The dashboard posts an explanation with a link to the live status before closing. It leaves the PR open if no reminder was posted, its head or routing inputs changed since evaluation, it has a never-stale label, or a live timestamp is missing or invalid.

Repositories can add `author_stale.warn_after_days` to send a separate closure warning after that many quiet calendar days following the friendly reminder or latest PR update. With this setting, the configured `close_after_days` interval starts from the delivered warning, not the friendly reminder. New activity invalidates the warning and restarts the warning interval; the dashboard does not repeat the friendly reminder. If the reminder comment is missing, the dashboard skips stale closure for that PR. Without this setting, author closure keeps its existing timing and sends no separate warning.

Repositories can separately enable `reviewer_stale` for PRs waiting on reviewers and `draft_stale` for drafts. Both are disabled by default. Enabling either policy requires explicit `warn_after_days` and `close_after_days` intervals; an empty object leaves it disabled. A fresh PR update invalidates the warning and restarts inactivity; the warning itself does not count as fresh activity. Each state needs its own delivered warning. Draft warnings do not require a dashboard status comment.

When the dashboard posts an inactivity warning, the deadline uses the `close_after_days` value in effect at that time and the time the comment was posted. If GitHub records the PR update one second after the comment, the dashboard checks the timeline before attributing the update to its own warning. Changing the intervals affects new warnings, not existing deadlines. Disabling the warning-based policy still prevents closure under that policy. If a warning has no recorded interval, the dashboard starts a new warning period instead of closing the PR.

The dashboard checks eligibility before posting the close explanation, then closes without another check. Changes made between that check and closure may not prevent the close. If GitHub doesn't confirm a warning, close explanation, or closure, the dashboard stops that attempt. Before trying again, it checks what GitHub recorded and whether the PR still qualifies.

Maintainer-routed PRs never receive stale warnings or automatic closure. The dashboard does not infer reviewer eligibility from an unknown or failed evaluation, and it rechecks the live PR before delivery. See [configuration and cutover](./README.md#stale-policies) for opt-in settings and message overrides.
