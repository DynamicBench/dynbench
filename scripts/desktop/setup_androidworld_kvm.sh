#!/usr/bin/env bash
# Reproducible bootstrap for AndroidWorld live KVM certification on a Linux x86_64 KVM host (e.g. 4090-0).
#
# Steps performed:
#   1. Verifies Docker + /dev/kvm access (KVM_API_VERSION=12).
#   2. Builds the Android API 33 KVM emulator image (dynbench/androidworld-avd-api33:lock)
#      layered over ghcr.io/dynamicbench/base-android-emulator (SDK + emulator + API 33 image ~2.0 GB).
#   3. Extracts host `adb` from the built image into ${DYNBENCH_IMAGES}/bin/adb and installs pinned
#      google-research/android_world@55ddaf5edc6f6c25673aed343907d5b9dca66f84 + android_env==1.2.3
#      into a dedicated Python 3.11 venv (${DYNBENCH_IMAGES}/androidworld-venv).
#   4. Boots the KVM AVD container once and runs AndroidWorld's official one-time `emulator_setup=True`
#      pass to install the 20 benchmark APKs + Accessibility Forwarder APK (~1.5 GB) and save the
#      QuickBoot snapshot into ${DYNBENCH_IMAGES}/layers/android-base.
#   5. Prints the exact live `dynbench bench certify androidworld-upstream` command.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DYNBENCH_IMAGES="${DYNBENCH_IMAGES:-${REPO_ROOT}/.local/images}"
AW_COMMIT="55ddaf5edc6f6c25673aed343907d5b9dca66f84"
IMAGE_TAG="dynbench/androidworld-avd-api33:lock"
AVD_LAYER_DIR="${DYNBENCH_IMAGES}/layers/android-base"
AW_VENV="${DYNBENCH_IMAGES}/androidworld-venv"
AW_REPO="${DYNBENCH_IMAGES}/android_world"
HOST_BIN="${DYNBENCH_IMAGES}/bin"

echo "=== [1/4] Verifying /dev/kvm inside Docker ==="
docker run --rm --device /dev/kvm --entrypoint bash \
  ghcr.io/dynamicbench/base-android-emulator@sha256:13c1d9a657b15b3d08136555c5873866a44ff5efb6a05fdde4c231de7bde9f37 \
  -c 'python3 -c "import os, fcntl; fd=os.open(\"/dev/kvm\", os.O_RDWR); v=fcntl.ioctl(fd, 0xAE00); assert v == 12, v; print(\"KVM_API_VERSION:\", v)"'

echo "=== [2/4] Building Android API 33 KVM emulator image (${IMAGE_TAG}) ==="
mkdir -p "${AVD_LAYER_DIR}" "${HOST_BIN}"
docker build \
  -t "${IMAGE_TAG}" \
  -f "${REPO_ROOT}/scripts/desktop/androidworld_kvm/Dockerfile" \
  "${REPO_ROOT}/scripts/desktop/androidworld_kvm"

IMAGE_DIGEST="$(docker image inspect --format='{{.Id}}' "${IMAGE_TAG}")"
echo "Built ${IMAGE_TAG} (${IMAGE_DIGEST})"

echo "=== [3/4] Extracting host adb and installing pinned android_world@${AW_COMMIT} (Python 3.11) ==="
TMP_CID="$(docker create "${IMAGE_TAG}")"
trap 'docker rm -f "${TMP_CID}" >/dev/null 2>&1 || true' EXIT
docker cp "${TMP_CID}:/opt/android-sdk/platform-tools/adb" "${HOST_BIN}/adb"
chmod +x "${HOST_BIN}/adb"
docker rm -f "${TMP_CID}" >/dev/null 2>&1 || true

if [ ! -d "${AW_REPO}/.git" ]; then
  git clone https://github.com/google-research/android_world.git "${AW_REPO}"
fi
git -C "${AW_REPO}" fetch --all --tags
git -C "${AW_REPO}" checkout --detach "${AW_COMMIT}"

if [ ! -x "${AW_VENV}/bin/python" ]; then
  if command -v uv >/dev/null 2>&1; then
    uv venv --python 3.11 "${AW_VENV}"
    uv pip install --python "${AW_VENV}/bin/python" -r "${AW_REPO}/requirements.txt"
    uv pip install --python "${AW_VENV}/bin/python" --no-deps -e "${AW_REPO}"
  elif command -v python3.11 >/dev/null 2>&1; then
    python3.11 -m venv "${AW_VENV}"
    "${AW_VENV}/bin/pip" install --upgrade pip
    "${AW_VENV}/bin/pip" install -r "${AW_REPO}/requirements.txt"
    "${AW_VENV}/bin/pip" install --no-deps -e "${AW_REPO}"
  else
    echo "ERROR: Python 3.11 (or uv) is required for android_world==55ddaf5e (numpy==1.26.3, matplotlib==3.6.1, android_env==1.2.3)." >&2
    exit 1
  fi
fi

echo "=== [4/4] Booting Pixel_6_API_33 KVM AVD for one-time 20-APK AndroidWorld setup ==="
# Ensure host ~/.android/adbkey{.pub} exists so we can mount it into the container and
# let the emulator pre-authorize host `adb` via androidboot.qemu.adb.pubkey (zero UI prompt).
"${HOST_BIN}/adb" start-server >/dev/null 2>&1 || true
ADB_KEY_ARGS=()
if [ -f "${HOME}/.android/adbkey" ] && [ -f "${HOME}/.android/adbkey.pub" ]; then
  ADB_KEY_ARGS+=(
    -v "${HOME}/.android/adbkey:/root/.android/adbkey:ro"
    -v "${HOME}/.android/adbkey.pub:/root/.android/adbkey.pub:ro"
  )
