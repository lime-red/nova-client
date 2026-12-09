#!/bin/sh
# Set up nova-client's deploy runner on novahub-hl. Run as root; safe to re-run
# (it replaces what it installed and never touches a registration that exists).
#
#   sudo sh deploy/ci/install.sh
#
# gitea-runner, pinned and checked, as user gitea-runner in host mode, and its
# systemd unit. The runner needs no sudo: its jobs only ssh to the boards,
# where the tailnet policy and the nova_client_deploy role decide what that
# may do. Registering the runner and recording each board's host key are
# separate, one-time steps (README.md).
set -eu

# As lime/eqx's deploy runner; move both together (common/homelab#38).
RUNNER_VERSION=5.2.4
RUNNER_SHA256=674145e627e5c879d72c293a08991458cf73c81124e54afdd40cf6995098a01b
RUNNER_URL=https://dl.gitea.com/gitea-runner/$RUNNER_VERSION/gitea-runner-$RUNNER_VERSION-linux-amd64
RUNNER_HOME=/var/lib/gitea-runner
HERE=$(cd "$(dirname "$0")" && pwd)

[ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }
command -v ssh >/dev/null || { apt-get update -qq && apt-get install -y -qq openssh-client; }
command -v python3 >/dev/null || { echo "no python3 (the job prints with it)"; exit 1; }

if [ -f /etc/systemd/system/act-runner.service ] && ! grep -q 'nova-client deploys' /etc/systemd/system/act-runner.service; then
  echo "act-runner.service here is not nova-client's deploy runner; not replacing it"; exit 1
fi

id gitea-runner >/dev/null 2>&1 || \
  useradd --system --create-home --home-dir "$RUNNER_HOME" --shell /usr/sbin/nologin gitea-runner
install -d -o gitea-runner -g gitea-runner -m 750 "$RUNNER_HOME" "$RUNNER_HOME/work"
install -d -o gitea-runner -g gitea-runner -m 700 "$RUNNER_HOME/.ssh"
if ! echo "$RUNNER_SHA256  /usr/local/bin/gitea-runner" | sha256sum -c --status 2>/dev/null; then
  tmp=$(mktemp)
  curl -fsSL -o "$tmp" "$RUNNER_URL"
  echo "$RUNNER_SHA256  $tmp" | sha256sum -c -
  install -m 755 "$tmp" /usr/local/bin/gitea-runner
  rm -f "$tmp"
fi
/usr/local/bin/gitea-runner --version

install -d -m 755 /etc/act_runner
install -m 644 "$HERE/config.yaml" /etc/act_runner/config.yaml
install -m 644 "$HERE/act-runner.service" /etc/systemd/system/act-runner.service
systemctl daemon-reload
systemctl enable act-runner.service

if [ -f "$RUNNER_HOME/.runner" ]; then
  echo "Restarting act-runner.service: a running deploy finishes first (up to 90 min)."
  systemctl restart act-runner.service
  systemctl --no-pager --lines=5 status act-runner.service
else
  echo
  echo "Not registered yet. With a registration token from"
  echo "  https://gitea-hl.taild204f.ts.net/lime/nova-client/settings/actions/runners"
  echo "run:"
  echo "  sudo -u gitea-runner sh -c 'cd $RUNNER_HOME && gitea-runner --config /etc/act_runner/config.yaml register --no-interactive \\"
  echo "    --instance https://gitea-hl.taild204f.ts.net --name novahub-hl --labels novadeploy:host --token <TOKEN>'"
  echo "  sudo systemctl start act-runner.service"
fi
