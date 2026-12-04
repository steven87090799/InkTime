#!/usr/bin/env bash
# Run a bounded ESP32-S3 contract + flash persistence check locally.
# Requires Arduino CLI 1.5.1, esp32:esp32@3.3.10, and Espressif's
# qemu-system-xtensa with the esp32s3 machine. No accounts or credentials.
set -euo pipefail

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)
arduino_cli=${ARDUINO_CLI:-arduino-cli}
qemu=${QEMU_XTENSA:-qemu-system-xtensa}
timeout_seconds=${INKTIME_QEMU_TIMEOUT_SECONDS:-15}
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

source_dir="$repo/esp32/ink-display-7C-photo"
sketch="$work/inktime_qemu_contract"
mkdir -p "$sketch"
cp "$repo/tests/firmware/qemu/inktime_qemu_contract/inktime_qemu_contract.ino" "$sketch/"
for name in offline_schedule_core queue_client_core max_awake_recovery_core; do
  cp "$source_dir/$name.h" "$sketch/"
done

"$arduino_cli" compile --fqbn 'esp32:esp32:esp32s3:FlashSize=16M,PSRAM=opi,CDCOnBoot=default' \
  --jobs 4 --build-path "$work/build" "$sketch"
# The merged image is a disposable flash device. Never flash this test sketch
# or use a previously captured real-device image here.
cp "$work/build/inktime_qemu_contract.ino.merged.bin" "$work/flash.bin"
for phase in 1 2; do
  log="$work/phase-$phase.log"
  status=0
  timeout "$timeout_seconds" "$qemu" -M esp32s3 -m 8M -nographic -nic none \
    -global driver=ssi_psram,property=is_octal,value=true \
    -drive "file=$work/flash.bin,if=mtd,format=raw" >"$log" 2>&1 || status=$?
  cat "$log"
  # The sketch waits in loop after its assertions; timeout is normal.
  if [ "$status" -ne 124 ] || grep -q 'INKTIME_QEMU_FAIL' "$log"; then
    printf 'Unexpected emulator result in phase %s (status %s)\n' "$phase" "$status" >&2
    exit 1
  fi
  grep -q 'INKTIME_QEMU_START chip=ESP32-S3 cores=2 psram=8388608' "$log"
  if [ "$phase" -eq 1 ]; then
    grep -q 'INKTIME_QEMU_PHASE1_NVS_WRITTEN' "$log"
  else
    grep -q 'INKTIME_QEMU_PHASE2_NVS_RESTORED' "$log"
  fi
  grep -q 'INKTIME_QEMU_PASS' "$log"
done
