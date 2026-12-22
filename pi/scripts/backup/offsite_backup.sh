#!/bin/bash
# Stable maintenance entry (units and docs call this path). prepare-disk keeps
# the exclusive legacy lock and runs live code. Frozen runs record their PID
# on fd 10: receipts and restore-test hold job-offsite-read, other runs hold
# job-offsite. Each lane execs its own frozen copy, so installers may publish
# while a multi-day seed runs. configure-smb takes no lock: it reads the DSM
# password first, then starts configure-smb-run with it on a pipe.
# See pi/docs/backup/CONCURRENCY.md and OFFSITE.md.
set -eu
umask 077
refuse() { printf '%s\n' "$1" >&2; exit 1; }
require_root() { (( EUID == 0 )) || refuse 'Run offsite_backup.sh with sudo.'; }
case "${1:-}" in
  dashboard|rates|pause|resume|source-control|configure-smb|schedule-ready|schedule-condition) require_root ;;
  scheduled) [[ $# == 2 && $2 == --remote ]] || refuse 'Usage: offsite_backup.sh scheduled --remote' ;;
esac
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
. "$here/backup_conf.sh"
export OFFSITE_IGNITION_FLAG="$IGNITION_FLAG"
command_name=${1:-}
expected_skip() {
  if [[ $command_name == scheduled ]]; then
    printf 'offsite: scheduled skip (%s); reconsider at next timer tick.\n' "$1"
    exit 0
  fi
  refuse "$1"
}
require_parked() {
  [[ ! -e "$IGNITION_FLAG" && ! -L "$IGNITION_FLAG" ]] || expected_skip 'Ignition is on; park before offsite work.'
}

try_run_lock() {
  local rc
  # Outside flock's sysexits range: an I/O or execution error must not look busy.
  if [[ $command_name == scheduled ]]; then
    "$JOB_LOCK_FLOCK" -n -E 42 "$@" && return 0
    rc=$?
    [[ $rc == 42 ]] || refuse 'Offsite launcher lock failed.'
    expected_skip 'offsite or maintenance lock busy'
  fi
  "$JOB_LOCK_FLOCK" -n "$@"
}

hold_offsite_run() { # job identity first, then the legacy lock shared for the snapshot copy only
  local fd
  offsite_job_lock=$(backup_lock_path job "$offsite_job_kind") || exit 1
  backup_lock_open fd "$offsite_job_lock" backup_lock_validate || exit 1
  exec 10<&"$fd"
  [[ "$fd" == 10 ]] || exec {fd}<&-
  try_run_lock 10 || refuse 'Another offsite run is active.'
  backup_lock_record_pid 10 || exit 1
  # Restore, hotspare initialization, prepare-disk and the deployment fence
  # hold this exclusively; holding it shared while copying keeps installers
  # from publishing mid-copy, and is released before the run starts.
  backup_lock_open fd "$JOB_LOCK" validate_job_lock_file || exit 1
  exec 9<&"$fd"
  exec {fd}<&-
  try_run_lock -s 9 ||
    refuse 'A restore, hotspare initialization, prepare-disk or backup deployment is active.'
  backup_deploy_refuse_jobs || exit 1
}

remote_command() { # 0 when the command reaches a remote target; only such a run may need rclone frozen
  local argument
  case "$1" in
    init-remote|receipts|restore-test|resume-run|scheduled) return 0 ;;
    backup|check)
      for argument in "${@:2}"; do
        [[ "$argument" != --remote ]] || return 0
      done
      ;;
  esac
  return 1
}

case "${1:-}" in
  status|dashboard|rates|pause|resume|source-control|configure-smb|-h|--help) ;;
  prepare-disk)
    require_root
    acquire_job_lock || refuse 'Another backup or maintenance job is active.'
    require_parked
    ;;
  schedule-ready|schedule-condition)
    backup_deploy_refuse_jobs || exit 1
    unset OFFSITE_CODE_ROOT
    export VANPI_BACKUP_LOCK_DIR="$BACKUP_LOCK_DIR"
    ;;
  backup|check|receipts|restore-test|resume-run|init-remote|configure-smb-run|scheduled|tm-stage-reset)
    require_root
    case "$command_name" in
      receipts|restore-test) offsite_job_kind=offsite-read ;;
      *) offsite_job_kind=offsite ;;
    esac
    hold_offsite_run
    require_parked
    # Descriptor metadata for children is the run's own; never trust a caller's.
    unset VANPI_BACKUP_LEGACY_LOCK_FD VANPI_BACKUP_DISK_LOCK_FDS VANPI_BACKUP_CLOUD_SLOT_FD \
      VANPI_BACKUP_CLOUD_DOWNLOAD_FD OFFSITE_ADMISSION
    export VANPI_BACKUP_JOB_KIND="$offsite_job_kind" VANPI_BACKUP_JOB_LOCK_FD=10 \
      VANPI_BACKUP_JOB_LOCK_PATH="$offsite_job_lock" VANPI_BACKUP_LOCK_DIR="$BACKUP_LOCK_DIR"
    if remote_command "$@"; then snapshot_request=(create --remote); else snapshot_request=(create); fi
    snapshot=$(/usr/bin/python3 -B "$here/offsite_snapshot.py" "${snapshot_request[@]}") || exit 1
    [[ "$snapshot" == /* && "$snapshot" != *$'\n'* && -f "$snapshot/backup/offsite_backup.py" ]] ||
      refuse "Offsite code snapshot is unusable: $snapshot"
    exec 9<&-
    export OFFSITE_CODE_ROOT="$snapshot"
    exec /usr/bin/python3 -B "$snapshot/backup/offsite_backup.py" "$@"
    ;;
esac
exec /usr/bin/python3 -B "$here/offsite_backup.py" "$@"
