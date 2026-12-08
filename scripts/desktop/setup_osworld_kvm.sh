#!/usr/bin/env bash
# Reproducible bootstrap for OSWorld-Verified Linux KVM certification on a Linux x86_64 KVM host.
#
# Steps performed:
#   1. Verifies Docker, /dev/kvm access (KVM_API_VERSION=12), qemu-img, and dynbench-egress network.
#   2. Pulls the digest-pinned OSWorld QEMU/KVM runtime image (happysixd/osworld-docker).
#   3. Downloads & SHA-256-verifies official Ubuntu.qcow2.zip from xlangai/ubuntu_osworld
#      at pinned Hugging Face commit a5d9c3eaae98eebf6e3a0beb84e7e47cf72ae133, extracts
#      Ubuntu.qcow2 into ${DYNBENCH_IMAGES}/layers/linux-base/disk.qcow2, and finalizes
#      layer.json (dynbench-disk-layer/v1, read-only 0o444 disk) via scripts/desktop/build_base.py.
#   4. Clones pinned xlang-ai/OSWorld@98c0c7082d428ab7c713446b7e740b9c502374d9 into
#      ${DYNBENCH_NATIVE}/OSWorld and creates its Python 3.11 evaluator bridge venv (.venv) via uv.
#   5. Verifies the linux-base layer and optionally runs a live LinuxVM boot-check (--boot-check).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DYNBENCH_IMAGES="${DYNBENCH_IMAGES:-${REPO_ROOT}/.local/images}"
DYNBENCH_NATIVE="${DYNBENCH_NATIVE:-${REPO_ROOT}/.local/native}"
export DYNBENCH_IMAGES DYNBENCH_NATIVE

OSWORLD_COMMIT="98c0c7082d428ab7c713446b7e740b9c502374d9"
OSWORLD_IMAGE="happysixd/osworld-docker@sha256:0e6497a9295647cf05bf2b2af522fdd79bdeba2737595259cab310a3bcf6baa9"
HF_DATASET="xlangai/ubuntu_osworld"
HF_COMMIT="a5d9c3eaae98eebf6e3a0beb84e7e47cf72ae133"
HF_BASE="${HF_ENDPOINT:-https://huggingface.co}"
UBUNTU_ZIP_URL="${HF_BASE%/}/datasets/${HF_DATASET}/resolve/${HF_COMMIT}/Ubuntu.qcow2.zip"
UBUNTU_ZIP_SHA256="b795b6cd4c69b252c1b4f10150a347795555032501b60fd031751ed09b896712"
UBUNTU_QCOW2_SHA256="6bf667a852b3c307f61d9f09c42559351f45e0607e428b4997becf534cf4d313"

LAYER_DIR="${DYNBENCH_IMAGES}/layers/linux-base"
LAYER_DISK="${LAYER_DIR}/disk.qcow2"
CACHE_DIR="${DYNBENCH_IMAGES}/cache"
ZIP_PATH="${CACHE_DIR}/Ubuntu.qcow2.zip"
OSWORLD_REPO="${DYNBENCH_NATIVE}/OSWorld"
OSWORLD_VENV="${OSWORLD_REPO}/.venv"
PYTHON_BIN="${DYNBENCH_PYTHON:-python3}"

RUN_BOOT_CHECK=0
for arg in "$@"; do
  case "${arg}" in
    --boot-check) RUN_BOOT_CHECK=1 ;;
    -h|--help)
      echo "Usage: $0 [--boot-check]"
      exit 0
      ;;
    *)
      echo "ERROR: unknown argument: ${arg}" >&2
      exit 2
      ;;
  esac
done

export PATH="${HOME}/.local/bin:${PATH}"

verify_sha256() {
  local file="$1"
  local expected="$2"
  local actual
  actual="$(sha256sum "${file}" | awk '{print $1}')"
  if [ "${actual}" != "${expected}" ]; then
    echo "ERROR: SHA-256 mismatch for ${file}: expected ${expected}, got ${actual}" >&2
    return 1
  fi
  echo "Verified SHA-256 (${file}): ${actual}"
}

echo "=== [1/5] Verifying Docker, /dev/kvm, qemu-img, and dynbench-egress network ==="
command -v docker >/dev/null 2>&1 || { echo "ERROR: docker not found" >&2; exit 1; }
command -v qemu-img >/dev/null 2>&1 || { echo "ERROR: qemu-img not found" >&2; exit 1; }
command -v unzip >/dev/null 2>&1 || { echo "ERROR: unzip not found" >&2; exit 1; }
[ -e /dev/kvm ] || { echo "ERROR: /dev/kvm not found on this host" >&2; exit 1; }

