#!/usr/bin/env bash
# Helpers for the isolated end-to-end test (three systemd containers).
set -euo pipefail
E2E_NET=${E2E_NET:-whp-e2e}
E2E_IMAGE=${E2E_IMAGE:-whp-vps:26.04}
export ROOT; ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)

# cgroup v2 hosts (GitHub runners, modern Docker) mount the host hierarchy;
# on cgroup v1 hosts set E2E_CGROUP2_DIR to a mounted cgroup2 directory.
cgroup_args() {
  if [[ -n "${E2E_CGROUP2_DIR:-}" ]]; then
    echo "--cgroupns=host -v ${E2E_CGROUP2_DIR}:/sys/fs/cgroup:rw"
  else
    echo "--cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw"
  fi
}

say() { printf '\n\033[1m### %s\033[0m\n' "$*"; }
pass() { printf '  \033[32mPASS\033[0m %s\n' "$*"; PASSED=$((PASSED+1)); }
fail() { printf '  \033[31mFAIL\033[0m %s\n' "$*"; FAILED=$((FAILED+1)); }
PASSED=0 FAILED=0

on() { local h=$1; shift; docker exec -i "$h" bash -c "$*"; }

check() {  # check "description" host 'command'
  local desc=$1 host=$2; shift 2
  if out=$(on "$host" "$*" 2>&1); then pass "$desc"; else fail "$desc"; printf '%s\n' "$out" | tail -8 | sed 's/^/      /'; fi
}

check_fails() {  # expects the command to FAIL
  local desc=$1 host=$2; shift 2
  if out=$(on "$host" "$*" 2>&1); then fail "$desc (unexpectedly succeeded)"; printf '%s\n' "$out" | tail -4 | sed 's/^/      /'; else pass "$desc"; fi
}

start_vps() {  # start_vps name alias...
  local name=$1; shift
  local aliases=()
  for a in "$@"; do aliases+=(--network-alias "$a"); done
  docker rm -f "$name" >/dev/null 2>&1 || true
  # shellcheck disable=SC2046
  docker run -d --name "$name" --hostname "$name.whp.test" --network "$E2E_NET" "${aliases[@]}" \
    --privileged $(cgroup_args) --tmpfs /run --tmpfs /run/lock "$E2E_IMAGE" >/dev/null
  for _ in $(seq 1 30); do
    state=$(docker exec "$name" systemctl is-system-running 2>/dev/null || true)
    [[ "$state" == running || "$state" == degraded ]] && return 0
    sleep 1
  done
  echo "container $name did not boot" >&2; return 1
}

wait_for() {  # wait_for seconds host 'command'
  local secs=$1 host=$2; shift 2
  for _ in $(seq 1 "$secs"); do on "$host" "$*" >/dev/null 2>&1 && return 0; sleep 1; done
  return 1
}

# Wait until no task is pending/leased on the central, then show them.
wait_tasks() {
  local secs=${1:-180}
  for _ in $(seq 1 "$secs"); do
    n=$(on vps1 "whpctl --json task list --limit 500" | python3 -c 'import json,sys; print(sum(1 for t in json.load(sys.stdin) if t["status"] in ("pending","leased")))')
    [[ "$n" == 0 ]] && return 0
    sleep 2
  done
  return 1
}
