#!/usr/bin/env bash
set -euo pipefail

AVD_NAME="${AVD_NAME:-Pixel_6_API_33}"
CONSOLE_PORT="${ANDROID_CONSOLE_PORT:-5554}"
ADB_PORT=$((CONSOLE_PORT + 1))
GRPC_PORT="${ANDROID_GRPC_PORT:-8554}"
SNAPSHOT_NAME="${ANDROID_SNAPSHOT:-}"

if [ ! -e /dev/kvm ]; then
  echo "ERROR: /dev/kvm is required to boot the Android API 33 KVM emulator." >&2
  exit 1
fi

# Copy read-only pre-baked AVD layer (with 20 AndroidWorld APKs + QuickBoot snapshot)
# into an ephemeral writable runtime directory so episodes never mutate the shared base layer.
RUNTIME_AVD_HOME="/tmp/dynbench-avd"
rm -rf "${RUNTIME_AVD_HOME}"
mkdir -p "${RUNTIME_AVD_HOME}"

if [ -d "/var/cache/dynbench/avd/${AVD_NAME}.avd" ]; then
  cp -a "/var/cache/dynbench/avd/${AVD_NAME}.ini" "${RUNTIME_AVD_HOME}/${AVD_NAME}.ini" 2>/dev/null || true
  cp -a "/var/cache/dynbench/avd/${AVD_NAME}.avd" "${RUNTIME_AVD_HOME}/${AVD_NAME}.avd"
  if [ -f "${RUNTIME_AVD_HOME}/${AVD_NAME}.ini" ]; then
    sed -i "s|^path=.*|path=${RUNTIME_AVD_HOME}/${AVD_NAME}.avd|" "${RUNTIME_AVD_HOME}/${AVD_NAME}.ini"
  fi
else
  cp -a "/opt/android-avd/${AVD_NAME}.ini" "${RUNTIME_AVD_HOME}/${AVD_NAME}.ini"
  cp -a "/opt/android-avd/${AVD_NAME}.avd" "${RUNTIME_AVD_HOME}/${AVD_NAME}.avd"
  sed -i "s|^path=.*|path=${RUNTIME_AVD_HOME}/${AVD_NAME}.avd|" "${RUNTIME_AVD_HOME}/${AVD_NAME}.ini"
fi

export ANDROID_AVD_HOME="${RUNTIME_AVD_HOME}"

# Disable console auth token so host `adb emu avd snapshot save/load` succeeds across container boundary.
mkdir -p "${HOME}"
: > "${HOME}/.emulator_console_auth_token"

# When running on Docker bridge networking, forward container-external ports to the emulator's
# loopback-bound console and ADB sockets. Skip socat when ANDROID_HOST_NETWORK=1 (--network host),
# where emulator already binds 127.0.0.1:{CONSOLE_PORT,ADB_PORT} directly and QEMU 10.0.2.2 reaches
# host loopback services (such as AndroidWorld's A11yGrpcWrapper).
SOCAT_CONSOLE_PID=""
SOCAT_ADB_PID=""
if [ "${ANDROID_HOST_NETWORK:-0}" != "1" ]; then
  BIND_IP="$(hostname -i | awk '{for (i=1; i<=NF; i++) if ($i != "127.0.0.1" && $i !~ /:/) {print $i; exit}}')"
  if [ -z "${BIND_IP}" ]; then
    echo "ERROR: could not determine non-loopback container IPv4 address for socat port forwarding." >&2
    exit 1
  fi
  socat TCP-LISTEN:"${CONSOLE_PORT}",bind="${BIND_IP}",reuseaddr,fork TCP:127.0.0.1:"${CONSOLE_PORT}" &
  SOCAT_CONSOLE_PID=$!
  socat TCP-LISTEN:"${ADB_PORT}",bind="${BIND_IP}",reuseaddr,fork TCP:127.0.0.1:"${ADB_PORT}" &
  SOCAT_ADB_PID=$!
fi

cleanup() {
  kill ${EMU_PID:-} ${SOCAT_CONSOLE_PID} ${SOCAT_ADB_PID} 2>/dev/null || true
}
trap cleanup TERM INT EXIT

EMU_ARGS=(
  -avd "${AVD_NAME}"
  -no-window
  -no-audio
  -no-boot-anim
  -gpu swiftshader_indirect
  -port "${CONSOLE_PORT}"
  -grpc "${GRPC_PORT}"
  -no-metrics
)

if [ -n "${SNAPSHOT_NAME}" ]; then
  EMU_ARGS+=(-snapshot "${SNAPSHOT_NAME}" -no-snapshot-save)
else
  EMU_ARGS+=(-no-snapshot-load -no-snapshot-save)
fi

emulator "${EMU_ARGS[@]}" &
EMU_PID=$!
wait "${EMU_PID}"
