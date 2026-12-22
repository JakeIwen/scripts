#!/bin/bash
# vanpi backup configuration — sourced by pi_backup.sh,
# /home/pi/scripts/backup/clone_to_sd.sh, backup_watchdog.sh,
# restore_from_borg.sh, ntfy_send.sh

[ -f /home/pi/secrets/.bash_variables ] && . /home/pi/secrets/.bash_variables

# destinations
BACKUP_WINDOW_START_HOUR=3
BACKUP_WINDOW_END_HOUR=9
BACKUP_DISK_LABEL=bigboi
BACKUP_MNT=/mnt/bigboi
export BORG_REPO="$BACKUP_MNT/borg/vanpi-encrypted"
BORG_PASSFILE=/root/.config/borg/vanpi-encrypted.passphrase
# Backups are unattended, so root reads the repository passphrase from a
# root-only file. Keep an independent copy in the password manager: the copy
# inside a Borg archive cannot unlock that archive.
unset BORG_PASSPHRASE
export BORG_PASSCOMMAND="/usr/bin/cat $BORG_PASSFILE"

# borg retention
KEEP_DAILY=14
KEEP_WEEKLY=8
KEEP_MONTHLY=12
BORG_CHECK_DOM=1  # day of month for the integrity check (borg check)

# One card per rotation interval; retain the other recovery generation.
# Target intervals describe each card’s normal full cycle. Cards are found by ext4 label at
# runtime; init new ones with:
# /home/pi/scripts/backup/clone_to_sd.sh --init <label> sdX
# Later, replace exactly one card at a time with new_hotspare.sh; it infers the
# missing configured label and validates the new card against the other reader.
CLONE_ROTATION_DAYS=7
CLONE_TARGETS=(hotspare-a:14 hotspare-b:14)
CLONE_MAX_DISK_GB=500  # refuse to clone onto anything bigger (TB-drive footgun guard)
# The two physical readers are different revisions. Replacement discovery accepts
# only these USB VID:PID pairs and a card within this many GiB of the surviving
# spare, so unrelated removable USB disks cannot become clone candidates.
CLONE_USB_READER_IDS=(14cd:1212 14cd:125d)
CLONE_SPARE_SIZE_TOLERANCE_GB=4

# media mirror (movingparts -> bigboi), carried over from rsync_schedule.sh
MEDIA_SRC=/mnt/movingparts
MEDIA_DST="$BACKUP_MNT/mp_backup"
MEDIA_EXCLUDES=/home/pi/rsync-exclude-media.txt

# home assistant (venv install; sqlite must be snapshotted, not live-copied)
HA_DB=/home/homeassistant/.homeassistant/home-assistant_v2.db

# Paths omitted from Borg's versioned root snapshots. Keep glob patterns quoted
# so the shell does not expand them while this configuration is sourced.
BORG_EXCLUDES=(
  "$HA_DB"
  "$HA_DB-wal"
  "$HA_DB-shm"
  /var/swap
  '/var/cache/apt/archives/*'
  '/tmp/*'
  '/var/lib/apt/lists/*'
  '/home/*/.cache/*'
  '/root/.cache/*'
  '/home/pi/build/*'
  '/home/*/.local/share/Trash/*'
  '/var/lib/vanpi-network'
  '/var/log/openwrt'
  # High-churn or reproducible data, trimmed to shrink nightly churn and the
  # iCloud copy of the repository. obd-things' tmp/ is its ignored transient
  # output (durable findings live in projects/*/findings). The journal, syslog
  # and auth.log stay on the Pi; only post-restore forensics would lose them.
  # The Codex and Claude installs are re-downloaded by their installers (a
  # restored ~/.local/bin/claude or codex link dangles until then).
  '/home/pi/dev/obd-things/tmp/*'
  '/var/log/journal/*'
  '/var/log/syslog*'
  '/var/log/auth.log*'
  '/home/pi/.codex/packages'
  '/home/pi/.codex/logs_2.sqlite*'
  '/home/pi/.local/share/claude/versions'
  # obd-things' DTC research service: its image holds only churn and the
  # service's own sign-in (signing in again is two commands), and the pinned
  # CLI copy is re-created by its install command. Its research records under
  # /var/lib/van-telemetry-advisor stay backed up.
  /var/lib/vanresearch.img
  /var/lib/vanresearch
  /opt/van-research-cli
)

# state + notifications
STAMP_DIR=/home/pi/backups/stamps
SNAP_DIR=/home/pi/backups/snapshots
BACKUP_PROGRESS_DIR="$STAMP_DIR/progress"

