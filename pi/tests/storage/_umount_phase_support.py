from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Sequence


REPO_ROOT = Path(__file__).resolve().parents[3]
SOURCE = REPO_ROOT / "pi" / "scripts" / "umount_disks.sh"
FENCE = SOURCE.parent / "backup" / "umount_disks_fence.sh"


@dataclass(frozen=True)
class Result:
    status: int = 0
    output: str = ""


@dataclass(frozen=True)
class Resolution:
    status: int = 0
    device: str = "/dev/sdz1"
    parent: str = "/dev/sdz"
    mounts: str = ""
    reason: str = ""
    error: str = ""
    vanished_device: str = ""


@dataclass(frozen=True)
class ParentCheck:
    status: int = 0
    error: str = ""


@dataclass(frozen=True)
class Scenario:
    name: str
    args: tuple[str, ...] = ()
    hdd_labels: tuple[str, ...] = ("movingparts", "bigboi")
    mount_labels: tuple[str, ...] = ("movingparts",)
    manual_mount_labels: tuple[str, ...] = ("bigboi",)
    resolutions: Mapping[str, tuple[Resolution, ...]] = field(default_factory=dict)
    samba_drain: Result = Result()
    samba_close: Result = Result()
    abort_backup: Result = Result()
    qbit_stop: Result = Result()
    emergency_samba: Result = Result()
    unmounts: Mapping[str, tuple[Result, ...]] = field(default_factory=dict)
    findmnt_sources: Mapping[str, tuple[Result, ...]] = field(default_factory=dict)
    holder_summaries: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    parent_checks: Mapping[str, ParentCheck] = field(default_factory=dict)
    old_policy: bool = False  # deployed disk_policy.sh without the qBittorrent helper
    hd_idle: Mapping[str, Result] = field(default_factory=dict)
    identities: Mapping[str, tuple[Result, ...]] = field(default_factory=dict)
    ata_mountinfo: str = ""
    smart_budget_elapsed: int = 0
    smart_available: bool = True
    smart_checks: Mapping[str, tuple[Result, ...]] = field(default_factory=dict)
    smart_standby: Mapping[str, Result] = field(default_factory=dict)
    all_mounts: Result = Result()
    report_mounts: Result = Result()
    blkid: Result = Result(2)


def _quote(value: object) -> str:
    return shlex.quote(str(value))


def _array(name: str, values: Sequence[str]) -> str:
    return f"{name}=({' '.join(_quote(value) for value in values)})"


def _assoc(name: str, values: Mapping[str, object]) -> str:
    body = "\n".join(
        f"  [{_quote(key)}]={_quote(value)}" for key, value in sorted(values.items())
    )
    return f"declare -A {name}=(\n{body}\n)"


def _sequence_fields(
    mapping: Mapping[str, Sequence[object]], fields: Mapping[str, str]
) -> dict[str, dict[str, object]]:
    output = {array_name: {} for array_name in fields.values()}
    for subject, sequence in mapping.items():
        for index, item in enumerate(sequence, 1):
            for attribute, array_name in fields.items():
                output[array_name][f"{subject}#{index}"] = getattr(item, attribute)
        if sequence:
            for attribute, array_name in fields.items():
                output[array_name][f"{subject}#last"] = getattr(sequence[-1], attribute)
    return output


