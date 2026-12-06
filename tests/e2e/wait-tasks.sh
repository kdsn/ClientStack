#!/bin/sh
# Runs on the central (vps1): wait until no task is pending or leased.
# Usage: wait-tasks.sh [seconds]
end=$(( $(date +%s) + ${1:-180} ))
while [ "$(date +%s)" -lt "$end" ]; do
  n=$(whpctl --json task list --limit 1000 | python3 -c 'import json,sys; print(sum(1 for t in json.load(sys.stdin) if t["status"] in ("pending","leased")))')
  [ "$n" = 0 ] && exit 0
  sleep 2
done
echo "tasks still open:" >&2
whpctl task list --limit 20 >&2
exit 1