# OpenWrt exports run daily independently and refresh before Borg. The router
# key is forced-command-only; the last valid local bundle is retained on error.
OPENWRT_SNAPSHOT_DIR="$SNAP_DIR/openwrt"
OPENWRT_SNAPSHOT_FILE="$OPENWRT_SNAPSHOT_DIR/dendelion-latest.tar.gz"
OPENWRT_BACKUP_STAMP="$STAMP_DIR/openwrt_ok"
OPENWRT_BACKUP_STALE_HOURS=72
OPENWRT_BACKUP_HOST=root@192.168.6.1
OPENWRT_BACKUP_KEY=/home/pi/.ssh/openwrt-backup
OPENWRT_BACKUP_KNOWN_HOSTS=/home/pi/.ssh/known_hosts

# Complete airOS /etc/persistent snapshot pulled from the primary NanoStation
# before each Borg archive. This is independent of the repo's interactive
# push/pull workflow, and the last valid local snapshot is retained on error.
UBNT_SNAPSHOT_DIR="$SNAP_DIR/ubnt"
UBNT_SNAPSHOT_FILE="$UBNT_SNAPSHOT_DIR/ubnt-persistent-latest.tar.gz"
UBNT_BACKUP_STAMP="$STAMP_DIR/ubnt_ok"
UBNT_BACKUP_UNREACHABLE_STAMP="$STAMP_DIR/ubnt_unreachable_since"
UBNT_BACKUP_FAILED_STAMP="$STAMP_DIR/ubnt_export_failed"
UBNT_BACKUP_UNREACHABLE_STATUS=75
UBNT_BACKUP_STALE_HOURS=72
UBNT_BACKUP_HOST=ubnt@192.168.8.20
UBNT_BACKUP_KEY=/home/pi/.ssh/id_rsa
UBNT_BACKUP_KNOWN_HOSTS=/home/pi/.ssh/known_hosts
UBNT_BACKUP_MAX_BYTES=$((16 * 1024 * 1024))
# backup alerts go to NTFY_BACKUP_URL (set in secrets, e.g. https://ntfy.sh/<topic>);
# if unset, ntfy_send.sh's own fallbacks apply (NTFY_MESSAGE_URL, then local server).
# exported because ntfy_send.sh runs as a child process, not sourced
export NTFY_URL="${NTFY_BACKUP_URL:-}"
NTFY_ON_SUCCESS=1      # 0 = only notify on failures/watchdog findings
BORG_STALE_HOURS=48    # watchdog alerts past this
# Borg waits this long for the Pi cloud job's repository copy to finish before
# giving up; the hourly window retries a run that times out.
BORG_REPO_LOCK_WAIT_SECONDS=1800
CLONE_STALE_FACTOR=2   # watchdog alerts when clone age > factor * interval
MIN_FREE_GB=100        # watchdog alerts when bigboi free space drops below this
# Default nominal capacity shared by the live boot card and bootable clone
# cards. The dashboard selector persists an override in the data file below.
# Keep the root-usage warning at the original 26/32 safety ratio so changing
# capacity adjusts the clone-fit guard while retaining filesystem-growth headroom.
CLONE_CARD_NOMINAL_GB=64
CLONE_CARD_NOMINAL_GB_FILE=${CLONE_CARD_NOMINAL_GB_FILE:-/home/pi/backups/clone_card_nominal_gb}
if [[ -f "$CLONE_CARD_NOMINAL_GB_FILE" && ! -L "$CLONE_CARD_NOMINAL_GB_FILE" ]]; then
  configured_clone_card_nominal_gb=$(< "$CLONE_CARD_NOMINAL_GB_FILE")
  case "$configured_clone_card_nominal_gb" in
    32|64|128|256) CLONE_CARD_NOMINAL_GB=$configured_clone_card_nominal_gb ;;
  esac
  unset configured_clone_card_nominal_gb
