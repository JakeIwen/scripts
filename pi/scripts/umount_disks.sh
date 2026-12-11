#!/bin/bash

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=disk_policy.sh
if ! . "$script_dir/disk_policy.sh"; then
  echo "ERROR: cannot load $script_dir/disk_policy.sh" >&2
  return 1 2>/dev/null || exit 1
fi
. "$script_dir/backup/backup_locks.sh" || { return 1 2>/dev/null || exit 1; }
. "$script_dir/backup/umount_disks_fence.sh" || { return 1 2>/dev/null || exit 1; }
samba_share_control=${UMOUNT_DISKS_SAMBA_SHARE_CONTROL:-"$script_dir/samba_share_control.sh"}

UD_DEVICE=
UD_PARENT=
UD_MOUNTS=
UD_FAST_DEVICE=
UD_FAST_PARENT=
UD_FAST_DISKSEQ=
UD_FAILURES=()
UD_STATE_DIR=${UMOUNT_DISKS_STATE_DIR:-/run/lock/vanpi-hdd-spindown}
UD_STATE_GROUP=${UMOUNT_DISKS_STATE_GROUP:-pi}
UD_STATE_INSTALL=${UMOUNT_DISKS_STATE_INSTALL:-/usr/bin/install}
UD_STATE_MKDIR=${UMOUNT_DISKS_STATE_MKDIR:-/usr/bin/mkdir}
UD_STATE_MV=${UMOUNT_DISKS_STATE_MV:-/usr/bin/mv}
UD_STATE_RM=${UMOUNT_DISKS_STATE_RM:-/usr/bin/rm}
UD_STATE_STAT=${UMOUNT_DISKS_STATE_STAT:-/usr/bin/stat}
UD_SMART_TIMEOUT=5
UD_SMART_KILL_GRACE=1
UD_SMART_BUDGET=20
UD_QBIT_GRACE_SECONDS=${UMOUNT_DISKS_QBIT_GRACE_SECONDS:-30}
UD_EMERGENCY_QBIT_GRACE_SECONDS=${UMOUNT_DISKS_EMERGENCY_QBIT_GRACE_SECONDS:-8}

ud_usage() {
  echo "usage: ${0##*/} [--dry-run] [--spindown] [label]" >&2
  echo "       ${0##*/} --spindown --emergency" >&2
  echo "       ${0##*/} [--dry-run] --all" >&2
  echo "       ${0##*/} --clear-spindown-state" >&2
}

