#!/usr/bin/env bash
# Isolated end-to-end acceptance test on three Ubuntu 26.04 systemd containers:
#   vps1 = central, vps2 = hosting (web,mail), vps3 = extra hosting node.
# Usage: tests/e2e/run.sh [--keep]     (needs Docker; see docs/testing.md)
set -euo pipefail
source "$(dirname "$0")/lib.sh"
KEEP=0; [[ "${1:-}" == --keep ]] && KEEP=1
cleanup() { [[ $KEEP == 1 ]] || docker rm -f vps1 vps2 vps3 >/dev/null 2>&1 || true; }
trap cleanup EXIT

say "build release and test image"
docker build -q -t "$E2E_IMAGE" -f "$ROOT/tests/docker/Dockerfile.vps" "$ROOT/tests/docker" >/dev/null
DIST=$(mktemp -d)
if [[ -z "$(git -C "$ROOT" status --porcelain)" ]]; then
  REL=$("$ROOT/scripts/build-release.sh" "$DIST")
else
  # Uncommitted working tree (local development): package it as a dev release.
  REL="dev-e2e-$(date +%s)"
  mkdir -p "$DIST/whp-$REL"
  tar -C "$ROOT" --exclude=.git --exclude=dist -cf - . | tar -C "$DIST/whp-$REL" -xf -
  echo "$REL" > "$DIST/whp-$REL/RELEASE"
  tar -C "$DIST" -czf "$DIST/whp-$REL.tar.gz" "whp-$REL"
fi
echo "release $REL"
docker network inspect "$E2E_NET" >/dev/null 2>&1 || docker network create "$E2E_NET" >/dev/null

say "boot three fresh VPS containers"
start_vps vps1 central.whp.test
start_vps vps2 mail.vps2.whp.test webmail.vps2.whp.test www.kunde1.test www.kunde2.test
start_vps vps3 mail.vps3.whp.test webmail.vps3.whp.test staging.kunde1.test kunde1.test
for h in vps1 vps2 vps3; do
  docker cp "$DIST/whp-$REL.tar.gz" "$h:/root/"
  on $h "cd /root && tar xzf whp-$REL.tar.gz"
done
# Optional: pre-seed the checksum-pinned downloads (WordPress, WP-CLI) for
# networks where the containers cannot reach them. Ansible still verifies
# the checksums and skips the download when they match.
if [[ -n "${E2E_ARTIFACT_DIR:-}" ]]; then
  for h in vps2 vps3; do
    on $h "mkdir -p /opt/whp/cache"
    docker cp "$E2E_ARTIFACT_DIR/wordpress-7.1.5.tar.gz" "$h:/opt/whp/cache/"
    docker cp "$E2E_ARTIFACT_DIR/wp-cli.phar" "$h:/usr/local/bin/wp"
  done
fi
docker cp "$ROOT/tests/e2e/central.yml" vps1:/root/central.yml
docker cp "$ROOT/tests/e2e/client.py" vps1:/root/client.py
docker cp "$ROOT/tests/e2e/wait-tasks.sh" vps1:/root/wait-tasks.sh
docker cp "$ROOT/tests/e2e/fake-mx.py" vps1:/root/fake-mx.py
docker cp "$ROOT/tests/e2e/vps2.yml" vps2:/root/hosting.yml
docker cp "$ROOT/tests/e2e/vps3.yml" vps3:/root/hosting.yml
export REL
source "$ROOT/tests/e2e/acceptance.sh"
