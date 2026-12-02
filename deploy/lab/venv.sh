#!/usr/bin/env bash
# Create the lab's Python environment if needed and install the
# dependencies pyproject.toml declares. Already-satisfied dependencies
# need no network, so a node without the Internet keeps working.
#   venv.sh <federated-cms checkout> <environment directory>
set -euo pipefail

repo=$1
venv=$2
[ -x "$venv/bin/python" ] || python3 -m venv "$venv"
mapfile -t deps < <("$venv/bin/python" - "$repo/pyproject.toml" <<'PY'
import sys
import tomllib

with open(sys.argv[1], "rb") as fh:
    for dep in tomllib.load(fh)["project"].get("dependencies", []):
        print(dep)
PY
)
if [ "${#deps[@]}" -gt 0 ]; then
    timeout 300 "$venv/bin/python" -m pip install --quiet --disable-pip-version-check \
        "${deps[@]}"
fi
