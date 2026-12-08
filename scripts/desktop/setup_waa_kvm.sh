#!/usr/bin/env bash
# Reproducible bootstrap for Windows 11 KVM base layers (win-base -> win-desktop)
# and pinned Microsoft WindowsAgentArena checkout on a Linux x86_64 KVM host.
#
# Steps performed:
#   1. Verifies Docker + /dev/kvm (KVM_API_VERSION=12) + qemu-img.
#   2. Pulls digest-pinned dockurr/windows and windowsarena/winarena runtimes.
#   3. Clones pinned microsoft/WindowsAgentArena into ${DYNBENCH_NATIVE}/WindowsAgentArena.
#   4. Downloads & caches the official Microsoft Windows 11 Enterprise Eval ISO and free WAA
#      tool installers into ${DYNBENCH_IMAGES}/cache/.
#   5. Runs an unattended dockurr/windows build (if win-base is not yet finalised) that installs
#      Windows 11 + Python 3.10 + WAA guest verifier server (:5000) + WAA desktop tools,
#      registers the DynBenchServer logon task, and powers off cleanly.
#   6. Finalises ${DYNBENCH_IMAGES}/layers/win-base (read-only 0444 disk.qcow2 + aux/ + layer.json).
#   7. Builds & finalises ${DYNBENCH_IMAGES}/layers/win-desktop via WinDesktopRecipe
#      (hidden wscript launcher, console QuickEdit off, clean Documents).
#   8. Verifies the layer chain and runs build_base.py boot-check windows --layer win-desktop.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DYNBENCH_IMAGES="${DYNBENCH_IMAGES:-${REPO_ROOT}/.local/images}"
DYNBENCH_NATIVE="${DYNBENCH_NATIVE:-${REPO_ROOT}/.local/native}"
PYTHON_BIN="${DYNBENCH_PYTHON:-python3}"

DOCKUR_IMAGE="dockurr/windows@sha256:16fd7c39a3e48bb946d29c59dc6015942e5b900a1fa5d7e5552053bfc48ee2ea"
WINARENA_IMAGE="windowsarena/winarena@sha256:869afffe384f0e0356dbfcdf78486611e31d62e692544cbfd9a6c08606f07440"
WAA_REPO_URL="https://github.com/microsoft/WindowsAgentArena.git"
WAA_COMMIT="eb220c4dcf64babefc1bfc287edda91ab04132ed"

WIN11_ISO_URL="${WIN11_ISO_URL:-https://software-static.download.prss.microsoft.com/dbazure/888969d5-f34g-4e03-ac9d-1f9786c66749/26200.6584.250915-1905.25h2_ge_release_svc_refresh_CLIENTENTERPRISEEVAL_OEMRET_x64FRE_en-us.iso}"
ISO_CACHE="${DYNBENCH_IMAGES}/cache/win11-enterprise-eval.iso"
INSTALLER_CACHE="${DYNBENCH_IMAGES}/cache/win-installers"
WAA_DIR="${DYNBENCH_NATIVE}/WindowsAgentArena"
WIN_BASE_DIR="${DYNBENCH_IMAGES}/layers/win-base"
WIN_DESKTOP_DIR="${DYNBENCH_IMAGES}/layers/win-desktop"
BUILD_TIMEOUT_S="${WIN_BASE_BUILD_TIMEOUT_S:-3600}"

export DYNBENCH_IMAGES DYNBENCH_NATIVE
export PYTHONPATH="${REPO_ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}"

mkdir -p \
  "${DYNBENCH_IMAGES}/cache/waa" \
  "${INSTALLER_CACHE}" \
  "${DYNBENCH_IMAGES}/layers" \
  "${DYNBENCH_IMAGES}/runs" \
  "${DYNBENCH_NATIVE}"

echo "=== [1/8] Verifying Docker, /dev/kvm, and qemu-img ==="
command -v docker >/dev/null 2>&1 || { echo "ERROR: docker not found" >&2; exit 1; }
command -v qemu-img >/dev/null 2>&1 || { echo "ERROR: qemu-img not found" >&2; exit 1; }
[ -e /dev/kvm ] || { echo "ERROR: /dev/kvm not present on this host" >&2; exit 1; }
"${PYTHON_BIN}" -c 'import os, fcntl; fd=os.open("/dev/kvm", os.O_RDWR); v=fcntl.ioctl(fd, 0xAE00); assert v == 12, v; print("KVM_API_VERSION:", v)'

if ! docker network inspect dynbench-egress >/dev/null 2>&1; then
  echo "Creating Docker network dynbench-egress..."
  docker network create dynbench-egress
