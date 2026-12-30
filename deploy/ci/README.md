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
   changed (uv where the owner has it, pip otherwise);
3. waits for the client to be idle by taking its own locks: `<config>.lock`, held
   for each sync, and `NOVARUN.LCK` in each game folder, held for each game run.
   Then it restarts the unit. No sync or game run is cut off. After 20 minutes it
   gives up rather than force it;
4. checks that the unit is still up, and has not restarted, 30 seconds later.

If anything fails after step 2 has started, the board puts the previous
checkout back and restarts onto it.

| Board | Account | Checkout | Unit |
|---|---|---|---|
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

## The old route, on novahub-hl

Until common/homelab#119 retires it, the runner below is still installed but no job
uses it any more. "Who may do what" and "Setting it up" below describe that route.

## Who may do what

- **Runner:** gitea-runner on novahub-hl, host mode, registered to this repo
  only, capacity 1. It has no sudo. Its jobs can only ssh out.
- **Tailnet:** novahub-hl carries `tag:nova-deploy`. The policy lets that tag
  ssh to `tag:bbs` as `nova-deploy`, and nothing else. No key is minted.
- **Board:** `nova-deploy` may run one root-owned script as the client's owner.
  The owner may run `systemctl restart <unit>` as root.

Tailscale ssh trusts the machine, not the local account. So anything running
on novahub-hl can reach the boards as `nova-deploy`, including the dev
account's agent sessions. That is why every check lives on the board. Whoever
gets there can only move a client between release tags that are on main.

## Setting it up

1. lime/ansible: enrol the three boards in `role-nova_client_deploy`. sj-vtr's
   NetBox config context sets
   `"nova_client_deploy": {"owner": "eqx", "checkout": "/opt/eqx/nova-client", "unit": "eqx-nova"}`;
   bbs10 and bbs12 need nothing. Then run `apply_host_config` on each.
2. Tailnet: tag novahub-hl `tag:nova-deploy`. Add the ssh rule
   `tag:nova-deploy → tag:bbs` as `nova-deploy`, and a tcp:22 grant to match.
3. On novahub-hl, from any checkout of this repo: `sudo sh deploy/ci/install.sh`.
   Then register the runner with a token from
   Settings → Actions → Runners → Create new runner
   (`https://gitea-hl.taild204f.ts.net/lime/nova-client/settings/actions/runners`):

       sudo -u gitea-runner sh -c 'cd /var/lib/gitea-runner && gitea-runner --config /etc/act_runner/config.yaml register --no-interactive \
         --instance https://gitea-hl.taild204f.ts.net --name novahub-hl --labels novadeploy:host --token <TOKEN>'
       sudo systemctl start act-runner.service

4. Record each board's host key for gitea-runner, once you have checked the key.
   The job runs with `StrictHostKeyChecking=yes` and has no one to ask:

       sudo -u gitea-runner ssh nova-deploy@sj-vtr.taild204f.ts.net nova-client-deploy status

   and the same for bbs12-hl and bbs10-hl. The command reports what each board is
   running, so it also tests the whole path. A board added later needs this too,
   or its deploy stops at "Host key verification failed" (nova-client#83).
5. Repository settings:
   - variable `NOVA_DEPLOY_HOSTS`:
     `sj-vtr.taild204f.ts.net bbs12-hl.taild204f.ts.net bbs10-hl.taild204f.ts.net`.
     List only boards whose client should run: a board whose unit is disabled
     or stopped (bbs11-hl, SJ's standby) is refused before anything changes,
     and that stops the boards after it. The secrets are in "Repository secrets" above.

Until the runner exists, `deploy` jobs wait in the queue for `novadeploy`. The
gate and the notes run regardless.

## By hand

- On a board, as the owner: `/usr/local/lib/nova-client-deploy/host-deploy.sh <tag>`
  (or `status`).
- Notes only: `GITEA_TOKEN=… GH_TOKEN=… tools/release.sh <tag>`, or with `--dry-run`.
