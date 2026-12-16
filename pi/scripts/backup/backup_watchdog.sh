#!/bin/bash
# independent daily sanity check — alerts via ntfy when backups go stale,
# clones age out, or the backup disk is missing/full. Runs separately from
# pi_backup.sh so a dead backup job cannot fail silently (the old scheme
# failed for 2+ weeks with only failing SMS alerts to show for it).
set -u
. "${BACKUP_WATCHDOG_CONF:-/home/pi/scripts/backup/backup_conf.sh}" || exit 1
backup_script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
. "${BACKUP_WATCHDOG_DISK_POLICY:-$backup_script_dir/../disk_policy.sh}" || exit 1
. "$backup_script_dir/rootfs_budget.sh" || exit 1
notify() { "${BACKUP_WATCHDOG_NOTIFY:-/home/pi/scripts/ntfy_send.sh}" "$@"; }

problems=()
status=""
now=$(date +%s)

# detect running on a swapped-in hot spare (the ext4 label travels with the card,
# so after a disaster swap the / partition still says hotspare-*). Nag until the
# card is relabeled and a fresh spare is initialized — see
# pi/docs/backup/RESTORE.md scenario 1.
root_src=$(findmnt -no SOURCE /)
root_label=$(blkid -o value -s LABEL "$root_src" 2>/dev/null)
if [[ "$root_label" == hotspare-* ]]; then
  clone_info=$(cat /boot/firmware/CLONE_INFO.txt 2>/dev/null || echo "clone date unknown")
  problems+=("SYSTEM IS RUNNING ON SPARE '$root_label' ($clone_info) — check borg for newer files, then: sudo e2label $root_src rootfs, then init a fresh spare")
fi

# borg recency
if [ -f "$STAMP_DIR/borg_ok" ]; then
  age_h=$(( (now - $(stat -c %Y "$STAMP_DIR/borg_ok")) / 3600 ))
  status+="borg: ${age_h}h ago. "
  [ "$age_h" -le "$BORG_STALE_HOURS" ] || problems+=("last good borg backup was ${age_h}h ago (limit ${BORG_STALE_HOURS}h)")
else
  problems+=("no successful borg backup recorded yet")
fi

# Dedicated EXFAT hard-link snapshot freshness. The target normally remains
# unmounted and spun down, so inspect only the local stamp and the non-probing
# udev label link here; free space is checked while the snapshot job has it
# mounted.
if [ -f "$EXFAT_SNAPSHOT_STAMP" ]; then
  age_h=$(( (now - $(stat -c %Y "$EXFAT_SNAPSHOT_STAMP")) / 3600 ))
  status+="exfat-snapshot: ${age_h}h ago. "
  [ "$age_h" -le "$EXFAT_SNAPSHOT_STALE_HOURS" ] ||
    problems+=("last good EXFAT snapshot was ${age_h}h ago (limit ${EXFAT_SNAPSHOT_STALE_HOURS}h)")
else
  problems+=("no successful EXFAT snapshot recorded yet")
fi
if [[ ! -b "/dev/disk/by-label/$EXFAT_SNAPSHOT_DISK_LABEL" ]]; then
  problems+=("EXFAT backup disk '$EXFAT_SNAPSHOT_DISK_LABEL' is not attached")
fi

# OpenWrt snapshot recency is independent of Borg recency. A router pull can
# fail while the Pi backup correctly continues with the last valid snapshot.
if [ -s "$OPENWRT_SNAPSHOT_FILE" ] && [ -f "$OPENWRT_BACKUP_STAMP" ]; then
  age_h=$(( (now - $(stat -c %Y "$OPENWRT_BACKUP_STAMP")) / 3600 ))
  status+="openwrt: ${age_h}h ago. "
  [ "$age_h" -le "$OPENWRT_BACKUP_STALE_HOURS" ] \
    || problems+=("last good OpenWrt snapshot was ${age_h}h ago (limit ${OPENWRT_BACKUP_STALE_HOURS}h)")
else
  problems+=("no verified OpenWrt snapshot recorded yet")
fi

