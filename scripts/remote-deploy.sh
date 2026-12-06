#!/usr/bin/env bash
# Runs on the CI runner: deliver a release tarball to one server over SSH
# and run whp-deploy there. Host keys must already be in ~/.ssh/known_hosts
# (StrictHostKeyChecking=yes); the deploy identity may only sudo whp-deploy.
#
#   scripts/remote-deploy.sh check|install central|hosting USER@HOST TARBALL
#   scripts/remote-deploy.sh status central|hosting USER@HOST
set -euo pipefail
action=$1 kind=$2 target=$3 tarball=${4:-}
SSH=(ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=20 -o ServerAliveInterval=30)
SCP=(scp -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=20)

if [[ "$action" == status ]]; then
  exec "${SSH[@]}" "$target" sudo -n /usr/local/sbin/whp-deploy status "$kind"
fi
[[ -f "$tarball" ]] || { echo "tarball not found: $tarball" >&2; exit 1; }
sum=$(sha256sum "$tarball" | cut -d' ' -f1)
name=$(basename "$tarball")
"${SSH[@]}" "$target" 'install -d -m 0700 /tmp/whp-deploy'
"${SCP[@]}" "$tarball" "$target:/tmp/whp-deploy/$name"
"${SSH[@]}" "$target" sudo -n /usr/local/sbin/whp-deploy "$action" "$kind" "/tmp/whp-deploy/$name" "$sum"
