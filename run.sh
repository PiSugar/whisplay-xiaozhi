#!/bin/bash
# Run whisplay-xiaozhi.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

if [ -d "venv" ]; then
    source venv/bin/activate
    # Luckfox Lyra Zero W has no system BLAS/libopus; install.sh places them
    # in venv/lib so numpy and opuslib can be loaded.
    if [ -d "venv/lib" ]; then
        export LD_LIBRARY_PATH="$SCRIPT_DIR/venv/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
    fi
fi

exec python3 main.py "$@"
