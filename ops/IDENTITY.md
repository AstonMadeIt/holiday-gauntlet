# Non-admin machine identity for automated writes (autonomy review #6)

The owner's admin credential must not be the credential used by scheduled workers: an agent using
it inherits the admin bypass on `main`. Automated official freezes need a dedicated, non-admin
machine identity with narrow repo write access.

## Current identity (configured 2026-12-25)

- **Type:** repository-scoped SSH **deploy key** (write), title `holiday-gauntlet-ops worker (deploy key)`,
  id `174492540`. Private key lives only at `~/.ssh/holiday_gauntlet_ops` (mode 600, never in a repo).
- **Ruleset `protect-main` (id `30514559`):** the admin `RepositoryRole` bypass was removed
  (`current_user_can_bypass: never` for the owner). The only bypass actor is `DeployKey`
  (`actor_id: null`, which applies to deploy keys on this repo; only the key above exists).
- **Worker environment:** `HG_OPS_DEPLOY_KEY=~/.ssh/holiday_gauntlet_ops`,
  `HG_OPS_MACHINE_LOGIN=deploy-key:holiday-gauntlet-ops`, `HG_GIT_AUTHOR_NAME=holiday-gauntlet-ops`,
  `HG_GIT_AUTHOR_EMAIL=ops@holiday-gauntlet.local`.
- **Transport:** when `HG_OPS_DEPLOY_KEY` is set, `ops/identity.py:git_transport` pushes/verifies over
  `git@github.com:AstonMadeIt/holiday-gauntlet.git` with
  `GIT_SSH_COMMAND="ssh -i <key> -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new ..."`.
  Owner HTTPS credentials are never used by the worker.

## Guard behaviour (fail closed)

`ops/identity.py` accepts either:
1. a deploy key (`HG_OPS_DEPLOY_KEY`): must be a readable file, mode not group/world-readable, outside
   the repo, with `HG_OPS_MACHINE_LOGIN` declared; or
2. a machine user token checked through `gh api`: `HG_OPS_MACHINE_LOGIN` must equal the active GitHub
   login, and the token must have `push` but NOT `admin` permission.

`ops/freeze_publish.py` checks identity before writing; `ops/freeze_cycle.py` checks it before any
official freeze. Any unset/ambiguous/over-privileged identity exits non-zero and writes a failed
receipt (DLQ).

## Verify (read-only)

```bash
HG_OPS_DEPLOY_KEY=~/.ssh/holiday_gauntlet_ops HG_OPS_MACHINE_LOGIN=deploy-key:holiday-gauntlet-ops \
  python3 ops/identity.py
```

The key can bypass `protect-main` because it is a deploy key on this repo; treat it like a secret and
rotate/delete it via `gh api -X DELETE repos/AstonMadeIt/holiday-gauntlet/keys/174492540` if leaked.
