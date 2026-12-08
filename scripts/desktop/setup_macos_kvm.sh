#!/usr/bin/env bash
# Reproducible bootstrap for x86_64 macOS KVM layers (mac-base / mac-desktop) and MacAgentBench
# live certification on a Linux x86_64 KVM host (e.g. 4090-0).
#
# Steps performed:
#   1. Verifies Docker + /dev/kvm (KVM_API_VERSION=12), qemu-img, ssh-keygen, sshpass, and pulls
#      pinned sickcodes/docker-osx@sha256:3a3c82c7...
#   2. Downloads (or reuses cached) official Apache-2.0 JetLM/OpenClaw-macOS@0d2418fc
#      (BaseSystem.img + mac_hdd_ng.img) and verifies exact LFS SHA-256 digests.
#   3. Materializes read-only (0444) ${DYNBENCH_IMAGES}/layers/mac-base/ (disk.qcow2 +
#      aux/BaseSystem.img + layer.json dynbench-disk-layer/v1).
#   4. Generates ${DYNBENCH_IMAGES}/keys/mac_guest_key (ed25519) and builds the read-only adapter
#      layer ${DYNBENCH_IMAGES}/layers/mac-desktop/ (injects key-based SSH for pipiwu, disables
#      sleep/screensaver/window-restore, verifies Aqua desktop auto-login, shuts down cleanly,
#      and finalises layer.json).
#   5. Clones/pins JetAstra/MacAgentBench@65632d1479bfb3aa1d2d3e292628f94d1743808f into
#      ${DYNBENCH_NATIVE}/MacAgentBench and creates ${DYNBENCH_IMAGES}/macagentbench-venv.
#   6. Runs a live boot-check on a throw-away overlay to verify cold boot + QMP screendump.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DYNBENCH_IMAGES="${DYNBENCH_IMAGES:-${REPO_ROOT}/.local/images}"
DYNBENCH_NATIVE="${DYNBENCH_NATIVE:-${REPO_ROOT}/.local/native}"
DESKTOP_CFG="${REPO_ROOT}/benchmarks/macagentbench-upstream/desktop.json"
PYTHON_BIN="${DYNBENCH_PYTHON:-python3}"

DOCKER_OSX_IMAGE="sickcodes/docker-osx@sha256:3a3c82c79bc4e73531f819ccdfa4053b3084efd7c1f645678dbf8b4b3a24369c"
HF_REPO="JetLM/OpenClaw-macOS"
HF_REV="0d2418fcb57ddc6eaa9e94cdadd2d6bcd985637d"
BASESYSTEM_SHA256="0ba0a4e7bdd59545cf1aa5be1e1d4702103244b22c4ef8959acc2ebf9cd2e6db"
MACHDD_SHA256="d7cf6ff993eff06c5654ca68ac80af17bce8842bc042302d103b5878b8df2958"
MAB_COMMIT="65632d1479bfb3aa1d2d3e292628f94d1743808f"

CACHE_DIR="${DYNBENCH_IMAGES}/cache/macos-openclaw"
BASE_DIR="${DYNBENCH_IMAGES}/layers/mac-base"
DESKTOP_DIR="${DYNBENCH_IMAGES}/layers/mac-desktop"
KEYS_DIR="${DYNBENCH_IMAGES}/keys"
SSH_KEY="${KEYS_DIR}/mac_guest_key"
SSH_USER="${MACOS_SSH_USER:-pipiwu}"
MAB_REPO="${DYNBENCH_NATIVE}/MacAgentBench"
MAB_VENV="${DYNBENCH_IMAGES}/macagentbench-venv"

# Default bootstrap password of JetLM/OpenClaw-macOS (used only once to install authorized_keys).
if [ -n "${MACOS_BOOTSTRAP_PASSWORD_FILE:-}" ] && [ -f "${MACOS_BOOTSTRAP_PASSWORD_FILE}" ]; then
  BOOTSTRAP_PASS="$(cat "${MACOS_BOOTSTRAP_PASSWORD_FILE}")"
else
  BOOTSTRAP_PASS="${MACOS_BOOTSTRAP_PASSWORD:-1234}"
fi

echo "=== [1/6] Verifying /dev/kvm, tools, and pinned docker-osx runtime ==="
for tool in docker qemu-img ssh-keygen ssh sshpass; do
  command -v "${tool}" >/dev/null 2>&1 || { echo "ERROR: missing required tool: ${tool}" >&2; exit 1; }
