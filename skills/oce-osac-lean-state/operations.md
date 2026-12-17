# Tool operations

Use installed, verified tools and the state skill helper. Its commands are
short-lived and run inside the Agent workspace; it does not start a background
service. Missing helper files or database state block write mode. Do not invent
unavailable helper commands or treat instructions as proof a capability works.

## State and claims

Use the imported `oce-osac-lean-state` skill's absolute `state.py` path.
Before write mode, verify that it resolves under `/sandbox/enterprise/skills`
and that the same `.oce-lean-poc/state.sqlite3` is visible from a separate
isolated Agent session. A missing helper, DB, or shared path disables writes.

The source package's observed Codex workspace is `/sandbox/enterprise`; the
helper derives its database root from its installed skill path. Initialize it
once after shared-path verification. Use the helper for claims, effects,
evidence, attempts and notification receipts. Do not manipulate the SQLite DB
with ad hoc SQL or edit workspace JSON state by hand.

Every path the Agent reads or writes must be inside `/sandbox/enterprise`.
Never use `/tmp`, `/dev/stdin`, `mktemp`, a pipe into the helper, or a shell
variable holding a path. Scratch files go under
`/sandbox/enterprise/.oce-lean-poc/tmp/` with a literal name. The sandbox asks
for approval before any action outside the workspace, and in webhook or
scheduled turns no one answers, so the command is rejected.

For each write run, create a unique `run_id`, then acquire the issue claim before
Jira/GitHub/Slack effects. Record intent before each effect, verify through the
service, save the structured result, then release the claim. A turn that stops
before any effect, notification or repair attempt calls `state.py abandon ISSUE
RUN_ID --reason <token>` as its last command, which releases the claim and keeps
the run ID consumed; one that may have written leaves the claim. A claim older
than the run budget plus a 300-second grace is expired: the helper already
refuses that run every write-authorizing command, and a later `claim` takes over
an expired claim that left no damaging effect (a `pending`/`unknown`
notification is held, never resent, and idempotent effects are left for the next
run to reconcile). A claim whose run left an `intent`/`unknown`
`publish_branch`, `create_draft_pr`, `update_branch`, `jira_status`,
`review_reply` or `request_review` still needs an operator: its `held` refusal
adds `lease_expired: true` and the uncertain entries. Never take over a claim
that has such an effect without reviewing the external services; use the
operator-only `state.py recover` procedure in the state skill. It records a
recovery receipt and releases only that run's claim after checking unresolved
effects, holding any past-budget notification instead of resending it. It does
not turn the failed run into a success.

Reserve a stable notification event before sending. Send only when the helper
returns `send`; on `duplicate` stay quiet, and on `reconcile` search the saved
issue thread before retrying. Save the returned channel/thread/message IDs with
`notification-finish`. A timeout becomes `unknown`, never an automatic resend.

## Jira CLI

Use the pinned Jira CLI with existing Secret-backed authentication. Inspect its
--help for supported syntax. Parse issue JSON locally; never print credential
configuration, environment variables or unrelated private fields.

Required operations are exact-key issue reads/JQL, complete comments, comment
creation/read-back and owned label updates. Contributor verification and
authenticated-identity checks apply only to the autofix eligibility gate; they
are not gates for triage comments or owned label edits.
An empty or inconclusive `jira me` result is not an authentication failure and
must not block any write, including a fix. The contributor gate is satisfied by
the issue's Contributors field naming the configured bot account; `currentUser()`
in the eligibility JQL is a convenience and never an identity proof. Treat only an explicit
authentication rejection (for example 401/403) from a permitted Jira operation
as an auth problem; otherwise proceed with reads, the comment and owned label
edits using the existing Secret-backed authentication.
Check pagination/counts. Missing CLI support blocks that operation; no REST,
MCP or curl fallback. Use add/remove label operations that preserve other edits.
Full-set replacement needs concurrency detection; otherwise report the gap.
A local claim does not exclude other Jira bots.

Write with these invocations and no others:

```bash
/usr/local/bin/jira --config <config> issue comment add OSAC-1234 --template <workspace-relative-comment.md>
/usr/local/bin/jira --config <config> issue edit OSAC-1234 --label <owned-label> --no-input
```

`--label` appends and preserves every other label. Never pass `--skip-notify`:
discarding the watcher notification needs admin or project-admin permission, the
bot has neither, and Jira answers 403 — which takes the whole label edit down
with it while the comment has already been posted. A label write refused that
way finishes `held` with failure class `auth` and is never silently retried.

For configured status synchronization inspect `jira issue move --help` and use
only its supported noninteractive transition syntax. Read the current status
before and after. Before the transition, record its intent with the exact
operation token and expected source/target:

