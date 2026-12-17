---
name: oce-osac-lean-state
description: Operate the local durable workflow state, issue claims, evidence deduplication and notification receipts for the OCE Lean POC skills. Use only with OCE OSAC triage, autofix or PR follow-up.
metadata:
  version: 0.1.0
---

# OCE Lean POC state

The helper is `state.py` in this skill. Resolve its absolute path from
the loaded skill. In the observed Triage Claw Codex workspace it is expected at
`/sandbox/enterprise/skills/oce-osac-lean-state/state.py`; verify that
file before write mode. The helper derives its shared database location from
its installed skill: `<execution-workspace>/.oce-lean-poc/state.sqlite3`.
Manual and isolated automation turns must see the same directory; verify across
sessions before activation.

The helper creates `.oce-lean-poc` as `0700` and the database as `0600`. It uses
SQLite's rollback journal with full synchronous writes. Do not enable WAL on an
unverified filesystem. It stores IDs, hashes, small workflow fields and receipts,
not credentials or complete issue/Slack text.

Run `python3 <absolute-script-path> --help` for exact arguments. `init` is a
one-time operator action after the shared workspace is verified:

```bash
python3 <absolute-script-path> init
```

Do not initialize another per-session database. Other commands fail closed when
the DB is missing or has unsafe permissions. All write commands use a SQLite
`BEGIN IMMEDIATE` transaction.

An existing schema-1 database is refused with `state_schema_requires_migration`
until an operator runs `migrate` once, with workflow jobs paused. It copies the
database to `.oce-lean-poc/backups/` (0600), verifies the copy, then upgrades in
one transaction; an interruption leaves schema 1 intact and a rerun is safe. A
repeat on schema 2 returns `already_current`. A schema-2 database that predates
a later table (`continuations`, `hold_releases`, `write_runs`, `events`) gets the
missing table on first use; no rows change. A row with no safe schema-2 state
(a PR phase without a PR, an invalid PR binding, a merged/closed PR on an open
phase, an unknown phase, a Jira intent in another transition format, or an
unresolved effect stored under a sync target name that fits several operations)
refuses the whole migration with `state_migration_requires_operator_review` and
`blockers`, leaving the database unchanged; the deployment guide lists each
resolution. `awaiting_authorization` becomes `triaged` with a
`needs_authorization` hold. Review its `report` (phase/hold mappings, renamed
and operator-resolved effect operations, cleared PR bindings, expected values
recovered from schema-1 intents, verified legacy entries kept as history,
adopted entries of active claims). Workflow runs never call `migrate`.

The helper is a workflow guardrail for a cooperating Agent. It is not a security
boundary: files and the database are writable from the Agent sandbox.

## One run

Create a unique run ID from the current task/session and issue, then acquire the
claim before any write-mode work:

```bash
python3 <absolute-script-path> claim OSAC-1234 RUN_ID triage
python3 <absolute-script-path> status OSAC-1234
```

A `held` result means stop without external effects. A claim expires only after
the run budget plus a short grace, by which time the helper already refuses the
owning run every write (`run_budget_exceeded`); a later `claim` then takes over
an expired claim that left no damaging effect. Terminal phases (`merged`,
`closed`, `handed_off`)
accept only `followup` claims; `triage` and `autofix` are refused
`terminal_phase`. Before Jira/GitHub/Slack writes, call `effect-start`
with a stable effect ID; after reading the service result, call `effect-finish`
with `verified`, `unknown` or `held`. Treat `effect-start` as a hard gate:
invoke the external service only when the command exits successfully and
returns `{"ok":true,"status":"intent_recorded"}`. If it fails, returns
`reconcile`, or returns anything else, do not make the external call; inspect
state and finish the run as blocked or reconcile the existing effect.

For a Jira status change, the operation token is exactly `jira_status`:

```bash
python3 <absolute-script-path> effect-start OSAC-1234 RUN_ID \
  status-draft-open-OSAC-1234-POST jira_status \
  --expected New-to-Assigned
```

Do not shorten or infer operation names. `--expected` is `<source>-to-<target>`;
write spaces or hyphens in a status name as `_` (`In_Progress-to-POST`). Any other form is
rejected with `invalid_jira_transition`. A rejected or failed journal command
never permits a fallback Jira call.

`effect-start` refuses (exit 4, `ok:false`) an operation outside the claim's
action (`triage`: triage comment/labels; `autofix`: lifecycle labels, branch
publication, PR, PR reference, review request, Jira status; `followup`: lifecycle labels,
branch update, PR reference, milestone, Jira status), branch/PR writes during a
hold or terminal phase, a new branch or PR once a PR is registered, and a
new effect ID while another `create_draft_pr`/`pr_reference` exists or another
`publish_branch`/`jira_status` for the same target is unresolved or exhausted.
Never mint a new effect ID to get around a refusal.

