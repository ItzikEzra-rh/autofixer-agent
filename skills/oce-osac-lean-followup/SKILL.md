---
name: oce-osac-lean-followup
description: Monitor and advance one registered OSAC autofix PR through CI, review and terminal reconciliation. Applies to existing owned PRs, not new fix selection or PR creation.
metadata:
  version: 0.1.0
---

# OSAC PR follow-up

Use the [workflow contract](../oce-osac-lean-state/workflow.md). Ownership requires
the registry's exact repository/PR/issue binding, not bot authorship alone. A
scheduled follow-up takes its work from `next-work --action followup --limit N`,
never "the first registered PR". It returns `items[]` in red-first order with
`priority` (`red_actionable`, `red_waiting`, `unseen`, `due`), `issue_key`,
`ci_marker` and `observed_head`. Process the items one at a time, strictly in that
order: for each use the per-PR run id `<RUN_ID>-<issue_key>` — `claims.run_id` is
unique, so never reuse one RUN_ID across PRs — and finish claim → work → record →
release before starting the next. Stop the batch on a `start + 1500 s` deadline,
9 writes total, three consecutive `setup_blocked`, or a helper fault on the first
item. Skip one item and continue on claim refusal, `waiting_human`, still-running
CI (treat as `no_change`), a terminal PR, or an exhausted daily write budget.
`N` defaults to 3 (clamped to 1..5), so a bare `--action followup` already
returns the batch; loop every item in `items[]`.

1. Acquire the shared local claim for write-mode work. Read current Jira, PR
   head/base, complete relevant reviews/threads and CI.
   Read state, outstanding synchronization, human holds and attempt counters.
   Existing retry branch names are valid when registered; do not require
   `chai/...` or derive a new branch from the issue key.
2. If merged/closed, verify the forge event, record phase and reconcile pending
   Jira/milestone effects, including an explicitly enabled mapped status
   transition. Do not create a replacement or infer QA/closure from a merge.
   On a confirmed merge apply `lifecycle ISSUE RUN_ID --set merged`; on a
   confirmed unmerged closure apply `lifecycle ISSUE RUN_ID --set closed`.
   That command owns the four lifecycle labels and, for a merge, moves `POST` to
   `ON_QA` only when the current status is a mapped source; it never regresses a
   human status change. Terminal Jira/stop labels revoke code writes; retain terminal observation and
   previously authorized synchronization unless a human explicitly forbids it.
   `record` itself confirms the PR's state on GitHub. If it returns
   `terminal_pr: "unverified"`, the phase did not advance: do no terminal
   synchronization this run; a later follow-up retries.
3. For an open PR, diagnose using
   [CI and review rules](ci-review.md). Waiting/known unchanged
   blockers produce no notification. Never call generic mergeStateStatus
   BLOCKED a new failure without identifying the cause. A failed check is never
   repaired speculatively and never left silent: that rule allows at most one
   evidence-backed `ci_rerun` per check per head per 6-hour
   `CI_RECHALLENGE_SECONDS` window; after it passes on an unchanged head,
   re-read the logs and decide again (rerun once more, or repair if the
   failure is attributable), and otherwise exactly one
   `pr_comment` notice per head, journaled with `--expected <check>@<head>` or
   `blocked@<head>`. Keep every worktree, body file and result path under
   `/sandbox/enterprise`.
4. Status/reference/label synchronization may use a separate jira:status grant;
   it does not grant code or branch writes. Without assisted mode and explicit
   followup:write authority, return code proposals only. With code authority
   and valid lock, batch in-scope work in the registered
   workspace as one helper repair iteration, and validate proportionately.
   There are two authorized repair paths, one attempt per run in either:

   - **CI-failure repair**: `attempt-start` before code changes (the helper
     allows one `update_branch` push per run). `attempt-start` verifies on
     GitHub that a check failed on the current head — any failed check, not
     only a branch-protection-required one; it does not decide that the
     failure is a code defect. When the failure is attributable to this PR's
     diff: read the linked Jira issue first (the issue the registered PR
     references), decide whether the tests or the implementation contradict
     the issue's stated acceptance criteria, fix that side only, push one
     bounded commit and let CI rerun. If the issue is ambiguous, or the fix
     demands a product decision no reviewer or ticket has made, STOP and
     report with file:line — do not commit. Never weaken a test past its
     meaning to make a check green, and never invent spec; the ticket, not
     greenness, arbitrates.
   - **Review-thread repair**: when an open human review thread, or a human issue
     comment carrying no `oce-lean-poc` marker, asks for a concrete, bounded
     code change inside the PR's approved scope (for example, wire the named
     test into the scenario list), journal the finding first
     with `evidence-seen ISSUE RUN_ID github_review <comment-id> <head8>
     --head <head> --disposition accepted`, then `review-attempt-start ISSUE
     RUN_ID review:<comment-id> --head <head>`. The helper refuses without that
     journal row, without a live head match, or over the PR/problem budgets;
     a problem key repeats at most `max_fix_attempts_per_problem` and the PR at
     most `max_repair_iterations_per_pr`. This path is authorized under the
     standing PR-follow-up grant for registered PRs; no attended activation is
     required.

   In both cases: verify remote head again after the work; unexpected
   human/other-worker movement pauses writes. Never force-push to a branch
   other than its own `autofix/*` branch, rebase history outside the single
   permitted case below, mark ready, approve, merge, close or transfer the PR.
   Scope expansion, conflicting reviewers, security or architecture decisions
   are not repairable: do not code them; record them and answer the thread
   per step 5 (decline with reason) or escalate when the reviewer must decide.
   Permitted rebase (mirroring the exclusion block): exactly one `git rebase`
   of the registered PR's own `autofix/*` branch onto its current base branch
   per run, only while no reviewer approval is on the current head, followed by
   exactly one push of the rebased branch (new sha; never any other branch).
   Note the head change in the PR reference comment. Anything more stays
   excluded.
