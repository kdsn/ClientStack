#!/usr/bin/env bash
# Shared logic for install-central.sh and install-hosting.sh.
# Usage: installer_main central|hosting "$@"
set -euo pipefail

usage() {
  cat <<USAGE
Usage: $0 --config FILE [--check | --plan] [--yes]

  --config FILE  ${KIND}.yml (see config/${KIND}.example.yml)
  --check        read-only preflight: validate config, OS, ports, conflicts,
                 network prerequisites. Changes nothing on the system.
  --plan         Ansible check mode with diff on an installed system
                 (shows what a re-run would change; changes nothing).
Re-running the installer is safe: data, identities, secrets and domains are kept.
USAGE
}

log() { printf '==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

release_id() {
  if [[ -f "$SRC/RELEASE" ]]; then
    tr -d '[:space:]' < "$SRC/RELEASE"
  elif git -C "$SRC" rev-parse --short=12 HEAD >/dev/null 2>&1; then
    local sha; sha=$(git -C "$SRC" rev-parse --short=12 HEAD)
    if [[ -n "$(git -C "$SRC" status --porcelain 2>/dev/null)" ]]; then echo "dev-$sha-dirty"; else echo "dev-$sha"; fi
  else
    echo "dev-$(date -u +%Y%m%d%H%M%S)"
  fi
}

ensure_python_yaml() {
  python3 -c 'import yaml' 2>/dev/null && return 0
  if [[ "$MODE" == check ]]; then
    die "python3-yaml is missing (it is installed automatically by a real run; Ubuntu Server ships it)"
  fi
  log "installing python3-yaml"
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q python3-yaml >/dev/null
}

ensure_ansible() {
  command -v ansible-playbook >/dev/null 2>&1 && return 0
  log "installing ansible-core from the Ubuntu archive"
  apt-get update -q >/dev/null
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q ansible-core >/dev/null
}

installer_main() {
  KIND="$1"; shift
  SRC=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
  CONFIG="" MODE=install
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --config) CONFIG="${2:-}"; shift 2 ;;
      --config=*) CONFIG="${1#*=}"; shift ;;
      --check) MODE=check; shift ;;
      --plan) MODE=plan; shift ;;
      --yes|-y) shift ;;
      -h|--help) usage; exit 0 ;;
      *) usage >&2; die "unknown argument: $1" ;;
    esac
  done
  [[ -n "$CONFIG" ]] || { usage >&2; die "--config is required"; }
  [[ -f "$CONFIG" ]] || die "config file not found: $CONFIG"
  CONFIG=$(realpath "$CONFIG")
  [[ $EUID -eq 0 ]] || die "run as root (sudo $0 ...)"

  export PYTHONPATH="$SRC/src" PYTHONDONTWRITEBYTECODE=1
  ensure_python_yaml

  # Serialise installer runs on this machine (deploys from CI and by hand).
  exec 9>/run/whp-install.lock
  flock -n 9 || die "another installation is running on this server"

  work=$(mktemp -d /run/whp-install.XXXXXX)
  trap 'rm -rf "$work"' EXIT
  python3 -m whp.common.config "$KIND" "$CONFIG" --json "$work/config.json" \
    || die "configuration is invalid; nothing was changed"

  if [[ "$MODE" == check ]]; then
    log "preflight for $KIND (read-only)"
    python3 -m whp.preflight "$KIND" --config "$CONFIG"
    exit $?
  fi

  local rel; rel=$(release_id)
  local reldir="/opt/whp/releases/$rel"

  if [[ "$MODE" == plan ]]; then
    command -v ansible-playbook >/dev/null || die "--plan needs ansible-core (installed by the first real run)"
    [[ -d /opt/whp/current ]] || die "--plan is meaningful on an installed system; use --check before the first install"
    log "Ansible check mode for release $rel (no changes)"
    python3 -c 'import json,sys; json.dump({"whp": json.load(open(sys.argv[1]))}, open(sys.argv[2],"w"))' \
      "$work/config.json" "$work/vars.json"
    cd "$SRC/ansible"
    ANSIBLE_CONFIG="$SRC/ansible/ansible.cfg" ansible-playbook -i localhost, "$KIND.yml" --check --diff \
      -e "@$work/vars.json" -e "whp_release=$rel" -e "whp_release_dir=$SRC" -e "whp_config_file=$CONFIG"
    exit $?
  fi

  log "preflight for $KIND"
  if ! python3 -m whp.preflight "$KIND" --config "$CONFIG"; then
    die "preflight found blocking problems (see above); nothing was changed"
  fi

  ensure_ansible

  # Install this release side by side with earlier ones (for rollback).
  mkdir -p /opt/whp/releases
  if [[ "$SRC" != "$reldir" ]]; then
    if [[ -d "$reldir" && "$rel" != dev-* ]]; then
      log "release $rel already present in $reldir"
    else
      log "installing release $rel to $reldir"
      rm -rf "$reldir.tmp"
      mkdir -p "$reldir.tmp"
      tar -C "$SRC" --exclude=.git --exclude='__pycache__' --exclude='.pytest_cache' -cf - . | tar -C "$reldir.tmp" -xf -
      echo "$rel" > "$reldir.tmp/RELEASE"
      chown -R root:root "$reldir.tmp"
      chmod -R go-w "$reldir.tmp"
      rm -rf "$reldir"
      mv "$reldir.tmp" "$reldir"
    fi
  fi

  python3 -c 'import json,sys; json.dump({"whp": json.load(open(sys.argv[1]))}, open(sys.argv[2],"w"))' \
    "$work/config.json" "$work/vars.json"
  log "running Ansible ($KIND, release $rel)"
  cd "$reldir/ansible"
  ANSIBLE_CONFIG="$reldir/ansible/ansible.cfg" ansible-playbook -i localhost, "$KIND.yml" \
    -e "@$work/vars.json" -e "whp_release=$rel" -e "whp_release_dir=$reldir" \
    -e "whp_config_file=$CONFIG" -e "whp_preflight_done=true"
  log "done: $KIND release $rel installed"
}
