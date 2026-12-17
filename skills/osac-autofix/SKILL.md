---
name: osac-autofix
description: Run selected OSAC bugfix phases in one Agent and open a draft PR only after all required checks pass.
---

# OSAC Autofix (POC)

Run this workflow in this Agent only. Do not spawn, message, or delegate to
subagents or another Agent. Jira access follows `../osac-jira-cli/SKILL.md`.
The copied phase guidance is under `../ai-workflows/bugfix/`; shared content
rules are `../ai-workflows/_shared/content-rules.md`.

## Start gate — all conditions required

Before editing source, confirm all of the following:

1. The input is an existing OSAC `Bug` carrying
   `jira-autofix-candidate-poc`.
2. Jira CLI reads show the issue has a non-empty assignee.
3. The Jira CLI JQL check in `../osac-jira-cli/SKILL.md` returns this exact
   issue for `"Contributors" = currentUser()`; this must verify the bot identity
   configured for the run.
4. Duplicate work is ruled out: use Jira CLI JQL to search for matching open
   issues and approved read-only GitHub/repository access to check for an
   existing fix, active branch, or PR. If access is unavailable or the result is
   ambiguous, stop without editing source.
5. The approved checkout at `repos/osac` is refreshed to current `origin/main`,
   clean, and its commit SHA recorded. Start any work on a feature branch based
   on that main commit, never on `main` itself.

If any gate fails, do not start a fix, change Jira, push, or open a PR. Report
which gate failed and the evidence checked.

## Execute phases in this Agent

Read and apply `../ai-workflows/bugfix/guidelines.md`,
`../ai-workflows/bugfix/skills/unattended.md`, and these phase files in order:

1. `../ai-workflows/bugfix/skills/diagnose.md`
2. `../ai-workflows/bugfix/skills/fix.md`
3. `../ai-workflows/bugfix/skills/test.md`
4. `../ai-workflows/bugfix/skills/review.md`
5. `../ai-workflows/bugfix/skills/document.md`

Keep evidence and reports in the task's artifact/worktree context. Treat
optional artifacts referenced by a phase as optional inputs; if absent, work
from Jira evidence and current source, and do not invent their contents.

Use the unattended workflow for sequential phase control and self-correction.
Its no-commit/no-push/no-PR boundary is superseded only by the POC PR gate
below: after every gate passes, this workflow may commit and push its feature
branch and create one draft PR. This exception never permits a push to `main`,
a merge, or an approval. No phase may create or update a Jira issue, transition
it, assign it, or write Jira fields; Jira access remains within
`../osac-jira-cli/SKILL.md`. In the document phase, produce permitted local
artifacts and the PR description, but do not perform Jira ticket edits.

Perform a fresh, skeptical review of the full changed files and tests in this
same Agent; do not delegate. Also run applicable OSAC review skills standalone:
`../security-review/SKILL.md` for security-sensitive changes,
`../performance-review/SKILL.md` for performance-sensitive changes,
`../integration-coverage-review/SKILL.md` for integration/test coverage, and
consult `../logging-guidelines/SKILL.md` for logging or propagated-error
changes. Do not invoke the unrelated `create-pr` wrapper; the selected review
skills are used in standalone mode.

Follow `../ai-workflows/_shared/content-rules.md` for generated artifacts and
PR text. Follow all applicable instructions in the OSAC repository's
`AGENTS.md` and project test/lint guidance. Do not skip or waive failing checks.

## Draft PR gate

Create a draft PR in `osac-project/osac` only when all are true:

- The required regression and project test suites pass after the final change;
  required lint/format checks pass after the final change. If no applicable
  linter or check can be established from repository guidance, stop and report
  it rather than silently treating it as passed.
- The bugfix review finds no unresolved blocker and all required OSAC specialist
  reviews are complete with no unresolved blocking findings. If a finding causes
  rework, rerun the affected tests, lint, and reviews before continuing.
- The documentation phase contains an accurate PR description and the task's
  required verification records; the branch is based on the recorded
  current-main SHA.

After the gate, push only the task feature branch and open exactly one **draft**
PR targeting `main` in `osac-project/osac`. Do not mark it ready, merge it,
approve it, push to `main`, or change Jira fields. If any check fails or remains
uncertain, do not push or create a PR; report the blocker and evidence instead.

## Runtime prerequisites

- OSAC source checkout at `repos/osac`, current-main refresh, working tree, and
  project-prescribed test/lint tools.
- `/usr/local/bin/jira` pinned to an approved exact release and connected using
  approved runtime-managed secrets; see `../osac-jira-cli/SKILL.md`. The POC
  bundle does not choose a CLI release or include credentials.
- Approved read access to Jira through that CLI and approved GitHub access for
  duplicate checking and draft-PR creation in `osac-project/osac`.