`effect-finish verified` requires `--external-id` and `--verification` from a
read-back. `held` means the write is known not applied and requires
`--failure-class`: `auth` (401/403), `rate_limited` (429), `server_error` (5xx),
`timeout`, `client_error` (other 4xx; never retried) or `unclassified`. A
server `Retry-After` may be passed as `--retry-after-seconds`; it can only
lengthen the backoff. A lost response or timeout on a write is `unknown`, never
`held`: read the external state first, then finish `verified`, or `held` with a
`--verification` read-back that proves absence. Retry budgets and backoff come
from `effect_retry` in the policy. When the budget is spent the effect becomes
`failed`; report it once with `human_action_needed` keyed by the effect ID.

Retry a held effect only under its stable ID:

```bash
python3 <absolute-script-path> effect-retry OSAC-1234 RUN_ID \
  status-draft-open-OSAC-1234-POST --expected New-to-POST
```

Call Jira only on `intent_recorded`. `not_due` (with `next_retry_at`),
`retry_budget_exhausted` and `reconcile_required` are stops.

Execution budgets bound activity, not cost. Per issue, policy
`limits.max_write_runs_per_issue_per_day` (default 8) caps the runs that become
write-capable in a UTC day, whatever their run ID: a run counts when its first
`effect-start`, `effect-retry` or `attempt-start` is authorized.
`limits.max_external_writes_per_run` (default 12) caps the effect intents and
retries a run is newly authorized to attempt; a normal autofix run makes 7. A
refusal is `budget_exhausted` with `scope` (`write_runs_per_day` or
`external_writes_per_run`), `used`, `limit` and, for the daily scope,
`resets_at`. Stop writing and record the unfinished work as `pending_sync`.
A refusal changes no effect, attempt or hold, so the limit lifts by itself.
Idempotent re-reports, `effect-finish`, `record` and `release` are never gated;
an `autofix` claim is refused early once the day is spent. Slack notifications
are not counted. `status` shows `execution_budget`. The helper cannot interrupt
a model request or limit model use before a claim, and no token or cost usage is
available to it, so there is no token or cost limit.

`limits.run_budget_seconds` (default 1800) bounds a claim in wall-clock time.
Once it has passed, `effect-start` (new or re-armed), `effect-retry`,
`attempt-start` and `notification-reserve` refuse with `run_budget_exceeded`
(exit 4) and write nothing. Finishing or recording what the run already
started (`effect-finish`, `notification-finish`, `record`, `release`,
`abandon`) stays allowed, so a slow run can still close out honestly.

Before sending Slack, reserve a stable event key:

```bash
python3 <absolute-script-path> notification-reserve OSAC-1234 RUN_ID EVENT_KEY draft_opened "Draft PR opened"
```

Only a `send` result permits a new message. `duplicate` means stay quiet;
`reconcile` requires message lookup and then a recorded receipt or held/unknown
outcome. After verified delivery call `notification-finish sent` with the
channel, thread and message IDs. A timeout stays `unknown`; never resend blindly.

Use `evidence-seen` to deduplicate stable Jira comment, GitHub review or check
identities.

Every committed transition above also appends one event to the append-only
`events` table, in the same transaction; refused or rolled-back requests and
idempotent replays add none. Types: `claim.acquired|released|expired|abandoned|recovered`,
`run.recorded`, `pr.registered`, `hold.set`, `hold.released` (basis `approval`,
`continuation` or `terminal_pr`; the operator-only release also sets
`source: operator` with `operator`, `reason`, `evidence` and `release_id`),
`terminal_pr.unverified`, `continuation.granted`,
`repair.started|finished`, `effect.queued|intent|outcome`,
`notification.outcome`, `evidence.recorded` and `budget.exhausted` (once per
scope window). `events [--after-id N] [--limit N]` prints JSONL, oldest first;
resume from the last `event_id` read. Each event has `event_id`,
`occurred_at`, `event_type`, `issue_key`, `run_id`, `subject` and a small
`detail` of identifiers and scalars: no credentials, API responses or Jira/Slack
text (join `continuations` or `effects` for more). `ci-observe` stays read-only,
so CI observations are events only through `repair.started` and
`evidence.recorded`. The stream starts at install or migration; nothing is
backfilled.