def _scenario_config(scenario: Scenario) -> str:
    chunks = [
        _array("ARGS", scenario.args),
        _array("HDD_LABELS", scenario.hdd_labels),
        _array("MOUNT_LABELS", scenario.mount_labels),
        _array("MANUAL_MOUNT_LABELS", scenario.manual_mount_labels),
        f"SAMBA_DRAIN_STATUS={scenario.samba_drain.status}",
        f"SAMBA_DRAIN_OUTPUT={_quote(scenario.samba_drain.output)}",
        f"SAMBA_CLOSE_STATUS={scenario.samba_close.status}",
        f"SAMBA_CLOSE_OUTPUT={_quote(scenario.samba_close.output)}",
        f"ABORT_STATUS={scenario.abort_backup.status}",
        f"ABORT_OUTPUT={_quote(scenario.abort_backup.output)}",
        f"QBIT_STATUS={scenario.qbit_stop.status}",
        f"QBIT_OUTPUT={_quote(scenario.qbit_stop.output)}",
        f"EMERGENCY_SAMBA_STATUS={scenario.emergency_samba.status}",
        f"EMERGENCY_SAMBA_OUTPUT={_quote(scenario.emergency_samba.output)}",
        f"ALL_MOUNTS_STATUS={scenario.all_mounts.status}",
        f"ALL_MOUNTS_OUTPUT={_quote(scenario.all_mounts.output)}",
        f"REPORT_MOUNTS_STATUS={scenario.report_mounts.status}",
        f"REPORT_MOUNTS_OUTPUT={_quote(scenario.report_mounts.output)}",
        f"SMART_AVAILABLE={int(scenario.smart_available)}",
        f"SMART_BUDGET_ELAPSED={scenario.smart_budget_elapsed}",
        f"BLKID_STATUS={scenario.blkid.status}",
        f"BLKID_OUTPUT={_quote(scenario.blkid.output)}",
    ]

    field_groups = (
        _sequence_fields(scenario.identities, {"output": "IDENTITY_SEQ", "status": "IDENTITY_STATUS"}),
        _sequence_fields(scenario.smart_checks, {"status": "SMART_CHECK_STATUS"}),
        _sequence_fields(
            scenario.resolutions,
            {
                "status": "RESOLVE_STATUS",
                "device": "RESOLVE_DEVICE",
                "parent": "RESOLVE_PARENT",
                "mounts": "RESOLVE_MOUNTS",
                "reason": "RESOLVE_REASON",
                "error": "RESOLVE_ERROR",
                "vanished_device": "RESOLVE_VANISHED",
            },
        ),
        _sequence_fields(
            scenario.unmounts,
            {"status": "UNMOUNT_STATUS", "output": "UNMOUNT_OUTPUT"},
        ),
        _sequence_fields(
            scenario.findmnt_sources,
            {"status": "FINDMNT_STATUS", "output": "FINDMNT_OUTPUT"},
        ),
    )
    for group in field_groups:
        chunks.extend(_assoc(name, values) for name, values in group.items())

    holder_values: dict[str, str] = {}
    for mountpoint, summaries in scenario.holder_summaries.items():
        for index, summary in enumerate(summaries, 1):
            holder_values[f"{mountpoint}#{index}"] = summary
        if summaries:
            holder_values[f"{mountpoint}#last"] = summaries[-1]
    chunks.append(_assoc("HOLDER_TEXT", holder_values))

    for name, mapping, attributes in (
        ("HD_IDLE", scenario.hd_idle, ("status", "output")),
        ("SMART_STANDBY", scenario.smart_standby, ("status",)),
        ("PARENT", scenario.parent_checks, ("status", "error")),
    ):
        for attribute in attributes:
            chunks.append(
                _assoc(
                    f"{name}_{attribute.upper()}",
                    {key: getattr(value, attribute) for key, value in mapping.items()},
                )
            )
    return "\n\n".join(chunks) + "\n"