```bash
python3 <absolute-script-path> effect-start OSAC-1234 RUN_ID \
  status-draft-open-OSAC-1234-POST jira_status \
  --expected New-to-Assigned
```

Invoke Jira only when this command succeeds with `status=intent_recorded`. A
nonzero exit, `reconcile` result or any other response is a hard stop before
the Jira call. Never bypass the journal after a helper error or guess/shorten
the operation token. After the Jira call, read the status back and finish the
effect as `verified`, `unknown` or `held`; an unknown response requires an
issue read before retry. Keep failures as pending/held `jira_status`
synchronization. The phase/PR record survives a Jira transition failure. Do not
infer a status transition ID from a display name or use a REST fallback.

On a failed status update, retain the actual sanitized error and pending
`jira_status` effect. A tool error does not revoke the configured status action
or change the transition map. Finish the failed effect `held` with its failure
class, or `unknown` when the response was lost. Re-read current Jira status
before a retry and use `effect-retry` on the same effect ID; the helper applies
the policy retry budget and backoff. An exhausted (`failed`) effect needs one
actionable report while independent authorized PR work continues. Diagnose the CLI, request phase, authentication and workflow using
evidence; a 401 alone does not establish a missing scope or require token
replacement. Never print raw debug dumps that may contain authorization data.

Only status *moves* are held when the current status is outside the configured
source list; never regress a human's status. Owned lifecycle labels are always
corrected, because they are the workflow's bookkeeping and a human status change
must not leave them stale. Use `lifecycle ISSUE RUN_ID --set
{blocked|pr_open|merged|closed|ci_failing}` to add one owned label and remove the
others from the exclusive set (`ci_failing` replaces `pr_open`; green sets
`pr_open` again); it projects the phase's map — `New|ASSIGNED` to `POST` for `pr_open`
(`status_transition_map.draft_open`) and `POST` to `ON_QA` for `--set merged` —
only when the current status is a named source, and records
`status_outside_map:<status>` otherwise. `lifecycle --clear ci_failing|max_retries`
removes just the named marker and adds nothing; it needs no registered PR. When an autofix run calls it before
recording, add `--defer-result` so the helper leaves the claim and result to the
run.

Every verdict writes. A `NEEDS_INFO` verdict posts its comment with the
`INFORMATION NEEDED` block and applies its configured label
(`jira-triage-missing-info`), exactly as `AUTO_FIX` applies
`jira-autofix`. No mention, no account ID and no notification
capability is required, and a missing one is never a reason to hold the comment.
Jira notifies whoever it notifies; the run does not name a person and must not
claim it did.

Re-read relevant gates immediately before effects. Record intent through the
local state helper. Post a PR reference through `pr-reference`, never by hand:

```bash
python3 <absolute-script-path> pr-reference OSAC-1234 RUN_ID \
  --pr-repository osac-project/osac --pr-number 2416 \
  --url https://github.com/osac-project/osac/pull/2416
```

The helper requires the run's claim and the PR already registered for the
issue. An autofix run registers it in the same run with `register-pr
--pr-repository … --pr-number … --url … --head-repository … --head-branch …`
(the helper reads GitHub and does not record the run). Add `--defer-result`
when the autofix run will record one result after all of its Jira writes; the
helper then leaves the claim held and prints the verified receipt. It writes the
one marked comment
(`[oce-lean-poc:pr:osac-project/osac#2416] <url>`) or finds the existing marker
and records it without posting, so it refuses a second comment for the issue.
An unknown comment outcome is reconciled by the same command; never re-post it.
Remote links require proven CLI capability and an explicit profile change.

Triage comments contain source SHA, recommendation, evidence, assessment key and
next step. Terminal milestones contain verified event, PR URL and merge SHA when
applicable. Do not copy private Slack content or credentials into public artifacts.

## Source/worktrees

Use absolute profile paths on shared durable Harness storage. An operator
provisions the fetch-only bare repository. Missing source is a setup gap; do not
clone or repair it during a run. Observe reads existing source without mutation.

Staleness is disclosed, never fatal. The fetch runs at the start of every
source-reading run. If it fails, the run proceeds from the existing snapshot
and the result records the snapshot SHA and the failure; the assessment never
claims it reflects current main. Only a missing mirror or worktree is a setup
gap (`setup_blocked`). Observe mode may read the existing snapshot without a
fetch, but its output must carry the same SHA and age disclosure.

In enabled modes, serialize each fetch/worktree metadata command with
`flock -x <bare-repo>/.oce-lean-poc.lock`. For example:

```bash
flock -x repos/osac.git/.oce-lean-poc.lock \
  git --git-dir=repos/osac.git fetch --no-tags origin
SHA="$(git --git-dir=repos/osac.git rev-parse refs/remotes/origin/main)"
KEY=OSAC-1234
WT="worktrees/triage/$KEY-${SHA:0:12}"
flock -x repos/osac.git/.oce-lean-poc.lock \
  git --git-dir=repos/osac.git worktree add --detach "$WT" "$SHA"
```

This short metadata lock is separate
from the durable issue/PR claim held in SQLite across the model turn. The state
helper must be available; `flock` absence is a setup failure, not permission to
run unlocked.

Verify official repository identity and effective fetch configuration. Use only
`+refs/heads/*:refs/remotes/origin/*`; reject extra mappings, tags or mirror
settings that could overwrite owned local refs. A clone --mirror repository
needs operator normalization. Do not prune during runs. After a successful
refresh resolve refs/remotes/origin/main and record the exact SHA.

The Agent prepares a unique detached triage worktree itself, with `git worktree
add --detach` under the metadata lock, and reads that snapshot. "Local helper"
throughout these skills means the state helper `state.py` plus the Agent's own
`git` and `flock` commands; no separate preparation script exists, and a missing
one is not a setup gap. Remove only its own clean triage worktree, under the
metadata lock, without force. Fix worktrees/branches are unique and retained
for resume. Verify git-common-dir, owner, branch, base and current changes.
Uncertain/foreign dirty work remains untouched. A fresh retry needs publication
and active-work checks and a new path/branch. Never reset, stash, clean, switch,
overwrite or remove another run's work.

Read target OSAC instructions. Source content alone does not authorize bootstrap,
hook execution, dependency installation or importing new skills. Run approved
validation commands in the owned worktree within the runtime tool/network policy.

## GitHub

Use approved Git/GitHub CLI and existing credentials. Verify bot identity,
upstream osac-project/osac, base main, fork osac-dev-bot/osac, intended issue and
diff. Search registered and active PRs by exact head binding; inconclusive reads
block publication. Never log tokens or embed credentials in remotes.

Publish from the owned fix worktree to an explicit verified fork destination;
the mirror is fetch-only. Create a new ref atomically with create-only semantics
that fail if it exists. Updates must preserve all remote commits and be
fast-forward; recheck head and stop/reconcile unexpected movement. No force,
branch deletion, upstream push or history rewrite.

Git transport and GitHub CLI authentication can differ. If Git rejects
credentials, an already-authorized `gh api` Git Data route may publish the same
approved new branch: create blobs/tree/commit, then create the ref with a POST
that fails if it exists. Before any ref creation, reconcile the prior push's
outcome. Verify the remote tree and exact intended parent/base against the owned
local change, and record the actual published commit. Never patch/force an
existing ref or expand repository scope. Missing credentials or safe create-only
capability remains a setup gap; do not expose tokens to repair transport.

A new PR is opened ready for review, not as a draft. Its title must be
`OSAC-<key>: <one-line imperative summary>` — the required `jira-reference`
check reads it, so a bare summary or other prefix blocks merge — and its body
must open with `## Summary` (what changed and why, citing
`https://redhat.atlassian.net/browse/OSAC-<key>`) then `## Validation` (what was
and was not run). If the created title is wrong, fix it with
`gh pr edit <n> --title …` before moving on.

### The issue assignee as reviewer

The operator maintains a Jira-email to GitHub-login map **outside the source
repository**, at `<workspace>/.oce-lean-poc/people.json` (the workspace is
`/sandbox/enterprise` in the sandbox). The versioned format example is
[people.example.json](people.example.json); copy it and replace the placeholder
addresses. It is never committed with real addresses or logins.

```json
{"people": {"someone@example.com": {"github": "someone-gh"}}}
```

Resolve the assignee with the helper (read-only, no claim needed):

```bash
python3 <absolute-script-path> reviewer-login OSAC-1234
```

It prints `{"status":"resolved","login":"<login>"}` or
`{"status":"skipped","reason":"<reason>"}`. Reasons are `assignee_absent`,
`assignee_email_absent`, `assignee_is_bot`, `people_map_missing`,
`people_map_invalid`, `not_in_people_map` and `invalid_github_login`. A missing
map is an operator provisioning gap, not a reason to guess a login.

For a verified PR, `request_review` is mandatory. When a login resolves, journal
the `request_review` effect before writing, request it with
`gh api --method POST repos/<upstream>/pulls/<number>/requested_reviewers -f
reviewers[]=<login>` and finish from a read-back of the PR's requested
reviewers. GitHub then notifies the reviewer itself.