A CI/review repair is one iteration. Under a `followup` claim with a registered
PR, call `attempt-start OSAC-1234 RUN_ID PROBLEM_KEY --head <PR head SHA>` before
code changes, and `attempt-finish` (`failed`, `succeeded` or `blocked`) before
`record`. For a repair justified by an open human review thread (a concrete,
bounded ask inside the PR's scope), journal the finding first with
`evidence-seen OSAC-1234 RUN_ID github_review EVIDENCE_ID HEAD8 --head <head>
--disposition accepted`, then call `review-attempt-start OSAC-1234 RUN_ID
review:EVIDENCE_ID --head <head>`; it applies the same budgets and refuses
without that journal row, without a live head match or over budget. The rest
of the flow (budgets, one attempt per run, the hold and `attempt-finish`) is
identical to `attempt-start`. Budgets come from the policy `limits`: `max_repair_iterations_per_pr`
counts every attempt ever started for the PR, whatever its run, head, problem
or outcome; `max_fix_attempts_per_problem` counts per problem key. A run gets
one attempt: repeating the identical call returns `already_started`, anything
else `one_attempt_per_run`. `update_branch` needs this run's running attempt and
is granted once per run, including re-arming a held push with `effect-retry`;
an unresolved earlier push blocks a new effect ID. When the PR budget is spent,
`attempt-start` sets a `max_iterations` hold and returns `limit_reached`: stop
repairing, send one `human_action_needed` notification keyed by the hold ID and
record `human_hold: true`. Operator recovery marks an interrupted attempt
`interrupted`; it still counts.

A `max_iterations` hold has a unique ID (`<issue>-H<n>`). An allowlisted human
continues it by commenting on the Jira issue with a first line
`claw-continue <hold ID> +N <reason>`. Under a `followup` claim, call
`continue OSAC-1234 RUN_ID --hold-id <hold ID>`: the helper reads the comments
itself with `jira issue view --raw` and accepts the earliest comment whose
author `accountId` is in the approver file and not excluded (bot and shared
accounts), is an active `atlassian` account, was created after the hold, was
never edited, names this hold and asks for 1 to
`limits.max_iterations_per_continuation`. A grant adds N to the PR budget, never
resets the used count, is recorded in `continuations` and `hold_releases` in
one transaction and lifts the hold; at
most `limits.max_continuations_per_pr` grants per PR. Refusals:
`no_valid_approval` (with per-comment reasons), `continuation_limit_reached`,
`terminal_phase` (see `hold-release`),
`hold_not_continuable` (any other hold), `hold_id_mismatch`, `jira_unverified`
(failed read or incomplete comment list), `approvers_unavailable` and
`approvers_invalid`. A repeated call returns `already_continued`. Never pass or
restate approval text, identities or flags yourself; the next `attempt-start`
still verifies the PR and CI. The approver file is read from
`/usr/local/share/oce-lean-poc/continuation-approvers.json` in the runtime
image, outside the workspace.

Any other Agent-requested hold (`human_requested`, `needs_authorization`,
`pr_conflict`, `recovery_required`, including holds mapped from schema 1) is
lifted the same way with a first line `claw-release <hold ID> <reason>` (hold ID
`<issue>:<run ID>`, or `<issue>:migrated-v1` after migration) and, under a
`followup` claim, `hold-release OSAC-1234 RUN_ID --hold-id <hold ID>`. The
approver rules are those of `continue`; there is no extension and no budget
effect, and the release authorizes no write: autofix still needs its task
grant. Refusals: `no_valid_approval`, `hold_requires_continuation`
(`max_iterations` while the workflow is not terminal), `hold_not_set`,
`hold_id_mismatch`, `jira_unverified`, `approvers_unavailable` and
`approvers_invalid`; a repeat returns `already_released`, including for a hold
that `continue` lifted. A hold on a terminal workflow is released the same way,
`max_iterations` included, since `continue` refuses terminal workflows.

`attempt-start` reads GitHub itself through `/usr/local/bin/gh` (read-only
`gh api` GETs). It starts an attempt only when the registered PR is open with
the registered identity, `--head` equals its current head, and at least one
check failed on that head. Any failed check counts, whether or not branch
protection requires it. A failed check is one whose conclusion (or legacy
status state) is `failure` or a terminal non-passed conclusion (`cancelled`,
`timed_out`, `action_required`, `stale`, `startup_failure`); `skipped` and
`neutral` are passed, never failures. Each check is read as its newest run,
and any run of the same name still in flight makes that check pending rather
than failed. `ci-observe` also reports the required checks, which come from the
base branch's rulesets and classic protection; with a merge-queue rule, policy
`github.merge_queue_only_checks` names checks that run only on merge-queue
commits. There, a requirement bound to one app (a positive ID) matches only
that app's check-run; a null or `-1` app ID, which GitHub uses for "any app",
matches a check-run (or legacy status) of that name from any app. That required
view is reporting only: it never decides whether an attempt starts. The attempt
receipt (`ci_evidence_json`, the `repair.started` event and the command output)
records the `justified_by` check name and conclusion, and every failed check
read. Refusals: `ci_not_failed` (with the observation: `pending`, `missing`,
`success`, `error` for cancelled/timed-out, or `unknown`), `stale_head`,
`head_changed_during_observation`, `pr_not_open`, `pr_identity_mismatch` and
`ci_unverified` (failed, partial or unpaginated reads). The exhaustion hold is
set only after a verified failure. `ci-observe OSAC-1234` prints the same
observation read-only, with `required` (the required checks), `failed` (every
failed check on the head) and `ci_state`. A failed check is not proof of a code
defect: diagnose it with the [CI rules](../oce-osac-lean-followup/ci-review.md)
before starting an attempt.

Repair attempts may start on any channel, scheduled or attended, under the
Agent's standing authority. No operator activation is required.

Save the common result as a JSON file under the execution workspace and call
`record --file <relative-result-path>`. It verifies the active claim and checks
that completed side effects have prior intent and notifications have local
receipts. Call `release` only after record succeeds. `status`, `list`,
`fingerprint` and `assessment-key` are read-only.

The input fingerprint is a projection of the issue, not the whole document.
Ask the helper for it directly; the helper reads the issue from Jira itself and
returns the assessment key and the input fingerprint as the same value:

```bash
python3 <absolute-script-path> assessment-key OSAC-1234
```

The offline equivalent, for an already-saved `jira issue view --raw` document,
is `python3 <absolute-script-path> fingerprint --jira --file results/OSAC-1234.json`.

Only the fields a verdict depends on are hashed: issue type, summary,
description, priority, `created` and the sorted component names. Status, labels,
assignee, the contributor field, comments and `updated` are excluded on purpose:
the workflow and humans change them during a run, and a fingerprint that moved
on its own writes would report a change that never happened. Pass the returned
SHA as the result's `input_fingerprint`, and compare it with the stored one to
decide `already_triaged`.

`effect-start ... triage_comment` requires `--fingerprint`. When it equals the
stored fingerprint *and* the issue already carries a verified triage comment, the
helper refuses with `input_unchanged_no_comment`, so a second comment on
unchanged inputs is impossible rather than discouraged. A run that recorded a
fingerprint without posting — a hold, observe, or a failed delivery — leaves the
issue writable. A materially changed issue hashes differently and posts.
Omitting the flag is refused too: `triage_comment_requires_input_fingerprint`.

### One-shot triage write

`triage-publish` replaces the triage Agent's manual effect and Jira steps:

```bash
python3 <absolute-script-path> triage-publish OSAC-1234 RUN_ID \
  --verdict AUTO_FIX --confidence 80 \
  --comment-file .oce-lean-poc/tmp/OSAC-1234-comment.md \
  --source-sha <40-hex>
```

It requires the claim for RUN_ID through the same path as `claim`: it acquires
`triage` when none exists, takes over an expired claim that left no damaging
effect, and refuses `held` otherwise. It reads the issue once and derives the
assessment key itself, appends the `[oce-lean-poc:triage:<assessment_key>]`
marker line when the body lacks it, and posts at most one comment per assessment
key. A comment already carrying that marker is adopted from its comment ID
instead of posted. It then adds the policy `jira.triage_labels` label for
`--verdict` and removes the other two owned triage labels when present,
preserving every other label. Both effects are journaled before their writes and
verified by a Jira read-back; a write that cannot be verified is `held` or
`unknown` and is never re-posted blindly. Finally it records a schema-valid
`triage` result (`outcome` `triaged`, or `already_triaged` when nothing was
written) through the same path as `record`, and releases the claim. A re-run with
the same RUN_ID reconciles an existing intent or receipt instead of writing
twice; a consumed RUN_ID replays the recorded summary as `already_recorded`.
Output is one JSON object with `ok`, `status`, `issue_key`, `verdict`,
`comment_id`, `label`, `assessment_key`, `wrote_comment` and `wrote_label`. Do
not call `effect-start`, `record`, `release` or the Jira write commands for
triage.

### PR registration and in-run Jira synchronization

`record` is the run's final write, so an autofix run cannot both register its PR
and then synchronize Jira through helpers that record. Register the verified PR
first without ending the run:

```bash
python3 <absolute-script-path> register-pr OSAC-1234 RUN_ID \
  --pr-repository osac-project/osac --pr-number 2416 \
  --url https://github.com/osac-project/osac/pull/2416 \
  --head-repository osac-dev-bot/osac --head-branch autofix/OSAC-1234
```

It requires the run's own claim (action `autofix` or `followup`), refuses a
terminal phase or a hold, and reads GitHub itself: the PR must exist with exactly
this repository, number, URL, head repository/branch and base branch, and must be
open. The verified identity is stored in the workflow and an event is journaled;
no run result is recorded and the claim stays held. Repeating the same identity
returns `already_registered`; a different identity is refused
`pr_identity_conflict`.

`pr-reference` and `lifecycle` accept `--defer-result`: they perform and verify
their writes but do not record a result or release the claim, and print the
verified receipt(s) (plus any `pending_sync`) for the run's single `record`. Use
them in that order after `register-pr`, then request the reviewer, then record the
autofix result with every receipt in `actions_completed`. A real Jira failure is
returned as `pending_sync` (effect `held`/`unknown`), not as a failed run.

### Proto changes

While policy `jira.block_proto_changes` is true, a change that touches `*.proto`
or anything under `proto/` may not open a PR: `proto/gen/` cannot be regenerated
without `buf.build` egress. Pass every changed path to `effect-start …
create_draft_pr --changed-path <path>`; the helper refuses `proto_change_blocked`
and names the paths (the flag is a guardrail, so the skill must also list the
paths itself). Record the decline through `lifecycle --set blocked --note-file`,
naming `OCE/LeanPOC/docs/GAP-PROTO-CODEGEN-2026-12-08.md` and the fact that
removing `jira-autofix-blocked` retries it after egress exists. Set the flag to
`false` only when the sandbox can generate proto code.

### The assignee as reviewer

`reviewer-login ISSUE` resolves the Jira assignee's email through the
operator-provided map `<workspace>/.oce-lean-poc/people.json` (format:
[people.example.json](people.example.json); placeholders only). It is read-only
and prints `resolved` with the GitHub login, or `skipped` with a reason
(`assignee_absent`, `assignee_email_absent`, `assignee_is_bot`,
`people_map_missing`, `people_map_invalid`, `not_in_people_map`,
`invalid_github_login`). Use it before journaling `request_review`; record a skip
or refusal in the run result `evidence` as `review_request_skipped:<reason>` or
`review_request_refused:<failure-class>`. Never invent a login and never leave
the skip unrecorded.

### PR reference

`pr-reference` is the only way to write the Jira PR-reference comment:

```bash
python3 <absolute-script-path> pr-reference OSAC-1234 RUN_ID \
  --pr-repository osac-project/osac --pr-number 2416 \
  --url https://github.com/osac-project/osac/pull/2416
```

It requires a claim owned by RUN_ID with action `autofix` or `followup` (it
reuses the claim the run already holds, including an `autofix` claim; otherwise
it acquires one like `claim`, using `followup` once a draft is open and `autofix`
before that) and the PR already registered for the issue; the URL must
be the registered `https://github.com/<owner/repo>/pull/<number>`, so another
repository, number or URL is refused `pr_not_registered`. The body is written to
a workspace-relative file under `.oce-lean-poc/tmp/`. If any comment already
contains the marker `[oce-lean-poc:pr:<owner/repo>#<number>]` — including one
posted before a migration cleared the journal, which is how OSAC-4074 acquired
three identical comments — the helper adopts that comment as a verified
`pr_reference` effect and posts nothing. Otherwise it journals the intent, posts
one marked comment, reads the issue back and finishes `verified` with the real
comment ID; a read-back that lacks the marker is `unknown` and refused, never
re-posted. A verified `pr_reference` receipt with no marked comment in Jira (an
operator deleted it) is refused `pr_reference_already_posted`, not adopted again
and not re-posted. Finally it records a schema-valid result through the same
path as `record` and releases the claim; a replay of a consumed RUN_ID prints
`already_recorded`. Output is one JSON object with `ok`, `status`, `issue_key`,
`pr`, `comment_id`, `wrote_comment` and `marker`. Do not post this comment by
hand.

Two interleavings remain inherent and are accepted, not guarded in code: two
processes sharing one RUN_ID can both pass the intent check and both post, so a
RUN_ID must be unique to one turn; and a runner that stalls past its lease can
still fire an already-authorized post. The marker check makes the common replay
safe; these two need the caller's discipline.

### Lifecycle labels and the merge status

`lifecycle` is the only way to write the workflow-owned lifecycle labels:

```bash
python3 <absolute-script-path> lifecycle OSAC-1234 RUN_ID --set merged [--expected-head <40-hex>]
python3 <absolute-script-path> lifecycle OSAC-1234 RUN_ID --clear ci_failing
```

`--set` is one of `blocked`, `pr_open`, `merged`, `closed`, `ci_failing`,
`max_retries`, naming `jira-autofix-blocked`, `jira-autofix-review`,
`jira-autofix-merged`, `jira-autofix-rejected`, `jira-autofix-ci-failing` and
`jira-autofix-max-retries` in `jira.lifecycle_labels`; pass exactly one of
`--set` / `--clear`. The helper requires a claim owned by RUN_ID: it reuses
the claim this run already holds (any action in `autofix`/`followup`),
otherwise acquires `followup`, reads the issue once, adds the requested label
and removes what the removal matrix names, preserving every label outside the
owned set. `blocked`, `pr_open`, `ci_failing`, `merged`, `closed` are exclusive:
each removes the others (`merged`/`closed` also remove `max_retries`).
`ci_failing` REPLACES `pr_open` — a red PR is no longer also shown as in review;
going green sets `pr_open`, which removes `ci_failing`. `blocked` is absorbing:
setting `ci_failing` while `blocked` is present writes nothing
(`blocked_supersedes_ci`). `max_retries` is the only additive marker: the repair
budget for the PR is exhausted and it lingers until the PR goes terminal. A PR is
required for every `--set` except `blocked`
(refused `pr_not_registered` before the claim); `--clear` needs none. The
requested state is checked against GitHub unconditionally: `merged` is refused
`pr_state_mismatch` unless GitHub reports the PR merged, `closed` is refused on
a merged PR, and `pr_open`, `ci_failing` and `max_retries` are refused
`pr_not_open` unless the PR is open. Each write
is journaled before it happens and verified by a Jira read-back; a refused edit
is `held` or `unknown`, never retried blindly. `--set pr_open` and `--set merged`
also project their status map: the status is re-read immediately before the move
and moved to the mapped `to` — `jira.status_transition_map.draft_open` (New or
ASSIGNED to `POST`) for `pr_open`, `…merged` (`POST` to `ON_QA`) for `merged` —
only when it is still named in that map's `from`; `jira issue move` resolves the
target by name, so a status that left the source list in the meantime is a
skipped move. A status outside that map — including a human's move already to
the target, or `POST` on a `pr_open` — is never moved and is reported as
`status_outside_map:<status>`; the labels are still corrected. The labels belong
to the workflow even when a human changes
the status; only status transitions are gated by the map. A `held` lifecycle
effect from an earlier run must be re-armed with `effect-retry` before
`lifecycle` can rewrite it; a lease takeover does not resurrect it. The phase
advances to `draft_open`, `merged`
or `closed` when `PHASE_TRANSITIONS` allows it, and a refused transition keeps
the current phase with `phase_transition_refused` in `evidence` rather than
failing. The helper records a schema-valid result through the same path as
`record` and releases the claim; repeating RUN_ID on correct state prints
`no_change` and writes nothing. With `--defer-result` it instead performs and
verifies the writes, leaves the claim held, and prints the verified `receipts`
and any `pending_sync` for the caller's single `record` (the in-run autofix
path). `--set blocked --note-file` under an autofix claim always defers this way:
the note is the same-run evidence `record` requires before an autofix decline,
so the helper posts it and leaves the run's claim for that `record`. A
`--set blocked` with no `--note-file` is refused `autofix_decline_note_required`
under an autofix claim unless this run already journaled a `blocked-note-`
effect; a decline may never be silent. A consumed RUN_ID only replays the set it
recorded; a `no_change` run replays only while that set's label is still
applied. Output includes `ok`, `status`, `issue_key`,
`set`, `label`, `previous_labels`, `status_moved`, `wrote`, `outcome`,
`evidence`, `receipts` and `pending_sync`.