"${PYTHON_BIN}" -c 'import os, fcntl; fd=os.open("/dev/kvm", os.O_RDWR); v=fcntl.ioctl(fd, 0xAE00); assert v == 12, v; print("KVM_API_VERSION:", v)'

if ! docker network inspect dynbench-egress >/dev/null 2>&1; then
  docker network create --driver bridge --subnet 172.30.0.0/24 --gateway 172.30.0.1 dynbench-egress >/dev/null
  echo "Created Docker bridge network dynbench-egress (172.30.0.0/24)"
else
  echo "Docker network dynbench-egress already exists"
fi

echo "=== [2/5] Pulling digest-pinned OSWorld KVM runtime image ==="
docker pull "${OSWORLD_IMAGE}" >/dev/null
IMAGE_ID="$(docker image inspect --format='{{.Id}}' "${OSWORLD_IMAGE}")"
echo "Runtime ready: ${OSWORLD_IMAGE} (${IMAGE_ID})"

echo "=== [3/5] Preparing read-only SHA-256-pinned linux-base layer ==="
mkdir -p "${LAYER_DIR}" "${CACHE_DIR}" "${DYNBENCH_IMAGES}/cache/osworld" "${DYNBENCH_IMAGES}/runs" "${DYNBENCH_NATIVE}"

LAYER_READY=0
if [ -f "${LAYER_DISK}" ] && [ -f "${LAYER_DIR}/layer.json" ]; then
  if PYTHONPATH="${REPO_ROOT}/src" "${PYTHON_BIN}" "${REPO_ROOT}/scripts/desktop/build_base.py" \
       --config "${REPO_ROOT}/benchmarks/osworld-linux/desktop.json" verify linux-base >/dev/null 2>&1; then
    echo "Existing linux-base layer verified cleanly at ${LAYER_DIR}"
    LAYER_READY=1
  fi
fi

if [ "${LAYER_READY}" -ne 1 ]; then
  NEED_DOWNLOAD=1
  if [ -f "${ZIP_PATH}" ]; then
    if verify_sha256 "${ZIP_PATH}" "${UBUNTU_ZIP_SHA256}" 2>/dev/null; then
      NEED_DOWNLOAD=0
    fi
  fi
  if [ "${NEED_DOWNLOAD}" -eq 1 ]; then
    echo "Downloading official OSWorld Ubuntu.qcow2.zip (${HF_DATASET}@${HF_COMMIT})..."
    if command -v aria2c >/dev/null 2>&1; then
      aria2c --disable-ipv6=true --summary-interval=15 -c -x 16 -s 16 -k 16M \
        -d "${CACHE_DIR}" -o "Ubuntu.qcow2.zip" "${UBUNTU_ZIP_URL}"
    else
      curl -4 -fL --retry 5 --retry-delay 5 -C - -o "${ZIP_PATH}" "${UBUNTU_ZIP_URL}"
    fi
    verify_sha256 "${ZIP_PATH}" "${UBUNTU_ZIP_SHA256}"
  fi

  EXTRACT_TMP="$(mktemp -d "${LAYER_DIR}/.extract.XXXXXX")"
  trap 'rm -rf "${EXTRACT_TMP}"' EXIT
  echo "Extracting Ubuntu.qcow2 from ${ZIP_PATH}..."
  unzip -o -q "${ZIP_PATH}" -d "${EXTRACT_TMP}"
  EXTRACTED_QCOW2="$(find "${EXTRACT_TMP}" -maxdepth 2 -type f -name '*.qcow2' | head -n 1)"
  if [ -z "${EXTRACTED_QCOW2}" ] || [ ! -f "${EXTRACTED_QCOW2}" ]; then
    echo "ERROR: no .qcow2 file found inside ${ZIP_PATH}" >&2
    exit 1
  fi
  if [ -n "${UBUNTU_QCOW2_SHA256}" ]; then
    verify_sha256 "${EXTRACTED_QCOW2}" "${UBUNTU_QCOW2_SHA256}"
  fi
  chmod u+w "${LAYER_DISK}" 2>/dev/null || true
  mv -f "${EXTRACTED_QCOW2}" "${LAYER_DISK}"
  rm -rf "${EXTRACT_TMP}"
  trap - EXIT

  echo "Finalizing linux-base layer (read-only 0o444 disk + layer.json)..."
  PYTHONPATH="${REPO_ROOT}/src" "${PYTHON_BIN}" "${REPO_ROOT}/scripts/desktop/build_base.py" \
    --config "${REPO_ROOT}/benchmarks/osworld-linux/desktop.json" \
    finalise linux-base \
    --source "hf_dataset=${HF_DATASET}" \
    --source "hf_commit=${HF_COMMIT}" \
    --source "archive_sha256=${UBUNTU_ZIP_SHA256}" \
    --source "url=${UBUNTU_ZIP_URL}"
