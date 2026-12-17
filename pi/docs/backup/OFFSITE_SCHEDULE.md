# Unattended SMB backups

The optional Pi timer runs **one due source at a time** against one registered,
seeded SMB repository. Each of the four sources is due once a week after its
last **scheduled** success. A source needs a completed backup and a verified
encrypted receipt to advance. A manual command, a locally seeded snapshot,
`systemctl` success, or a partial upload does not advance the schedule.

The timer does not initialize repositories, prune, unlock, repair indexes,
change iCloud settings or restart Tailscale. The existing [on-demand commands](OFFSITE.md)
remain available. The consumer registry's on-demand description predates the
optional timer; the timer uses the same `pi.offsite_backup` consumer, never an
exemption. The native REST receiver is not a scheduled target.

## What permits a transfer

- Require a synchronized Pi clock, ignition off, no deployment fence or manual
  hold, normal cloud priority and no outstanding cloud backup-now request.
  The existing job, upload slot and source locks apply. The readiness check
  can briefly contend for a lock; a busy resource defers work rather than
  waiting under the cloud lock. Borg yields to the local backup window.
- Pin a single known unlimited hotspot. Require current router evidence that
  the expected interface is carrying the full default policy, the associated
  network matches the pin, and the other uplinks cannot carry traffic. An
  antenna still connected to a metered network is not safe merely because the
  hotspot has a higher priority. Established connections can keep using the
  old uplink. Unrecognized interfaces or incomplete evidence mean wait.
- Require fresh metering admission, automatic mode and no override for this
  consumer. An approval for a bounded restore or check cannot authorize an
  upload. While opted in, the same strict network rule applies to manual
  remote backups and resumes for the label. Read-only verification retains
  its normal guard and needs a separate byte budget on a paid connection.
- Require local Tailscale and the configured peer online (or the peer answering
  a TSMP ping, up to three tries, when control lists either offline), `tailscale0` routing,
  matching protected configuration, registered ID and decrypted repository ID.
  A successful ping or open SMB port alone is insufficient.

The readiness check is advisory. The frozen worker repeats admission and
monitors transfers before, during and after restic commands. This is sampled
protection, **not a packet filter**. A switch between probes or while stopping
can still move data. The usual five-second polling interval excludes the time
spent collecting evidence. No rules are added to the router.

## Retries and interruptions

The timer checks five minutes after boot and about 15 minutes after the
preceding service exits. An hourly fallback also checks readiness if the
first trigger was skipped; it cannot bypass the recorded retry time. When no
payload is active, the worker repeats the full admission check once immediately
with fresh evidence and normal probe timeouts after a probe timeout or the strict
guard's `uplink:stale-evidence`, unless a stop is requested. It also retries
`uplink:clientwan-disconnecting` with `clientwan` at 100%, or with a connecting
tracker and an `unreachable` policy. Other transition shapes,
`uplink:clientwan-offline`, other classified collector
exits, and `metered:stale-evidence` are not retried. Readiness shares a 60-second
budget across both passes and won't retry after it runs out.

