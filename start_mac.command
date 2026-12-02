#!/usr/bin/env bash
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
nohup python3 -X utf8 "$DIR/monitor.py" >/dev/null 2>&1 &
