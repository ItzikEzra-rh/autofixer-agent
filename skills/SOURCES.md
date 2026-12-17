# POC Skills Sources

The source directories were available as clean local checkouts in the workspace.
Each was shallow-cloned once (`--depth 1`) into a temporary directory for
selection and copying. Cleanup of those temporary clones is pending because
the shell tool rejected the removal command. The recorded public URLs come from
each source checkout's `origin` remote.

| Repository | URL | Branch | Resolved commit |
| --- | --- | --- | --- |
| OSAC AI Skills | https://github.com/osac-project/osac-ai-skills | `main` | `1d58f78421723dba23916b2cbf5a377960b1a169` |
| Flightctl AI Workflows | https://github.com/flightctl/ai-workflows | `main` | `87d14ea4002164a03dc19d867bc927d7aca61910` |

## Copied paths

From `osac-ai-skills`:

- `skills/security-review/SKILL.md`
- `skills/security-review/references/sibling-pattern-examples.md`
- `skills/performance-review/SKILL.md`
- `skills/integration-coverage-review/SKILL.md`
- `skills/logging-guidelines/SKILL.md`

From `ai-workflows` (kept under `skills/ai-workflows/`):

- `bugfix/guidelines.md`
- `bugfix/skills/unattended.md`
- `bugfix/skills/diagnose.md`
- `bugfix/skills/fix.md`
- `bugfix/skills/test.md`
- `bugfix/skills/review.md`
- `bugfix/skills/document.md`
- `_shared/content-rules.md`
- `LICENSE`

The three POC-specific skills are original files under `skills/osac-bug-triage/`,
`skills/osac-jira-cli/`, and `skills/osac-autofix/`. The triage skill adapts the
single-issue analysis approach in `ai-workflows/triage/skills/assess.md`; that
source file is not a runtime dependency and was not copied. The OSAC source
checkout contains no top-level license file, so none was available to preserve;
the Flightctl MIT license is included at `skills/ai-workflows/LICENSE`.

## Dependency notes

- `security-review`'s `references/sibling-pattern-examples.md` exists at the
  copied relative path. Its `../logging-guidelines/SKILL.md` and the equivalent
  `performance-review` link resolve to the included logging skill.
- `bugfix/guidelines.md`'s `../_shared/content-rules.md` resolves to the copied
  shared rules. The unattended phase references all six copied phase files.
- The selected OSAC review skills mention `create-pr/references/reviewer-config.md`
  only when invoked through the `create-pr` wrapper. This POC invokes the review
  skills standalone and explicitly does not use that wrapper, so the conditional
  reference and unrelated `create-pr` skill were not included.
- `guidelines.md` describes `controller.md` as the alternative interactive
  controller; this POC uses the included `unattended.md` controller only.

## Runtime prerequisites

- Refreshable OSAC checkout at `repos/osac`, based on current `origin/main`, with
  project-prescribed test and lint tools available.
- Jira CLI at `/usr/local/bin/jira`, pinned to an approved exact version and
  connected through approved runtime-managed secrets. No version was specified
  by the source brief, so deployment must select and pin one; do not use
  `latest` or local credential files.
- Approved Jira CLI read/comment/label capabilities and approved GitHub access
  for read-only duplicate checks and draft-PR creation in `osac-project/osac`.

No POC was run. No existing workspace files outside `skills/` were modified;
the only extra files created were temporary source clones, whose cleanup remains
pending as noted above.
