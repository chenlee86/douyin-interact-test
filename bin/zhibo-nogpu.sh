#!/usr/bin/env bash
set -euo pipefail

export ZHIBO_NO_GPU=true
export ZHIBO_ASR="${ZHIBO_ASR:-gemini}"
export PYTHONUTF8=1

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [[ -x ".venv-nogpu/bin/python" ]]; then
  PY=".venv-nogpu/bin/python"
elif [[ -x ".venv/bin/python" ]]; then
  PY=".venv/bin/python"
elif [[ -x ".venv-qwen/bin/python" ]]; then
  PY=".venv-qwen/bin/python"
else
  PY="python3"
fi

exec "$PY" -u launcher.py nogpu "${1:-watch}"
