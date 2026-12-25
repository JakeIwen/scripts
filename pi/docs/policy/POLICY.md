# Vanpi storage and torrent policy

[Pi documentation index](../../README.md)

`/home/pi/.config/vanpi/policy.json` is the single source of requested state:

```json
{
  "disks_enabled": true,
  "torrents_enabled": true,
  "version": 2
}
```

Only `/home/pi/scripts/policyctl` should modify this file. It validates the
complete document, serializes writers with `flock`, atomically replaces the
file, and requests `vanpi-policy.service` after a change. The dashboard and
interactive shell aliases use this same interface.

## Effective policy

Ignition is observed safety state and always overrides requested state:

| Condition | Disks | qBittorrent |
| --- | --- | --- |
| Ignition on | unmounted and spun down | stopped |
| Disks disabled | unmounted and spun down | stopped |
| Torrents disabled | mounted | stopped |
| Torrents enabled, `vanpi-metered allows pi.torrents` denied | mounted | not started |
| Torrents enabled, metering permits | mounted | running |

`/home/pi/scripts/disk_policy.sh` is the shared source for automatic, manual,
always-available, and rotational disk labels. Mounting, guarded unmounts,
dashboard disk controls, and the ignition-on path all consume those arrays.
`policyctl` keeps a small Python tuple of rotational labels for status output;
its regression test requires that tuple to match `HDD_LABELS` exactly.

Metered uplinks (Starlink included) are gated by
[metered connections](../networking/METERED_CONNECTIONS.md), which also holds
torrents already running in qBittorrent; a missing or failing permission command
fails closed.

Disk availability does not depend on mwan3 state, upstream Wi-Fi attachment,
or internet availability. While parked, disks are mounted unless explicitly
disabled. qBittorrent may remain running without an internet uplink and resume
naturally when connectivity returns.

`vanpi-storage.path` watches the udev-managed filesystem-label and
partition-label directories and requests immediate policy reconciliation when
their contents change. `vanpi-policy.timer` performs a lightweight fallback
reconciliation every 15 minutes for missed events and boot races.

`vanpi-policy-watchdog.timer` checks the lifecycle lock once a minute without
running reconciliation. It alerts when a policy run holds the lock for more
than two minutes. This check is deliberately independent because systemd
coalesces attempts to start an already-running oneshot.

While parked and before applying requested policy, reconciliation checks every
`MOUNT_LABELS` target for a kernel mount whose `/dev` source vanished during a
USB reset or disconnect. It stops backup, torrent, and SMB consumers,
revalidates the exact stale source, and attempts a bounded normal unmount. It
never force-unmounts or lazy-detaches a filesystem. After successful cleanup,
the ordinary exact-label mount logic can attach a re-enumerated device at the
same target. Ignition shutdown deliberately takes priority over this ordinary
recovery so its longer graceful waits cannot delay HDD protection.

Ignition shutdown uses a separate bounded emergency mode. All managed-disk
unmounts create per-filesystem Samba drain markers before disconnecting the
corresponding shares, so Finder or another SMB client cannot reconnect during
the unmount window. qBittorrent receives a graceful deadline and is then killed
by exact process name; a failure to verify that stop is logged but does not
prevent the guarded unmount attempt. Ignition mode shortens the graceful
deadline for backup and qBittorrent processes. If scoped Samba closure fails,
ignition shutdown stops the global `smbd` service and kills any remaining
service processes.

Each filesystem is synchronized and normally unmounted. If a normal unmount is
still busy, the script records its userspace holders, sends TERM and then KILL
through `fuser -mM` for that exact verified mountpoint, synchronizes again, and
retries a normal unmount. Physical spindown remains conditional on verifying
that the filesystem and every partition on its parent disk are unmounted.
No mode uses force (`umount -f`) or lazy (`umount -l`) detach. Parked policy
changes, dashboard ejects, and safe system power operations retain longer
graceful deadlines and do not use ignition's global Samba fallback, but they do
evict exact-mount holders rather than leave a verified managed disk mounted.

Successful physical spindowns are recorded under
`/run/lock/vanpi-hdd-spindown` using the exact device, parent, and kernel
`diskseq`. Root-run backup cleanup and the `pi`-run ignition service share this
state through a setgid directory with group `pi` (mode `2770`; root creates it
as `root:pi`) and group-writable markers (mode `0660`). The state path is
validated before any disk operation; unsafe ownership or permissions fail
before unmount or spindown. A remount, device re-enumeration, or reboot
invalidates the corresponding marker.

The Samba drain markers live under `/run` and therefore clear at reboot.
`mount_disks.sh` explicitly clears the marker for an exact share after accepting
or mounting its labeled filesystem.

The dashboard retains kernel storage errors for seven days, but only errors from
the current boot affect a disk health badge. The compact card shows current
mount/access state; hover the current-error badge for the diagnostic or tap it
on mobile. Historical errors remain available to the monitor without producing
dashboard warnings.
The manual Repair action supports exact-label USB exFAT and ext4 filesystems. It
serializes disk lifecycle work, preserves whether the target was mounted, stops
its consumers, runs bounded automatic repair followed by a read-only
verification, and restores the prior state only after success. A failed check
quarantines the label against remounting. Filesystem repair is not presented as
a repair for failing media, USB transport, cabling, or power.

