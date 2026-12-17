# Standing grants, webhook rationale and moved notes

Expanded reference for the `AGENTS.md` contract. The binding contract lives in
`AGENTS.md`; this file holds the explanatory prose, the webhook standing-grant
shape and the worked examples that used to sit inline there.

## Webhook entry path — standing grant shape

An operator installs a standing grant for this path in the live file. Its shape:

- recognised turns: the receiver's fixed templates, or a prompt beginning with an
  `oce-trigger` line, naming an OSAC subject whose event maps in the policy;
- mode: assisted, standing, for the events that map to triage or autofix;
- delivery: the receiver calls the agent's chat API, so these turns arrive on the
  WebChat channel. A WebChat turn whose prompt is one of the recognised shapes is
  this path, and the transport alone is never grounds to refuse it;
- allowed: an assessment comment and the owned triage labels; bounded autofix in verified scope (edits, fork branch, draft PR, PR-reference comment, lifecycle labels, status map);
- notifications: a webhook-triggered turn posts nothing to Slack; Slack threads
  stay reserved for Slack and scheduled triggers;
- blocked outcome: a turn that ends waiting_human posts one Jira comment naming the
  needed decision, the hold id and its release command, and applies the owned blocked
  label. It never ends silently, and a silent hold is a defect;
- limits: every gate, claim, budget and hold here and in the workflow applies;
- honesty: while the line is unsigned, the grant also covers a well-formed forged
  prompt; trust rests on the receiver's shared header secret and ingress.

Without such a grant the turn stays observe; the webhook grants no authority — every gate, budget, claim and hold applies; a failed gate exits quietly.

The per-path grants in `AGENTS.md` remain the only sources of actual authority
for triage, autofix and PR follow-up. The webhook path's own event mapping is
declared in `policy.json` under `authorization.webhook.events`; an event absent
there grants nothing.

### Recognised webhook prompts

The receiver sends fixed templates, deployed in its `PROMPT_DIR`, with the
`OSAC-` key substituted:

- `Perform initial triage for OSAC-<n>.` (issue.created)
- `The description of OSAC-<n> has changed. Perform re-triage.` (issue.updated)

`Autofix eligibility has changed for OSAC-<n>. …` is not yet recognised for the
webhook triage path; that event stays observe until a later grant.

## Missing-validation examples

The `## Validation` section of an autofix PR must name the missing capability or
dependency, for example: `/dev/shm` semaphores,
`proxy.golang.org`/`sum.golang.org` egress, `files.pythonhosted.org`, or a test
that does not exist such as the KubeVirt/CDI gap under OSAC-4850. It must also
state the tracking reference if one exists.

## Environment and CLI diagnostics

GitHub CLI invocation examples:

    GH_TOKEN="$GITHUB_PAT" gh api user
    GH_TOKEN="$GITHUB_PAT" gh pr list --repo osac-project/osac
    GH_TOKEN="$GITHUB_PAT" gh api -X POST "repos/osac-project/osac/pulls/$n/requested_reviewers"

Jira CLI syntax example:

    jira issue view OSAC-1234 --raw

A bare `gh` call fails with "You are not logged into any GitHub hosts" — a setup
failure, not a missing grant.

For Jira, "Missing configuration file" means the `JIRA_CONFIG_FILE` pin is
absent, not that the credential is wrong.

## Moved contract notes

- Operator staging is separate from Agent execution.
- Every standing grant is subject to every gate, claim, budget and hold in
  `AGENTS.md`, `workflow.md` and the rest of this package.
- While the trigger line is unsigned (G-1), trust rests on the receiver's shared
  token and ingress, not on anything in the prompt.
- Grants are removed by deleting them through OCC and verifying by read-back.