fi

echo "=== [4/5] Cloning pinned xlang-ai/OSWorld@${OSWORLD_COMMIT} and setting up evaluator venv ==="
if [ ! -d "${OSWORLD_REPO}/.git" ]; then
  git clone https://github.com/xlang-ai/OSWorld.git "${OSWORLD_REPO}"
fi
git -C "${OSWORLD_REPO}" fetch --all --tags >/dev/null 2>&1 || true
git -C "${OSWORLD_REPO}" checkout --detach "${OSWORLD_COMMIT}"

if [ ! -x "${OSWORLD_VENV}/bin/python" ] || ! PYTHONPATH="${OSWORLD_REPO}" "${OSWORLD_VENV}/bin/python" -c "from desktop_env.desktop_env import DesktopEnv; from playwright.sync_api import sync_playwright" >/dev/null 2>&1; then
  command -v uv >/dev/null 2>&1 || { echo "ERROR: uv not found (expected in PATH or ~/.local/bin/uv)" >&2; exit 1; }
  CONSTRAINTS="$(mktemp)"
  LIGHT_REQS="$(mktemp)"
  trap 'rm -f "${CONSTRAINTS}" "${LIGHT_REQS}"' EXIT
  printf 'cryptography<46\npymupdf<1.26\nllvmlite<0.45\nnumba<0.62\n' > "${CONSTRAINTS}"
  grep -vE '^(transformers|torch|accelerate|easyocr|librosa|ag2|wandb|google-genai|google-generativeai|dashscope|openai|pygame|groq|boto3|azure-|alibabacloud_|volcengine-|daytona|ui-tars|parallel-web|mcp)' \
    "${OSWORLD_REPO}/requirements.txt" | grep -v '^#' | grep . > "${LIGHT_REQS}"
  uv venv --clear -p 3.11 "${OSWORLD_VENV}"
  UV_HTTP_TIMEOUT=600 uv pip install -p "${OSWORLD_VENV}/bin/python" -r "${LIGHT_REQS}" -c "${CONSTRAINTS}" gymnasium
  UV_HTTP_TIMEOUT=600 uv pip install -p "${OSWORLD_VENV}/bin/python" \
    --extra-index-url https://download.pytorch.org/whl/cpu --index-strategy unsafe-best-match \
    -c "${CONSTRAINTS}" easyocr torch librosa
  rm -f "${CONSTRAINTS}" "${LIGHT_REQS}"
  trap - EXIT
fi

PYTHONPATH="${OSWORLD_REPO}" "${OSWORLD_VENV}/bin/python" -c "from desktop_env.desktop_env import DesktopEnv; from desktop_env.controllers.setup import SetupController; from desktop_env.controllers.python import PythonController; from playwright.sync_api import sync_playwright; print('OSWorld evaluator bridge imports ok')"

echo "=== [5/5] Verifying linux-base layer ==="
PYTHONPATH="${REPO_ROOT}/src" "${PYTHON_BIN}" "${REPO_ROOT}/scripts/desktop/build_base.py" \
  --config "${REPO_ROOT}/benchmarks/osworld-linux/desktop.json" verify linux-base

if [ "${RUN_BOOT_CHECK}" -eq 1 ]; then
  echo "=== Running live LinuxVM boot-check (QMP screenshot + guest HTTP :5000) ==="
  BOOT_OUT="${DYNBENCH_IMAGES}/runs/osworld-linux-boot-check.json"
  PYTHONPATH="${REPO_ROOT}/src" "${PYTHON_BIN}" "${REPO_ROOT}/scripts/desktop/build_base.py" \
    --config "${REPO_ROOT}/benchmarks/osworld-linux/desktop.json" \
    boot-check linux --layer linux-base --out "${BOOT_OUT}"
fi

cat << EOF

=== OSWorld Linux KVM Base Ready ===
Runtime:     ${OSWORLD_IMAGE} (${IMAGE_ID})
Base Layer:  ${LAYER_DIR}
OSWorld:     ${OSWORLD_REPO} @ ${OSWORLD_COMMIT}
Bridge Venv: ${OSWORLD_VENV}/bin/python

Next steps to certify osworld-linux:
  1. Export DYNBENCH_IMAGES=${DYNBENCH_IMAGES} and DYNBENCH_NATIVE=${DYNBENCH_NATIVE}
  2. Run:
       dynbench data pull --select osworld-linux
       dynbench bench validate --select osworld-linux
       dynbench bench controls --select osworld-linux
       dynbench bench certify osworld-linux \\
         --config .local/models.toml \\
         --models gemini-4-hydrogen \\
         --limit 2 \\
         --output configs/benchmarks/certified/osworld-linux.json
EOF
