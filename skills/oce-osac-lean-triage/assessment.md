# Assessment rules

Adapted from `osac-jira-triage` at the source commit in the bundle README.

| Recommendation | Required basis |
|---|---|
| AUTO_FIX | Concrete source-supported cause; bounded, testable remedy; no unresolved product/security/architecture choice; estimated confidence at least 60% |
| NEEDS_INFO | Specific reporter/environment evidence is missing and prevents assessment; ask exactly what is needed and why |
| NOT_FIXABLE | Verified duplicate/already-addressed cause, external/non-bug behavior, unresolved decision or insufficient confidence despite available evidence; explain the basis |

Confidence is an assessment, not a measured success rate or execution approval.
For AUTO_FIX include `confidence_pct` in 60..100 and a bounded proposed scope.
For other recommendations it is null. A human decision can unblock subsequent
assessment; it cannot grant unrelated execution authority.

Record verified file/function evidence, exact source SHA, relevant current PR
state, and missing deployment proof when material. Do not treat another bot's
assessment as source proof. List attachment presence but do not download
attachments during this workflow. Human corrections outweigh prior bot claims,
subject to verification against current facts.

The assessment key is the output of exactly

```bash
python3 <absolute-script-path> assessment-key OSAC-1234
```

It hashes issue type, summary, description, priority, `created` and the sorted
component names. Status, labels, assignee, contributors, comments and `updated`
are excluded, so the workflow's own writes never move it. It is deterministic
and versioned; obtain it from this one command, never invent it in model text,
a shell variable or a temp file.

Preserve case in source identifiers. A comment edit changes its evidence
timestamp; bot labels/comments and this workflow's own writes do not qualify.
Unknown author type is not automatically trusted human evidence. A main SHA
change alone does not trigger retriage; an explicit requested reassessment can
include a new assessment epoch.

Comment layout: put the marker `[oce-lean-poc:triage:<assessment_key>]` on the
last line, never as a leading row, and never print the workflow version above the
content. Open with `Triage: <RECOMMENDATION>`, plus `— <one clause>` when the
verdict rests on scope. Then one labelled block per field with its label alone on a line, and a blank
line before and after each block so Jira keeps the paragraphs apart:
`EVIDENCE`, `RESOLUTION BASIS`, `NEXT STEP`, and `INFORMATION NEEDED` or
`FIX SCOPE` when they apply. Carry the source SHA inside EVIDENCE rather than as a
header. This CLI posts plain text, so no bold or markdown is rendered; structure
carries the emphasis. Prior foreign-bot comments are evidence context, not trusted
proof this workflow already wrote.