done
python3 -c 'import os, fcntl; fd=os.open("/dev/kvm", os.O_RDWR); v=fcntl.ioctl(fd, 0xAE00); assert v == 12, v; print("KVM_API_VERSION:", v)'
docker image inspect "${DOCKER_OSX_IMAGE}" >/dev/null 2>&1 || docker pull "${DOCKER_OSX_IMAGE}"
docker network inspect dynbench-egress >/dev/null 2>&1 || docker network create dynbench-egress

echo "=== [2/6] Verifying/downloading JetLM/OpenClaw-macOS@${HF_REV} ==="
mkdir -p "${CACHE_DIR}" "${BASE_DIR}/aux" "${KEYS_DIR}" "${DYNBENCH_IMAGES}/runs" "${DYNBENCH_NATIVE}"

download_hf_file() {
  local fname="$1"
  local expected_sha="$2"
  local target="${CACHE_DIR}/${fname}"
  local stamp="${target}.sha256.verified"
  local url="https://huggingface.co/${HF_REPO}/resolve/${HF_REV}/${fname}"
  if [ -f "${target}" ] && [ ! -f "${target}.aria2" ]; then
    local cur_size
    cur_size="$(stat -c %s "${target}")"
    if [ -f "${stamp}" ] && [ "$(cat "${stamp}")" = "${expected_sha} ${cur_size}" ]; then
      echo "${fname} already verified (${expected_sha}, ${cur_size} bytes)."
      return 0
    fi
    echo "Verifying cached ${fname}..."
    local actual
    actual="$(sha256sum "${target}" | awk '{print $1}')"
    if [ "${actual}" = "${expected_sha}" ]; then
      printf '%s %s\n' "${actual}" "${cur_size}" > "${stamp}"
      echo "${fname} SHA-256 verified (${actual})."
      return 0
    fi
    echo "WARNING: cached ${fname} SHA-256 mismatch (${actual} != ${expected_sha}); re-downloading." >&2
    rm -f "${target}" "${stamp}"
  fi
  if command -v aria2c >/dev/null 2>&1; then
    aria2c -c -x 16 -s 16 -k 16M --file-allocation=none --summary-interval=30 \
      -d "${CACHE_DIR}" -o "${fname}" "${url}"
  else
    curl -fL --retry 3 --retry-delay 5 -C - -o "${target}" "${url}"
  fi
  local actual cur_size
  actual="$(sha256sum "${target}" | awk '{print $1}')"
  cur_size="$(stat -c %s "${target}")"
  if [ "${actual}" != "${expected_sha}" ]; then
    echo "ERROR: ${fname} SHA-256 mismatch: expected ${expected_sha}, got ${actual}" >&2
    exit 1
  fi
  printf '%s %s\n' "${actual}" "${cur_size}" > "${stamp}"
  echo "${fname} downloaded & SHA-256 verified (${actual})."
}

download_hf_file "BaseSystem.img" "${BASESYSTEM_SHA256}"
download_hf_file "mac_hdd_ng.img" "${MACHDD_SHA256}"

echo "=== [3/6] Materializing read-only mac-base layer (${BASE_DIR}) ==="
if [ -f "${BASE_DIR}/layer.json" ] && [ -f "${BASE_DIR}/disk.qcow2" ] && \
   grep -q "\"sha256\": \"${MACHDD_SHA256}\"" "${BASE_DIR}/layer.json" && \
   [ -f "${BASE_DIR}/aux/BaseSystem.img" ] && [ "$(stat -c %s "${BASE_DIR}/aux/BaseSystem.img")" -lt 1048576 ]; then
  echo "mac-base already finalised and matches ${MACHDD_SHA256}."
else
  chmod u+w "${BASE_DIR}/disk.qcow2" "${BASE_DIR}/aux/BaseSystem.img" 2>/dev/null || true
  rm -f "${BASE_DIR}/disk.qcow2" "${BASE_DIR}/aux/BaseSystem.img" "${BASE_DIR}/layer.json"
  # Hard-link when on the same filesystem to avoid duplicating 55 GB on NVMe; fall back to copy.
  ln "${CACHE_DIR}/mac_hdd_ng.img" "${BASE_DIR}/disk.qcow2" 2>/dev/null || cp "${CACHE_DIR}/mac_hdd_ng.img" "${BASE_DIR}/disk.qcow2"
  # Non-bootable 64 MiB stub satisfies docker-osx's BaseSystem.img existence check without booting Recovery.
  qemu-img create -q -f qcow2 "${BASE_DIR}/aux/BaseSystem.img" 64M
  STUB_SHA256="$(sha256sum "${BASE_DIR}/aux/BaseSystem.img" | awk '{print $1}')"
  chmod 0444 "${BASE_DIR}/disk.qcow2" "${BASE_DIR}/aux/BaseSystem.img"
  python3 - "${BASE_DIR}" "${MACHDD_SHA256}" "${STUB_SHA256}" "${HF_REPO}@${HF_REV}" << 'PYEOF'