5. After evaluating each review thread, reply in the thread once per change
   (fixed or declined). A `Fixed in <sha>` reply is mandatory in the same run
   once the push is verified on the remote head; if the push is held or fails,
   do not post it and record the decision for the next run instead. Do not
   defer the reply to a later run or gate it on CI conclusions — CI's verdict
   comes later, but the reviewer asked for something; answer once the work is
   verified on the remote. The reply states what changed and the current CI
   state honestly (pending vs green); it never claims an unrun check passed.
   One reply per thread per head commit; a second run on the same head must not
   reply again. A reply is one of:
   `Fixed in <short-sha>: <what changed, one or two sentences>` or
   `Not changing this: <reason grounded in code or scope, with file:line when
   relevant>. <what a human should decide if they disagree>`. After a
   review-driven repair and its reply, re-request review from the reviewer who
   raised the thread: journal a `request_review` effect (allowed under this
   action) and issue it before the run records. A repaired review with no
   reply and no re-request is an incomplete run — do not record it. End every reply
   body with the hidden marker `<!-- oce-lean-poc:reply:<head7> -->`; that marker
   is the dedupe key. Reply only when there is a decision: no acknowledgements,
   no "thanks", no status chatter, no questions that block on the reviewer.
   Never resolve or close a thread, never resolve a conversation, never
   approve/request changes, never @mention, never reply to non-allowlisted bots,
   and never reply on a stale head — re-read the PR head first and, if it moved
   unexpectedly, stop and report. Never reply to its own output: identify that
   by the `oce-lean-poc:reply` marker and by its own commits/PR authorship, not
   by account. When the authenticated account is shared with a human operator, a
   comment on a registered PR with no `oce-lean-poc` marker is human input and is
   evaluated like any other human finding. For items escalated to a human
   (architecture, scope expansion, conflicting reviewers), reply once with
   `Not changing this: …` naming the boundary and the human decision required —
   silence strands the reviewer; record the escalation in the result and the
   run summary as well. Security findings still get no substantive reply:
   record and escalate only. Cap at 5
   replies per run; if more are needed, reply to the most material ones and
   record the rest as deferred.

6. Finish the attempt, then record review/check IDs addressed, evidence and new
   head. Repair budgets (per PR and per problem) survive new heads, runs and
   restarts. On `limit_reached` stop repairing: for the PR budget the helper has
   set a `max_iterations` hold, so send one focused `human_action_needed`
   request keyed by its hold ID, naming the Jira approval line
   (`claw-continue <hold ID> +N <reason>`) and how many grants remain, and run
   `lifecycle ISSUE RUN_ID --set max_retries --defer-result` in the same run so
   the Jira ticket carries `jira-autofix-max-retries` for the dashboard and
   humans — `merged`/`closed` clears it later; for a problem, hand it off with
   one focused request and the same `--set max_retries` call. Any followup that
   ends waiting_human (architecture, scope expansion, conflicting reviewers)
   also runs `lifecycle ISSUE RUN_ID --set blocked --defer-result` with a
   `--note-file` naming the needed decision, so the ticket is never silent. On later runs under that
   hold, call `continue` before any repair; `no_valid_approval` is a quiet
   wait, not a new request. The sweep now selects issues under a
   `max_iterations` hold precisely so this happens without a human nudge: on
   every such run, look for a `claw-continue` approval first, lift the hold with
   `continue` when one exists, and otherwise record a quiet no-change. Human pause or takeover persists across restarts and scheduled
   invocations.
7. Save the common [result](../oce-osac-lean-state/result.schema.json). Use the
   configured messaging tool only for new material human action/readiness or
   verified terminal events, reusing the saved issue thread and event identity.
   Record receipt/unknown delivery locally; routine pushes stay on the PR/state.
   Keep pending sync after phase changes. Release the claim after saving;
   scheduled completion is NO_REPLY.