`record` validates the full result schema and refuses: an effect of this run
still in `intent` or a notification still `pending` (finish them first);
`actions_completed` entries not already `verified` with the same receipt;
`pending_sync` entries that disagree with the journal (new entries may only
queue `pending` `jira_status`/`jira_pr_reference` work); a changed PR identity
(repository, number, URL, head repository/branch, base); a merged or closed PR
with a non-terminal phase; and an invalid phase transition. Phases are `discovered → triaged → fixing → draft_open →
merged|closed`, plus `handed_off` from any non-terminal phase; `fixing` may
return to `triaged`; `draft_open`, `merged` and `closed` need a registered PR;
terminal phases only re-record themselves.

`human_hold: true` sets a hold (`waiting_reason` may name `needs_authorization`,
`pr_conflict` or `recovery_required`; otherwise `human_requested`). Only
`attempt-start` sets `max_iterations`. While the PR is unfinished a hold ends
only through an allowlisted human's Jira approval that the helper reads itself:
`continue` for `max_iterations`, `hold-release` for every Agent-requested
reason. A result with `human_hold: false` is refused
(`hold_clear_requires_approval`, naming the command) while a hold is set.
The exception is a result that records a merged or closed PR with
`human_hold: false`.

A `merged` or `closed` phase is committed only on GitHub's word, with or
without a hold: the result must carry the PR in that state
(`terminal_phase_requires_matching_pr_state`), and the helper reads the PR
already registered for the workflow. A result cannot register the PR it
finishes (`phase_requires_registered_pr`; a different PR is
`pr_identity_conflict`). If GitHub shows that state, the phase is committed
and any hold on the observed PR ends. Another state, another PR or "not found"
refuses the result as `terminal_pr_unverified`. A credential or permission
failure (HTTP 401/403, or no `gh` credential) refuses it as
`github_access_denied` with `operator_action`; the claim is kept, so the same
run repeats `record` once the credential is fixed. If GitHub cannot answer
(no response, HTTP 429/5xx, unusable body), the run is recorded and its claim
can be released, but the workflow keeps its phase, PR binding, hold and
follow-up plan. The output carries `terminal_pr: "unverified"` and a
`terminal_pr.unverified` event names the reported state and reason; a later
`followup` run that reports the finished PR again retries. Every ended hold keeps a
`hold_releases` row (basis `approval`, `continuation` or `terminal_pr`; `continue`
also writes `continuations`), shown by `status` and by a `hold.released` event. Holds refuse autofix
claims, branch/PR writes and repair attempts;
follow-up observation, Jira/Slack synchronization and reconciliation continue.
A fixed run ID is consumed by its result, abandonment, recovery or lease expiry
and cannot claim again.

