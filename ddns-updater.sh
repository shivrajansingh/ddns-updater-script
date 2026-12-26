#!/bin/sh
# Thin launcher for ddns_updater.py. Set PYTHON to override the interpreter.
set -eu

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
python_bin=${PYTHON:-python3}

if ! command -v "$python_bin" >/dev/null 2>&1; then
    echo "ddns-updater: Python interpreter '$python_bin' not found (set PYTHON to override)" >&2
    exit 127
fi

exec "$python_bin" "$script_dir/ddns_updater.py" "$@"
