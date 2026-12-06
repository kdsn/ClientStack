#!/usr/bin/env bash
# Deploy a release tarball from an admin machine to the hosts of an inventory
# group, in order, using the same path as GitHub Actions (remote-deploy.sh).
#   scripts/deploy-inventory.sh INVENTORY GROUP check|install dist/whp-<release>.tar.gz
# Central first, then hosting; stops at the first failure.
set -euo pipefail
inv=$1 group=$2 action=$3 tarball=$4
here=$(cd "$(dirname "$0")" && pwd)
python3 - "$inv" "$group" <<'PY' | while read -r host addr kind user; do
import sys, yaml
inv = yaml.safe_load(open(sys.argv[1]))["all"]
user = inv.get("vars", {}).get("whp_deploy_user", "whp-deploy")
hosts = inv["children"][sys.argv[2]]["hosts"]
for name, hv in hosts.items():
    print(name, hv["ansible_host"], hv["whp_kind"], hv.get("whp_deploy_user", user))
PY
  echo "==> $host ($kind) $action"
  "$here/remote-deploy.sh" "$action" "$kind" "$user@$addr" "$tarball" </dev/null
  if [[ "$action" == install ]]; then "$here/remote-deploy.sh" status "$kind" "$user@$addr" </dev/null; fi
done
