---
name: oce-osac-lean-autofix
description: Implement one explicitly authorized OSAC bug fix and publish or reconcile its PR. Applies to approved fix execution, not triage recommendations or ongoing PR review.
metadata:
  version: 0.1.0
---

# OSAC authorized autofix

Use the [workflow contract](../oce-osac-lean-state/workflow.md) and
[operations](../oce-osac-lean-state/operations.md). One issue and
one owned workspace.

1. Require assisted mode, verified local helpers, a durable issue claim,
   current scoped authorization and all autofix gates. Re-read issue inputs and approved scope. Material
   ambiguity returns `waiting_human` with a hold; never infer authorization from AUTO_FIX.
2. Check active runs, registry, fork refs and upstream PRs before preparing code.
   If a verified matching PR exists, register/reconcile it and return
   `existing_pr`; do not run another fix or announce its existence repeatedly.
   Uncertain reads block competing publication.
3. Refresh the approved source and prepare an owned worktree through the local
   helper. Resume only verified owned work. Keep abandoned work untouched; a restart
   needs a new path/branch and recorded base. Do not clone missing source.
4. After successful gates and lock claim, project the configured Jira fixing
   status. Do not add a fixing label; the claim and state record mark active work. The New gate selects fresh work only; after
   this run's verified status transition, revalidate against its expected
   current status and ownership rather than rejecting its own transition.
   Implement only the approved scope. Perform focused validation and diff
   review. Follow the fast-draft validation policy in operations and record
   real limitations; no full infrastructure setup solely for this run.
5. Publish the exact branch to the approved bot fork using the verified
   tool path in operations, then verify the remote commit. Search before PR
   creation and reconcile uncertain responses. No meaningful diff means
   `no_change`, not PR success. No force-push, upstream push, merge or ready.
   Before opening a PR, list the changed paths (`git -C <worktree> diff
   --name-only <base>` plus any added files). **Proto rule:** while policy
   `jira.block_proto_changes` is true, a change that touches `*.proto` or
   anything under `proto/` may not open a PR, because `proto/gen/` cannot be
   regenerated without `buf.build` egress. Do not publish or open anything for
   that change; take the decline path in step 8 with the proto note.
6. Open the PR ready for review, not as a draft, with title
   `OSAC-<key>: <one-line imperative summary>` — the required `jira-reference`
   check reads the title and fails on a bare summary or other prefix — and a
   body opening with `## Summary` (2–4 bullets on what changed and why, citing
   `https://redhat.atlassian.net/browse/OSAC-<key>`) then `## Validation` (what
   was and was not run; never claim an unrun check passed). Set the description
   at creation; later edits are optional and not journaled. Pass every changed
   path to `effect-start … create_draft_pr --changed-path <path>` so the helper
   refuses a proto change even if this review was skipped. Once GitHub verifies
   the PR, do the Jira/Slack synchronization in this same run, before recording:
   - `register-pr` saves the exact verified identity under this run's claim and
     does not end the run. Never call `record` to register the PR; that consumes
     the run and forces the Jira writes into later follow-ups.
   - `pr-reference … --defer-result` posts or adopts the one marked Jira comment.
   - `lifecycle … --set pr_open --defer-result --expected-head <sha>` adds
     `jira-autofix-review`, removes the other exclusive owned labels (and
     `ci_failing`, which the follow-up path reapplies) and moves status per
     `status_transition_map.draft_open` (New|ASSIGNED → POST).
   - Request the reviewer (step 7), then `record` one result carrying every
     returned receipt in `actions_completed`. Only a real Jira failure stays in
     `pending_sync` (with its held/unknown effect); never turn a verified PR
     into a failed publication or start another fix.
7. Request the issue assignee as reviewer through the journaled `request_review`
   effect. This step is mandatory, not best-effort. Resolve the address with
   `state.py reviewer-login OSAC-<key>`, which reads the operator's people map
   at `<workspace>/.oce-lean-poc/people.json` (format: [people.example.json]
   (../oce-osac-lean-state/people.example.json)). When it resolves a login,
   `effect-start` `request_review`, POST the request with `gh api …/requested_reviewers`,
   read the requested reviewers back and finish `verified`. A GitHub refusal
   finishes `held` with its failure class. When it skips or GitHub refuses,
   record `review_request_skipped:<reason>` or `review_request_refused:<failure-class>`
   in the result `evidence` — a review that was never requested is never silent.
   An unresolved person never fails the publication and is never retried blindly.
8. **Never decline silently.** When you decide not to fix an eligible issue —
   already fixed upstream (name the PR/commit), cannot reproduce in current
   source, out of scope, ambiguous, a proto change blocked by policy, or a
   validation gap you cannot work around — explain it on the ticket **before**
   recording, in this same run: write a short note (what you checked, the
   evidence with file:line or upstream PR/commit, and what a human should do:
   close it, clarify it, or remove the label to retry) to a file under
   `/sandbox/enterprise/.oce-lean-poc/tmp/` and run
   `state.py lifecycle OSAC-<n> <run_id> --set blocked --note-file <file>`
   with this run's own RUN_ID. Under the run's existing autofix claim the helper
   posts one marked Jira comment, applies `jira-autofix-blocked` and leaves the
   claim for this run; it does not record. Then record the decline result
   (`no_change`/`skipped`, or `blocked`) and release the claim. That label takes
   the issue out of the autofix queue until a human removes it. A
   proto decline note must say, in substance: the change needs `proto/gen`
   regeneration; generation is blocked on `buf.build` egress in the agent
   sandbox; see `OCE/LeanPOC/docs/GAP-PROTO-CODEGEN-2026-12-08.md`; remove the
   `jira-autofix-blocked` label to retry after that egress exists.

   ```text
   Blocked: this fix needs generated proto code.

   The change touches <paths>, so proto/gen must be regenerated before the tree
   can build. Generation needs the remote buf.build plugins, and the agent
   sandbox cannot reach buf.build (see
   OCE/LeanPOC/docs/GAP-PROTO-CODEGEN-2026-12-08.md).

   No PR was opened. Remove the jira-autofix-blocked label to retry once
   buf.build egress exists.
   ```
   A transient environment failure (network, eviction) is not a decline: record
   it; the selector retries after its cooldown.
9. Save the common [result](../oce-osac-lean-state/result.schema.json) with the
   receipts from the in-run sync and any `pending_sync`. Send one
   `draft_opened` thread notification for a new PR through the configured
   messaging tool and record its receipt. A new actionable blocker may produce
   one `human_action_needed` message. Known blockers/existing PRs remain quiet.
   Release the claim after saving; scheduled completion is NO_REPLY.