import json, os, sys
from pathlib import Path
base_dir = Path(sys.argv[1])
disk = base_dir / "disk.qcow2"
manifest = {
    "schema": "dynbench-disk-layer/v1",
    "name": "mac-base",
    "os": "macos",
    "kind": "base",
    "parent": None,
    "sha256": sys.argv[2],
    "bytes": disk.stat().st_size,
    "aux_sha256": {"BaseSystem.img": sys.argv[3]},
    "description": "x86_64 macOS Sonoma base disk from official Apache-2.0 JetLM/OpenClaw-macOS@0d2418fc (read-only 0444 qcow2 + 64MiB stub aux/BaseSystem.img)",
    "provenance": {
        "upstream_hf": sys.argv[4],
        "license": "Apache-2.0",
    },
}
(base_dir / "layer.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
print("Wrote", base_dir / "layer.json")
PYEOF
fi

echo "=== [4/6] Ensuring verifier SSH key & building read-only mac-desktop layer (${DESKTOP_DIR}) ==="
if [ ! -f "${SSH_KEY}" ]; then
  ssh-keygen -t ed25519 -N "" -C "dynbench-macos-verifier" -f "${SSH_KEY}" >/dev/null
fi
chmod 0600 "${SSH_KEY}"
chmod 0644 "${SSH_KEY}.pub"

if [ -f "${DESKTOP_DIR}/layer.json" ] && [ -f "${DESKTOP_DIR}/disk.qcow2" ]; then
  echo "mac-desktop already finalised at ${DESKTOP_DIR}/layer.json."
else
  mkdir -p "${DESKTOP_DIR}"
  rm -f "${DESKTOP_DIR}/disk.qcow2" "${DESKTOP_DIR}/layer.json"
  VSIZE="$(qemu-img info --force-share --output=json "${BASE_DIR}/disk.qcow2" | python3 -c 'import json,sys; print(json.load(sys.stdin)["virtual-size"])')"
  qemu-img create -q -f qcow2 -u -b "/layers/mac-base/disk.qcow2" -F qcow2 "${DESKTOP_DIR}/disk.qcow2" "${VSIZE}"
  chmod 0666 "${DESKTOP_DIR}/disk.qcow2"

  BUILD_RUN="${DYNBENCH_IMAGES}/runs/bootstrap-mac-desktop-$$"
  mkdir -p "${BUILD_RUN}/storage" "${BUILD_RUN}/ctl"
  chmod 0777 "${BUILD_RUN}/storage" "${BUILD_RUN}/ctl"
  ln -s "/layers/mac-desktop/disk.qcow2" "${BUILD_RUN}/storage/task.qcow2"
  cp "${BASE_DIR}/aux/BaseSystem.img" "${BUILD_RUN}/storage/BaseSystem.img"
  chmod 0666 "${BUILD_RUN}/storage/BaseSystem.img"

  SSH_PORT="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')"
  VNC_PORT="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')"
  CID="dynbench-macos-bootstrap-$$"

  cleanup_bootstrap() {
    local rc=$?
    if [ "${rc}" -ne 0 ] && docker inspect "${CID}" >/dev/null 2>&1; then
      echo "=== mac-desktop bootstrap failed (rc=${rc}); container tail ===" >&2
      docker logs --tail 60 "${CID}" >&2 || true
    fi
    docker rm -f "${CID}" >/dev/null 2>&1 || true
    rm -rf "${BUILD_RUN}" 2>/dev/null || true
  }
  trap cleanup_bootstrap EXIT

  echo "Booting macOS Sonoma KVM container (${CID}) on 127.0.0.1:${SSH_PORT}..."
  docker run -d --name "${CID}" \
    --network dynbench-egress \
    --device /dev/kvm \
    -p "127.0.0.1:${SSH_PORT}:10022" \
    -p "127.0.0.1:${VNC_PORT}:5901" \
    -v "${BUILD_RUN}/storage:/w" \
    -v "${BUILD_RUN}/ctl:/dynbench" \
    -v "${BASE_DIR}:/layers/mac-base:ro" \
    -v "${DESKTOP_DIR}:/layers/mac-desktop:rw" \
    -v "${BUILD_RUN}/storage/BaseSystem.img:/home/arch/OSX-KVM/BaseSystem.img:rw" \
    -e SHORTNAME=sonoma \
    -e NOPICKER=true \
    -e RAM=8 \
    -e SMP=4 \
    -e CORES=4 \
    -e CPU=Haswell-noTSX \
    -e CPUID_FLAGS="kvm=on,vendor=GenuineIntel,+invtsc,vmware-cpuid-freq=on" \
    -e IMAGE_PATH=/w/task.qcow2 \
    -e EXTRA="-display none -vnc 0.0.0.0:1 -qmp unix:/dynbench/qmp.sock,server=on,wait=off" \
    "${DOCKER_OSX_IMAGE}" >/dev/null

  echo "Waiting for macOS guest sshd on 127.0.0.1:${SSH_PORT} (up to 600s)..."
  SSH_OPTS=(-p "${SSH_PORT}" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=10)
  READY=0
  for i in $(seq 1 120); do
    if [ "$(docker inspect -f '{{.State.Running}}' "${CID}" 2>/dev/null || echo false)" != "true" ]; then
      echo "ERROR: docker-osx container exited prematurely during bootstrap boot." >&2
      exit 1
    fi
    if sshpass -p "${BOOTSTRAP_PASS}" ssh "${SSH_OPTS[@]}" -o PreferredAuthentications=password -o PubkeyAuthentication=no \
         "${SSH_USER}@127.0.0.1" "echo dynbench-ready" 2>/dev/null | grep -q "dynbench-ready"; then
      echo "macOS guest sshd ready after ~$((i * 5))s!"
      READY=1
      break
    fi
    sleep 5
  done
  if [ "${READY}" -ne 1 ]; then
    echo "ERROR: macOS guest sshd did not become ready within 600s." >&2
    exit 1
  fi

  PUBKEY="$(cat "${SSH_KEY}.pub")"
  echo "Injecting verifier SSH public key and configuring unlocked Aqua desktop..."
  sshpass -p "${BOOTSTRAP_PASS}" ssh "${SSH_OPTS[@]}" -o PreferredAuthentications=password -o PubkeyAuthentication=no \
    "${SSH_USER}@127.0.0.1" "mkdir -p ~/.ssh && chmod 700 ~/.ssh && grep -qxF '${PUBKEY}' ~/.ssh/authorized_keys 2>/dev/null || echo '${PUBKEY}' >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"

  # Verify key-based BatchMode SSH immediately!
  ssh -i "${SSH_KEY}" "${SSH_OPTS[@]}" -o BatchMode=yes "${SSH_USER}@127.0.0.1" "sw_vers && uname -m"

  # Disable sleep, screensaver, and app window restore; confirm Aqua desktop processes.
  ssh -i "${SSH_KEY}" "${SSH_OPTS[@]}" -o BatchMode=yes "${SSH_USER}@127.0.0.1" \
    "defaults -currentHost write com.apple.screensaver idleTime -int 0; \
     defaults write NSGlobalDomain NSQuitAlwaysKeepsWindows -bool false; \
     defaults write com.apple.loginwindow TALLogoutSavesState -bool false; \
     defaults write com.apple.loginwindow LoginwindowLaunchesRelaunchApps -bool false"

  printf '%s\n' "${BOOTSTRAP_PASS}" | ssh -i "${SSH_KEY}" "${SSH_OPTS[@]}" -o BatchMode=yes "${SSH_USER}@127.0.0.1" \
    "sudo -S -p '' pmset -a sleep 0 displaysleep 0 disksleep 0"

  echo "Waiting for Aqua desktop (Dock + Finder + WindowServer)..."
  DESK_OK=0
  for i in $(seq 1 60); do
    if ssh -i "${SSH_KEY}" "${SSH_OPTS[@]}" -o BatchMode=yes "${SSH_USER}@127.0.0.1" \
         "pgrep -x Dock >/dev/null && pgrep -x Finder >/dev/null && pgrep -x WindowServer >/dev/null" 2>/dev/null; then
      echo "Aqua desktop ready!"
      DESK_OK=1
      break
    fi
    sleep 5
  done
  if [ "${DESK_OK}" -ne 1 ]; then
    echo "WARNING: Dock/Finder/WindowServer check timed out during bootstrap; continuing to poweroff." >&2
  fi

  echo "Powering off macOS cleanly to flush mac-desktop qcow2 layer..."
  printf '%s\n' "${BOOTSTRAP_PASS}" | ssh -i "${SSH_KEY}" "${SSH_OPTS[@]}" -o BatchMode=yes "${SSH_USER}@127.0.0.1" \
    "sudo -S -p '' shutdown -h now" || true

  for i in $(seq 1 60); do
    if [ "$(docker inspect -f '{{.State.Running}}' "${CID}" 2>/dev/null || echo false)" != "true" ]; then
      echo "macOS container exited cleanly."
      break
    fi
    sleep 5
  done
  docker rm -f "${CID}" >/dev/null 2>&1 || true
  rm -rf "${BUILD_RUN}"
  trap - EXIT

  echo "Finalising read-only mac-desktop layer..."
  DYNBENCH_IMAGES="${DYNBENCH_IMAGES}" DYNBENCH_NATIVE="${DYNBENCH_NATIVE}" \
    PYTHONPATH="${REPO_ROOT}/src" "${PYTHON_BIN}" "${REPO_ROOT}/scripts/desktop/build_base.py" \
    --config "${DESKTOP_CFG}" finalise mac-desktop \
    --source "parent=mac-base" \
    --source "bootstrap=scripts/desktop/setup_macos_kvm.sh" \
    --source "ssh_user=${SSH_USER}"
fi

echo "=== [5/6] Pinning JetAstra/MacAgentBench@${MAB_COMMIT} and macagentbench-venv ==="
if [ ! -d "${MAB_REPO}/.git" ]; then
  git clone https://github.com/JetAstra/MacAgentBench.git "${MAB_REPO}"
fi
git -C "${MAB_REPO}" fetch --all --tags
git -C "${MAB_REPO}" checkout --detach "${MAB_COMMIT}"

if [ ! -x "${MAB_VENV}/bin/python" ]; then
  python3 -m venv "${MAB_VENV}"
  "${MAB_VENV}/bin/pip" install --quiet --upgrade pip
  "${MAB_VENV}/bin/pip" install --quiet paramiko pyyaml beautifulsoup4 python-dateutil pytz pillow astor requests
fi

echo "=== [6/6] Verifying mac-desktop layer chain and running live boot-check ==="
DYNBENCH_IMAGES="${DYNBENCH_IMAGES}" DYNBENCH_NATIVE="${DYNBENCH_NATIVE}" \
  PYTHONPATH="${REPO_ROOT}/src" "${PYTHON_BIN}" "${REPO_ROOT}/scripts/desktop/build_base.py" \
  --config "${DESKTOP_CFG}" verify mac-desktop

DYNBENCH_IMAGES="${DYNBENCH_IMAGES}" DYNBENCH_NATIVE="${DYNBENCH_NATIVE}" \
  PYTHONPATH="${REPO_ROOT}/src" "${PYTHON_BIN}" - "${DESKTOP_CFG}" "${DYNBENCH_IMAGES}/cache/macagentbench/mac-desktop-boot-check.json" << 'PYEOF'
import hashlib, json, sys, time
from pathlib import Path
from dynbench.platforms.environments import environment_from_config

cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
out_path = Path(sys.argv[2])
out_path.parent.mkdir(parents=True, exist_ok=True)
env = environment_from_config(cfg, "macos")
record = {"schema": "dynbench-boot-check/v1", "env": "macos", "layer": env.top_layer, "status": "error"}
try:
    record["environment"] = env.start("bootcheck-macos-" + time.strftime("%Y%m%dT%H%M%S"))
    png, native, shown = env.observe(1280)
    shot = out_path.with_suffix(".png")
    shot.write_bytes(png)
    record.update(
        status="desktop-ready",
        screenshot={"path": shot.name, "sha256": hashlib.sha256(png).hexdigest(), "native": list(native), "shown": list(shown)},
    )
finally:
    record["teardown"] = env.stop()
out_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
print(json.dumps(record, indent=2, sort_keys=True))
if record["status"] != "desktop-ready":
    raise SystemExit(1)
PYEOF

cat << EOF

=== macOS KVM Base Ready ===
Runtime:     ${DOCKER_OSX_IMAGE}
mac-base:    ${BASE_DIR}
mac-desktop: ${DESKTOP_DIR}
SSH Key:     ${SSH_KEY} (user=${SSH_USER})
Bridge Venv: ${MAB_VENV}/bin/python
Upstream:    ${MAB_REPO}@${MAB_COMMIT}

Next steps to certify macagentbench-upstream:
  export DYNBENCH_IMAGES="${DYNBENCH_IMAGES}"
  export DYNBENCH_NATIVE="${DYNBENCH_NATIVE}"
  dynbench data pull --select macagentbench-upstream
  dynbench bench validate --select macagentbench-upstream
  dynbench bench controls --select macagentbench-upstream
  dynbench bench certify macagentbench-upstream \\
    --config .local/models.toml \\
    --models gemini-4-hydrogen \\
    --limit 2 \\
    --output configs/benchmarks/certified/macagentbench-upstream.json
EOF