If a run stops before any `effect-start`, notification or repair attempt, it
calls `abandon ISSUE RUN_ID --reason <token>` as its last command instead of
leaving the claim behind. The command refuses with `abandon_has_effects`,
`abandon_has_notifications` or `abandon_has_attempt` once the run has written
anything, and keeps the claim. A notification that is still `pending`/`unknown`
after the run budget does not block: it is marked `held` (never resent) and the
abandon proceeds. Operator `recover` remains for runs that wrote or cannot tell.

If a run crashes before recording, its claim stays. Claims expire only after the
run budget plus a 300-second grace, when the helper has already stopped that run
from starting any write (`run_budget_exceeded`), so no second writer can appear.
A `claim` by another run then takes over an expired claim that left no effect a
blind retry could damage:

- A `pending`/`unknown` notification never blocks. It is marked `held` (never
  resent) and its key is reported in `took_over.held_notifications`.
- An `intent`/`unknown` effect whose operation is idempotent — `triage_labels`,
  `lifecycle_labels`, `triage_comment`, `pr_reference` or `milestone_comment` —
  never blocks. It is left untouched for the next run to reconcile by reading
  Jira, and listed in `took_over.reconcile`.
- An `intent`/`unknown` `publish_branch`, `create_draft_pr`, `update_branch`,
  `jira_status`, `review_reply` or `request_review` still blocks, because a
  blind retry could damage state.

