---
name: osac-bug-triage
description: Assess one existing OSAC Bug against current OSAC main, then record one POC recommendation comment and its matching label.
---

# OSAC Bug Triage (POC)
Assess one existing OSAC Bug at a time by evaluating the single-issue
dimensions: error signature, recommendation, confidence, priority mismatch,
duplicates, and regression context where applicable. Adapt these dimensions to
this POC’s outcomes and Jira CLI boundary. Jira operations must follow
`../osac-jira-cli/SKILL.md`.

## Preconditions

- Input is an existing OSAC issue key, and Jira confirms the type is `Bug`.
  This POC does not create issues or accept free-text-only triage.
- Refresh the approved OSAC checkout at `repos/osac` to the latest
  `origin/main`. Confirm the checkout and relevant files are readable and
  record the exact main commit SHA. If source cannot be refreshed or verified,
  stop without Jira writes.
- Use only the pinned Jira CLI for Jira access. Do not use Jira MCP, Jira REST,
  `curl`, or local credential files.

## Analyze

1. Read the issue and relevant comments. Capture summary, description,
   reproduction steps, expected and actual behavior, component, environment,
   versions, priority, labels, status, assignee, and dates. Treat absent or
   contradictory evidence as uncertainty, not fact.
2. Extract a concise error signature where applicable: error type/code/message,
   affected component, symptoms, and environment hint.
3. Inspect current OSAC `main` for the affected code path, existing tests,
   relevant documentation, and evidence of a localized fix. Do not edit source.
4. Search Jira with JQL for likely duplicates from error, component, and symptom
   angles. Compare plausible matches and exclude the issue being assessed.
   Search recently resolved related bugs for a possible regression; a regression
   candidate must have been resolved before this issue was created.
5. Compare reported severity with Jira priority. Record a mismatch only when
   evidence supports one. Assess confidence and state remaining unknowns.

## Recommendation

Choose exactly one outcome:

- `AUTO_FIX` when the issue is actionable, sufficiently evidenced, attributable
  to current OSAC source, and appears bounded and testable. This is a candidate
  recommendation, not permission to begin a fix.
- `NEEDS_INFO` when missing or conflicting reporter, environment, or reproduction
  details prevent a reliable diagnosis. Name the smallest specific details
  needed next.
- `NOT_FIXABLE` when available evidence shows the report is out of OSAC scope,
  already represented by a confirmed duplicate, or otherwise not actionable by
  this POC. Explain the evidence; do not imply an unverified conclusion.

Do not treat low confidence as automatic `NOT_FIXABLE`; use `NEEDS_INFO` when
additional facts could change the assessment. Do not claim a root cause without
code or reproduction evidence.

## Record the result

For a successful assessment, post one concise structured Jira comment and set
exactly one of these POC labels:

| Outcome | Label |
| --- | --- |
| `AUTO_FIX` | `jira-autofix-candidate-poc` |
| `NEEDS_INFO` | `jira-triage-missing-info` |
| `NOT_FIXABLE` | `jira-triage-not-fixable` |

Include outcome, confidence, evidence-based reason, duplicate/regression context
when relevant, specific missing information when applicable, next action, and
OSAC main commit SHA. Preserve unrelated labels; remove conflicting triage
outcome labels so exactly one POC outcome label remains. Do not edit other Jira
fields or transition the issue. Verify the comment and labels with Jira CLI
reads. Report partial failures plainly and never claim a write succeeded unless
verified.

If a precondition fails, do not post a comment or change labels; report the
setup or evidence blocker and the source SHA only if it was verified.
