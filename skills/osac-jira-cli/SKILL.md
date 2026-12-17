---
name: osac-jira-cli
description: Use the pinned Jira CLI for permitted OSAC issue reads, JQL, comments, and label edits with runtime-managed credentials.
---

# OSAC Jira CLI (POC)

Use Jira CLI only for issue reads, JQL searches, comments, and label edits.
Never use Jira MCP, Jira REST/API calls, `curl`, or another Jira client. Never
create issues, transition issues, assign users, or edit any Jira field other
than labels. Credentials must come from approved runtime-managed secrets; never
read, create, or copy tokens from `.netrc`, local config files, shell history,
or command arguments.

## Runtime requirement

The deployment must provide `/usr/local/bin/jira`, pinned to an approved exact
version, and an approved runtime-managed authentication integration. Invoke it
with `/usr/local/bin/jira --config /sandbox/enterprise/.jira-cli/config.yml`.
That profile must contain no credentials; authentication must come from
runtime-managed secrets, not a local credential file. Do not install or use an
unpinned `latest` binary. If the binary, version pin, Jira connection, or
runtime secret integration is unavailable, stop before making Jira changes.

## Permitted commands

Use the pinned binary and profile explicitly:

```sh
/usr/local/bin/jira --config /sandbox/enterprise/.jira-cli/config.yml issue view OSAC-123 --plain
/usr/local/bin/jira --config /sandbox/enterprise/.jira-cli/config.yml issue view OSAC-123 --plain --comments 20
/usr/local/bin/jira --config /sandbox/enterprise/.jira-cli/config.yml issue list -q 'key = OSAC-123' --plain
/usr/local/bin/jira --config /sandbox/enterprise/.jira-cli/config.yml issue list -q 'summary ~ "distinctive phrase"' --plain
/usr/local/bin/jira --config /sandbox/enterprise/.jira-cli/config.yml issue comment add OSAC-123 "Structured assessment comment"
/usr/local/bin/jira --config /sandbox/enterprise/.jira-cli/config.yml issue edit OSAC-123 --label jira-autofix-candidate-poc --no-input
/usr/local/bin/jira --config /sandbox/enterprise/.jira-cli/config.yml issue edit OSAC-123 --label -jira-triage-missing-info --no-input
```

`--comments` takes a count. `--plain` is for reads. The CLI scopes JQL to its
configured default project, so use explicit project conditions when a search
must cross projects. Do not include `ORDER BY` in `-q`/`--jql` searches; this
CLI appends its own ordering. Do not use unsupported `--json` or `--no-input`
on comments and reads; use `--no-input` only for the shown label edit.

For the autofix eligibility gate, verify the current issue is assigned and the
authenticated bot is in Contributors with a JQL result for that exact issue:

```sh
/usr/local/bin/jira --config /sandbox/enterprise/.jira-cli/config.yml issue list -q 'key = OSAC-123 AND assignee IS NOT EMPTY AND "Contributors" = currentUser()' --plain
```

The exact issue must appear in the result. If Jira rejects the field/query,
identity is uncertain, or the result is empty, fail closed. Do not substitute
another API or infer membership from a display name.

## Safe write and verification

Read current labels first. For a triage result, add the selected POC outcome
label and remove conflicting triage outcome labels using CLI label edits only;
preserve unrelated labels. Add the structured comment with `issue comment add`.
Read the issue again and verify both the comment and final label set. Report
comment and label outcomes separately if either write or verification fails.

Do not use `issue create`, `issue move`, `issue assign`, issue edits to summary,
description, priority, assignee, versions, or any non-label field, or Jira
browser/REST endpoints.