def _transform_source(source_text: str) -> str:
    replacements = (
        ("[[ ! -x /usr/sbin/smartctl ]]", "! ud_fake_smart_available", 1),
        (
            '/usr/bin/sudo -n /usr/bin/timeout --kill-after="$UD_SMART_KILL_GRACE" "$UD_SMART_TIMEOUT" /usr/sbin/smartctl -d sat -n standby,99,98 "/dev/$parent_name"',
            '/usr/bin/sudo -n /usr/bin/timeout --kill-after="$UD_SMART_KILL_GRACE" "$UD_SMART_TIMEOUT" ud_fake_smart_check "$parent_name"',
            1,
        ),
        (
            '/usr/bin/sudo -n /usr/bin/timeout --kill-after="$UD_SMART_KILL_GRACE" "$UD_SMART_TIMEOUT" /usr/sbin/smartctl -d sat -n standby,99,98 -s standby,now "/dev/$parent_name"',
            '/usr/bin/sudo -n /usr/bin/timeout --kill-after="$UD_SMART_KILL_GRACE" "$UD_SMART_TIMEOUT" ud_fake_smart_standby "$parent_name"',
            1,
        ),
        ('/proc/self/mountinfo', '"$HARNESS_DIR/mountinfo"', 1),
        ("/bin/sleep 1", "ud_fake_sleep", 1),
        (
            "[[ ! -x /usr/sbin/hd-idle ]]",
            "! ud_fake_hd_idle_available",
            1,
        ),
        (
            '/usr/bin/sudo /usr/sbin/hd-idle -t "$parent_name"',
            'ud_fake_hd_idle "$parent_name"',
            1,
        ),
        (
            "/usr/bin/findmnt -rn -o SOURCE,TARGET",
            "ud_fake_all_mounts",
            1,
        ),
        (
            "/usr/bin/findmnt -rn -t ext4,exfat,hfsplus -o SOURCE,TARGET",
            "ud_fake_report_mounts",
            1,
        ),
        (
            "/usr/bin/grep '^/dev/sd'",
            "ud_fake_grep_scsi",
            2,
        ),
    )
    transformed = source_text
    for old, new, expected_count in replacements:
        actual_count = transformed.count(old)
        if actual_count != expected_count:
            raise AssertionError(
                f"safe-copy replacement count for {old!r}: "
                f"expected {expected_count}, got {actual_count}"
            )
        transformed = transformed.replace(old, new)
    return transformed


DISK_POLICY_STUB = SOURCE.with_name("disk_policy.sh").read_text(encoding="utf-8")