For a device-offline or USB transport fault, the dashboard also exposes the
per-port `uhubctl` power cycle as **Reset USB**. It selects only a
power-controlled port containing exactly that one filesystem label and remains
disabled until storage on the port is unmounted. The intended recovery order is
Unmount, Reset USB, then Repair; resetting USB is never an implicit side effect
of filesystem repair.

`vanpi-disk-health-watchdog.timer` checks always-mounted exFAT flash media once
a minute. A readable but read-only filesystem remains available and requires an
explicit dashboard repair. If two consecutive checks show that `pi` can neither
read nor write an exact mounted filesystem, the watchdog runs the same
label-only repair used by the dashboard: drain and unmount it, run automatic
`fsck.exfat`, verify it clean, remount it with `pi` ownership, and probe it
again. A failed filesystem check quarantines the label against remount/retry;
failures before quarantine receive a 15-minute retry cooldown.

## Commands and aliases

```bash
policyctl status
policyctl --json status
policyctl disks on|off
policyctl torrents on|off
policyctl reconcile
```

`policyctl status` reports both requested policy and authoritative runtime
observation. Its JSON form keeps the version 1 shape for the dashboard: the
requested fields at the top level, a constant `allow_starlink_torrents: false`
that grants nothing, and a `runtime` object:

```json
{
  "allow_starlink_torrents": false,
  "disks_enabled": false,
  "runtime": {
    "disks_mounted": false,
    "mounted_disk_labels": [],
    "qbittorrent_running": false
  },
  "torrents_enabled": true,
  "version": 1
}
```

Managed disk state comes from exact `/mnt/<HDD_LABELS>` mount entries, and the
process state uses the exact kernel process name `qbittorrent-nox`. A runtime
discovery error makes `status` fail instead of reporting a false stopped or
unmounted state. `policyctl read` is requested-policy-only because it is
the stable compact interface consumed by the reconciler and backup scripts; its
third column is a reserved `0`.

Bash aliases:

- `nodisk`: disable parked storage
- `nodiskx` / `mdisk`: enable parked storage
- `notor` / `notorx`: disable / enable all torrenting
- `startor [1h|4h|episode]` / `startorx`: grant (default 1h) / revoke a temporary
  metered-torrent approval through `vanpi-metered`
- `mconf`: display requested policy and authoritative runtime state

Every policy mutation and explicit `policyctl reconcile` waits up to 120 seconds
for `vanpi-policy.service` to finish, then reports freshly observed runtime
state. Required off states are verified: disabling disks requires all managed
HDD mounts and qBittorrent to be gone, and disabling torrents requires
qBittorrent to be stopped. `disks off --wait` is accepted for compatibility.
Read-only `policyctl read` and `status` do not start reconciliation.

Parked disk-disable reconciliation also performs a second stale-mount scan
after shutdown so a USB device that re-enumerates mid-run cannot leave an old
`/dev` source mounted until the next `vanpi-policy.timer` run.

`policyctl migrate` creates a missing policy from legacy `mconf` and
`mconf_last` markers, or rewrites a version 1 policy as version 2. Nothing else
reads those legacy directories.

If the policy file is missing or invalid while parked, reconciliation returns
an error without inferring a mount or unmount request. Ignition-on handling
still stops qBittorrent and spins down disks even when requested policy cannot
be read.

### Ad-hoc removable filesystems

`mount_disks.sh <label>` also mounts an unlisted filesystem LABEL at
`/mnt/<label>` after exact unique discovery and the usual mount safeguards.
Ad-hoc labels do not use PARTLABEL, quarantine, dashboard controls, automatic
reconciliation or HDD spindown; the policy lists still bound those operations.
Use `umount_disks.sh <label>` to sync and ordinarily unmount it; a busy mount
is refused without killing its users. Only a plain empty mount directory is
removed, using `rmdir`. Safe reboot/poweroff deliberately refuses while an
ad-hoc USB/SCSI filesystem remains mounted and tells you to unmount it first.

### Removing the xf-500 Samba share safely

The `xf-500` share is writable by `pi` while the exact filesystem is mounted.
It stays outside managed disk policy. Samba hides `myoverlander` and
`.myoverlander.ext4` at any depth to protect a nested filesystem and its
backing image. The mount check runs on connection. An idle SMB session can
survive an unmount, so close sessions before removing the disk.

1. Save work and eject the share on every client. Check
   `findmnt -R /mnt/xf-500` on the Pi. If the nested mount is present,
   stop it through its owner before proceeding. This repo does not manage it.
2. On the Pi, block reconnects with
   `sudo sh -C -c ': > /run/lock/vanpi-samba-drain/xf-500'`.
   Stop if creation fails. An existing marker belongs to someone else.
3. Check `sudo smbstatus -S`. If an idle session remains after saving work,
   run `sudo smbcontrol smbd close-share xf-500` and check again.
   Only once no client is connected, run `s umount_disks xf-500`.
   Leave a busy disk mounted.
4. After successful unmount, or if abandoning removal with the original disk
   still mounted, clear only the marker you created with
   `sudo unlink /run/lock/vanpi-samba-drain/xf-500`.
   A manual mount does not clear this marker.