fi
ROOT_USED_MAX_GB=$((CLONE_CARD_NOMINAL_GB * 13 / 16))
# Rootfs growth, level alerts (70/80/90%) and path budgets used by
# backup_watchdog.sh. Budgets are MiB so fractional-GiB limits stay exact; keep each entry in absolute-path:MiB form.
ROOT_GROWTH_WARN_GIB_7D=4
ROOTFS_HISTORY_FILE="$STAMP_DIR/rootfs_used_mib.history"
ROOTFS_HISTORY_MAX_ENTRIES=120
ROOTFS_DU_TIMEOUT_SECONDS=300
ROOTFS_PATH_BUDGETS_MIB=(
  /home/pi/dev/obd-things/tmp/compute:2560
  /home/pi/dev/obd-things/tmp:5120
  /home/pi/.codex:3072
  # The broker keeps 7 days of raw history; observed steady state is 2.7–3.0 GiB.
  /var/lib/van-telemetry:3584
  /var/lib/vanpi-monitor:1229
  # At most two frozen workers (one per offsite lane, including restic and rclone),
  # plus schedule and progress records and four fixed tm-stage JSON files
  # (each <=4 KiB). The encrypted staging repository lives on bigboi only.
  /var/lib/vanpi-offsite:256
  /var/log:1024
  /var/cache/apt:1024
  /home/pi/youtube-cast/releases:512
  /home/pi/Documents/agent-shared:2048
  /home/pi/.cache/dep-install-guard:4
  /home/pi/.claude/backups:32
  # The mod prunes compaction history to 30 days and 64 MiB at session start.
  /home/pi/.claude/clean-output:96
  /home/pi/.claude/delegation-nudge:16
  /home/pi/.claude/gateway-pin-refresh:1
  /home/pi/.local/state/llm-switchboard/desk:1
  /home/pi/.config/llm-switchboard/desk:1
  /var/lib/vanresearch.img:232
  /var/lib/van-telemetry-advisor:160
  /opt/van-research-cli:1024
)
# Per-day path sizes (one bounded line per day) and level/forecast alert state.
ROOTFS_PATH_HISTORY_FILE="$STAMP_DIR/rootfs_paths.history"
ROOTFS_PATH_HISTORY_DAYS=400
ROOTFS_ALERT_STATE_FILE="$STAMP_DIR/rootfs_alert.state"
ROOTFS_ALERT_HYSTERESIS=5          # points below a level before it re-arms
ROOTFS_FORECAST_WINDOW_DAYS=30     # least-squares window over the daily history
ROOTFS_FORECAST_MIN_POINTS=7
ROOTFS_FORECAST_HORIZON_DAYS=30    # alert when 90% is projected sooner than this
ROOTFS_FORECAST_CLEAR_DAYS=35      # re-arm once the projection is this far out
UNMOUNT_AFTER=1        # when pi_backup mounted bigboi itself, unmount it afterward;
                       # preserve a mount that was already present when the job began

# Daily, directly browsable hard-link snapshots of the always-mounted EXFAT
# flash drive. Unchanged files share ext4 inodes across snapshots, so the
# mostly frozen audiobook tree occupies space only once.
EXFAT_SNAPSHOT_SOURCE_LABEL=EXFAT512
EXFAT_SNAPSHOT_SOURCE_MNT=/mnt/EXFAT512
EXFAT_SNAPSHOT_DISK_LABEL=hdd1tb
EXFAT_SNAPSHOT_MNT=/mnt/hdd1tb
EXFAT_SNAPSHOT_ROOT="$EXFAT_SNAPSHOT_MNT/backups"
EXFAT_SNAPSHOT_PREFIX=EXFAT512_
EXFAT_SNAPSHOT_STAMP="$STAMP_DIR/exfat512_ok"
EXFAT_SNAPSHOT_STALE_HOURS=48
EXFAT_SNAPSHOT_MIN_FREE_GB=100
EXFAT_SNAPSHOT_KEEP_DAILY_DAYS=30
EXFAT_SNAPSHOT_KEEP_WEEKLY_DAYS=84
EXFAT_SNAPSHOT_KEEP_MONTHLY_DAYS=365
EXFAT_SNAPSHOT_TELEMETRY_SECONDS=300

# present while the van runs (ignition_monitor.sh); drives are unmounted then
IGNITION_FLAG=/home/pi/hooks/ignition_is_on

# serialize writes to a disk across clone/restore scripts. kernel drops the lock
# the moment the holding process exits or dies — cannot go stale like a flag file
lock_disk() { # lock_disk sda — held for the remaining life of the calling script
  exec 8>"/run/lock/vanpi_disk_$1.lock"
  flock -n 8 || { echo "another backup/restore is writing /dev/$1, aborting"; return 1; }
}

