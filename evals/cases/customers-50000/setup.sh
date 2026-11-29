#!/usr/bin/env bash
# Generates the large inputs at run time (too big to commit), then copies in only the two
# CSVs. The generator's truth.json never reaches the working directory.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../../.." && pwd)"
tmp="$(mktemp -d)"
uv run --frozen --no-dev --quiet --project "$repo" reconagent demo --family customers --rows 50000 --seed 13 --out "$tmp"
mkdir -p data
cp "$tmp/source.csv" "$tmp/target.csv" data/
rm -rf "$tmp"
