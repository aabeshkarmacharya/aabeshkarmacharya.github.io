#!/bin/sh
# Runs something in the dev container:  ./run.sh pytest tests
export MSYS_NO_PATHCONV=1
here=$(cd "$(dirname "$0")" && (pwd -W 2>/dev/null || pwd))
exec docker run --rm --init ${NAME:+--name "$NAME"} --network signoff-net -e PG="${PG:-17}" -v "$here:/app" -v "${EXTRA:-$here/demo}:/extra" signoff-dev "$@"