The takeover writes a `claim_recoveries` row (`operator_id` `lease-expired`,
reason `run_budget_expired`, evidence naming what was checked), keeps the old
run ID consumed, emits `claim.expired`, grants the new claim through every
normal check and reports `took_over` with the prior run ID, its age, the
effects to reconcile and the notifications it held. An expired claim blocked by
a damaging effect still needs an operator: the `held` refusal adds
`lease_expired: true` with the uncertain entries, which the operator
reconciles before performing operator-only recovery using the helper:

```bash
python3 <absolute-script-path> recover OSAC-1234 RUN_ID \
  --operator occ-workspace-files --reason interrupted-tool-result \
  --evidence cron-run-error --evidence no-active-process \
  --confirm-stopped --confirm-effects-reviewed
```

Supply evidence only after verifying the exact old run ended and reviewing Jira,
GitHub and Slack for possible effects. A damaging effect is never taken over by
age alone; the operator is the one who resolves it. The
command refuses claims with an
unrecorded run result, or with the interrupted run's own `intent`/`unknown`
effects, unless a past-budget run's `pending`/`unknown` notifications are held
(never resent) and named in `held_notifications`; entries left by earlier
completed runs do not block it. After checking the external service, the
operator resolves each listed entry with `effect-finish` (effects) or
`notification-finish` (notifications) under the interrupted run ID, then
retries recovery. Known `held` effects remain
pending with their retry count. It records an immutable recovery audit and
deletes only the matching claim; it does not create a successful run result or
clear workflow holds. A repeat for the same recovered run is idempotent. Never
run `recover` from a workflow run, delete the database or edit it directly.

