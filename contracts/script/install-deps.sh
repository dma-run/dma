#!/bin/sh
set -eu
if [ "$#" -ne 0 ]; then
    echo 'Usage: install-deps.sh' >&2
    exit 2
fi
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$here/install_deps.py"