DRIVER = r"""#!/usr/bin/env bash

export UMOUNT_DISKS_LIBRARY_ONLY=1
source "$HARNESS_DIR/umount_disks.sh"
source "$HARNESS_DIR/scenario.sh"
samba_share_control=fake_samba_share_control

unexpected_external() {
  printf 'unexpected external command: %s\n' "$*" >> "$HARNESS_DIR/unexpected"
  printf 'unexpected external command: %s\n' "$*" >&2
  exit 99
}
# Absolute command paths are denied by default, including commands inside
# substitutions; no PATH lookup may escape to the host either.
source "$HARNESS_DIR/external_guards.sh"
PATH=
command_not_found_handle() { unexpected_external "$@"; }

trace() {
  printf '%s\n' "$*" >> "$TRACE_FILE"
}

bump() {
  local key=$1 safe path value=0
  safe=${key//\//_}
  safe=${safe//:/_}
  safe=${safe// /_}
  path="$COUNTER_DIR/$safe"
  if [[ -f "$path" ]]; then
    IFS= read -r value < "$path"
  fi
  ((value += 1))
  printf '%s\n' "$value" > "$path"
  REPLY=$value
}

emit_output() {
  [[ -z "$1" ]] || printf '%s\n' "$1"
}

ud_record_failure() {
  local message=$1
  printf 'ERROR: %s\n' "$message" >&2
  UD_FAILURES+=("$message")
  trace "failure:$message"
}

ud_notify_failures() { :; }
ud_notify_recovery() { :; }
ud_prepare_spindown_state_dir() { return 0; }
ud_clear_spindown_state() { return 0; }
ud_spindown_state_is_current() { return 1; }

ud_resolve_label() {
  local label=$1 key last status
  bump "resolve:$label"
  key="$label#$REPLY"
  last="$label#last"
  status=${RESOLVE_STATUS[$key]-${RESOLVE_STATUS[$last]-1}}
  UD_DEVICE=${RESOLVE_DEVICE[$key]-${RESOLVE_DEVICE[$last]-}}
  UD_PARENT=${RESOLVE_PARENT[$key]-${RESOLVE_PARENT[$last]-}}
  UD_MOUNTS=${RESOLVE_MOUNTS[$key]-${RESOLVE_MOUNTS[$last]-}}
  DISK_POLICY_RESOLVE_REASON=${RESOLVE_REASON[$key]-${RESOLVE_REASON[$last]-}}
  DISK_POLICY_RESOLVE_ERROR=${RESOLVE_ERROR[$key]-${RESOLVE_ERROR[$last]-}}
  DISK_POLICY_VANISHED_DEVICE=${RESOLVE_VANISHED[$key]-${RESOLVE_VANISHED[$last]-}}
  trace "resolve:$label:$REPLY:status=$status:device=${UD_DEVICE:-none}:parent=${UD_PARENT:-none}:mounts=${UD_MOUNTS:-none}"
  if (( status != 0 && status != 1 )) &&
      [[ "$DISK_POLICY_RESOLVE_REASON" != vanished-udev-mapping ]]; then
    ud_record_failure "${DISK_POLICY_RESOLVE_ERROR:-synthetic discovery failure}"
  fi
  return "$status"
}

ud_accept_vanished_label_for_all() { return 1; }

disk_policy_samba_share_name() {
  trace "share-name:$1"
  case "$1" in
    movingparts) printf '%s\n' MovingParts ;;
    bigboi) printf '%s\n' BigBoi ;;
    mbp2tbkup) printf '%s\n' mbp2tbkup ;;
    EXFAT512) printf '%s\n' EXFAT512 ;;
    *) return 1 ;;
  esac
}

fake_samba_share_control() {
  local action=$1
  shift
  trace "samba:$action:$*"
  case "$action" in
    drain)
      emit_output "$SAMBA_DRAIN_OUTPUT"
      return "$SAMBA_DRAIN_STATUS"
      ;;
    close)
      emit_output "$SAMBA_CLOSE_OUTPUT"
      return "$SAMBA_CLOSE_STATUS"
      ;;
    *) return 2 ;;
  esac
}

hold_backup_disks_exclusive() {
  local -a expected=("${mounted_labels[@]}")
  (( spindown )) && expected=("${attached_labels[@]}")
  if [[ "$*" != "${expected[*]}" ]]; then
    trace "invalid-claim-arguments:$*"
    return 99
  fi
  return 0
}

ud_abort_backup_jobs() {
  local label index mode=normal
  local -a actual=("$@") expected=() fenced=("${mounted_labels[@]}")
  (( emergency )) && { expected=(--emergency); mode=--emergency; }
  # hd-idle stops every attached disk, so --spindown fences all of them;
  # otherwise only the disks being unmounted may be drained.
  (( spindown )) && fenced=("${attached_labels[@]}")
  for label in "${fenced[@]}"; do
    expected+=("$label")
  done
  if (( ${#actual[@]} != ${#expected[@]} )); then
    trace "invalid-abort-arguments:$*"
    return 99
  fi
  for index in "${!expected[@]}"; do
    if [[ "${actual[$index]}" != "${expected[$index]}" ]]; then
      trace "invalid-abort-arguments:$*"
      return 99
    fi
  done
  trace "abort-backup:$mode"
  emit_output "$ABORT_OUTPUT"
  return "$ABORT_STATUS"
}

ud_kill_torrent_client() {
  trace "qbit-stop:$1"
  emit_output "$QBIT_OUTPUT"
  return "$QBIT_STATUS"
}

ud_emergency_stop_samba() {
  trace "emergency-samba"
  emit_output "$EMERGENCY_SAMBA_OUTPUT"
  return "$EMERGENCY_SAMBA_STATUS"
}

ud_sync_mount() { trace "sync:$1"; }

ud_normal_unmount() {
  local mountpoint=$1 key last status output
  bump "unmount:$mountpoint"
  key="$mountpoint#$REPLY"
  last="$mountpoint#last"
  status=${UNMOUNT_STATUS[$key]-${UNMOUNT_STATUS[$last]-0}}
  output=${UNMOUNT_OUTPUT[$key]-${UNMOUNT_OUTPUT[$last]-}}
  trace "unmount:$mountpoint:$REPLY:status=$status"
  emit_output "$output"
  return "$status"
}

ud_findmnt_source_targets() {
  local device=$1 key last status output
  bump "findmnt:$device"
  key="$device#$REPLY"
  last="$device#last"
  status=${FINDMNT_STATUS[$key]-${FINDMNT_STATUS[$last]-1}}
  output=${FINDMNT_OUTPUT[$key]-${FINDMNT_OUTPUT[$last]-}}
  trace "findmnt-source:$device:$REPLY:status=$status:output=${output:-none}"
  emit_output "$output"
  return "$status"
}

ud_mount_holder_summary() {
  local mountpoint=$1 key last output
  bump "holders:$mountpoint"
  key="$mountpoint#$REPLY"
  last="$mountpoint#last"
  output=${HOLDER_TEXT[$key]-${HOLDER_TEXT[$last]-no userspace mount holder identified}}
  trace "holder-summary:$mountpoint:$REPLY:$output"
  printf '%s\n' "$output"
}

ud_evict_mount_holders() { trace "evict:$1"; }

ud_parent_is_unmounted() {
  local parent=$1 status=${PARENT_STATUS[$1]:-0} error=${PARENT_ERROR[$1]:-}
  trace "parent-check:$parent:status=$status"
  if (( status != 0 )) && [[ -n "$error" ]]; then
    ud_record_failure "$error"
  fi
  return "$status"
}

ud_fake_hd_idle_available() { return 0; }

ud_fake_hd_idle() {
  local parent="/dev/$1" status=${HD_IDLE_STATUS["/dev/$1"]:-0}
  local output=${HD_IDLE_OUTPUT["/dev/$1"]:-}
  trace "hd-idle:$parent:status=$status:output=${output:-none}"
  emit_output "$output"
  return "$status"
}

ud_fast_identity() {
  local key last
  bump "identity:$1"
  key="$1#$REPLY"
  last="$1#last"
  UD_FAST_DEVICE=$UD_DEVICE
  UD_FAST_PARENT=$UD_PARENT
  UD_FAST_DISKSEQ=${IDENTITY_SEQ[$key]-${IDENTITY_SEQ[$last]-123}}
  trace "identity:$1:$REPLY:$UD_FAST_DISKSEQ"
  if (( ${IDENTITY_STATUS[$key]-${IDENTITY_STATUS[$last]-0}} == 1 )); then
    UD_FAST_PARENT=
    return 1
  fi
  [[ -n "$UD_FAST_DISKSEQ" ]] || return 2
}

ud_fake_smart_available() { (( SMART_AVAILABLE )); }
ud_fake_sleep() { :; }
ud_fake_smart_check() {
  local parent="/dev/$1" key last status
  bump "smart:$parent"
  key="$parent#$REPLY"
  last="$parent#last"
  status=${SMART_CHECK_STATUS[$key]-${SMART_CHECK_STATUS[$last]-99}}
  trace "smart-check:$parent:$REPLY:status=$status"
  if (( SMART_BUDGET_ELAPSED && REPLY == 5 )); then
    SECONDS=$((start + SMART_BUDGET_ELAPSED))
  fi
  return "$status"
}
ud_fake_smart_standby() {
  local parent="/dev/$1" status=${SMART_STANDBY_STATUS["/dev/$1"]:-0}
  trace "smart-standby:$parent:status=$status"
  return "$status"
}

ud_prepare_spindown_state_dir() { [[ -d "$UD_STATE_DIR" ]]; }
ud_state_metadata_is() { return 0; }
UD_STATE_MV=ud_fake_state_mv
ud_fake_state_mv() {
  local record
  IFS= read -r record < "$3" || return 1
  trace "write-state:${4##*/}:$record"
}

function /usr/bin/lsblk() {
  [[ "$*" == '-nrpo NAME,MAJ:MIN -- /dev/sdz' ]] || unexpected_external /usr/bin/lsblk "$@"
  trace "ata-topology:$4"
  printf '/dev/sdz 8:240\n/dev/sdz1 8:241\n/dev/sdz2 8:242\n'
}

function /usr/bin/readlink() {
  [[ "$*" == '-f -- /dev/disk/by-label/sibling btrfs' ]] || unexpected_external /usr/bin/readlink "$@"
  printf '/dev/sdz2\n'
}

function /usr/bin/awk() {
  [[ "${!#}" == "$HARNESS_DIR/mountinfo" ]] || unexpected_external /usr/bin/awk "$@"
  command /usr/bin/awk "$@"
}

function /usr/bin/sudo() {
  [[ "$1 $2" == '-n /usr/bin/timeout' ]] || unexpected_external /usr/bin/sudo "$@"
  shift
  "$@"
}

function /usr/bin/timeout() {
  if [[ "$1 $2 $3" == "--kill-after=1 5 ud_fake_smart_check" || "$1 $2 $3" == "--kill-after=1 5 ud_fake_smart_standby" ]]; then
    shift 2
    "$@"
    return $?
  fi
  if [[ "$*" != '--kill-after=2 3 /usr/bin/sudo -n /sbin/blkid -s LABEL -o value -- /dev/sdx1' ]]; then
    unexpected_external /usr/bin/timeout "$@"
  fi
  trace "blkid:/dev/sdx1:status=$BLKID_STATUS"
  emit_output "$BLKID_OUTPUT"
  return "$BLKID_STATUS"
}

ud_fake_all_mounts() {
  trace "all-mounts:status=$ALL_MOUNTS_STATUS"
  emit_output "$ALL_MOUNTS_OUTPUT"
  return "$ALL_MOUNTS_STATUS"
}

ud_fake_report_mounts() {
  trace "report-mounts:status=$REPORT_MOUNTS_STATUS"
  emit_output "$REPORT_MOUNTS_OUTPUT"
  return "$REPORT_MOUNTS_STATUS"
}

ud_fake_grep_scsi() {
  local line matched=1
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "$line" == /dev/sd* ]]; then
      printf '%s\n' "$line"
      matched=0
    fi
  done
  return "$matched"
}

umount_disks_main "${ARGS[@]}"
exit $?
"""