# UBNT snapshot recency is independent of Borg recency for the same reason:
# a powered-off or unreachable antenna must not erase the last valid snapshot.
if [[ -s "$UBNT_SNAPSHOT_FILE" && -f "$UBNT_BACKUP_STAMP" && -r "$UBNT_BACKUP_STAMP" ]] &&
   ubnt_last_good=$(stat -c %Y "$UBNT_BACKUP_STAMP") && [[ "$ubnt_last_good" =~ ^[0-9]+$ ]]; then
  age_h=$(( (now - ubnt_last_good) / 3600 ))
  status+="ubnt: ${age_h}h ago"
  if (( age_h > UBNT_BACKUP_STALE_HOURS )); then
    unreachable_stamp=${UBNT_BACKUP_UNREACHABLE_STAMP:-$STAMP_DIR/ubnt_unreachable_since}
    failed_stamp=${UBNT_BACKUP_FAILED_STAMP:-$STAMP_DIR/ubnt_export_failed}
    # The export is nightly; 36 hours allows a late run but expires the
    # exception if a night's export is missed.
    if [[ -f "$unreachable_stamp" && ! -L "$unreachable_stamp" && -r "$unreachable_stamp" ]] &&
       unreachable_since=$(<"$unreachable_stamp") && [[ "$unreachable_since" =~ ^[1-9][0-9]{0,11}$ ]] &&
       unreachable_seen=$(stat -c %Y "$unreachable_stamp") && [[ "$unreachable_seen" =~ ^[1-9][0-9]{0,11}$ ]] &&
       (( ubnt_last_good <= unreachable_since && unreachable_since <= unreachable_seen &&
          unreachable_seen <= now && now - unreachable_seen <= 36 * 3600 )) &&
       [[ ! -e "$failed_stamp" && ! -L "$failed_stamp" ]] &&
       unreachable_date=$(date -d "@$unreachable_since" '+%F %T'); then
      status+=" (unreachable since $unreachable_date)"
    else
      problems+=("last good UBNT snapshot was ${age_h}h ago (limit ${UBNT_BACKUP_STALE_HOURS}h)")
    fi
  fi
  status+=". "
else
  problems+=("no verified UBNT snapshot recorded yet")
fi

# per-card clone recency
for entry in "${CLONE_TARGETS[@]}"; do
  label=${entry%%:*}; interval=${entry##*:}
  attached="not attached"
  disk_policy_resolve_exact_label "$label" label-only
  resolve_status=$?
  if (( resolve_status == 0 )); then
    attached="attached"
  elif (( resolve_status != 1 )); then
    attached="unsafe label mapping"
    problems+=("cannot safely identify clone target '$label': $DISK_POLICY_RESOLVE_ERROR")
  fi
  if [[ -e "$STAMP_DIR/clone_$label.incomplete" || -L "$STAMP_DIR/clone_$label.incomplete" ]]; then
    problems+=("$label clone is incomplete; the other recovery card is retained")
  fi
  if [ -f "$STAMP_DIR/clone_$label" ]; then
    age_d=$(( (now - $(stat -c %Y "$STAMP_DIR/clone_$label")) / 86400 ))
    status+="$label: ${age_d}d old ($attached). "
    [ "$age_d" -le $(( interval * CLONE_STALE_FACTOR )) ] \
      || problems+=("$label clone is ${age_d}d old ($attached, interval ${interval}d)")
  else
    status+="$label: never cloned ($attached). "
    problems+=("$label has never been cloned ($attached)")
  fi
done

# Warn before growth or a budgeted path threatens the configured bootable
# clone-card capacity. The sourced helper keeps daily history and bounded du
# measurements out of this already broad watchdog.
check_rootfs_budget "$now"

# backup disk presence + free space
src=$(findmnt -no SOURCE "$BACKUP_MNT" 2>/dev/null)
if [ -n "$src" ] && [ -b "$src" ]; then
  free_gb=$(( $(df -k --output=avail "$BACKUP_MNT" | tail -1) / 1024 / 1024 ))
  status+="$BACKUP_DISK_LABEL: ${free_gb}GB free."
  [ "$free_gb" -ge "$MIN_FREE_GB" ] || problems+=("only ${free_gb}GB free on $BACKUP_MNT (limit ${MIN_FREE_GB}GB)")
elif [ "$UNMOUNT_AFTER" != 1 ] && [ ! -f "$IGNITION_FLAG" ]; then
  # while the van runs, drives are unmounted on purpose — not a problem
  problems+=("$BACKUP_MNT not mounted (or zombie mount)")
fi
[ -f "$IGNITION_FLAG" ] && status+=" (van running, disk checks skipped)"

# Offsite has its own weekly deduplication; do not mix its findings into the
# existing daily notification. A broken helper itself is a watchdog problem.
if [[ -n "${BORG_REPO:-}" ]] && ! BORG_REPO="$BORG_REPO" OFFSITE_IGNITION_FLAG="$IGNITION_FLAG" \
    /usr/bin/python3 -E -B "$backup_script_dir/offsite_watchdog.py" \
    "${BACKUP_WATCHDOG_NOTIFY:-/home/pi/scripts/ntfy_send.sh}"; then
  problems+=("offsite schedule watchdog could not complete; check the daily watchdog log")
fi

echo "[$(date '+%F %T')] $status problems: ${#problems[@]}"
# The count alone told nobody what the problems were; keep their text in the log.
for problem in "${problems[@]+"${problems[@]}"}"; do
  printf '  problem: %s\n' "${problem//$'\n'/ }"
done
if [ ${#problems[@]} -gt 0 ]; then
  notify "vanpi backup watchdog" "$(printf '%s\n' "${problems[@]}")" high rotating_light
fi