fi

echo "=== [2/8] Ensuring pinned dockurr/windows runtime is present ==="
docker image inspect "${DOCKUR_IMAGE}" >/dev/null 2>&1 || docker pull "${DOCKUR_IMAGE}"

echo "=== [3/8] Cloning/verifying pinned WindowsAgentArena@${WAA_COMMIT} + evaluator venv ==="
if [ ! -d "${WAA_DIR}/.git" ]; then
  git clone "${WAA_REPO_URL}" "${WAA_DIR}"
fi
if [ "$(git -C "${WAA_DIR}" rev-parse HEAD 2>/dev/null || true)" != "${WAA_COMMIT}" ]; then
  git -C "${WAA_DIR}" fetch --all --tags
  git -C "${WAA_DIR}" checkout --detach "${WAA_COMMIT}"
fi
echo "WindowsAgentArena pinned at $(git -C "${WAA_DIR}" rev-parse HEAD)"
if [ ! -x "${WAA_DIR}/.venv/bin/python" ]; then
  bash "${REPO_ROOT}/scripts/desktop/setup_waa_venv.sh" "${WAA_DIR}"
fi

download_file() {
  local dest="$1" url="$2"
  if [ -s "${dest}" ]; then
    return 0
  fi
  echo "Downloading $(basename "${dest}")..."
  if command -v aria2c >/dev/null 2>&1 && [[ "${dest}" == *.iso ]]; then
    aria2c -x 16 -s 16 -k 16M --file-allocation=falloc --summary-interval=30 --console-log-level=notice \
      -d "$(dirname "${dest}")" -o "$(basename "${dest}").part" "${url}"
  else
    curl -fSL -C - --retry 3 --retry-delay 5 -o "${dest}.part" "${url}"
  fi
  mv "${dest}.part" "${dest}"
}

if [ -f "${WIN_BASE_DIR}/layer.json" ] && [ -f "${WIN_BASE_DIR}/disk.qcow2" ]; then
  echo "=== [4/8 & 5/8 & 6/8] win-base already finalised at ${WIN_BASE_DIR}; verifying ==="
  "${PYTHON_BIN}" "${REPO_ROOT}/scripts/desktop/build_base.py" verify win-base
