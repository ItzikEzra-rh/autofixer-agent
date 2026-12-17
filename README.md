# autofixer-agent

Content bundle for the **autofixer** agent, an OCE agent modelled on Triage Claw.

This repository holds what the agent reads at runtime: its operating contract and its
skills. It exists because that content no longer fits comfortably through the OCE
workspace-files API, which accepts four fixed names at 16 KiB each — the contract alone is
16372 bytes, 12 short of the limit. Keeping it here means it can grow, be reviewed like
code, and be versioned by a commit.

## Layout

```
AGENTS.md      the operating contract (16372 bytes, sha256 305a883cb45edebd…)
skills/        the agent's skills; each directory is one skill
```

## How it is consumed

The OCE **agent kit** in `openshift-online/hp-gitops-manifests` declares the agent and pins
this repository by commit:

```yaml
bundle:
  ref: <commit sha>
  repos:
    - {url: https://github.com/ItzikEzra-RH/autofixer-agent, target: .}
```

The agent clones this repository at that ref on its first turn and refreshes it each turn,
verifying `git rev-parse HEAD` against the pin. Changing what the agent reads is therefore
two reviewed steps: a PR here, then a one-line ref bump in the kit.

## Provenance

Exported from the live Triage Claw workspace (native-ui environment) on 2026-12-17.
`AGENTS.md` is byte-identical to the file the running agent reads. Excluded from the
export: `*.bak-<timestamp>` files (345 of them — hand edits with manual backups) and
`__pycache__`.

## Conventions

- No secrets, tokens or credentials belong in this repository.
- One directory per skill under `skills/`; no backup files — git is the backup.
- Changes here do not take effect until the pin in the kit is bumped.

## Corrections to the export

- The permitted-effects list said **one ready-for-review PR per issue**, while the action
  set says *one draft PR* and the hard limits say *never mark ready*. A draft PR is what
  the contract intends; the line now says so.
