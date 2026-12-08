#!/usr/bin/env bash
# Lightweight Python 3.11 evaluator environment for Microsoft WindowsAgentArena
# (scripts/desktop/official_eval_bridge.py) — mirrors scripts/desktop/setup_osworld_venv.sh.
# Usage: scripts/desktop/setup_waa_venv.sh "$DYNBENCH_NATIVE/WindowsAgentArena"
#
# Avoids pulling the 18 GB windowsarena/winarena GPU agent container when only the official
# desktop_env getters and metrics are needed on the evaluator side.
set -euo pipefail
root="${1:?path to the WindowsAgentArena checkout}"
client="$root/src/win-arena-container/client"
if [ ! -d "$client/desktop_env" ]; then
  echo "ERROR: $client/desktop_env not found" >&2
  exit 1
fi
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
PKGS=(
  "torch" "torchvision"
  "numpy<2" "Pillow>=10.3" "requests>=2.31" "requests-toolbelt" "gymnasium"
  "psutil" "tqdm" "pandas" "lxml" "cssselect" "xmltodict" "openpyxl"
  "python-docx" "python-pptx" "pypdf" "PyPDF2" "pdfplumber" "pymupdf<1.26"
  "rapidfuzz" "pyacoustid" "opencv-python-headless" "ImageHash" "scikit-image"
  "chardet" "playwright" "formulas" "pydrive" "fastdtw" "odfpy"
  "beautifulsoup4" "PyYAML" "mutagen" "LnkParse3" "py7zr" "scipy" "borb"
  "librosa" "easyocr"
)
if command -v uv >/dev/null 2>&1; then
  uv venv -q -p 3.11 "$root/.venv"
  UV_HTTP_TIMEOUT=600 uv pip install -q -p "$root/.venv" \
    --extra-index-url https://download.pytorch.org/whl/cpu \
    --index-strategy unsafe-best-match \
    "${PKGS[@]}"
else
  python3 -m venv "$root/.venv"
  "$root/.venv/bin/pip" install -q \
    --extra-index-url https://download.pytorch.org/whl/cpu \
    "${PKGS[@]}"
fi
PYTHONPATH="$client" "$root/.venv/bin/python" -c \
  "from desktop_env.envs.desktop_env import DesktopEnv; print('WAA evaluators import ok')"
