#!/usr/bin/env bash
# Build an identifiable release tarball from a clean commit.
#   scripts/build-release.sh [OUTDIR]  ->  OUTDIR/whp-<release>.tar.gz (+ .sha256)
# Release id: <UTC date>-<12-char commit sha>. The same tarball is deployed
# to every server.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
OUT=${1:-$ROOT/dist}
cd "$ROOT"
[[ -z "$(git status --porcelain)" ]] || { echo "working tree not clean; commit first" >&2; exit 1; }
SHA=$(git rev-parse --short=12 HEAD)
DATE=$(git show -s --format=%cd --date=format-local:%Y%m%d%H%M HEAD)
REL="${DATE}-${SHA}"
mkdir -p "$OUT"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
git archive --format=tar --prefix="whp-$REL/" HEAD | tar -C "$TMP" -xf -
echo "$REL" > "$TMP/whp-$REL/RELEASE"
git rev-parse HEAD > "$TMP/whp-$REL/COMMIT"
tar -C "$TMP" --sort=name --owner=0 --group=0 --numeric-owner --mtime="@$(git show -s --format=%ct HEAD)" \
  -czf "$OUT/whp-$REL.tar.gz" "whp-$REL"
(cd "$OUT" && sha256sum "whp-$REL.tar.gz" > "whp-$REL.tar.gz.sha256")
echo "$REL"
