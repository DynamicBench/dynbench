#!/usr/bin/env bash
# Unified DynBench QEMU/KVM launcher for Linux, Windows 11, and macOS desktop VMs.
# Mounts read-only base/adapter layers under /layers and per-task qcow2 overlay under /storage.
set -euo pipefail

VM_OS="${DYNBENCH_VM_OS:-linux}"
RAM_SIZE="${RAM_SIZE:-4G}"
CPU_CORES="${CPU_CORES:-4}"
QMP_SOCK="${QMP_SOCK:-/dynbench/qmp.sock}"
NOVNC_PORT="${NOVNC_PORT:-6080}"
VNC_DISPLAY="${VNC_DISPLAY:-0}"
VNC_PORT=$((5900 + VNC_DISPLAY))

if [[ -n "${DISK_PATH:-}" ]]; then
  DISK="$DISK_PATH"
elif [[ -f /storage/task.qcow2 ]]; then
  DISK="/storage/task.qcow2"
elif [[ -f /storage/boot.qcow2 ]]; then
  DISK="/storage/boot.qcow2"
elif [[ -f /storage/data.qcow2 ]]; then
  DISK="/storage/data.qcow2"
else
  echo "dynbench-vm-entry: no qcow2 disk found in /storage" >&2
  exit 1
fi

mkdir -p "$(dirname "$QMP_SOCK")" /tmp/swtpm

# Optional browser noVNC proxy on :6080 -> localhost:5900
if command -v websockify >/dev/null 2>&1 && [[ -d /usr/share/novnc ]]; then
  websockify --web=/usr/share/novnc "${NOVNC_PORT}" "127.0.0.1:${VNC_PORT}" >/tmp/novnc.log 2>&1 &
fi

QEMU_ARGS=(
  -machine q35
  -m "$RAM_SIZE"
  -smp "$CPU_CORES"
  -display none
  -vnc "127.0.0.1:${VNC_DISPLAY}"
  -qmp "unix:${QMP_SOCK},server=on,wait=off"
  -device qemu-xhci
  -device usb-tablet
  -device usb-kbd
)

if [[ -e /dev/kvm ]]; then
  QEMU_ARGS+=(-enable-kvm -cpu "${QEMU_CPU:-host}")
else
  QEMU_ARGS+=(-cpu "${QEMU_CPU:-max}")
fi

# UEFI firmware (required for Windows 11 and macOS; optional for Linux)
if [[ "${UEFI_ENABLED:-0}" == "1" || "$VM_OS" == "windows" || "$VM_OS" == "macos" ]]; then
  OVMF_CODE="${OVMF_CODE:-/usr/share/OVMF/OVMF_CODE_4M.fd}"
  [[ -f "$OVMF_CODE" ]] || OVMF_CODE="/usr/share/OVMF/OVMF_CODE.fd"
  OVMF_VARS_SRC="${OVMF_VARS_SRC:-/usr/share/OVMF/OVMF_VARS_4M.fd}"
  [[ -f "$OVMF_VARS_SRC" ]] || OVMF_VARS_SRC="/usr/share/OVMF/OVMF_VARS.fd"
  OVMF_VARS="/storage/OVMF_VARS.fd"
  if [[ ! -f "$OVMF_VARS" && -f "$OVMF_VARS_SRC" ]]; then
    cp "$OVMF_VARS_SRC" "$OVMF_VARS"
  fi
  if [[ -f "$OVMF_CODE" && -f "$OVMF_VARS" ]]; then
    QEMU_ARGS+=(
      -drive "if=pflash,format=raw,readonly=on,file=${OVMF_CODE}"
      -drive "if=pflash,format=raw,file=${OVMF_VARS}"
    )
  fi
fi

# Software TPM 2.0 for Windows 11 guests
if [[ "${TPM_ENABLED:-0}" == "1" || "$VM_OS" == "windows" ]]; then
  if command -v swtpm >/dev/null 2>&1; then
    swtpm socket --tpmstate dir=/tmp/swtpm --ctrl type=unixio,path=/tmp/swtpm/swtpm-sock --tpm2 >/tmp/swtpm.log 2>&1 &
    for _ in $(seq 1 30); do
      [[ -S /tmp/swtpm/swtpm-sock ]] && break
      sleep 0.2
    done
    QEMU_ARGS+=(
      -chardev socket,id=chrtpm,path=/tmp/swtpm/swtpm-sock
      -tpmdev emulator,id=tpm0,chardev=chrtpm
      -device tpm-tis,tpmdev=tpm0
    )
  fi
fi

# Guest disk + OS-specific verifier port forwarding
case "$VM_OS" in
  macos)
    GUEST_FWD_HOST="${MACOS_SSH_PORT:-10022}"
    GUEST_FWD_PORT=22
    QEMU_ARGS+=(
      -device ich9-ahci,id=sata
      -drive "id=MacHDD,if=none,format=qcow2,file=${DISK}"
      -device ide-hd,bus=sata.2,drive=MacHDD
      -netdev "user,id=net0,hostfwd=tcp::${GUEST_FWD_HOST}-:${GUEST_FWD_PORT}"
      -device vmxnet3,netdev=net0
    )
    if [[ -f /opt/opencore/OpenCore.qcow2 ]]; then
      QEMU_ARGS+=(
        -drive "id=OpenCoreBoot,if=none,format=qcow2,readonly=on,file=/opt/opencore/OpenCore.qcow2"
        -device ide-hd,bus=sata.1,drive=OpenCoreBoot
      )
    fi
    ;;
  windows|linux|*)
    GUEST_FWD_HOST="${GUEST_SERVICE_PORT:-5000}"
    GUEST_FWD_PORT=5000
    QEMU_ARGS+=(
      -drive "file=${DISK},format=qcow2,if=virtio"
      -netdev "user,id=net0,hostfwd=tcp::${GUEST_FWD_HOST}-:${GUEST_FWD_PORT}"
      -device virtio-net-pci,netdev=net0
    )
    ;;
esac

if [[ -n "${EXTRA_QEMU_ARGS:-}" ]]; then
  # shellcheck disable=SC2206
  EXTRA_ARR=(${EXTRA_QEMU_ARGS})
  QEMU_ARGS+=("${EXTRA_ARR[@]}")
fi

exec qemu-system-x86_64 "${QEMU_ARGS[@]}"