## Deployment

Deploy `state.py` and `policy.json` together. A new helper with an older
three-key `jira.lifecycle_labels` policy makes `lifecycle` and `next-work` (the
scheduled safety net) fail `state_policy_invalid` until the policy file is
copied too; the other commands keep working, and copying the policy before the
helper is safe.

## Scheduled safety net

Two scheduled (cron) jobs start with `next-work`. It is read-only: it takes no
claim and writes nothing to Jira or the database.

The PR follow-up job runs:

```bash
python3 <absolute-script-path> next-work --action followup
```

It selects from local state only: a workflow with a registered PR in
`draft_open`, not held, not freshly claimed and due, ordered by its most recent
`followup` run (never-checked first). A recent `no_change` follow-up keeps that
PR quiet for 20 minutes; a run that changed something stays due. It prints
`{"ok":true,"action":"followup"|"none","issue_key":...,"reason":...,
"candidates":{"followup":N}}`. Follow up exactly the PR it names, through the
follow-up skill below; never "the first registered PR".

The safety-net job runs:

```bash
python3 <absolute-script-path> next-work --action any --limit-age-days 2
```

`--action any` (the default) names exactly one autofix or triage item;
`--action autofix` and `--action triage` restrict it to one bucket, and `any`
never returns a follow-up. It prints `{"ok":true,"action":"autofix"|"triage"|
"none","issue_key":...,"reason":...,"candidates":{"triage":N,"autofix":M}}`.
Autofix outranks triage, and within each it picks the oldest eligible bug.
Perform exactly that one action for that one key through the normal skill below
(autofix: claim, verify, publish, record; triage: claim, assess, comment, label,
record). On `none`, do nothing and end the turn with `NO_REPLY`. Do not scan
for other work, and do not work a second issue in the same turn.