fi

SETUP_CID="dynbench-androidworld-setup-$$"
cleanup_setup() {
  local rc=$?
  if [ "${rc}" -ne 0 ] && docker inspect "${SETUP_CID}" >/dev/null 2>&1; then
    echo "=== Setup failed (exit=${rc}); container diagnostics ===" >&2
    docker inspect --format='Status={{.State.Status}} ExitCode={{.State.ExitCode}} OOMKilled={{.State.OOMKilled}} Error={{.State.Error}}' "${SETUP_CID}" >&2 || true
    docker logs --tail 80 "${SETUP_CID}" >&2 || true
  fi
  docker rm -f "${SETUP_CID}" >/dev/null 2>&1 || true
}
trap cleanup_setup EXIT

# Clean up any leftover setup containers from previous aborted runs that may hold ports 5554/8554.
for stale in $(docker ps -aq --filter "name=^dynbench-androidworld-setup-"); do
  docker rm -f "${stale}" >/dev/null 2>&1 || true
done

docker run -d --name "${SETUP_CID}" \
  --device /dev/kvm \
  --network host \
  -e ANDROID_HOST_NETWORK=1 \
  -e ANDROID_CONSOLE_PORT=5554 \
  -e ANDROID_GRPC_PORT=8554 \
  --cpus 4 --memory 12g --shm-size 2g \
  "${ADB_KEY_ARGS[@]}" \
  "${IMAGE_TAG}"

echo "Waiting for Android API 33 KVM boot_completed=1 on emulator-5554..."
BOOTED=0
for i in $(seq 1 120); do
  if [ $((i % 10)) -eq 0 ]; then
    "${HOST_BIN}/adb" reconnect offline >/dev/null 2>&1 || true
  fi
  if [ "$(docker inspect -f '{{.State.Running}}' "${SETUP_CID}" 2>/dev/null || echo false)" != "true" ]; then
    echo "ERROR: Android API 33 KVM container exited prematurely during boot." >&2
    exit 1
  fi
  if "${HOST_BIN}/adb" -s emulator-5554 shell getprop sys.boot_completed 2>/dev/null | grep -q '^1$'; then
    echo "Android API 33 KVM booted!"
    BOOTED=1
    break
  fi
  sleep 2
done
if [ "${BOOTED}" -ne 1 ]; then
  echo "ERROR: Android API 33 KVM emulator did not reach sys.boot_completed=1 within 240s." >&2
  "${HOST_BIN}/adb" devices -l >&2 || true
  docker logs --tail 80 "${SETUP_CID}" >&2 || true
  exit 1
fi

"${AW_VENV}/bin/python" - << PYEOF
from android_world.env import env_launcher
env = env_launcher.load_and_setup_env(
    console_port=5554,
    emulator_setup=True,
    freeze_datetime=True,
    adb_path="${HOST_BIN}/adb",
    grpc_port=8554,
)
print("AndroidWorld 20-APK setup completed cleanly.")
env.close()
PYEOF

echo "Saving QuickBoot snapshot 'ready'..."
"${HOST_BIN}/adb" -s emulator-5554 emu avd snapshot save ready

echo "Stopping emulator cleanly to flush AVD disk and snapshot state..."
"${HOST_BIN}/adb" -s emulator-5554 emu kill >/dev/null 2>&1 || true
for _ in $(seq 1 30); do
  if [ "$(docker inspect -f '{{.State.Running}}' "${SETUP_CID}" 2>/dev/null || echo false)" != "true" ]; then
    break
  fi
  sleep 1
done
docker stop -t 15 "${SETUP_CID}" >/dev/null 2>&1 || true

rm -rf "${AVD_LAYER_DIR}/Pixel_6_API_33.ini" "${AVD_LAYER_DIR}/Pixel_6_API_33.avd"
docker cp "${SETUP_CID}:/tmp/dynbench-avd/Pixel_6_API_33.ini" "${AVD_LAYER_DIR}/Pixel_6_API_33.ini"
docker cp "${SETUP_CID}:/tmp/dynbench-avd/Pixel_6_API_33.avd" "${AVD_LAYER_DIR}/Pixel_6_API_33.avd"
rm -f "${AVD_LAYER_DIR}/Pixel_6_API_33.avd/"*.lock

if [ ! -d "${AVD_LAYER_DIR}/Pixel_6_API_33.avd/snapshots/ready" ]; then
  echo "ERROR: QuickBoot snapshot directory ${AVD_LAYER_DIR}/Pixel_6_API_33.avd/snapshots/ready not found after save." >&2
  ls -la "${AVD_LAYER_DIR}/Pixel_6_API_33.avd/snapshots" >&2 || true
  exit 1
fi
cleanup_setup

cat << EOF

=== AndroidWorld KVM Base Ready ===
Image:       ${IMAGE_TAG} (${IMAGE_DIGEST})
AVD Layer:   ${AVD_LAYER_DIR}
Bridge Venv: ${AW_VENV}/bin/python
Host ADB:    ${HOST_BIN}/adb

Next steps to certify androidworld-upstream:
  1. Ensure DYNBENCH_IMAGES=${DYNBENCH_IMAGES} and ${HOST_BIN} is on PATH.
  2. Run:
       dynbench data pull --select androidworld-upstream
       dynbench bench validate --select androidworld-upstream
       dynbench bench controls --select androidworld-upstream
       dynbench bench certify androidworld-upstream \\
         --config .local/models.toml \\
         --models gemini-4-hydrogen \\
         --limit 2 \\
         --output configs/benchmarks/certified/androidworld-upstream.json
EOF