else
  echo "=== [4/8] Caching official Windows 11 Enterprise Eval ISO and WAA tool installers ==="
  download_file "${ISO_CACHE}" "${WIN11_ISO_URL}"
  if [ ! -f "${ISO_CACHE}.sha256" ]; then
    sha256sum "${ISO_CACHE}" > "${ISO_CACHE}.sha256"
  fi
  ISO_SHA256="$(awk '{print $1}' "${ISO_CACHE}.sha256")"
  echo "ISO ready: ${ISO_CACHE} (sha256=${ISO_SHA256})"

  download_file "${INSTALLER_CACHE}/vc_redist.x64.exe" "https://aka.ms/vs/17/release/vc_redist.x64.exe"
  download_file "${INSTALLER_CACHE}/python-3.10.11-amd64.exe" "https://www.python.org/ftp/python/3.10.11/python-3.10.11-amd64.exe"
  download_file "${INSTALLER_CACHE}/vlc-3.0.21-win64.exe" "https://mirror.fcix.net/videolan-ftp/vlc/3.0.21/win64/vlc-3.0.21-win64.exe"
  if [ ! -s "${INSTALLER_CACHE}/LibreOffice_Win_x86-64.msi" ]; then
    LO_VER="$(curl -fsSL --max-time 20 "https://download.documentfoundation.org/libreoffice/stable/" | grep -oE '[0-9]+\.[0-9]+\.[0-9]+/' | sort -V | tail -n 1 | tr -d '/')"
    download_file "${INSTALLER_CACHE}/LibreOffice_Win_x86-64.msi" "https://download.documentfoundation.org/libreoffice/stable/${LO_VER}/win/x86_64/LibreOffice_${LO_VER}_Win_x86-64.msi"
  fi
  download_file "${INSTALLER_CACHE}/VSCodeUserSetup-x64.exe" "https://update.code.visualstudio.com/latest/win32-x64-user/stable"
  download_file "${INSTALLER_CACHE}/chrome_installer.exe" "https://dl.google.com/chrome/install/latest/chrome_installer.exe"
  download_file "${INSTALLER_CACHE}/7z2408-x64.exe" "https://www.7-zip.org/a/7z2408-x64.exe"
  if [ ! -s "${INSTALLER_CACHE}/caddy_windows_amd64.exe" ]; then
    download_file "${INSTALLER_CACHE}/caddy_2.8.4_windows_amd64.zip" "https://github.com/caddyserver/caddy/releases/download/v2.8.4/caddy_2.8.4_windows_amd64.zip"
    "${PYTHON_BIN}" -c "import zipfile; z=zipfile.ZipFile('${INSTALLER_CACHE}/caddy_2.8.4_windows_amd64.zip'); open('${INSTALLER_CACHE}/caddy_windows_amd64.exe','wb').write(z.read('caddy.exe'))"
    rm -f "${INSTALLER_CACHE}/caddy_2.8.4_windows_amd64.zip"
  fi

  echo "=== [5/8] Building win-base via unattended dockurr/windows KVM install ==="
  BUILD_DIR="${DYNBENCH_IMAGES}/runs/build-win-base-$(date -u +%Y%m%dT%H%M%S)"
  BUILD_CID="dynbench-winbase-build-$$"
  mkdir -p "${BUILD_DIR}/storage" "${BUILD_DIR}/ctl" "${BUILD_DIR}/shared" "${BUILD_DIR}/oem/installers"
  chmod 0777 "${BUILD_DIR}/storage" "${BUILD_DIR}/ctl" "${BUILD_DIR}/shared"

  cp "${REPO_ROOT}/scripts/desktop/waa_oem/install.bat" "${BUILD_DIR}/oem/"
  cp "${REPO_ROOT}/scripts/desktop/waa_oem/setup_win_base.ps1" "${BUILD_DIR}/oem/"
  cp "${REPO_ROOT}/scripts/desktop/waa_oem/start-server.cmd" "${BUILD_DIR}/oem/"
  cp -r "${WAA_DIR}/src/win-arena-container/vm/setup/server" "${BUILD_DIR}/oem/server"
  cp "${INSTALLER_CACHE}/"* "${BUILD_DIR}/oem/installers/"

  cleanup_build() {
    local rc=$?
    if [ "${rc}" -ne 0 ] && docker inspect "${BUILD_CID}" >/dev/null 2>&1; then
      echo "=== win-base build failed (exit=${rc}); last container logs ===" >&2
      docker logs --tail 80 "${BUILD_CID}" >&2 || true
      [ -f "${BUILD_DIR}/shared/setup_ps.log" ] && tail -n 60 "${BUILD_DIR}/shared/setup_ps.log" >&2 || true
    fi
    docker rm -f "${BUILD_CID}" >/dev/null 2>&1 || true
  }
  trap cleanup_build EXIT

  # Bridge network is used ONLY for this one-time base build (pip install from PyPI);
  # all runtime episodes run isolated on dynbench-egress.
  docker run -d --name "${BUILD_CID}" \
    --network bridge \
    --device /dev/kvm --device /dev/net/tun --cap-add NET_ADMIN \
    -e USERNAME=Docker \
    -e DISK_FMT=qcow2 \
    -e DISK_SIZE=48G \
    -e RAM_SIZE=6G \
    -e CPU_CORES=4 \
    -e ARGUMENTS="-qmp unix:/ctl/qmp.sock,server=on,wait=off" \
    -v "${ISO_CACHE}:/custom.iso:ro" \
    -v "${BUILD_DIR}/oem:/oem:ro" \
    -v "${BUILD_DIR}/storage:/storage" \
    -v "${BUILD_DIR}/ctl:/ctl" \
    -v "${BUILD_DIR}/shared:/data" \
    "${DOCKUR_IMAGE}"

  echo "Waiting for unattended Windows 11 install + OEM provisioning (timeout ${BUILD_TIMEOUT_S}s)..."
  START_TS="$(date +%s)"
  while true; do
    RUNNING="$(docker inspect -f '{{.State.Running}}' "${BUILD_CID}" 2>/dev/null || echo false)"
    if [ "${RUNNING}" != "true" ]; then
      break
    fi
    ELAPSED="$(( $(date +%s) - START_TS ))"
    if [ "${ELAPSED}" -ge "${BUILD_TIMEOUT_S}" ]; then
      echo "ERROR: win-base build timed out after ${BUILD_TIMEOUT_S}s" >&2
      exit 1
    fi
    if [ $((ELAPSED % 60)) -lt 10 ]; then
      echo "  [+${ELAPSED}s] still installing..."
      [ -f "${BUILD_DIR}/shared/setup_ps.log" ] && tail -n 3 "${BUILD_DIR}/shared/setup_ps.log" || true
    fi
    sleep 10
  done

  if [ -f "${BUILD_DIR}/shared/install-failed.txt" ]; then
    echo "ERROR: Guest provisioning reported failure: $(cat "${BUILD_DIR}/shared/install-failed.txt")" >&2
    exit 1
  fi
  if [ ! -f "${BUILD_DIR}/shared/base-ready.txt" ]; then
    echo "ERROR: Build container exited without writing base-ready.txt" >&2
    docker logs --tail 80 "${BUILD_CID}" >&2 || true
    exit 1
  fi
  echo "Guest provisioning succeeded:"
  cat "${BUILD_DIR}/shared/base-ready.txt"

  docker rm -f "${BUILD_CID}" >/dev/null 2>&1 || true
  trap - EXIT

  echo "=== [6/8] Finalising ${WIN_BASE_DIR} (read-only disk.qcow2 + aux + layer.json) ==="
  rm -rf "${WIN_BASE_DIR}"
  mkdir -p "${WIN_BASE_DIR}/aux"
  # Move data.qcow2 and copy non-ISO dockurr state/firmware side files to aux/.
  mv "${BUILD_DIR}/storage/data.qcow2" "${WIN_BASE_DIR}/disk.qcow2"
  for f in "${BUILD_DIR}/storage"/windows.*; do
    [ -f "$f" ] || continue
    case "$f" in
      *.iso|*.ISO) continue ;;
    esac
    cp "$f" "${WIN_BASE_DIR}/aux/"
  done
  # Fix ownership on host if dockurr wrote root-owned files (ensure owned by current user before finalise).
  if [ "$(stat -c %u "${WIN_BASE_DIR}/disk.qcow2" 2>/dev/null || echo 0)" != "$(id -u)" ]; then
    docker run --rm --network none --entrypoint chown -v "${WIN_BASE_DIR}:/layer" "${DOCKUR_IMAGE}" \
      -R "$(id -u):$(id -g)" /layer
  fi

  "${PYTHON_BIN}" "${REPO_ROOT}/scripts/desktop/build_base.py" finalise win-base \
    --source "iso=win11-enterprise-eval" \
    --source "iso_sha256=${ISO_SHA256}" \
    --source "waa_commit=${WAA_COMMIT}" \
    --source "runtime=${DOCKUR_IMAGE}"

  # Clean up build scratch dir (may contain root-owned storage files).
  rm -rf "${BUILD_DIR}" 2>/dev/null || \
    docker run --rm --network none --entrypoint rm -v "${BUILD_DIR}:/victim" "${DOCKUR_IMAGE}" -rf /victim/storage /victim/ctl /victim/shared /victim/oem && rm -rf "${BUILD_DIR}"