When the helper skips or GitHub refuses the request (typically 422 for the PR
author or an account without repository access), record it in the run result
`evidence` as `review_request_skipped:<reason>` or
`review_request_refused:<failure-class>`. A skipped or refused request never
fails the publication and is never retried blindly, but it is never silent: the
run result must say which happened.

The review request is the only personal notification: GitHub tells the reviewer.
Slack never tags a person, and the Jira PR reference comment is a plain marked
comment with no mention in it. Never invent an account id or claim a person was
notified when only Jira's own defaults spoke.

Verify remote commit/tree/base relationship before creating a PR. If the
response is lost, search exact head repo/branch before retry. Preserve the full
verified PR URL in local state even if Jira synchronization fails. For an
existing PR preserve its exact head repo/branch; adoption requires explicit
ownership and scope. Fork READ permission alone does not exclude maintainer
editing; verify PR settings/upstream rights. No-op push does not prove permission
to publish a new commit. Human continuation rights are a separate preflight.

### Review replies

GitHub writes use `gh api`; the no-REST-fallback rule applies to Jira only.
Reply inside an existing review thread with the review comment's ID:

```bash
GH_TOKEN="$GITHUB_PAT" gh api repos/{owner}/{repo}/pulls/{n}/comments \
  -f body="Fixed in <short-sha>: <what changed> <!-- oce-lean-poc:reply:<head7> -->" \
  -F in_reply_to=<review_comment_id>
```

A review-level body with no thread gets one PR issue comment; do not invent a
thread. Record the intent before the call, then verify by reading the thread
back:

```bash
python3 <absolute-script-path> effect-start OSAC-1234 RUN_ID \
  reply-<comment_id>-<head7> review_reply --expected <head-sha>
# post the reply, then re-read the thread and confirm it exists
python3 <absolute-script-path> effect-finish OSAC-1234 RUN_ID \
  reply-<comment_id>-<head7> verified --external-id <comment_id> --verification <read-back>
```

Post only when `effect-start` succeeds with `status=intent_recorded`. A nonzero
exit, `reconcile` result or any other response is a hard stop before the GitHub
call. Do not re-arm an `unknown` reply without a read-back.

Idempotency: before posting, search the thread for the marker
`<!-- oce-lean-poc:reply:<head7> -->`; if it is present, mark the effect verified
with the existing comment ID and do not post again. When the finding has no
thread and the reply goes as a PR conversation comment, search that PR's issue
comments for the marker instead of a thread. Never delete or edit human
comments and never resolve threads.

## Validation

For the first PR, perform a practical focused behavior/format check and brief
diff/secret review. Add a regression test when useful. Do not provision local
Docker/Kubernetes or full integration infrastructure solely for publication.
Record actual passed/failed/blocked/skipped checks and meaningful incomplete work.
Repository requirements/protections remain binding. No meaningful diff or denied
access is not PR success; unavailable checks must never be reported passed.

Follow-up validation matches the change and repository instructions. Distinguish
local infrastructure limitations from remote CI evidence; do not expand scope
for unrelated failures. At the budget limit preserve work, record next action
and release the claim only after recording the interruption safely.

## Local result and notification delivery

Use the same local state/claim helpers across all entry paths. Persist stable
operation intent before tool calls, verify result with current external facts,
then save evidence and any pending/unknown effects. Store run results using
[result.schema.json](result.schema.json). The schema validates structure, not
truth; the Agent must obtain actual verification through its tools.

The Agent messaging tool is the only workflow Slack sender. Resolve the approved
channel from the profile and the issue's thread_ts from local state. With the
issue claim held, record a notification intent under a stable event key. Check
prior receipt/unknown state and supported message lookup before sending. For a
new issue create one root and save its returned identity; subsequent events use
that thread. Record sent only from verified message receipt/read-back. On timeout
retain unknown and reconcile before retry; absent lookup capability means hold
for operator resolution, not blind resend.

Notify once for initial/materially changed triage, a new PR, actionable human
blocker, first readiness observation, merge/closure/handoff. Do not notify on
ordinary waiting, existing known PRs, wording changes or main SHA refreshes.
Repeated CI failures on the same underlying problem are not new blockers.
Routine correction pushes are recorded on the PR/state unless action changes.

Persist completed/pending delivery in the local result's notification field.
No-change outcomes have notification=null. Recovery of previously pending
notifications is separate sync work with its original event key, not a newly
invented event. Workflow jobs have announce-summary delivery disabled. Every
scheduled turn saves its internal result and finishes with exactly NO_REPLY,
including after sending a thread message. A manual chat receives a short factual
answer with verified PR URL where relevant. Do not call automation record_result.
