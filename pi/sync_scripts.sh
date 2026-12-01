#! /bin/bash
dsc="/Users/jacobr/dev/scripts"
VAN_COMPUTE_CHECKOUT="${VAN_COMPUTE_CHECKOUT:-/Users/jacobr/dev/van-compute}"
repo_scripts="$dsc/pi/scripts"
services="$dsc/pi/services"
tmpfiles="$dsc/pi/tmpfiles.d"
hooks="$dsc/pi/hooks"
configs="$dsc/pi/configs"
secrets="$dsc/pi/secrets"
shared_sh="$dsc/shared/sh"
pi_ip='pi@vanpi'
# pi_ip='pi@100.82.91.76'
package_units=""

# nfn on the Pi commits ~/.bashrc edits straight to GitHub. Refuse to install
# pi/.bashrc over a live copy that is no version this checkout has seen, so an
# unpulled nfn commit (or an edit made on the Pi) is never silently reverted.
check_pi_bashrc_known() {
  local live
  if ! live="$(ssh -o BatchMode=yes -o ConnectTimeout=10 "$pi_ip" \
    'git hash-object /home/pi/.bashrc')" || [[ -z "$live" ]]; then
    echo "couldn't read the Pi's ~/.bashrc hash" >&2
    return 1
  fi
  if ! { git -C "$dsc" hash-object pi/.bashrc &&
    git -C "$dsc" log -m --format= --raw --no-abbrev -- pi/.bashrc |
      awk '{print $4}'; } | grep -qx "$live"; then
    echo "The Pi's ~/.bashrc is no version of pi/.bashrc in this checkout (an unpulled" \
      "nfn commit, or an edit made on the Pi). Pull first (git -C $dsc pull --ff-only)," \
      "or compare: ssh $pi_ip cat .bashrc | diff $dsc/pi/.bashrc -" >&2
    return 1
  fi
}

# The scripts-era dashboard unit runs -m pi.apps.van_dashboard from the package
# release, which this checkout no longer ships: syncing before the dashboard's
# own repo is deployed would break its next restart. The Pi's receiver makes
# the same effective-state check as the package install (deploy_python.py
# check_external_consumers), so the preflight and the later guard can't
# disagree, and any failure to run it refuses the sync before any upload.
check_dashboard_cut_over() {
  python3 "$dsc/pi/deploy_python.py" --check-consumers --target "$pi_ip" >&2 || {
    echo "Dashboard cutover check failed; see the message above and the van-dashboard" \
      "repo's docs/cutover.md. No upload was made." >&2
    return 1
  }
}

check_backup_bootstrap_allows_sync() {
  [[ ${BACKUP_SYNC_REMOTE_BOUNDARY:-} =~ ^/tmp/vanpi-sync-check\.[A-Za-z0-9]{6}/backup_deploy_sync\.py$ ]] || {
    echo 'Run sync_scripts.sh through its guarded entry point.' >&2; return 1;
  }
  ssh -o BatchMode=yes -o ConnectTimeout=10 "$pi_ip" /usr/bin/sudo -n \
    /usr/bin/python3 -B "$BACKUP_SYNC_REMOTE_BOUNDARY" check || {
    echo 'Backup readiness check failed; no unrelated upload was made.' >&2; return 1;
  }
}

sync_local_preflight() {
  (cd "$dsc" && python3 -m pi.generate_backup_lock_registry --check) || return 1
  # sync_compute runs this installer last; refuse before any upload if it is missing.
  compute_installer="$VAN_COMPUTE_CHECKOUT/macbook/scripts/install_van_compute_worker.zsh"
  if [[ ! -x "$compute_installer" ]]; then
    echo "Van compute checkout is missing its executable installer: $compute_installer" >&2
    return 1
  fi
}

sync_preflight() {
  sync_local_preflight || return 1
  check_backup_bootstrap_allows_sync || return 1
  check_pi_bashrc_known || return 1
  check_dashboard_cut_over || return 1

  if ! package_units="$(python3 "$dsc/pi/deploy_python.py" --list-units)" ||
    [[ -z "$package_units" ]]; then
    echo "Python package unit discovery failed; see pi/deploy_python.py" >&2
    return 1
  fi

  if ! ssh -o BatchMode=yes -o ConnectTimeout=10 "$pi_ip" \
    'test -f /home/pi/scripts/python-packages/activated.json'; then
    echo "Python package activation preflight failed; see pi/docs/deployment.md" >&2
    return 1
  fi

  while IFS= read -r unit; do
    [[ -n "$unit" ]] || continue
    if [[ ! "$unit" =~ ^[A-Za-z0-9_.@:-]+\.service$ ]]; then
      echo "invalid Python package unit from deploy_python.py: $unit" >&2
      return 1
    fi
    if ! ssh -o BatchMode=yes -o ConnectTimeout=10 "$pi_ip" \
      "test -f '/home/pi/scripts/python-packages/service-state/$unit.json'"; then
      echo "Python package service activation preflight failed: $unit" >&2
      return 1
    fi
  done <<< "$package_units"
}