def _harness_environment(**updates: str) -> dict[str, str]:
    environment = os.environ.copy()
    for variable in tuple(environment):
        if variable.startswith("UMOUNT_DISKS_") or variable in {
            "BASH_ENV",
            "CDPATH",
            "ENV",
        }:
            environment.pop(variable)
    environment.update({"LC_ALL": "C", **updates})
    return environment


def _write_backup_libraries(harness: Path) -> None:
    backup = harness / "backup"
    backup.mkdir()
    for name in ("backup_locks.sh", "backup_lock_registry.sh", "backup_lock_io.sh",
                 "backup_lifecycle.sh", FENCE.name):
        (backup / name).write_bytes((FENCE.parent / name).read_bytes())
    # Keep the real target validation, but never touch a live registry here.
    with (backup / "backup_locks.sh").open("a", encoding="utf-8") as output:
        output.write("\nhold_backup_disks_exclusive() { :; }\n")


def _run_scenario(source: Path, bash: Path, scenario: Scenario) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="umount-phase-regression-") as temp_name:
        root = Path(temp_name)
        harness = root / "harness"
        counters = root / "counters"
        harness.mkdir()
        counters.mkdir()
        state_dir = root / "state"
        state_dir.mkdir()
        (harness / "mountinfo").write_text(
            "24 1 0:22 / / rw - overlay overlay rw\n" + scenario.ata_mountinfo,
            encoding="utf-8",
        )
        source_text = source.read_text(encoding="utf-8")
        (harness / "umount_disks.sh").write_text(
            _transform_source(source_text), encoding="utf-8"
        )
        policy_text = DISK_POLICY_STUB
        if scenario.old_policy:
            policy_text = re.sub(
                r"disk_policy_needs_qbittorrent_stopped\(\) \{.*?\n\}\n", "",
                policy_text, flags=re.S,
            )
            assert "disk_policy_needs_qbittorrent_stopped()" not in policy_text
        (harness / "disk_policy.sh").write_text(policy_text, encoding="utf-8")
        _write_backup_libraries(harness)
        guarded_text = source_text + DISK_POLICY_STUB + "".join(
            path.read_text(encoding="utf-8") for path in (harness / "backup").glob("*.sh")
        )
        command_paths = sorted(set(re.findall(
            r"/(?:usr/)?s?bin/[A-Za-z0-9_.-]+", guarded_text
        )))
        (harness / "external_guards.sh").write_text(
            "".join(
                f'function {path}() {{ unexpected_external {path} "$@"; }}\n'
                for path in command_paths
            ),
            encoding="utf-8",
        )
        (harness / "scenario.sh").write_text(
            _scenario_config(scenario), encoding="utf-8"
        )
        driver = harness / "driver.sh"
        driver.write_text(DRIVER, encoding="utf-8")
        driver.chmod(0o700)
        trace_file = root / "trace"

        environment = _harness_environment(
            HARNESS_DIR=str(harness),
            TRACE_FILE=str(trace_file),
            COUNTER_DIR=str(counters),
            UMOUNT_DISKS_STATE_DIR=str(state_dir),
        )
        completed = subprocess.run(
            [str(bash), str(driver)],
            cwd=root,
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )
        if (harness / "unexpected").exists():
            raise AssertionError((harness / "unexpected").read_text(encoding="utf-8"))
        trace = trace_file.read_text(encoding="utf-8") if trace_file.exists() else ""
        marker = "$TMP"
        return {
            "returncode": completed.returncode,
            "stdout": completed.stdout.replace(temp_name, marker),
            "stderr": completed.stderr.replace(temp_name, marker),
            "trace": trace.replace(temp_name, marker),
        }


