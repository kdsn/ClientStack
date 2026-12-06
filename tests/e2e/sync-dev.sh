#!/usr/bin/env bash
# Development helper: copy the working tree into running e2e containers as
# /root/whp-dev (installers create a fresh dev-* release from it).
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
for h in "${@:-vps1 vps2 vps3}"; do
  docker exec "$h" rm -rf /root/whp-dev
  tar -C "$ROOT" --exclude=.git --exclude=dist -cf - . | docker exec -i "$h" bash -c 'mkdir -p /root/whp-dev && tar -C /root/whp-dev -xf -'
done