sync_labwc() {
  ssh $mux "$pi_ip" 'mkdir -p /home/pi/.config/labwc' || return 1
  scp $mux -p "$configs/labwc/autostart" "$configs/labwc/blank-when-idle.sh" \
    "$pi_ip:/home/pi/.config/labwc/"
}

stage_backup_scope() {
  local kind name names helper="$dsc/pi/scripts/backup/backup_deploy_sync.py"
  /bin/mkdir -p "$local_stage/.backup-sync" || return 1
  for kind in scripts services tmpfiles.d; do
    python3 "$helper" excludes "$kind" > "$local_stage/backup-$kind.exclude" || return 1
  done
  names=$(python3 "$helper" files) || return 1
  while IFS= read -r name; do
    cp "$dsc/pi/scripts/backup/$name" "$local_stage/.backup-sync/$name" || return 1
  done <<< "$names"
  [[ -f "$local_stage/.backup-sync/backup_deploy_sync.py" ]] || return 1
}

# rsync -a keeps links as links, but the scp -r that ships the stage follows
# them, so a link in pi/services would reach the Pi as a real directory or file.
refuse_linked_services() {
  local linked
  linked="$(/usr/bin/find "$1" -type l -print -quit)" || return 1
  if [[ -n "$linked" ]]; then
    echo "refusing to sync: symlink in the staged services: $linked" >&2
    return 1
  fi
}