## Operator-only: releasing a stuck hold

This section is for the operator, not the Agent. Never run `operator-release`
from a workflow run, and never replace it by editing the database.

Migration maps schema-1 `waiting_human` to a lifecycle phase plus a hold whose
ID is `<issue>:migrated-v1`. While that hold is set, `claim` refuses `on_hold`,
and the only way out available to a workflow run is `hold-release`, which needs
an allowlisted human's `claw-release` Jira comment. Where no such approval
exists the issue cannot be worked at all. After verifying that the hold is genuinely stale and the issue
state matches the intended target phase, clear it (the helper itself refuses a
live claim, so recover or finish that run first):

```bash
python3 <absolute-script-path> operator-release OSAC-1234 \
  --to triaged --operator occ-workspace-files \
  --reason migrated-v1-hold-stuck \
  --evidence OSAC-1234:migrated-v1 --evidence jira-status-verified
```

`--to` must be a lifecycle phase the current one may transition to and must not
be terminal: `merged`, `closed` and `handed_off` are refused with
`cannot_release_to_terminal_phase` because reopening a terminal issue is out of
scope. `--to` may equal the current phase, which clears the hold in place. The
command applies the invariants `record` applies, so it cannot move the issue
where a run could not: an unusable PR binding keeps its existing problem code
(`pr_outside_registered_repositories`, `invalid_pr`, `invalid_pr_json` and the
rest), a merged or closed PR on a non-terminal target refuses
`terminal_phase_requires_matching_pr_state`, a PR phase needs a registered PR
(`phase_requires_registered_pr`), and a registered open PR only binds
`draft_open` (`phase_contradicts_registered_pr`). Other refusals:
`active_claim` (a run still owns the issue; the refusal names `owner_run_id` and
`action`, so recover that run or wait for it to record and release),
`hold_requires_continuation` (a `max_iterations` hold is lifted only by
`continue`, which adds the approved extension), `no_active_hold` (including a
repeat of a completed release), `terminal_phase` (the workflow is already
terminal), `phase_transition_refused`, `hold_id_missing` and
`hold_release_exists`. Every refusal leaves the database unchanged. An unknown
phase fails with `invalid_release_phase` and an unknown issue with
`issue_not_found`; an `--operator` that is not a token fails with
`invalid_operator_id`, because it also forms the audit run ID.
`--operator`, `--reason` and each `--evidence` are stripped first, so a
whitespace-only value counts as absent and refuses with
`release_requires_operator_reason_and_evidence`; the reason and each evidence
reference are bounded single-line values.

A hold on an issue whose registered PR is already `merged` or `closed` cannot be
released by this command: every non-terminal target contradicts the PR
(`terminal_phase_requires_matching_pr_state`) and terminal targets are refused.
That case ends only through `record`, which commits the terminal phase after
GitHub confirms the registered PR and supersedes the hold. Do not work around
it by rewriting `pr_json`, deleting rows or editing the database.

One transaction writes exactly one `hold_releases` row and one `hold.released`
event, then clears `hold_reason`, `hold_id`, `hold_set_at`, `waiting_reason`,
`next_action` and `next_action_at` and sets the target phase. The event carries
`source: operator` with `operator`, `reason`, `evidence`, `release_id`,
`from_phase` and `to_phase`. `hold_releases.basis` accepts no operator value, so
the row is written as `approval`; `jira_comment_id` and `approver_account_id`
stay NULL and the operator identity and evidence references are kept in
`reason`. The command grants no authorization, budget, claim, effect,
notification, repair attempt or run result: the issue returns to the normal
claim path and every later guard still applies.