# Build an identity using only udev symlinks and sysfs.  Unlike blkid, this
# does not issue reads to a sleeping disk.  diskseq changes when a block device
# is disconnected and another device later reuses the same /dev/sdX name.
ud_fast_identity() {
  local label=$1 label_link block sys_path parent

  UD_FAST_DEVICE=
  UD_FAST_PARENT=
  UD_FAST_DISKSEQ=
  label_link="/dev/disk/by-label/$label"
  [[ -d /dev/disk/by-label && -e "$label_link" ]] || return 1

  UD_FAST_DEVICE=$(/usr/bin/readlink -f -- "$label_link") || return 1
  [[ -b "$UD_FAST_DEVICE" ]] || return 1
  block=${UD_FAST_DEVICE##*/}
  [[ -e "/sys/class/block/$block" ]] || return 1

  if [[ -f "/sys/class/block/$block/partition" ]]; then
    sys_path=$(/usr/bin/readlink -f -- "/sys/class/block/$block") || return 1
    parent=${sys_path%/*}
    parent=${parent##*/}
  else
    parent=$block
  fi
  [[ -b "/dev/$parent" && -d "/sys/class/block/$parent" ]] || return 1
  UD_FAST_PARENT="/dev/$parent"

  if IFS= read -r UD_FAST_DISKSEQ 2>/dev/null < "/sys/class/block/$parent/diskseq" &&
      [[ "$UD_FAST_DISKSEQ" =~ ^[0-9]+$ ]]; then
    return 0
  fi
  # A failed read could mean a disconnect rather than missing diskseq support.
  # Status 2 allows hd-idle only if the original topology is still present.
  local current_device
  current_device=$(/usr/bin/readlink -f -- "$label_link") || return 1
  [[ "$current_device" == "$UD_FAST_DEVICE" && -b "$UD_FAST_DEVICE" &&
      -b "$UD_FAST_PARENT" && -d "/sys/class/block/$parent" ]] || return 1
  return 2
}

ud_running_as_root() {
  (( ${EUID:-$(/usr/bin/id -u)} == 0 ))
}

ud_state_metadata_is() {
  local path=$1 expected_mode=$2 metadata group mode extra
  metadata=$("$UD_STATE_STAT" -c '%G %a' -- "$path" 2>&1) || {
    ud_record_failure "cannot inspect spindown state path $path: $metadata"
    return 1
  }
  read -r group mode extra <<< "$metadata"
  if [[ "$group" != "$UD_STATE_GROUP" || "$mode" != "$expected_mode" ||
        -n ${extra:-} ]]; then
    ud_record_failure \
      "unsafe spindown state path $path (group=${group:-unknown}, mode=${mode:-unknown}; expected group=$UD_STATE_GROUP, mode=$expected_mode)"
    return 1
  fi
}

ud_prepare_spindown_state_dir() {
  local mkdir_status
  if [[ -L "$UD_STATE_DIR" || ( -e "$UD_STATE_DIR" && ! -d "$UD_STATE_DIR" ) ]]; then
    ud_record_failure "$UD_STATE_DIR is not a regular directory"
    return 1
  fi

  if ud_running_as_root; then
    "$UD_STATE_INSTALL" -d -o root -g "$UD_STATE_GROUP" -m 2770 \
      -- "$UD_STATE_DIR" || {
      ud_record_failure "cannot create shared spindown state directory $UD_STATE_DIR"
      return 1
    }
  elif [[ ! -d "$UD_STATE_DIR" ]]; then
    # /run/lock is sticky and writable. A simultaneous root caller may win the
    # mkdir race; accept that only after validating the resulting directory.
    (umask 000; "$UD_STATE_MKDIR" -m 2770 -- "$UD_STATE_DIR") 2>/dev/null
    mkdir_status=$?
    if (( mkdir_status != 0 )) && [[ ! -d "$UD_STATE_DIR" ]]; then
      ud_record_failure "cannot create shared spindown state directory $UD_STATE_DIR"
      return 1
    fi
  fi

  [[ -d "$UD_STATE_DIR" && ! -L "$UD_STATE_DIR" ]] || {
    ud_record_failure "$UD_STATE_DIR did not resolve to a regular directory"
    return 1
  }
  ud_state_metadata_is "$UD_STATE_DIR" 2770 || return 1
  [[ -r "$UD_STATE_DIR" && -w "$UD_STATE_DIR" && -x "$UD_STATE_DIR" ]] || {
    ud_record_failure "$UD_STATE_DIR is not accessible to the current caller"
    return 1
  }
}

ud_remove_spindown_state() {
  local label=$1 marker
  marker="$UD_STATE_DIR/$label"
  if [[ -e "$marker" ]]; then
    "$UD_STATE_RM" -f -- "$marker" || return 1
  fi
  return 0
}

ud_clear_spindown_state() {
  local label
  if [[ -e "$UD_STATE_DIR" && ! -d "$UD_STATE_DIR" ]]; then
    ud_record_failure "$UD_STATE_DIR exists but is not a directory"
    return 1
  fi
  for label in "${HDD_LABELS[@]}"; do
    ud_remove_spindown_state "$label" || return 1
  done
  [[ -d "$UD_STATE_DIR" ]] && /usr/bin/rmdir -- "$UD_STATE_DIR" 2>/dev/null || true
}

ud_spindown_state_is_current() {
  local label=$1 marker stored mounts rc
  marker="$UD_STATE_DIR/$label"
  [[ -f "$marker" ]] || return 1
  ud_fast_identity "$label" || {
    ud_remove_spindown_state "$label"
    return 1
  }
  IFS= read -r stored < "$marker" || {
    ud_remove_spindown_state "$label"
    return 1
  }
  if [[ "$stored" != "$UD_FAST_DEVICE $UD_FAST_PARENT $UD_FAST_DISKSEQ" ]]; then
    ud_remove_spindown_state "$label"
    return 1
  fi

  # A manual remount invalidates the state even if the hardware is unchanged.
  mounts=$(ud_findmnt_source_targets "$UD_FAST_DEVICE" 2>&1)
  rc=$?
  if (( rc == 1 )) && [[ -z "$mounts" ]]; then
    return 0
  fi
  ud_remove_spindown_state "$label"
  return 1
}

ud_write_spindown_state() {
  local label=$1 expected_device=$2 expected_parent=$3 expected_diskseq=$4 marker tmp
  ud_fast_identity "$label" || {
    ud_record_failure "cannot build non-probing spindown identity for $label"
    return 1
  }
  if [[ "$UD_FAST_DEVICE" != "$expected_device" || "$UD_FAST_PARENT" != "$expected_parent" ||
        "$UD_FAST_DISKSEQ" != "$expected_diskseq" ]]; then
    ud_record_failure "$label device identity changed while recording spindown state"
    return 1
  fi

  ud_prepare_spindown_state_dir || return 1
  marker="$UD_STATE_DIR/$label"
  tmp="$UD_STATE_DIR/.$label.$$"
  if [[ -e "$tmp" || -L "$tmp" ]]; then
    ud_record_failure "temporary spindown state path already exists for $label"
    return 1
  fi
  if ! (umask 007; printf '%s %s %s\n' \
      "$UD_FAST_DEVICE" "$UD_FAST_PARENT" "$UD_FAST_DISKSEQ" > "$tmp"); then
    ud_record_failure "cannot write spindown state for $label"
    return 1
  fi
  if ! ud_state_metadata_is "$tmp" 660; then
    "$UD_STATE_RM" -f -- "$tmp"
    return 1
  fi
  if ! "$UD_STATE_MV" -f -- "$tmp" "$marker"; then
    "$UD_STATE_RM" -f -- "$tmp"
    ud_record_failure "cannot install spindown state for $label"
    return 1
  fi
}

ud_record_failure() {
  local message=$1
  echo "ERROR: $message" >&2
  UD_FAILURES+=("$message")
}

ud_is_hdd_label() {
  local wanted=$1 label
  for label in "${HDD_LABELS[@]}"; do
    [[ "$label" == "$wanted" ]] && return 0
  done
  return 1
}

# Set UD_PARENT to the one whole-disk ancestor of a block device.
ud_find_parent_disk() {
  local device=$1 ancestry

  ancestry=$(/usr/bin/lsblk -s -nrpo NAME,TYPE "$device" 2>&1) || {
    ud_record_failure "lsblk failed for $device: $ancestry"
    return 1
  }
  if ! disk_policy_parent_from_rows "$ancestry" allow-extra; then
    ud_record_failure "$device has $DISK_POLICY_PARENT_COUNT whole-disk ancestors; expected exactly one"
    return 1
  fi
  UD_PARENT=$DISK_POLICY_PARENT_DISK
}

# Resolve an exact filesystem label and validate its physical parent.
# Returns 0 when present, 1 when safely absent, and 2 on a discovery error.
ud_resolve_label() {
  local label=$1 rc transport root_source root_parent

  UD_DEVICE=
  UD_PARENT=
  UD_MOUNTS=

  if [[ ! -d "$DISK_POLICY_BY_LABEL_DIR" ]]; then
    ud_record_failure "$DISK_POLICY_BY_LABEL_DIR is unavailable; refusing disk discovery"
    return 2
  fi

  disk_policy_resolve_exact_label "$label" label-only
  rc=$?
  if (( rc == 1 )); then
    return 1
  elif (( rc != 0 )); then
    # A dead USB controller can leave a by-label link pointing at a vanished
    # /dev node. --all may handle this one classified result after proving no
    # mount remains; every other caller and discovery failure stays fail-closed.
    if [[ "$DISK_POLICY_RESOLVE_REASON" != vanished-udev-mapping ]]; then
      ud_record_failure "$DISK_POLICY_RESOLVE_ERROR"
    fi
    return 2
  fi
  UD_DEVICE=$DISK_POLICY_RESOLVED_DEVICE

  ud_find_parent_disk "$UD_DEVICE" || return 2
  transport=$(/usr/bin/lsblk -dnro TRAN "$UD_PARENT" 2>&1) || {
    ud_record_failure "cannot determine transport for $UD_PARENT: $transport"
    return 2
  }
  if ! disk_policy_transport_is_usb "$transport"; then
    ud_record_failure "refusing label $label on non-USB parent $UD_PARENT (transport=${transport:-unknown})"
    return 2
  fi

  root_source=$(/usr/bin/findmnt -nro SOURCE / 2>&1) || {
    ud_record_failure "cannot identify the root filesystem source: $root_source"
    return 2
  }
  root_source=$(/usr/bin/readlink -f -- "$root_source") || {
    ud_record_failure "cannot resolve root filesystem source $root_source"
    return 2
  }
  ud_find_parent_disk "$root_source" || return 2
  root_parent=$UD_PARENT
  ud_find_parent_disk "$UD_DEVICE" || return 2
  if [[ "$UD_PARENT" == "$root_parent" ]]; then
    ud_record_failure "refusing label $label because $UD_PARENT contains the root filesystem"
    return 2
  fi

  UD_MOUNTS=$(/usr/bin/findmnt -rn -S "$UD_DEVICE" -o TARGET 2>&1)
  rc=$?
  if (( rc == 1 )) && [[ -z "$UD_MOUNTS" ]]; then
    UD_MOUNTS=
  elif (( rc != 0 )); then
    ud_record_failure "findmnt failed for $UD_DEVICE (status $rc): $UD_MOUNTS"
    return 2
  fi
  return 0
}

# A vanished udev label link is safe to ignore only for the all-filesystem
# reboot/poweroff preflight, and only when neither its expected target nor the
# vanished source appears anywhere in the kernel mount table. Returns 0 for
# that narrow detached state and 1 after recording any mounted/unknown state.
ud_accept_vanished_label_for_all() {
  local label=$1 device=$2 expected_mount
  local source output rc

  expected_mount="/mnt/$label"

  if [[ "$DISK_POLICY_RESOLVE_REASON" != vanished-udev-mapping ||
        -z "$device" || "$device" != /dev/* || -e "$device" || -b "$device" ]]; then
    ud_record_failure "$DISK_POLICY_RESOLVE_ERROR"
    return 1
  fi

  output=$(ud_findmnt_exact_source "$expected_mount" 2>&1)
  rc=$?
  if (( rc == 0 )); then
    source=$(printf '%s\n' "$output" | /usr/bin/awk 'NF { print; exit }')
    ud_record_failure "$DISK_POLICY_RESOLVE_ERROR; $expected_mount remains mounted from ${source:-an unknown source}"
    return 1
  elif (( rc != 1 )) || [[ -n "$output" ]]; then
    ud_record_failure "$DISK_POLICY_RESOLVE_ERROR; cannot verify $expected_mount is unmounted (findmnt status $rc): ${output:-no diagnostic output}"
    return 1
  fi

  output=$(ud_findmnt_source_targets "$device" 2>&1)
  rc=$?
  if (( rc == 0 )); then
    ud_record_failure "$DISK_POLICY_RESOLVE_ERROR; vanished source $device remains mounted at $output"
    return 1
  elif (( rc != 1 )) || [[ -n "$output" ]]; then
    ud_record_failure "$DISK_POLICY_RESOLVE_ERROR; cannot verify vanished source $device is unmounted (findmnt status $rc): ${output:-no diagnostic output}"
    return 1
  fi

  echo "$label: udev mapping points to vanished $device and no mount remains; treating as detached for --all"
  return 0
}

# Return success only when no partition on a parent disk is mounted.
ud_parent_is_unmounted() {
  local parent=$1 nodes rc node mounts

  nodes=$(/usr/bin/lsblk -nrpo NAME "$parent" 2>&1) || {
    ud_record_failure "cannot enumerate block devices below $parent: $nodes"
    return 1
  }
  while IFS= read -r node; do
    [[ -n "$node" ]] || continue
    mounts=$(/usr/bin/findmnt -rn -S "$node" -o TARGET 2>&1)
    rc=$?
    if (( rc == 0 )); then
      ud_record_failure "refusing to spin down $parent: $node is still mounted at $mounts"
      return 1
    elif (( rc != 1 )); then
      ud_record_failure "findmnt failed while checking $node (status $rc): $mounts"
      return 1
    fi
  done <<< "$nodes"
  return 0
}

ud_qbit_is_running() {
  /usr/bin/pgrep -x qbittorrent-nox >/dev/null 2>&1
}

ud_signal_qbit() {
  local signal=$1
  [[ "$signal" == TERM || "$signal" == KILL ]] || return 2
  /usr/bin/sudo /usr/bin/pkill "-$signal" -x qbittorrent-nox
}

ud_qbit_wait_one_second() {
  sleep 1
}

ud_kill_torrent_client() {
  local emergency=${1:-0} rc attempt wait_seconds=$UD_QBIT_GRACE_SECONDS

  if (( emergency )); then
    wait_seconds=$UD_EMERGENCY_QBIT_GRACE_SECONDS
  fi
  [[ "$wait_seconds" =~ ^[1-9][0-9]?$ ]] || {
    echo "ERROR: invalid qBittorrent stop timeout: $wait_seconds" >&2
    return 1
  }

  ud_qbit_is_running
  rc=$?
  (( rc == 1 )) && return 0
  (( rc == 0 )) || return 1

  echo "asking qbittorrent-nox to stop"
  ud_signal_qbit TERM
  rc=$?
  (( rc <= 1 )) || return 1

  # This Pi's qBittorrent can need about 18 seconds to save state and exit.
  # Normal disk shutdown retains that grace period and ignition emergency mode
  # uses a shorter deadline. Either path then kills only the exact executable
  # name because leaving a managed filesystem mounted is the greater risk.
  for ((attempt = 0; attempt < wait_seconds; attempt++)); do
    ud_qbit_is_running
    rc=$?
    (( rc == 1 )) && return 0
    (( rc == 0 )) || return 1
    ud_qbit_wait_one_second
  done

  echo "qbittorrent-nox did not stop within ${wait_seconds}s; killing it"
  ud_signal_qbit KILL
  rc=$?
  (( rc <= 1 )) || return 1
  for attempt in {1..3}; do
    ud_qbit_is_running
    rc=$?
    (( rc == 1 )) && return 0
    (( rc == 0 )) || return 1
    ud_qbit_wait_one_second
  done
  return 1
}

ud_mount_holder_summary() {
  local mountpoint=$1 output rc summary

  output=$(
    /usr/bin/timeout 3 \
      /usr/bin/sudo /usr/bin/fuser -vmM "$mountpoint" 2>&1
  )
  rc=$?
  if (( rc == 124 )); then
    printf '%s\n' "userspace-holder scan timed out"
    return 0
  elif (( rc != 0 && rc != 1 )); then
    printf '%s\n' "userspace-holder scan failed (fuser status $rc)"
    return 0
  fi

  # fuser always reports the kernel's own mount entry. Keep only userspace
  # rows, which contain the useful user, PID, access mode, and process name.
  summary=$(
    /usr/bin/awk '
      NR == 1 || /kernel[[:space:]]+mount/ { next }
      NF {
        sub(/^[[:space:]]+/, "")
        printf "%s%s", separator, $0
        separator = "; "
      }
      END { if (separator != "") print "" }
    ' <<< "$output"
  )
  printf '%s\n' "${summary:-no userspace mount holder identified}"
}

ud_sync_mount() {
  local mountpoint=$1 output rc

  output=$(
    /usr/bin/sudo /usr/bin/timeout --kill-after=2 8 \
      /usr/bin/sync -f -- "$mountpoint" 2>&1
  )
  rc=$?
  if (( rc != 0 )); then
    echo "WARNING: bounded sync failed for $mountpoint (status $rc): ${output:-no diagnostic output}" >&2
    return 1
  fi
}

ud_normal_unmount() {
  /usr/bin/sudo /usr/bin/timeout --kill-after=2 10 \
    /usr/bin/umount -- "$1"
}

ud_findmnt_source_targets() {
  /usr/bin/findmnt -rn -S "$1" -o TARGET
}

ud_findmnt_exact_source() {
  /usr/bin/findmnt -rn -M "$1" -o SOURCE
}

# umount can remain blocked in userspace long enough for timeout(1) to return
# 124 even though the kernel has already completed the unmount. Reconcile a
# nonzero command status against the exact source device before escalating or
# reporting failure. Only findmnt's unambiguous "not found" result is success;
# mounted devices and discovery errors continue to fail closed.
ud_reconcile_unmount_result() {
  local label=$1 device=$2 command_rc=$3 targets findmnt_rc
  (( command_rc != 0 )) || return 0

  targets=$(ud_findmnt_source_targets "$device" 2>&1)
  findmnt_rc=$?
  if (( findmnt_rc == 1 )) && [[ -z "$targets" ]]; then
    echo "umount returned status $command_rc for $label, but findmnt verifies $device is unmounted; continuing"
    return 0
  fi
  if (( findmnt_rc != 0 && findmnt_rc != 1 )); then
    echo "WARNING: cannot reconcile unmount result for $label (findmnt status $findmnt_rc): ${targets:-no diagnostic output}" >&2
  elif (( findmnt_rc == 1 )); then
    echo "WARNING: ambiguous findmnt result while reconciling $label: $targets" >&2
  fi
  return 1
}

ud_signal_mount_holders() {
  local mountpoint=$1 signal=$2
  [[ "$signal" == TERM || "$signal" == KILL ]] || return 2
  /usr/bin/sudo /usr/bin/timeout --kill-after=1 3 \
    /usr/bin/fuser -k "-$signal" -mM "$mountpoint"
}

ud_holder_wait() {
  sleep "$1"
}

ud_evict_mount_holders() {
  local mountpoint=$1 before after output rc

  before=$(ud_mount_holder_summary "$mountpoint")
  echo "holder eviction scan for $mountpoint: $before"
  output=$(ud_signal_mount_holders "$mountpoint" TERM 2>&1)
  rc=$?
  if (( rc != 0 && rc != 1 )); then
    echo "WARNING: TERM holder eviction failed for $mountpoint (status $rc): ${output:-no diagnostic output}" >&2
  fi

  ud_holder_wait 2
  after=$(ud_mount_holder_summary "$mountpoint")
  if [[ "$after" == "no userspace mount holder identified" ]]; then
    return 0
  fi

  echo "holders remain for $mountpoint after TERM: $after"
  output=$(ud_signal_mount_holders "$mountpoint" KILL 2>&1)
  rc=$?
  if (( rc != 0 && rc != 1 )); then
    echo "WARNING: KILL holder eviction failed for $mountpoint (status $rc): ${output:-no diagnostic output}" >&2
  fi
  ud_holder_wait 1
}

ud_emergency_stop_samba() {
  local output rc attempt

  echo "share-scoped Samba closure failed; stopping smbd globally"
  output=$(
    /usr/bin/sudo /usr/bin/timeout --kill-after=2 8 \
      /usr/bin/systemctl stop smbd.service 2>&1
  )
  rc=$?
  if (( rc != 0 )); then
    echo "WARNING: graceful smbd stop failed (status $rc): ${output:-no diagnostic output}" >&2
  fi

  for attempt in {1..3}; do
    /usr/bin/pgrep -x smbd >/dev/null 2>&1
    rc=$?
    (( rc == 1 )) && return 0
    (( rc == 0 )) || return 1
    sleep 1
  done

  echo "smbd processes remain; killing the smbd service cgroup"
  /usr/bin/sudo /usr/bin/systemctl kill --kill-who=all --signal=KILL smbd.service \
    >/dev/null 2>&1 || true
  /usr/bin/sudo /usr/bin/pkill -KILL -x smbd >/dev/null 2>&1 || true
  sleep 1
  /usr/bin/pgrep -x smbd >/dev/null 2>&1
  rc=$?
  (( rc == 1 ))
}

ud_notify_failures() {
  local should_notify=$1 summary
  (( should_notify )) || return 0
  (( ${#UD_FAILURES[@]} )) || return 0
  summary=$(IFS='; '; echo "${UD_FAILURES[*]}")
  /home/pi/scripts/hdd_alert.sh failure "$summary" || true
}

ud_notify_recovery() {
  local should_notify=$1
  (( should_notify )) || return 0
  /home/pi/scripts/hdd_alert.sh recovery || true
}

# Private phases of umount_disks_main. Bash dynamic scope intentionally shares
# its option flags, label/device maps and failure accumulators across phases.
# Each phase checks its immediate FUNCNAME caller before reading that state;
# a mutable sentinel could be inherited by an unrelated nested caller.
# Do not invoke these independently or shadow that operation state with locals.
ud_preflight() {
  if [[ ${FUNCNAME[1]:-} != umount_disks_main ]]; then
    echo "ERROR: ud_preflight may only be called by umount_disks_main" >&2
    return 1
  fi
  # An older deployed disk_policy.sh would make the torrent-stop check fail open.
  if ! declare -F disk_policy_needs_qbittorrent_stopped >/dev/null; then
    echo "ERROR: disk_policy.sh lacks disk_policy_needs_qbittorrent_stopped; refusing disk changes" >&2
    return 1
  fi

  # Prove that both root-run backup cleanup and the pi-run ignition service can
  # share completion state before changing any disk. This prevents a successful
  # physical spindown from being reported as failed only after the fact.
  if (( spindown && ! dry_run )); then
    if ! ud_prepare_spindown_state_dir; then
      ud_notify_failures 1
      return 1
    fi
  fi

  # Complete all discovery and mountpoint validation before changing anything.
  for label in "${labels[@]}"; do
    if (( spindown )) && ud_spindown_state_is_current "$label"; then
      echo "$label: already stopped on $UD_FAST_PARENT; skipping disk probe"
      continue
    fi

    ud_resolve_label "$label"
    rc=$?
    if (( rc == 1 )); then
      echo "$label: not attached"
      continue
    elif (( rc != 0 )); then
      if (( all_labels )) &&
          [[ "$DISK_POLICY_RESOLVE_REASON" == vanished-udev-mapping ]]; then
        if ud_accept_vanished_label_for_all \
            "$label" "$DISK_POLICY_VANISHED_DEVICE"; then
          continue
        fi
      elif [[ "$DISK_POLICY_RESOLVE_REASON" == vanished-udev-mapping ]]; then
        ud_record_failure "$DISK_POLICY_RESOLVE_ERROR"
      fi
      had_preflight_failure=1
      continue
    fi

    devices[$label]=$UD_DEVICE
    parents[$label]=$UD_PARENT
    mounts[$label]=$UD_MOUNTS
    attached_labels+=("$label")
    expected_mount="/mnt/$label"

    if [[ -n "$UD_MOUNTS" ]]; then
      while IFS= read -r target; do
        [[ -n "$target" ]] || continue
        if [[ "$target" != "$expected_mount" ]]; then
          ud_record_failure "$label is mounted at unexpected target $target (expected $expected_mount)"
          had_preflight_failure=1
        fi
      done <<< "$UD_MOUNTS"
      mounted_labels+=("$label")
      disk_policy_needs_qbittorrent_stopped "$label" && needs_torrent_stop=1
    fi
  done

  if (( had_preflight_failure )); then
    echo "refusing all disk changes because preflight validation failed" >&2
    ud_notify_failures "$(( spindown && ! dry_run ))"
    return 1
  fi

  if (( spindown && ${#attached_labels[@]} )) && [[ ! -x /usr/sbin/hd-idle ]]; then
    ud_record_failure "/usr/sbin/hd-idle is unavailable; refusing ignition disk shutdown"
    ud_notify_failures "$(( spindown && ! dry_run ))"
    return 1
  fi

  return 0
}

ud_unmount_all() {
  if [[ ${FUNCNAME[1]:-} != umount_disks_main ]]; then
    echo "ERROR: ud_unmount_all may only be called by umount_disks_main" >&2
    return 1
  fi

  if (( ${#mounted_labels[@]} )); then
    for label in "${mounted_labels[@]}"; do
      if share=$(disk_policy_samba_share_name "$label"); then
        samba_shares+=("$share")
      fi
    done
    samba_names=${samba_shares[0]:-none}
    for share in "${samba_shares[@]:1}"; do
      samba_names+=", $share"
    done

    # Block Finder and other clients from reconnecting between close-share and
    # the actual unmount. The marker remains until mount_disks explicitly
    # accepts the mounted filesystem again.
    drain_output=$("$samba_share_control" drain "${mounted_labels[@]}" 2>&1)
    rc=$?
    [[ -z "$drain_output" ]] || printf '%s\n' "$drain_output"
    if (( rc != 0 )); then
      ud_record_failure "cannot drain Samba shares $samba_names; refusing to unmount disks"
      ud_notify_failures "$(( spindown && ! dry_run ))"
      return 1
    fi
  fi

  ud_fence_backup_jobs || return 1

  if (( ${#mounted_labels[@]} )); then
    if (( needs_torrent_stop )) && ! ud_kill_torrent_client "$emergency"; then
      echo "WARNING: qbittorrent-nox stop could not be verified; continuing with guarded unmount and exact holder eviction" >&2
    fi

    # Release handles only for the drained shares. In ignition emergency mode,
    # a failed scoped close escalates to stopping Samba globally.
    samba_output=$("$samba_share_control" close "${mounted_labels[@]}" 2>&1)
    rc=$?
    [[ -z "$samba_output" ]] || printf '%s\n' "$samba_output"
    if (( rc != 0 )); then
      if (( emergency )) && ud_emergency_stop_samba; then
        echo "all smbd processes stopped; continuing emergency disk shutdown"
      else
        samba_detail=
        while IFS= read -r line; do
          if [[ "$line" == "ERROR: "* ]]; then
            line=${line#ERROR: }
            samba_detail+="${samba_detail:+; }$line"
          fi
        done <<< "$samba_output"
        if [[ -n "$samba_detail" ]]; then
          ud_record_failure "$samba_detail; disks remain mounted"
        else
          ud_record_failure "Samba shares $samba_names did not close; disks remain mounted"
        fi
        ud_notify_failures "$(( spindown && ! dry_run ))"
        return 1
      fi
    fi
  fi

  for label in "${mounted_labels[@]}"; do
    expected_mount="/mnt/$label"
    first_holders=
    final_holders=
    ud_sync_mount "$expected_mount" || true
    echo "unmounting $label from $expected_mount"
    unmount_output=$(ud_normal_unmount "$expected_mount" 2>&1)
    rc=$?
    if (( rc != 0 )) &&
        ud_reconcile_unmount_result "$label" "${devices[$label]}" "$rc"; then
      rc=0
    fi
    # Once preflight, backup termination, and share draining have succeeded,
    # preserving a userspace process is not a reason to leave a managed disk
    # mounted. Evict only holders of this exact mount, then retry a normal
    # unmount so the kernel remains the authority on whether it is safe.
    if (( rc != 0 )); then
      first_holders=$(ud_mount_holder_summary "$expected_mount")
      echo "normal unmount failed for $label (status $rc): ${unmount_output:-no diagnostic output}"
      ud_evict_mount_holders "$expected_mount" || true
      ud_sync_mount "$expected_mount" || true
      echo "retrying normal unmount for $label after holder eviction"
      unmount_output=$(ud_normal_unmount "$expected_mount" 2>&1)
      rc=$?
      if (( rc != 0 )) &&
          ud_reconcile_unmount_result "$label" "${devices[$label]}" "$rc"; then
        rc=0
      fi
    fi
    if (( rc != 0 )); then
      final_holders=$(ud_mount_holder_summary "$expected_mount")
      holder_summary=${first_holders:-$final_holders}
      [[ "$final_holders" == "$holder_summary" ]] ||
        holder_summary+="; remaining after escalation: $final_holders"
      ud_record_failure \
        "normal unmount failed for $label at $expected_mount (status $rc): ${unmount_output:-no diagnostic output}; holders: $holder_summary"
      unmount_failed[$label]=1
      had_runtime_failure=1
      continue
    fi

    post_mounts=$(ud_findmnt_source_targets "${devices[$label]}" 2>&1)
    rc=$?
    if (( rc == 0 )); then
      ud_record_failure "$label still has a mount after umount returned success"
      unmount_failed[$label]=1
      had_runtime_failure=1
    elif (( rc != 1 )); then
      ud_record_failure "cannot verify $label after unmount (findmnt status $rc): $post_mounts"
      unmount_failed[$label]=1
      had_runtime_failure=1
    fi
  done

  return 0
}

ud_spindown_target_check() {
  local label=$1 rc
  ud_resolve_label "$label"
  rc=$?
  if (( rc != 0 )); then
    [[ $rc == 1 ]] && ud_record_failure "$label disappeared before spindown"
    if [[ "$DISK_POLICY_RESOLVE_REASON" == vanished-udev-mapping ]]; then
      ud_record_failure "$DISK_POLICY_RESOLVE_ERROR"
    fi
    return 1
  fi
  if [[ "$UD_DEVICE" != "${devices[$label]}" || "$UD_PARENT" != "${parents[$label]}" ]]; then
    ud_record_failure "$label device mapping changed before spindown; refusing it"
    return 1
  fi
  if [[ -n "$UD_MOUNTS" ]]; then
    ud_record_failure "$label was remounted at $UD_MOUNTS before spindown"
    return 1
  fi
  ud_parent_is_unmounted "$UD_PARENT"
}

# Use only kernel topology and the mount table, not filesystem probes.
ud_ata_parent_is_unmounted() {
  local parent=$1 nodes mounts node number source target
  local -A node_paths=() node_numbers=()
  if ! nodes=$(/usr/bin/lsblk -nrpo NAME,MAJ:MIN -- "$parent" 2>&1); then
    ud_record_failure "cannot enumerate block devices below $parent before ATA standby: $nodes"
    return 1
  fi
  while read -r node number; do
    if [[ "$node" != /dev/* || ! "$number" =~ ^[0-9]+:[0-9]+$ ]]; then
      ud_record_failure "invalid block topology below $parent before ATA standby: $nodes"
      return 1
    fi
    node_paths[$node]=1
    node_numbers[$number]=1
  done <<< "$nodes"
  if [[ -z "${node_paths[$parent]:-}" ]]; then
    ud_record_failure "cannot identify $parent in block topology before ATA standby: $nodes"
    return 1
  fi
  if ! mounts=$(/usr/bin/awk '
    {
      for (i = 7; i <= NF - 3 && $i != "-"; i++);
      if (i > NF - 3) exit 1
      print $3, $(i + 2), $5
    }
    END { if (!NR) exit 1 }
  ' /proc/self/mountinfo 2>&1); then
    ud_record_failure "cannot read mount table before ATA standby for $parent: $mounts"
    return 1
  fi
  while read -r number source target; do
    if [[ -z "${node_numbers[$number]:-}" ]]; then
      # For example, a Btrfs subvolume can have an anonymous device number.
      [[ "$source" == /dev/* ]] || continue
      printf -v source '%b' "${source//\\/\\0}"
      if [[ -z "${node_paths[$source]:-}" ]]; then
        source=$(/usr/bin/readlink -f -- "$source") || {
          ud_record_failure "cannot resolve mount source at $target before ATA standby for $parent"
          return 1
        }
        [[ -n "$source" && -n "${node_paths[$source]:-}" ]] || continue
      fi
    fi
    ud_record_failure "refusing ATA standby for $parent: still mounted at $target"
    return 1
  done <<< "$mounts"
  return 0
}

ud_verify_spindown() {
  local label=$1 parent_name=$2 expected_identity=$3 phase attempt status start=$SECONDS recheck_start
  local call_budget=$((UD_SMART_TIMEOUT + UD_SMART_KILL_GRACE))
  if [[ ! -x /usr/sbin/smartctl ]]; then
    echo "power mode could not be verified for $label on /dev/$parent_name"
    return 0
  fi
  for phase in hd-idle ata; do
    for attempt in 1 2 3 4 5; do
      if (( UD_SMART_BUDGET - (SECONDS - start) < call_budget )); then
        echo "power mode could not be verified for $label on /dev/$parent_name"
        return 0
      fi
      /usr/bin/sudo -n /usr/bin/timeout --kill-after="$UD_SMART_KILL_GRACE" "$UD_SMART_TIMEOUT" /usr/sbin/smartctl -d sat -n standby,99,98 "/dev/$parent_name" >/dev/null 2>&1
      status=$?
      case "$status" in
        99)
          if [[ "$phase" == ata ]]; then
            echo "standby verified for $label on /dev/$parent_name after ATA fallback"
          fi
          return 0 ;;
        0)
          if (( attempt < 5 )); then
            if (( UD_SMART_BUDGET - (SECONDS - start) < call_budget + 1 )); then
              echo "power mode could not be verified for $label on /dev/$parent_name"
              return 0
            fi
            /bin/sleep 1
          fi ;;
        *)
          echo "power mode could not be verified for $label on /dev/$parent_name"
          return 0 ;;
      esac
    done
    if [[ "$phase" == hd-idle ]]; then
      if [[ -z "$expected_identity" ]]; then
        echo "power mode could not be verified for $label on /dev/$parent_name: no pre-hd-idle identity for ATA fallback"
        return 0
      fi
      recheck_start=$SECONDS
      ud_ata_parent_is_unmounted "/dev/$parent_name" || return 1
      if ! ud_fast_identity "$label" || [[ "$UD_FAST_DEVICE $UD_FAST_PARENT $UD_FAST_DISKSEQ" != "$expected_identity" ]]; then
        ud_record_failure "$label device identity changed before ATA standby; refusing it"
        return 1
      fi
      (( start += SECONDS - recheck_start ))
      if (( UD_SMART_BUDGET - (SECONDS - start) < call_budget )); then
        echo "power mode could not be verified for $label on /dev/$parent_name"
        return 0
      fi
      /usr/bin/sudo -n /usr/bin/timeout --kill-after="$UD_SMART_KILL_GRACE" "$UD_SMART_TIMEOUT" /usr/sbin/smartctl -d sat -n standby,99,98 -s standby,now "/dev/$parent_name" >/dev/null 2>&1
      status=$?
      # Only the guard's standby result is a power-mode observation. Even
      # a rejected command needs another sample before judging the disk.
      if (( status == 99 )); then return 0; fi
    fi
  done
  ud_record_failure "$label on /dev/$parent_name still spinning after hd-idle and ATA standby"
  return 1
}

ud_spindown() {
  if [[ ${FUNCNAME[1]:-} != umount_disks_main ]]; then
    echo "ERROR: ud_spindown may only be called by umount_disks_main" >&2
    return 1
  fi

  if (( spindown )); then
    for label in "${attached_labels[@]}"; do
      [[ -z "${unmount_failed[$label]:-}" ]] || continue
      if ! ud_spindown_target_check "$label"; then
        had_runtime_failure=1
        continue
      fi
      [[ -z "${attempted_parents[$UD_PARENT]:-}" ]] || continue
      attempted_parents[$UD_PARENT]=1
      local expected_identity= expected_diskseq=
      rc=0
      ud_fast_identity "$label" || rc=$?
      if (( rc != 0 && rc != 2 )) || [[ "$UD_FAST_DEVICE" != "$UD_DEVICE" || "$UD_FAST_PARENT" != "$UD_PARENT" ]]; then
        ud_record_failure "cannot verify non-probing spindown mapping for $label"
        had_runtime_failure=1
        continue
      fi
      if (( rc == 0 )); then
        expected_diskseq=$UD_FAST_DISKSEQ
        expected_identity="$UD_DEVICE $UD_PARENT $expected_diskseq"
      fi

      # Debian Bookworm's hd-idle 1.05 prepends /dev/ to -t internally and can
      # return zero even when it printed an open error, so pass only the kernel
      # disk name and require both a zero status and no diagnostic output.
      # It can also return zero without stopping the disk (a WD60NDZW over
      # USB), so the power mode is checked afterwards when the bridge reports it.
      parent_name=${UD_PARENT##*/}
      echo "spinning down $label on $UD_PARENT"
      hd_idle_output=$(/usr/bin/sudo /usr/sbin/hd-idle -t "$parent_name" 2>&1)
      rc=$?
      if (( rc == 0 )) && [[ -z "$hd_idle_output" ]]; then
        if ! ud_verify_spindown "$label" "$parent_name" "$expected_identity"; then
          had_runtime_failure=1
          continue
        fi
        if ! ud_write_spindown_state "$label" "$UD_DEVICE" "$UD_PARENT" "$expected_diskseq"; then
          had_runtime_failure=1
        fi
      else
        ud_record_failure "hd-idle failed for $label on $UD_PARENT (status $rc): ${hd_idle_output:-no diagnostic output}"
        had_runtime_failure=1
      fi
    done
  fi

  return 0
}

# Ad-hoc labels have no Samba export or registered backup lock. Keep this
# separate from managed shutdown: never evict a process using a user's stick.
ud_unmount_adhoc() {
  local label=$1 device=$2 target="/mnt/$1" source output rc
  source=$(ud_findmnt_exact_source "$target" 2>&1)
  rc=$?
  if (( rc == 1 )) && [[ -z "$source" ]]; then return 0; fi
  if (( rc != 0 )) || [[ -z "$device" || "$source" != "$device" ]]; then
    ud_record_failure "cannot verify $label at $target from its LABEL-resolved device $device: $source"
    return 1
  fi
  (( dry_run )) && { echo "dry run: would unmount $label at $target"; return 0; }
  ud_sync_mount "$target" || return 1
  # Sync can wait on the device; do not unmount a replacement at this path.
  source=$(ud_findmnt_exact_source "$target" 2>&1)
  rc=$?
  if (( rc != 0 )) || [[ "$source" != "$device" ]]; then
    ud_record_failure "$label mount changed during sync at $target; refusing unmount: $source"
    return 1
  fi
  output=$(ud_normal_unmount "$target" 2>&1)
  rc=$?
  if (( rc != 0 )); then
    ud_record_failure "ordinary unmount refused for $label at $target (possibly busy): $output"
    return 1
  fi
  output=$(ud_findmnt_source_targets "$device" 2>&1)
  rc=$?
  if (( rc != 1 )) || [[ -n "$output" ]]; then
    ud_record_failure "cannot verify $label is unmounted: $output"
    return 1
  fi
  output=$(ud_findmnt_exact_source "$target" 2>&1)
  rc=$?
  if (( rc != 1 )) || [[ -n "$output" ]]; then
    ud_record_failure "cannot verify $target is unmounted: $output"
    return 1
  fi
  # rmdir is the final emptiness check; never recurse or follow a symlink.
  [[ ! -L "$target" && -d "$target" ]] || return 0
  /usr/bin/sudo /usr/bin/rmdir -- "$target"
}

ud_report_remaining_mounts() {
  local rows=$1 device target extra label actual
  while read -r device target extra; do
    [[ "$device" == /dev/sd* ]] || continue
    label=${target#/mnt/}
    if [[ -z "$extra" && "$target" == /mnt/* ]] &&
        disk_policy_validate_label "$label" 2>/dev/null &&
        actual=$(/usr/bin/timeout --kill-after=2 3 /usr/bin/sudo -n \
          /sbin/blkid -s LABEL -o value -- "$device" 2>/dev/null) &&
        [[ "$actual" == "$label" ]]; then
      printf -v actual 's umount_disks %q' "$label"
      ud_record_failure "$label ($device) is still mounted at $target; unmount it first: $actual"
    else
      ud_record_failure "$device is still mounted at $target; unmount it first"
    fi
  done <<< "$rows"
}

umount_disks_main() {
  local dry_run=0 spindown=0 emergency=0 clear_state=0 all_labels=0 explicit_label=
  local label arg rc expected_mount target
  local post_mounts all_mounts remaining_scsi_mounts
  local parent_name hd_idle_output
  local share samba_names samba_output samba_detail line holder_summary
  local drain_output unmount_output first_holders final_holders
  local needs_torrent_stop=0 had_preflight_failure=0 had_runtime_failure=0
  local -a labels=() attached_labels=() mounted_labels=() samba_shares=()
  local -a abort_args=()
  local -A devices=() parents=() mounts=() unmount_failed=() attempted_parents=()

  while (( $# )); do
    arg=$1
    shift
    case "$arg" in
      --dry-run) dry_run=1 ;;
      --spindown) spindown=1 ;;
      --emergency) emergency=1 ;;
      --all) all_labels=1 ;;
      --clear-spindown-state) clear_state=1 ;;
      --help|-h) ud_usage; return 0 ;;
      --*) ud_usage; return 2 ;;
      *)
        if [[ -n "$explicit_label" ]]; then
          ud_usage
          return 2
        fi
        explicit_label=$arg
        ;;
    esac
  done

  if (( clear_state )); then
    if (( dry_run || spindown || emergency || all_labels )) || [[ -n "$explicit_label" ]]; then
      ud_usage
      return 2
    fi
    if [[ -e "$UD_STATE_DIR" || -L "$UD_STATE_DIR" ]]; then
      ud_prepare_spindown_state_dir || return 1
    fi
    ud_clear_spindown_state
    return $?
  fi

  if (( all_labels )) && { (( spindown )) || [[ -n "$explicit_label" ]]; }; then
    ud_usage
    return 2
  fi
  if (( emergency )) &&
      { (( ! spindown || dry_run || all_labels )) || [[ -n "$explicit_label" ]]; }; then
    ud_usage
    return 2
  fi

  if (( all_labels )); then
    # One preflight covers every filesystem this repository is permitted to
    # mount. This is used by safe reboot/poweroff so no earlier per-label
    # unmount can be undone before a later label is validated.
    labels=("${MOUNT_LABELS[@]}" "${MANUAL_MOUNT_LABELS[@]}")
  elif [[ -n "$explicit_label" ]]; then
    disk_policy_validate_label "$explicit_label" || return 1
    labels=("$explicit_label")
    if (( spindown )) && ! ud_is_hdd_label "$explicit_label"; then
      disk_policy_is_control_label "$explicit_label" || disk_policy_refuse_unlisted "$explicit_label"
      ud_record_failure "refusing to spin down label $explicit_label because it is not in HDD_LABELS"
      ud_notify_failures "$(( spindown && ! dry_run ))"
      return 1
    fi
  else
    labels=("${HDD_LABELS[@]}")
  fi

  ud_preflight || return 1

  if [[ -n "$explicit_label" ]] && ! disk_policy_is_control_label "$explicit_label"; then
    ud_unmount_adhoc "$explicit_label" "${devices[$explicit_label]:-}"
    return $?
  fi

  for label in "${attached_labels[@]}"; do
    if [[ -n "${mounts[$label]}" ]]; then
      echo "$label: ${devices[$label]} -> ${mounts[$label]}; parent=${parents[$label]}; action=unmount$([[ $spindown == 1 ]] && echo '+spindown')"
    else
      echo "$label: ${devices[$label]} is unmounted; parent=${parents[$label]}; action=$([[ $spindown == 1 ]] && echo spindown || echo none)"
    fi
  done
  if (( dry_run )); then
    echo "dry run: no services, mounts, or disks were changed"
    return 0
  fi

  ud_unmount_all || return 1
  ud_spindown

  if (( all_labels && ! dry_run )); then
    # A mounted, unrecognised USB/SCSI filesystem must not silently survive a
    # request advertised as disk-safe. Do not dynamically unmount unknown
    # devices: fail closed so their identity and consumers can be reviewed.
    all_mounts=$(/usr/bin/findmnt -rn -o SOURCE,TARGET 2>&1)
    rc=$?
    if (( rc != 0 )); then
      ud_record_failure "cannot verify mounted filesystems after --all (findmnt status $rc): $all_mounts"
      had_runtime_failure=1
    else
      remaining_scsi_mounts=$(
        /usr/bin/grep '^/dev/sd' <<< "$all_mounts" || true
      )
      if [[ -n "$remaining_scsi_mounts" ]]; then
        ud_record_failure "USB/SCSI filesystems remain mounted after --all: $remaining_scsi_mounts"
        ud_report_remaining_mounts "$remaining_scsi_mounts"
        had_runtime_failure=1
      fi
    fi
  fi

  echo "mounted USB/SCSI filesystems after disk operation:"
  /usr/bin/findmnt -rn -t ext4,exfat,hfsplus -o SOURCE,TARGET | /usr/bin/grep '^/dev/sd' || true

  if (( had_runtime_failure )); then
    ud_notify_failures "$(( spindown && ! dry_run ))"
  else
    ud_notify_recovery "$(( spindown && ! dry_run ))"
  fi
  (( had_runtime_failure == 0 ))
}

if [[ "${UMOUNT_DISKS_LIBRARY_ONLY:-0}" != 1 ]]; then
  umount_disks_main "$@"
  umount_disks_rc=$?
  if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    exit "$umount_disks_rc"
  else
    return "$umount_disks_rc"
  fi
fi
