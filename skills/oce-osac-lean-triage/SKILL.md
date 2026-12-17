---
name: oce-osac-lean-triage
description: Assess one OSAC Bug against current source and verified issue evidence, then return AUTO_FIX, NEEDS_INFO or NOT_FIXABLE. Applies to triage and new evidence, not fix execution or PR follow-up.
metadata:
  version: 0.1.0
---

# OSAC bug triage

Follow the workspace policy and
[workflow contract](../oce-osac-lean-state/workflow.md). Triage
never starts autofix.

1. Confirm the selected issue, trusted invocation, mode and gates; acquire the
   shared local issue claim before any write-mode work. Read complete issue
   context, distinguish human evidence from bot assessments, and check registered
   work and existing PRs. A missing tool or source is `setup_blocked`, not NEEDS_INFO.
2. Refresh, then use the source. Before any source read, run the flock'd
   refresh against the bare mirror
   (`flock -x repos/osac.git/.oce-lean-poc.lock git --git-dir=repos/osac.git fetch --no-tags origin`)
   and use the resolved `refs/remotes/origin/main` SHA. The fetch is
   mandatory but staleness is never fatal: if it fails, proceed from the
   existing snapshot and record the snapshot SHA plus the fetch failure in
   evidence and in the comment body ("source at <short-sha>, refresh failed:
   <reason>") — never claim currency you do not have. A snapshot that is days
   old is still a valid basis when its age is disclosed. A missing mirror or
   worktree entirely is `setup_blocked`, not NEEDS_INFO. Ground the cause in
   concrete files/functions and verify related issues/PRs before citing
   them. Distinguish current main, released code and the user's deployed
   version.
3. Apply [assessment rules](assessment.md). An active/published fix
   routes new evidence to follow-up/hold, never a competing fix or label reset.
4. In observe mode return the assessment without mutation. In triage/assisted
   mode, write the comment body (layout rules in
   [assessment rules](assessment.md)) to
   `/sandbox/enterprise/.oce-lean-poc/tmp/<KEY>-comment.md`, then run exactly:

   ```bash
   python3 <absolute-script-path> triage-publish OSAC-1234 RUN_ID \
     --verdict <AUTO_FIX|NEEDS_INFO|NOT_FIXABLE> \
     --comment-file .oce-lean-poc/tmp/OSAC-1234-comment.md \
     --confidence <60-100, AUTO_FIX only> --source-sha <40-hex>
   ```

   The helper reads the issue itself, derives the assessment key, appends the
   marker line, posts once, adds or removes only the owned triage labels,
   verifies by reading Jira back, records the result and releases the claim.
   Do not run `assessment-key`, `effect-start`, `record` or `release` for
   triage, and do not call the Jira comment or label commands directly.
5. Report the command's JSON. `triaged` or `already_triaged` means done; an
   unchanged issue never gets a second comment, and a re-run with the same
   RUN_ID writes nothing. On `held` or `unknown`, do not re-post: report the
   status, the operation and any failure class, and leave the claim for the
   documented reconciliation (verify Jira, `effect-retry` under the same
   effect ID, or operator recovery).
6. An unchanged result has notification=null. In enabled modes an authorized
   completed assessment may send one initial/materially changed summary through
   the configured messaging tool, recording its event key/receipt. It never
   announces that a fix started. Follow the scheduled NO_REPLY/manual response
   convention.