fi

echo "=== [7/8] Building/verifying win-desktop adapter layer (WinDesktopRecipe) ==="
if [ -f "${WIN_DESKTOP_DIR}/layer.json" ] && [ -f "${WIN_DESKTOP_DIR}/disk.qcow2" ]; then
  echo "win-desktop already finalised at ${WIN_DESKTOP_DIR}; verifying..."
  "${PYTHON_BIN}" "${REPO_ROOT}/scripts/desktop/build_base.py" verify win-desktop
else
  rm -rf "${WIN_DESKTOP_DIR}"
  "${PYTHON_BIN}" "${REPO_ROOT}/scripts/desktop/build_base.py" build win-desktop \
    --out "${DYNBENCH_IMAGES}/cache/waa/win-desktop-build.json"
  "${PYTHON_BIN}" "${REPO_ROOT}/scripts/desktop/build_base.py" verify win-desktop
fi

echo "=== [8/8] Running boot-check on windows (win-desktop) ==="
"${PYTHON_BIN}" "${REPO_ROOT}/scripts/desktop/build_base.py" boot-check windows \
  --layer win-desktop \
  --out "${DYNBENCH_IMAGES}/cache/waa/win-desktop-bootcheck.json"

cat << EOF

=== Windows 11 KVM Base Ready ===
win-base:    ${WIN_BASE_DIR}
win-desktop: ${WIN_DESKTOP_DIR}
WAA repo:    ${WAA_DIR} (${WAA_COMMIT})

Next steps to certify waa-windows:
  export DYNBENCH_IMAGES="${DYNBENCH_IMAGES}"
  export DYNBENCH_NATIVE="${DYNBENCH_NATIVE}"
  dynbench data pull --select waa-windows
  dynbench bench validate --select waa-windows
  dynbench bench controls --select waa-windows
  dynbench bench certify waa-windows \\
    --config .local/models.toml \\
    --models gemini-4-hydrogen \\
    --limit 2 \\
    --output configs/benchmarks/certified/waa-windows.json
EOF
