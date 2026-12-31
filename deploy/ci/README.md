# Releases from CI

Pushing a release tag (bare `X.Y.Z`, on main) is the whole release:
`.gitea/workflows/release.yml` publishes the notes and deploys it to the boards.

| Job | Runs on | What it does |
|---|---|---|
| `gate` | any runner | The tag is `X.Y.Z`, `VERSION` at the tag agrees, the tag is on main, and every "Nova Client Tests" job passed on its commit (`gate.py`, which waits up to 45 min while they still run). |
| `notes` | any runner | `tools/release.sh <tag>`: the tag's CHANGELOG.md section as the gitea release, then the GitHub one once the push mirror has carried the tag there. Each side is tried even if the other fails; a refused or missing token fails the job, with the reason, but does not stop the deploy. |
| `deploy` | any runner | Starts common/deploy's `deploy.yml` (service `nova-client`, `version` the tag) with its `bin/run-and-follow`, pinned by commit and sha256, and follows the log. On its deploy runner (gitea-deploy-hl), common/deploy checks the tag and the tests again, then goes board by board, in its `services.json` order: `ssh nova-deploy@<board> nova-client-deploy <tag>`, then `status` for every board. The first board that fails stops the rest. |

Dispatch the workflow with a tag to re-run it for an older tag. Set `deploy: false`
to publish only the notes, and `hosts` to deploy to some of common/deploy's boards
only (they still go in its order). A deploy can also be started from common/deploy's
Actions tab: `deploy.yml`, service `nova-client`, `version` the tag.

The boards, their account and command, and the check that the tests passed live in
common/deploy's `services.json`; adding a board is a PR there (common/homelab#119).
The follow gives up after 170 minutes, below Gitea's 3-hour job limit. A deploy queued
behind another can take longer than that; it goes on, and common/deploy's run page shows
how it ends.

## What a board does with it

`nova-client-deploy` and its script come from lime/ansible's `nova_client_deploy`
role, not from this repo. The board must not run code from the tag it is judging.
On each board it:

1. checks the tag again: `X.Y.Z`, on origin/main, `VERSION` agrees. It also refuses a
   checkout with local changes, or a unit that runs another venv or config;
2. checks the tag out, and installs `python/requirements.txt` into `.venv` if it
   changed (uv where the owner has it, pip otherwise, adding pip with ensurepip
   to a venv that uv made);
3. waits for the client to be idle by taking its own locks: `<config>.lock`, held
   for each sync, and `NOVARUN.LCK` in each game folder, held for each game run.
   Then it restarts the unit. No sync or game run is cut off. After 20 minutes on a
   prod board, 5 on eqx-hl, it gives up rather than force it;
4. checks that the unit is still up, and has not restarted, 30 seconds later.

If anything fails after step 2 has started, the board puts the previous
checkout back and restarts onto it.

eqx-hl, the non-prod board (it polls the dev hub, league 902I), goes first. A
release that fails there stops before any prod board. When eqx-hl is down, deploy
the prod boards by naming them in common/deploy's `hosts` input.

| Board | Account | Checkout | Unit |
|---|---|---|---|
| eqx-hl (test, dev hub) | eqx | /opt/eqx/nova-client | eqx-nova |
| sj-vtr (SJ) | eqx | /opt/eqx/nova-client | eqx-nova |
| bbs12-hl (DBZ) | lime | ~lime/nova-client | nova-client |
| bbs10-hl (Eclipse) | lime | ~lime/nova-client | nova-client |

## Repository secrets

- `DEPLOY_TOKEN`: a token allowed to dispatch workflows in common/deploy and read
  their runs and logs (the `deploy` job).
- `GH_RELEASE_TOKEN`: a fine-grained GitHub token for lime-red/nova-client with
  Contents: read and write (the `notes` job).
- `RELEASE_TOKEN`: only needed if the job's own token is refused when it creates
  the gitea release. Gitea rejects secret names that start with `GITEA_` or
  `GITHUB_`; the workflow hands this one to `release.sh` as `GITEA_TOKEN`.

## Who may do what

- **Caller:** the `deploy` job holds `DEPLOY_TOKEN`, which can start common/deploy's
  workflows and read their logs. It never reaches a board itself. Release tags and
  dispatches only: never pull requests.
- **Deploy runner:** gitea-deploy-hl, which only takes jobs from common/deploy's main
  (lime/ansible role `deploy_runner`). It decides which boards, which account and
  which command from `services.json`, never from an input.
- **Tailnet:** gitea-deploy-hl carries `tag:deploy`. The policy lets that tag ssh to
  the prod boards (`tag:bbs`) and eqx-hl (`tag:eqx-dev`) as `nova-deploy`. No key is minted.
- **Board:** `nova-deploy` may run one root-owned script as the client's owner.
  The owner may run `systemctl restart <unit>` as root.

Tailscale ssh trusts the machine, not the local account, so anything on the deploy
runner can reach the boards as `nova-deploy`. So the board checks the release tag,
that it is on main and that `VERSION` agrees, whoever asks: whoever gets there can only
move a client between release tags on main. Whether the tests passed is checked by the
release gate and by common/deploy only; a deploy run by hand on a board skips that check.

## Adding or removing a board

1. lime/ansible: enrol the board in `role-nova_client_deploy`. If the client isn't
   lime's stock `nova-client.service` in `~lime/nova-client`, set its NetBox config
   context, as sj-vtr's does:
   `"nova_client_deploy": {"owner": "eqx", "checkout": "/opt/eqx/nova-client", "unit": "eqx-nova"}`.
   Then run `apply_host_config` on it.
2. Tailnet: tag the board `tag:bbs`, for the Tailscale ssh rule from `tag:deploy`, and
   `tag:server`, for the tcp:22 grant from `tag:deploy` (or give it an equivalent grant).
   eqx-hl isn't a prod board, so it isn't `tag:bbs`: the same ssh rule names its
   `tag:eqx-dev` instead.
3. common/deploy: add the board to `services.json`'s `nova-client` hosts, in the order
   it should go, through a PR on its fork. List only boards whose client should run:
   a board whose unit is disabled or stopped (bbs11-hl, SJ's standby) is refused
   before anything changes, and that stops the boards after it.
4. The deploy runner records a new board's host key on first contact
   (`StrictHostKeyChecking=accept-new`). A board whose key changes (a rebuild) is
   refused until its old key is removed there (common/homelab#47).

## By hand

- On a board, as the owner: `/usr/local/lib/nova-client-deploy/host-deploy.sh <tag>`
  (or `status`).
- Notes only: `GITEA_TOKEN=… GH_TOKEN=… tools/release.sh <tag>`, or with `--dry-run`.
