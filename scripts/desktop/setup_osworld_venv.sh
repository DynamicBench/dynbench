#!/usr/bin/env bash
# Python environment for OSWorld's official evaluators (scripts/desktop/official_eval_bridge.py) on any host.
# Usage: scripts/desktop/setup_osworld_venv.sh "$DYNBENCH_NATIVE/OSWorld"   (a checkout at the catalog's pinned commit)
#
# OSWorld's requirements.txt pins torch~=2.5 and other packages that have no wheels for every Python/OS pair
# (e.g. Python 3.11 on macOS arm64). The evaluators only import torch/easyocr/librosa for OCR and audio metrics;
# here they come from current wheels instead, and a few packages are held to versions that ship wheels.
set -euo pipefail
root="${1:?path to the OSWorld checkout}"
cd "$root"
constraints="$(mktemp)"; light="$(mktemp)"
printf 'cryptography<46\npymupdf<1.26\nllvmlite<0.45\nnumba<0.62\n' > "$constraints"
grep -vE '^(transformers|torch|accelerate|easyocr|librosa)' requirements.txt | grep -v '^#' | grep . > "$light"
uv venv -q -p 3.11 .venv
UV_HTTP_TIMEOUT=600 uv pip install -q -p .venv -r "$light" -c "$constraints" gymnasium
UV_HTTP_TIMEOUT=600 uv pip install -q -p .venv -c "$constraints" easyocr torch librosa
.venv/bin/python -c "from desktop_env.desktop_env import DesktopEnv; print('OSWorld evaluators import ok')"
