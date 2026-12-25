# Pull request dashboard context

## Evaluation, acceptance, and persistence

Pull request evaluation is the dashboard's data plane. Given repository policy,
a pull request number, and the previous result, `pull_request_evaluation.py`
reads a canonical `PullRequestSource` and produces either `EvaluationSuccess` or
`EvaluationFailure`. A success carries typed `DashboardFacts`, the final route,
diagnostics, pending actions, and top-level history. A failure carries a failure
route and error, so failure routes cannot be combined with successful results.
Evaluation uses the shared effective-author resolver and owns activity, discussions,
classification, lifecycle and routing decisions, reviewer projection, command
acknowledgements, author-action links, nudge episodes, and PR-specific failure
shaping. It has no accepted-state or state-branch side effects.

`pull_request_source.py` is the sole aggregate GitHub source boundary. It
schedules the concurrent `gh pr view`, REST, and GraphQL reads, settles required
checks against branch rules, rejects a stale check rollup, and normalizes the
results into frozen records for pull metadata, actors, commits, comments,
reviews, review requests, review threads, checks, and non-blocking failures.
`github_cli.py` remains the transport layer; its response dictionaries do not
cross into evaluation or domain modules.

`pull_request_author.py` resolves Copilot authors to a human assignee or
first-commit committer. Evaluation and draft publication share this policy.
Publication uses assignees from the open-PR listing and fetches only the first
commit when a Copilot draft has no eligible assignee. Drafts remain outside
evaluation and routing.

`dashboard_contracts.py` defines the immutable in-memory boundary. A
`StoredDashboardResult` projects an evaluation success down to the fields that
survive refreshes. `DashboardState` holds those projections and the initial
backfill marker. It tracks draft PR numbers and their conflict clearances
separately so drafts participate in concurrent update detection without keeping
their prior route, wait date, or other feedback history. Evaluation
diagnostics keep typed classification results and freeze only the source
discussion records.

`state.py` owns the JSON boundary. Its dashboard facts, stored-result, and state
codecs translate the immutable contracts to `dashboard-routing-state.json`.
On a branch without that file, the loader can read compatible versions of
`dashboard-state.json`. Malformed pull request entries are discarded
individually, so one bad entry does not prevent valid entries from loading.

`dashboard_state_update.py` owns the acceptance transaction for one pull request
slot. It prepares the cached starting value, reconciles an evaluation with the
latest accepted state, protects a slot changed by another writer, rejects failed
evaluations, and returns the accepted state plus an explicit effect plan for
persistence, status comments, observations, and backfill-failure clearing. The
transaction is pure and does not fetch GitHub data or write state files.

`dashboard.py` is the operational control plane. It selects targeted and
backfill work, calls evaluation and the shared acceptance transaction, applies
the planned effects, advances backfill scheduling state, and reports diagnostics
and CLI status.

`state_branch.py` owns the Git checkout, commit, push, and retry mechanics around
those updates. The state branch remains the durable compare-and-swap boundary;
the acceptance transaction only decides which dashboard state a retry may
persist.

The combined processor writes accepted state on
`otelbot/pull-request-dashboard-state/<repository>`, then reads a detached
snapshot for delivery. It persists receipts and rollout progress on
`otelbot/pull-request-dashboard-delivery/<repository>`. Accepted state and
delivery receipts retain their existing Git compare-and-swap transactions.

## Execution ownership