def _bash_major(path: Path) -> tuple[int, str]:
    completed = subprocess.run(
        [str(path), "-c", 'printf "%s|%s\\n" "${BASH_VERSINFO[0]}" "$BASH_VERSION"'],
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0 or "|" not in completed.stdout:
        return 0, completed.stderr.strip() or "version probe failed"
    major, version = completed.stdout.strip().split("|", 1)
    return int(major), version


def _select_bash() -> tuple[Path, str]:
    override = os.environ.get("UMOUNT_PHASE_TEST_BASH")
    if override:
        candidates = [Path(override)]
    else:
        candidates = []
        path_bash = shutil.which("bash")
        if path_bash:
            candidates.append(Path(path_bash))
        candidates.extend((Path("/opt/homebrew/bin/bash"), Path("/usr/local/bin/bash")))

    seen: set[Path] = set()
    old_versions: list[str] = []
    for candidate in candidates:
        if candidate in seen or not candidate.is_file() or not os.access(candidate, os.X_OK):
            continue
        seen.add(candidate)
        major, version = _bash_major(candidate)
        if major >= 4:
            return candidate, version
        old_versions.append(f"{candidate} ({version})")

    if override:
        detail = f"override {override!r} is unavailable or older than Bash 4"
    elif old_versions:
        detail = "only older Bash interpreters were found: " + ", ".join(old_versions)
    else:
        detail = "no Bash interpreter was found"
    message = f"phase regression needs Bash >=4; {detail}"
    if os.environ.get("UMOUNT_PHASE_TEST_REQUIRE") == "1":
        raise RuntimeError(
            f"{message}; UMOUNT_PHASE_TEST_REQUIRE=1 forbids skipping"
        )
    raise unittest.SkipTest(message)
