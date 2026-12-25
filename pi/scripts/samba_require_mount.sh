#!/bin/bash
# Fail closed unless a disk-backed share path is the exact labeled filesystem.
# Samba runs this as the authenticated user through `preexec`; it never needs
# root privileges.
set -u

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=disk_policy.sh
. "$script_dir/disk_policy.sh" || exit 1

findmnt_command=${SAMBA_MOUNT_GATE_FINDMNT:-/usr/bin/findmnt}
readlink_command=${SAMBA_MOUNT_GATE_READLINK:-/usr/bin/readlink}
mount_root=${SAMBA_MOUNT_GATE_MOUNT_ROOT:-/mnt}
label_root=${SAMBA_MOUNT_GATE_LABEL_ROOT:-/dev/disk/by-label}
require_block_device=${SAMBA_MOUNT_GATE_REQUIRE_BLOCK_DEVICE:-1}
drain_dir=${SAMBA_SHARE_DRAIN_DIR:-/run/lock/vanpi-samba-drain}

label=${1:-}
# xf-500 mounts ad hoc. The managed share map also triggers drain cleanup,
# which rejects ad-hoc labels and would make a successful mount report failure.
if [[ "$label" != xf-500 ]] && ! disk_policy_samba_share_name "$label" >/dev/null; then
  echo "Samba mount gate: unsupported label" >&2
  exit 2
fi

if [[ "$require_block_device" != 0 && "$require_block_device" != 1 ]]; then
  echo "Samba mount gate: invalid block-device setting" >&2
  exit 2
fi

target="$mount_root/$label"
label_link="$label_root/$label"
drain_marker="$drain_dir/$label"

if [[ ! -d "$target" || -L "$target" ]]; then
  echo "Samba mount gate: $target is unavailable or unsafe" >&2
  exit 1
fi
if [[ -L "$drain_dir" || ( -e "$drain_dir" && ! -d "$drain_dir" ) ]]; then
  echo "Samba mount gate: unsafe drain state" >&2
  exit 1
fi
if [[ -e "$drain_marker" || -L "$drain_marker" ]]; then
  echo "Samba mount gate: $label is draining for disk shutdown" >&2
  exit 1
fi
if [[ ! -e "$label_link" ]]; then
  echo "Samba mount gate: exact label $label is unavailable" >&2
  exit 1
fi

source_output=$("$findmnt_command" -rn -M "$target" -o SOURCE 2>&1)
findmnt_status=$?
if (( findmnt_status != 0 )) || [[ -z "$source_output" ]]; then
  echo "Samba mount gate: $target is not an exact mount" >&2
  exit 1
fi
source_count=$(printf '%s\n' "$source_output" |
  /usr/bin/awk 'NF { count++ } END { print count + 0 }')
if (( source_count != 1 )); then
  echo "Samba mount gate: $target has ambiguous mount sources" >&2
  exit 1
fi
source_path=$(printf '%s\n' "$source_output" | /usr/bin/awk 'NF { print; exit }')

resolved_source=$("$readlink_command" -f -- "$source_path" 2>/dev/null) || {
  echo "Samba mount gate: cannot resolve mounted source" >&2
  exit 1
}
resolved_label=$("$readlink_command" -f -- "$label_link" 2>/dev/null) || {
  echo "Samba mount gate: cannot resolve exact label $label" >&2
  exit 1
}
if [[ -z "$resolved_source" || "$resolved_source" != "$resolved_label" ]]; then
  echo "Samba mount gate: $target is not backed by exact label $label" >&2
  exit 1
fi
if (( require_block_device )) && [[ ! -b "$resolved_source" ]]; then
  echo "Samba mount gate: resolved source is not a block device" >&2
  exit 1
fi

exit 0