Only an active transfer in the dedicated `vanpi-offsite-auto.service` or
`vanpi-offsite.service` systemd cgroup can pause for up to two fresh checks and
resumes only on a pass. During an identity-verified transfer the same paused
retry also covers the transition shapes excluded from the idle retry and
`uplink:clientwan-offline`. Settling for five seconds before
the first retry and 15 before the second gives the hotspot time to recover; the
[paused probe timeouts and 90-second window](OFFSITE.md#dashboard-data)
bound the wait below the backend's usual idle timeout. Stop requests are checked
at most one second apart during settling. These units kill remaining cgroup
processes if the supervisor dies. Direct CLI runs interrupt on the first refusal
once a payload is active. Restic, rclone and their descendants produce no new
bytes while paused, though already-queued kernel socket data may still drain.
A fresh verdict does not retroactively cover bytes sent before the pause. SMB
timeouts can still abort a transfer and leave partial packs. Live DSM behavior
has not been verified.

A non-retryable refusal or exhausted retries stop the transfer and release
resources; the next eligible tick starts from a new code snapshot and rechecks
everything. A Tailscale control connection may take 15–17 minutes to
recover. The job does not reset unrelated connections to speed this up.

Unsuccessful attempts back off for 30 minutes, one hour, two hours and then
four hours. Classified `uplink:<reason>` failures use the same backoff as
`uplink:exit`. After a network refusal (`network-refused`) or a stall
(`no-progress`), the next eligible tick tries the uniquely most recently
attempted source first if it is due, is not Time Machine, and the global
failure count is one or two. Tied timestamps keep the ordinary
oldest-attempt-first order. A blocked first choice yields to other due
sources in the same tick; only one attempt starts. At three failures ordinary
rotation resumes, and a verified success resets the failure count. A network
refusal also covers changed registration, password, transport or schedule
checks, so those refusals get the same bounded retry preference. The retry
ledger format is unchanged; rollback needs no state change.

Repeating the upload is not a byte-offset resume. Restic can reuse
indexed data; interrupted uploads can leave unused files and require rereading
or resending data. A crash after receipt publication but before local progress
is saved can cause another backup. Do not automatically remove repository locks,
leftover packs or incomplete snapshots.

A scheduled transfer stops after an hour without increasing processed bytes
or files. The service has a 48-hour outer limit. Time Machine has tighter
limits: the Mac must release its image naturally. The Pi never forces a detach
or disables the Mac's hourly backups. Once capture starts, the existing Samba
gate keeps the share unavailable during the copy. An attempt reserves the week
and has an 18-hour limit; two deadline failures suspend **only Time Machine**.
If handles never close or the upload is too slow, this source may not catch up.
After an unclean shutdown, follow [the gate recovery procedure](OFFSITE.md)
before attempting another capture. Never delete a gate just because it is old.

## Check the result

On the Pi:

```sh
systemctl list-timers --all vanpi-offsite-auto.timer
sudo journalctl -u vanpi-offsite-auto.service -n 40 --no-pager
sudo /home/pi/scripts/backup/offsite_backup.sh dashboard
sudo cat /var/lib/vanpi-offsite/schedule-progress.json
```

A successful service exit means the tick was handled, not necessarily that a
backup completed. Check per-source `last_ok` and `receipt` in the progress
record. The dashboard records individual runs. The independent backup watchdog
checks for invalid state, timer failures, exhausted captures and sources more
than eight days overdue since enablement or the last success. New issues are
grouped; persisting problems get weekly reminders. Normal skips and recorded
interruptions do not trigger per-tick alarms.

Use [manual pause and resume](OFFSITE.md#manual-remote-pause-and-resume) for a
hold across ticks. Resume is an explicit fresh worker, not a timer restart.
To stop automatic starts and then stop a running automatic attempt gracefully:

```sh
sudo systemctl disable --now vanpi-offsite-auto.timer
sudo systemctl stop vanpi-offsite-auto.service
```

Stopping the timer alone does not clear the strict upload policy or change the
private opt-in. Never interrupt local backups or remove lock inodes.

## Opt in, disable or reset

Install with the [guarded backup deployment](DEPLOY_BOOTSTRAP.md), not a
standalone copy or a crontab edit. Neither targeted installer enables this
timer on first install. Confirm the installed units, the registry and the
current SMB target. First complete the remote acceptance steps in
[OFFSITE.md](OFFSITE.md), including a `0.1%` sample and an actual verified
restore with independently compared source and restored SHA-256. Do not run
those tests unbounded on a paid connection.

Use the operator API from `/home/pi/scripts/backup` as root with the same
`BORG_REPO` and `OFFSITE_IGNITION_FLAG` environment as the launcher (source
`backup_conf.sh`, export `OFFSITE_IGNITION_FLAG="$IGNITION_FLAG"`). Start
`/usr/bin/python3 -E -B` there, import `offsite_schedule` and build `cfg`
with `offsite_config.Config.from_environment()`. Use trusted private inputs
in memory, not command arguments, transcripts or shell history:

- `offsite_schedule.enable(cfg, label=label, repo_id=repo_id, ssid=ssid, receipt=receipt, source_sha256=source_sha256, restored_sha256=restored_sha256)`
  checks the latest local evidence, including the receipt ID supplied, and
  binds the schedule to a registration. The operator must verify the two hashes
  and the exact configured unlimited hotspot independently. Do not use the
  current connection as a default. Never print `schedule.json`.
- `offsite_schedule.disable(cfg)` after stopping the units above disables
  strict policy for manual backups and preserves progress. An invalid opt-in
  fails closed; investigate it rather than deleting state to force a run.
- `offsite_schedule.reset_tm_deadlines(cfg)` after stopping the units clears
  only the exhausted deadline count. Use it after resolving the cause. It
  does not clear a hold or cancel the weekly reservation.

These operations require an idle offsite job lock. Do not race an installer.
After opt-in, or after a reset with the opt-in still enabled, run
`sudo systemctl enable --now vanpi-offsite-auto.timer`. Check the next trigger
and the service journal, not just the enable symlink. `offsite_backup.sh
schedule-ready` checks eligibility without a NAS transfer (0 ready, 75 normal
skip; unexpected errors are not normal skips).

For rollback, stop both units as above, confirm no writer, disable the private
opt-in and use a reviewed guarded predecessor deployment. An older manifest
may leave the disabled units behind. Before removing them, verify that the
regular files in `/etc/systemd/system/` named `vanpi-offsite-auto.service` and
`vanpi-offsite-auto.timer` still match the installed revision and have no other
owner or drop-ins; remove only those files and reload systemd. Retain progress,
receipts and repository data. Rolling back cannot undo transfers.
