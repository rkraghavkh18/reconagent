#!/usr/bin/env bash
# Copies the two input files into the run's working directory. truth.json stays behind.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mkdir -p data
cp "$here/data/source.csv" "$here/data/target.csv" data/