sync_non_python() {
  local_stage="$(mktemp -d "/tmp/vanpi-sync.XXXXXX")" || return 1
  staged_scripts="$local_stage/scripts"
  staged_services="$local_stage/services"
  staged_tmpfiles="$local_stage/tmpfiles.d"

  cleanup_local_stage() {
    rm -rf -- "$local_stage"
  }
  trap cleanup_local_stage EXIT

  /bin/mkdir -p "$staged_scripts" "$staged_services" "$staged_tmpfiles"
  stage_backup_scope || return 1
  # deploy_network_storage.py owns the recorder files it installs; never stage them.
  storage_managed="$dsc/pi/sync_storage_managed.exclude"
  package_units_exclude="$local_stage/python-package-units.exclude"
  if ! {
    while IFS= read -r unit; do
      [[ -n "$unit" ]] || continue
      printf '/%s\n' "$unit"
    done <<< "$package_units"
  } > "$package_units_exclude"; then
    return 1
  fi
  if [[ ! -s "$package_units_exclude" ]]; then
    echo "Python package unit exclusion list is empty" >&2
    return 1
  fi
  /usr/bin/rsync -a \
    --exclude '__pycache__/' \
    --exclude '*.pyc' --prune-empty-dirs \
    --exclude-from="$local_stage/backup-scripts.exclude" \
    --exclude-from="$storage_managed" \
    "$repo_scripts/" "$staged_scripts/" || return 1
  /usr/bin/rsync -a --exclude-from="$package_units_exclude" \
    --exclude-from="$local_stage/backup-services.exclude" \
    --exclude-from="$storage_managed" \
    "$services/" "$staged_services/" || return 1
  refuse_linked_services "$staged_services" || return 1
  /usr/bin/rsync -a --exclude-from="$storage_managed" \
    --exclude-from="$local_stage/backup-tmpfiles.d.exclude" \
    "$tmpfiles/" "$staged_tmpfiles/" || return 1
  /usr/bin/rsync -a --prune-empty-dirs --exclude-from="$local_stage/backup-scripts.exclude" \
    "$shared_sh/" "$staged_scripts/" || return 1
  # deploy_python.py owns allowlisted Python deployment.

  # one multiplexed connection shared by every ssh/scp below: parallel transfers
  # ride it as channels instead of separate connections, so sshd's MaxStartups
  # limit (~10 concurrent handshakes) can't randomly drop any of them
  mux="-o ControlMaster=auto -o ControlPath=$local_stage/ssh-%C -o ControlPersist=120"
  ssh $mux $pi_ip true || { echo "can't reach $pi_ip"; return 1; }
  sync_labwc || return 1

  cp_services() {
    local remote_stage="/tmp/systemd-tmp.$$"
    ssh $mux $pi_ip "mkdir -p '$remote_stage'" || return 1
    scp $mux -r "$staged_services" "$staged_scripts" "$staged_tmpfiles" "$local_stage/.backup-sync" \
      "$pi_ip:$remote_stage/" || return 1
    ssh $mux $pi_ip "bash '$remote_stage/scripts/update_services.sh' '$remote_stage'"
  }

  # crontabs are no longer pulled here — repo is the source of truth now:
  # use pi/push_crontabs.sh to deploy, pi/pull_crontabs.sh to snapshot
  # Stage scripts and units together so services are restarted only after their
  # updated programs have been installed.
  cp_services &
  services_pid=$!

  # RASPI — files grouped by destination, one scp per group
  scp $mux "$dsc/pi/.bashrc" "$dsc/pi/canbus_funcs.sh" "$dsc/pi/sns.sh" "$dsc/pi/keepalive.txt" \
    "$configs/.bash_defaults" \
    "$configs/rsync-exclude-media.txt" \
    "$pi_ip:/home/pi/" &
  home_pid=$!

  scp $mux -r "$hooks" "$secrets" "$pi_ip:/home/pi/" &
  dirs_pid=$!

  # /etc/samba/smb.conf is root-owned; install it with sudo, and only when changed.
  cp_smb_conf() {
    local remote_tmp
    remote_tmp="$(ssh $mux $pi_ip 'mktemp /tmp/vanpi-smb.conf.XXXXXX')" || return 1
    scp $mux "$configs/smb.conf" "$pi_ip:$remote_tmp" || return 1
    ssh $mux $pi_ip "cmp -s '$remote_tmp' /etc/samba/smb.conf ||
      sudo install -m 0644 -o root -g root -- '$remote_tmp' /etc/samba/smb.conf
      status=\$?; rm -f -- '$remote_tmp'; exit \$status"
  }
  cp_smb_conf &
  smb_pid=$!

  # /etc/logrotate.d/rsyslog bounds syslog and auth.log (size cap, immediate
  # compression). install_logrotate_conf.sh validates the effective config
  # with logrotate -d (exit status) before replacing the live file.
  cp_logrotate_conf() {
    local remote_dir
    remote_dir="$(ssh $mux $pi_ip 'mktemp -d /tmp/vanpi-logrotate.XXXXXX')" || return 1
    scp $mux "$configs/logrotate-rsyslog" "$dsc/pi/scripts/install_logrotate_conf.sh" \
      "$pi_ip:$remote_dir/" || return 1
    ssh $mux $pi_ip "bash '$remote_dir/install_logrotate_conf.sh' '$remote_dir/logrotate-rsyslog'
      status=\$?; rm -rf -- '$remote_dir'; exit \$status"
  }
  cp_logrotate_conf &
  logrotate_pid=$!

  sync_failed=0
  chmod_pid=""
  if wait "$home_pid"; then
    ssh $mux $pi_ip 'sudo chmod 770 /home/pi/rsync-exclude-media.txt' &
    chmod_pid=$!
  else
    echo "home-file deployment failed" >&2
    sync_failed=1
  fi
  if ! wait "$dirs_pid"; then
    echo "directory/secret deployment failed" >&2
    sync_failed=1
  fi
  if ! wait "$services_pid"; then
    echo "script/service deployment failed" >&2
    sync_failed=1
  fi
  if ! wait "$smb_pid"; then
    echo "Samba configuration deployment failed" >&2
    sync_failed=1
  fi
  if ! wait "$logrotate_pid"; then
    echo "logrotate configuration deployment failed" >&2
    sync_failed=1
  fi
  if [[ -n "$chmod_pid" ]] && ! wait "$chmod_pid"; then
    echo "rsync-exclude permission update failed" >&2
    sync_failed=1
  fi
  if (( sync_failed )); then
    return 1
  fi
}

sync_python_packages() {
  python3 "$dsc/pi/deploy_python.py" --target "$pi_ip" --update || return 1
}

sync_compute() {
  # van_compute owns a coupled Mac/Pi deployment and must never be copied through
  # the generic script staging above. Its installer performs a cheap fingerprint
  # and health check, returning immediately when current. Keep it in the
  # foreground so this one-shot updater cannot report success before a required
  # compute upgrade has actually completed.
  compute_installer="$VAN_COMPUTE_CHECKOUT/macbook/scripts/install_van_compute_worker.zsh"
  if [[ ! -x "$compute_installer" ]]; then
    echo "Van compute checkout is missing its executable installer: $compute_installer" >&2
    return 1
  fi
  # The van-compute installer still defaults to pi@vanpi.lan (its worker LaunchAgent
  # shares that host), so this step needs the van LAN until that repo splits them.
  if ! "$compute_installer" --if-needed; then
    echo "conditional van_compute deployment failed from $VAN_COMPUTE_CHECKOUT" >&2
    return 1
  fi
}

source "$dsc/pi/sync_workflow.sh" || exit 1
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  sync_local_preflight || exit 1
  cd "$dsc" || exit 1
  exec python3 -B -m pi.backup_sync_client "$dsc" "$pi_ip"
fi