# Legacy whole-system lock. Migrated jobs hold it shared alongside their
# resource locks (backup_locks.sh); restore, hotspare initialization and
# offsite prepare-disk still hold it exclusively through acquire_job_lock, which
# therefore excludes and is excluded by every running job. Offsite runs hold
# only resource locks, so acquire_job_lock also excludes both offsite lanes;
# the deployment fence takes the legacy lock alone. systemd-tmpfiles
# pre-creates this file as root:pi 0660. Keeping a root-owned inode is
# important because /run/lock is sticky and fs.protected_regular may otherwise
# prevent a root abort helper from reopening a lock first created by pi.
# Exclusive holders record their PID so abort_backup.sh can TERM that tree.
JOB_LOCK=${VANPI_BACKUP_JOB_LOCK:-/run/lock/vanpi_backup.lock}
JOB_LOCK_OWNER=${VANPI_BACKUP_JOB_LOCK_OWNER:-root}
JOB_LOCK_GROUP=${VANPI_BACKUP_JOB_LOCK_GROUP:-pi}
JOB_LOCK_MODE=${VANPI_BACKUP_JOB_LOCK_MODE:-660}
JOB_LOCK_STAT=${VANPI_BACKUP_JOB_LOCK_STAT:-/usr/bin/stat}
JOB_LOCK_FLOCK=${VANPI_BACKUP_JOB_LOCK_FLOCK:-/usr/bin/flock}
# Code paths resolve beside this file, so a frozen copy of the scripts tree
# (offsite runs) keeps calling its own helpers; live installs are unchanged.
BACKUP_CONF_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
BACKUP_PRIORITY_TOOL=${VANPI_BACKUP_PRIORITY_TOOL:-$BACKUP_CONF_DIR/backup_priority_control.py}
. "$BACKUP_CONF_DIR/backup_deploy_state.sh" || return 1
# Every job admission (acquire_job_lock, acquire_backup_job and the offsite
# launcher) opens the legacy lock through this validator, and the deployment
# fence and disk lifecycle never do: it is the one place an interrupted
# deployment's possibly mixed cohort refuses jobs, without ever delaying a drain.
validate_job_lock_file() {
  local metadata owner group mode inode extra
  backup_deploy_refuse_jobs || return 1
  if [[ -L "$JOB_LOCK" || ! -f "$JOB_LOCK" ]]; then
    echo "backup job lock is missing or unsafe: $JOB_LOCK" >&2
    return 1
  fi
  metadata=$("$JOB_LOCK_STAT" -c '%U %G %a %d:%i' -- "$JOB_LOCK" 2>&1) || {
    echo "cannot inspect backup job lock $JOB_LOCK: $metadata" >&2
    return 1
  }
  read -r owner group mode inode extra <<< "$metadata"
  if [[ "$owner" != "$JOB_LOCK_OWNER" || "$group" != "$JOB_LOCK_GROUP" ||
        "$mode" != "$JOB_LOCK_MODE" || -n ${extra:-} ]]; then
    echo "unsafe backup job lock metadata for $JOB_LOCK (owner=${owner:-unknown}, group=${group:-unknown}, mode=${mode:-unknown}; expected $JOB_LOCK_OWNER:$JOB_LOCK_GROUP $JOB_LOCK_MODE)" >&2
    return 1
  fi
  [[ -z ${2:-} ]] || printf -v "$2" '%s' "$inode"
  return 0
}
acquire_job_lock() {
  local fd
  backup_lock_open fd "$JOB_LOCK" validate_job_lock_file || return 1
  exec 9<&"$fd"
  exec {fd}<&-
  "$JOB_LOCK_FLOCK" -n 9 || return 1
  # Check under the hold: an installer may have died after the pre-open check.
  backup_deploy_refuse_jobs || { exec 9<&-; return 1; }
  if ! hold_offsite_exclusion; then
    exec 9>&-
    return 1
  fi
  if [[ -f "$BACKUP_PRIORITY_TOOL" ]]; then
    if ! /usr/bin/python3 "$BACKUP_PRIORITY_TOOL" --admit "${1:-disk}"; then
      release_offsite_exclusion
      "$JOB_LOCK_FLOCK" -u 9
      exec 9>&-
      return 1
    fi
  elif [[ -d /var/lib/vanpi-backup-priority ]]; then
    echo 'backup priority helper is unavailable; refusing admission' >&2
    release_offsite_exclusion
    "$JOB_LOCK_FLOCK" -u 9
    exec 9>&-
    return 1
  fi
  backup_lock_record_pid 9
}

# Resource-specific locks for migrated jobs (job identity, disks, data sets and
# the cloud upload and download slots). See pi/docs/backup/CONCURRENCY.md.
. "$BACKUP_CONF_DIR/backup_locks.sh"

# The fixed helper emits only known setting names and validated integers.
if [[ -e /etc/vanpi-backup-settings.json || -L /etc/vanpi-backup-settings.json ]]; then
  backup_preference_assignments=$(/usr/bin/python3 "$BACKUP_CONF_DIR/backup_settings_control.py" --shell) || return 1
  while IFS='=' read -r backup_preference_name backup_preference_value; do
    [[ -n "$backup_preference_name" ]] || continue
    [[ "$backup_preference_name" =~ ^[A-Z][A-Z0-9_]*$ && "$backup_preference_value" =~ ^[0-9]+$ ]] || return 1
    printf -v "$backup_preference_name" '%s' "$backup_preference_value"
  done <<< "$backup_preference_assignments"
  unset backup_preference_assignments backup_preference_name backup_preference_value
fi

# Keep the watchdog's per-card freshness thresholds aligned with rotation.
for clone_target_index in "${!CLONE_TARGETS[@]}"; do
  CLONE_TARGETS[$clone_target_index]="${CLONE_TARGETS[$clone_target_index]%%:*}:$((2 * CLONE_ROTATION_DAYS))"
done
unset clone_target_index
