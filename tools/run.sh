#!/bin/sh
set -eu
root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
venv=${UTR_LOGGER_VENV:?UTR_LOGGER_VENV must point to the dedicated virtual environment}
exec "$venv/bin/python" -E -s -B "$root/src/app.py" "$@"
