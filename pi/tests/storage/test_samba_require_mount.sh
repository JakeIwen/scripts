#!/bin/bash

set -u

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)
test_root=$(mktemp -d)
trap 'rm -rf "$test_root"' EXIT

# shellcheck source=../lib.sh
source "$repo_root/pi/tests/lib.sh"

mount_root="$test_root/mnt"
label_root="$test_root/by-label"
source_root="$test_root/dev"
drain_root="$test_root/drain"
fake_findmnt="$test_root/findmnt"
gated_labels=(mbp2tbkup movingparts bigboi EXFAT512 xf-500)
mkdir -p "$label_root" "$source_root" "$drain_root"
for label in "${gated_labels[@]}" unshared-test; do
  mkdir -p "$mount_root/$label"
  touch "$source_root/$label-device"
  ln -s "$source_root/$label-device" "$label_root/$label"
done
touch "$source_root/wrong-device"

cat > "$fake_findmnt" <<'HELPER'
#!/bin/bash
[[ $1 == -rn && $2 == -M && $4 == -o && $5 == SOURCE ]] || exit 99
label=${3##*/}
[[ ${TEST_UNMOUNTED:-0} == 0 ]] || exit 1
if [[ -n ${TEST_MOUNT_SOURCE:-} ]]; then
  printf '%s\n' "$TEST_MOUNT_SOURCE"
else
  printf '%s/%s-device\n' "$TEST_SOURCE_ROOT" "$label"
fi
HELPER
chmod +x "$fake_findmnt"

run_gate() {
  SAMBA_MOUNT_GATE_FINDMNT="$fake_findmnt" \
    SAMBA_MOUNT_GATE_MOUNT_ROOT="$mount_root" \
    SAMBA_MOUNT_GATE_LABEL_ROOT="$label_root" \
    SAMBA_MOUNT_GATE_REQUIRE_BLOCK_DEVICE=0 \
    SAMBA_SHARE_DRAIN_DIR="$drain_root" \
    TEST_SOURCE_ROOT="$source_root" \
    bash "$repo_root/pi/scripts/samba_require_mount.sh" "$@"
}

for label in "${gated_labels[@]}"; do
  run_gate "$label" >/dev/null || fail "exact $label mount was rejected"
done

touch "$drain_root/movingparts"
run_gate movingparts >/dev/null 2>&1 &&
  fail "draining Samba share accepted a reconnect"
rm "$drain_root/movingparts"
run_gate movingparts >/dev/null ||
  fail "cleared Samba drain continued blocking the exact share"

for label in mbp2tbkup xf-500; do
  TEST_UNMOUNTED=1 run_gate "$label" >/dev/null 2>&1 &&
    fail "plain directory without a mount at $label was accepted"
  TEST_MOUNT_SOURCE="$source_root/wrong-device" run_gate "$label" >/dev/null 2>&1 &&
    fail "wrong filesystem mounted at $label was accepted"
done

touch "$drain_root/xf-500"
run_gate xf-500 >/dev/null 2>&1 && fail "xf-500 admitted a reconnect during removal"
rm "$drain_root/xf-500" "$label_root/xf-500"
run_gate xf-500 >/dev/null 2>&1 && fail "xf-500 accepted a missing label"

mv "$mount_root/mbp2tbkup" "$mount_root/mbp2tbkup-real"
ln -s "$mount_root/mbp2tbkup-real" "$mount_root/mbp2tbkup"
run_gate mbp2tbkup >/dev/null 2>&1 &&
  fail "symlink Time Machine target was accepted"
rm "$mount_root/mbp2tbkup"
mv "$mount_root/mbp2tbkup-real" "$mount_root/mbp2tbkup"

rm "$label_root/mbp2tbkup"
run_gate mbp2tbkup >/dev/null 2>&1 &&
  fail "missing filesystem label was accepted"

run_gate unshared-test >/dev/null 2>&1 &&
  fail "non-Samba label was accepted"

echo "PASS: disk-backed Samba shares require their exact mounted labels"