`PR_DASHBOARD_EXECUTION_MODE` must explicitly select `paused` or `owned`.
The Netlify bridge rejects missing or invalid values. Its deployment override
can keep the bridge paused independently of GitHub's repository setting.
[Pausing execution](../../../pull-request-dashboard/operations.md#pausing-execution)
describes the procedure for incompatible ownership changes or manual maintenance.

In `owned` mode, webhooks, manual PR and head-SHA refreshes, hourly and manual
backfills, and author-reminder write sweeps enter the existing Blob queue.
Draft-open events use that same path. An enqueue run reports acceptance, not
completion, with an item key, generation, and request ID for later status
queries. The request ID prevents a later use of the same item key from looking
like completion of an earlier request. Receipts are bounded; an unavailable
receipt produces `unknown`, never assumed success.

Live PR/head refreshes and maintenance backfills/reminder sweeps have independent
dispatcher leases and processing capacity. Items retain their existing shard
keys and request identities; their kind determines the lane. The live dispatcher
uses `dispatcher`, and maintenance uses `maintenance-dispatcher` in the same Blob
store. Claims, heartbeats, recovery, successors, and queue health are lane-specific.

Each lane's dispatcher lease is its execution owner. A requested generation
deduplicates dispatches but is not active execution ownership. A drain activates
it after acquiring a runner. Expired requested generations can be replaced;
recovery can replay a runnerless requested generation after 15 minutes without
waiting for its request lease to expire. Whichever run acquires a runner first
must win activation; duplicate or stale runs cannot claim work. The drain has no
GitHub concurrency group, so an unassigned old run cannot block its replacement.

`drain_queue.py` keeps one heartbeat across preparation and all processing.
It schedules rolling repository jobs: one coordinator keeps up to four jobs
running in a persistent thread pool and, whenever any job finishes, claims
eligible work for the free slots while the other jobs continue. Each job
processes a bounded group of claims for one repository serially, so claim
grouping and coalesced publication are unchanged. Claims exclude repositories
that already have an active job in the lane and are capped to the free slots,
oldest eligible work first. New jobs stop being admitted ten minutes before the
processing deadline; running jobs remain fenced by that hard deadline and the
lease monitor, and the successor handoff is unchanged. Stable and canary claims both use `process_queue_batch.py`,
not workflow dispatch as a completion signal. The processing path covers
calculation, accepted-state persistence, delivery, issue publication, and
full-publication receipt updates. Coalesced publication must succeed before
affected claims receive success. Ordinary errors retry the whole item with
bounded backoff and dead letters. Accepted state, pending intents, and delivery
receipts survive those retries; there is no separate publication queue.

Both lanes may calculate and persist state for the same repository concurrently.
After calculation, the processor acquires a shared repository delivery lease
before delivery, issue publication, receipt updates, or reminder writes. These
commands read accepted state after acquiring ownership. Dispatcher heartbeats
renew the delivery lease, and the same local safety deadline fences subprocesses.
Waiting for delivery ownership does not block the other lane's calculations.
Release retries are idempotent and cannot release a newer lease generation.

`execution_code.py` loads scripts from immutable commit archives into temporary
directories without replacing the worker checkout. Each ref has its own Python
environment and runtime dependencies. Canaries use the drain's triggering
commit on main. Stable code comes from the immutable SHA and release in
`stable-release.json`; `promote_rollout.py` remains the promotion
authority. Repository policy comes from the current worker checkout in both
channels. Stable repositories do not run main's evaluation or state codecs.

Owned processors use an independent shallow Git clone per target repository,
reused across jobs within a drain. Each clone has its own configuration, refs,
objects, and worktree registrations, with `origin` pointing to shared-workflows
for accepted-state and delivery transactions. Clones are seeded locally from the
worker checkout; immutable scripts and dependency environments remain shared by
code ref. Worktree creation and removal in one processor cannot expose incomplete
metadata to another. Both lanes retain four-repository parallelism and their
existing cross-run state compare-and-swap and delivery leases. Preparation is
lease-monitored, and temporary checkouts are removed when the drain exits.

A backfill is one repository item, not a list of queued PRs. It invokes the
existing bounded `dashboard.py` backfill CLI, including its durable cursor,
failed-PR tracking, closed-PR cleanup, and full-publication generation.
Initial population continues through bounded slices until it can publish.
A `continue` result releases the claim for another slice without acknowledging
completion or consuming a retry. Subsequent hourly backfills retain the
existing bounded round-robin refresh behavior. Only scheduled backfills prepare
due author nudges, including when a scheduled request coalesces with a manual
one. Large-repository rendering and draft rollout remain in their existing
CLIs.

Heartbeats renew dispatcher and item leases. Acknowledgments fence both the
dispatcher generation and the item claim generation. The local monitor uses
monotonic time and stops execution a minute before the server's lease deadline,
even if a heartbeat call hangs. Lease loss stops the monitored subprocess tree
and prevents later commands from starting. A processing time limit preserves
time for shutdown; abandoned claims recover through lease expiry.

Delivery is not exactly once. A GitHub or Slack request can succeed just before
the worker dies, before its receipt reaches Git. Existing status markers,
live-state reconciliation, and delivery ledgers suppress ordinary duplicates,
but cannot eliminate that external-success/receipt-loss window.

`paused` accepts work but prevents activation, claims, and successor dispatch.
Already claimed work can finish under its existing heartbeat. Recovery logs each
lane's queue counts, retries, dead letters, pending backfills and sweeps, dispatcher
expiry, and the oldest unfinished timestamp. The watchdog only monitors webhook
deployment, not dashboard processing. All production dashboard writers use
queue ownership; direct-dispatch execution has no supported rollback path.

Other CLI writers are maintenance tools, not independent production workers.
Before invoking `dashboard.py`, `delivery.py`, `publish_dashboard.py`, or a
reminder sweep in write mode by hand, pause dispatch, retire all active writers,
and keep the queue paused until the command finishes. Dry-run reminder sweeps
perform no writes and need no ownership lease.

## Activity timeline

The activity timeline projects canonical commits, issue comments, review
comments, and reviews into ordered activity events. Each event uses a normalized
actor, role, and activity timestamp while preserving the source fields needed by
reviewer state and the discussion lifecycle. Comment and review events also
preserve their creation time for ordering.

### Substantive activity

Substantive activity is participant activity that can advance an activity clock.
It excludes activity in the bot role and non-author merge commits. A bot that
opened the pull request takes the author role instead, so its own activity still
counts. Non-comment review states are substantive without body text; other
activity events require non-whitespace text. The timeline records separate
latest participant, author, and approver activity clocks.

## Discussion lifecycle

The discussion lifecycle turns current pull request discussion into the pending
actions that drive routing. It covers the three discussion kinds below and
tracks top-level feedback across refreshes.

## Classification policy

`classification_policy.py` is the pure classification boundary. It defines
immutable discussion identities, decisions, feedback outcomes, successful
results, failures, deferrals, diagnostics, model requests, and raw model
responses. It also owns prompt inputs and rendering, deterministic review-thread
shortcuts, prompt batching plans, response validation, verdict-to-action
mapping, result projection, and cache-key computation.

Policy preparation turns typed discussions into model requests or deterministic
results. Policy resolution consumes a typed raw model response and returns typed
classification results. Neither phase reads files, changes the environment, or
starts a process.

`classification_execution.py` owns operational classification. Its service
accepts one immutable request containing typed policy discussions and returns
typed `DiscussionClassifications`. The service coordinates deterministic
review-thread results, cache hits, model requests, batching, per-pull-request
limits, failures, and deferrals. It attributes each model call to the first
result produced by that call.

The async model runner accepts an immutable rendered prompt and returns a typed
`RawModelResponse`. Each dashboard or evaluation command owns one scoped Copilot
SDK client, started only when a model call is needed. Every batch and retry uses
a fresh session with no conversation history from other calls. Empty mode,
disabled tools, and a trusted replacement system prompt keep coding-agent
instructions out of classification. The rendered batch remains the user message.
The runner owns the request timeout, session cleanup, isolated environment, and
client-scoped telemetry output. It has no cache dependency. The cache store owns the existing
per-pull-request JSON files, validation, replacement, and pruning. It has no
classification policy.

Production evaluation awaits an injected classification service, and the
dashboard prunes classification caches through the default cache store.
Classification cache keys include the system prompt and execution configuration
version as well as the domain prompt, model, and item.

Both targeted refreshes and backfills evaluate a PR before entering the
synchronous Git push-retry loop. Retries reconcile the immutable evaluated update
with the latest accepted state, preserving concurrent changes to the same PR.
Each backfill PR reads a fresh starting state and is persisted before the next
PR is evaluated. Evaluation scripts use bounded async tasks on one event loop;
the queue's separate dashboard subprocesses do not share SDK clients.

### Review thread

An unresolved, non-outdated inline review conversation. Its latest meaningful
comment determines whether the author or reviewer has the pending action.

### Top-level feedback

Actionable feedback in a pull request comment or review summary that is not
attached to an inline review thread. GitHub has no resolved state for it, so the
dashboard tracks its outcome.

### Author reply

A later top-level comment from the pull request author that addresses one or
more top-level feedback items. A completed reply closes the matching pending
action. A reply that commits to more work keeps it with the author.

### Pending action

One discussion waiting on either the author or a reviewer. Pull request routing
combines these actions with checks, approvals, conflicts, overrides, and
Copilot review state.

### Top-level history

Durable evidence that an author reply or confirmed conflict clearance closed
a top-level feedback item. It preserves the outcome across later refreshes.

## Routing decision

The routing decision is one transition from current facts and pending actions,
plus the previous route and durable facts, to a final route and enriched facts.
It owns route progression, required-check and Copilot coordination, and every
clock that affects routing.

### Gate hold

An unsettled required check or Copilot review can stop a pull request from
advancing, but cannot stop it from moving back toward its author. The hold
starts its clock when an unreported gate blocks progress to a reviewer route.
A missing report does not start the clock while the pull request remains on an
existing reviewer route. Conflicts block new Copilot requests and clear the
handoff clock without resetting an existing dispatch deadline. Required checks
may hold a handoff for four hours. Copilot gets two hours from a send that
GitHub accepts for the expected head, 15 minutes from a send with an ambiguous
outcome, or 15 minutes from an interrupted reservation. A pending review
request blocks duplicate sends without changing the deadline. An eligible
retry waits on the journal's deadline as well. Without an active dispatch
cycle, the two-hour routing clock caps the Copilot hold.
Releasing a hold that kept the pull request with its author starts a fresh
reviewer wait. A release between reviewer routes keeps the existing wait.

### Reviewer handoff

An acknowledged dashboard override records the observed head as its durable
binding identity. Across later pushes, the handoff bypasses discussions,
conflicts, required checks, and the Copilot gate. The approval threshold
determines whether it waits on approvers or maintainers. Newer actionable human
reviewer feedback ends it, including a reply or edit on a review thread that the
handoff had suppressed. Legacy acknowledgements without the persistence marker
retain their original head-bound behavior.

## Routing snapshot

The routing snapshot is the shared live view used when the dashboard computes
facts and when prepared author reminders or Copilot review requests are
delivered. It carries the pull request state, draft state, node ID, head SHA,
required checks, review requests, review threads, and both routing
fingerprints.

The source boundary also carries a frozen fingerprint projection with the
historical JSON field spellings. Routing hashes that projection rather than the
domain records, preserving existing fingerprints while keeping transport shapes
out of routing logic.

### Routing fingerprint

The dashboard routing fingerprint covers every input that can change routing,
including required checks. Prepared author reminders compare it with the live
snapshot before delivery.

### Copilot request fingerprint

The Copilot request fingerprint covers the same routing inputs except required
checks. A request can therefore be delivered while checks move from pending to
passing. Component digests identify which covered input changed when delivery
rejects a stale request.

## Reviewer state

Reviewer state is prepared once from normalized pull request events, current
review requests, and assignee actors. It determines active approver-team
approvals, normalized assignees, and pending human re-reviews before routing.

### Pending re-review

A pending re-review is an individual review request for someone who has already
submitted a review. It invalidates that reviewer's approval but keeps a
CHANGES_REQUESTED state active. Team requests and first-time review requests do
not create pending re-review rows.

### Reviewer summary

A reviewer summary is the final dashboard row produced after discussion actions
are resolved. It combines approval state, pending re-review, changes requested,
inline discussion ownership, top-level feedback ownership, approver
participation, and assignee visibility.
