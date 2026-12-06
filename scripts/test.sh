#!/usr/bin/env bash
# Run lint and the test suite inside an Ubuntu 26.04 container (or directly
# when already inside one, e.g. in CI). Usage: scripts/test.sh [pytest args]
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)

if [[ "${WHP_IN_TEST_CONTAINER:-}" != 1 ]]; then
  docker build -q -t whp-unit:26.04 -f "$ROOT/tests/docker/Dockerfile.unit" "$ROOT/tests/docker" >/dev/null
  exec docker run --rm -e WHP_IN_TEST_CONTAINER=1 -v "$ROOT:/src:ro" -w /src whp-unit:26.04 \
    scripts/test.sh "$@"
fi

PGVER=$(ls /usr/lib/postgresql | sort -n | tail -1)
PGDATA=$(mktemp -d)
chown postgres "$PGDATA"
sudo -u postgres "/usr/lib/postgresql/$PGVER/bin/initdb" -D "$PGDATA" -A trust >/dev/null
sudo -u postgres "/usr/lib/postgresql/$PGVER/bin/pg_ctl" -D "$PGDATA" -o "-k /tmp -c listen_addresses=''" \
  -l "$PGDATA/log" start >/dev/null
trap 'sudo -u postgres "/usr/lib/postgresql/$PGVER/bin/pg_ctl" -D "$PGDATA" stop -m fast >/dev/null' EXIT

export WHP_TEST_PG="host=/tmp user=postgres"
export PYTHONDONTWRITEBYTECODE=1
python3 -m pytest -p no:cacheprovider -q tests/unit "$@"
