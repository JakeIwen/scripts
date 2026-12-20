# Weekly Pi recovery copies in iCloud Drive

This job uploads **encrypted copies of the existing Borg repository** directly
from vanpi. Each generation contains its own root/boot backup history, the
Home Assistant SQLite snapshot, and the OpenWrt/UBNT exports already captured
by the local daily job. It excludes external media, EXFAT snapshots, and Mac
Time Machine history. It is not a bootable raw card image. The separate
[Time Machine replication job](TIME_MACHINE_ICLOUD.md) handles the Mac's
encrypted sparsebundle using the same account and uplink safeguards.

The repository was approximately 13.7 GB when configured. Eight weekly copies
would occupy roughly 110 GB at that size; both figures grow with the repository.
Full upload plus download verification transfers about twice one generation's
size. This design trades bandwidth for independent, verifiable recovery copies.

## Schedule and data safety

- A systemd timer checks hourly at :17 plus up to five minutes of jitter,
  in the Pi's local timezone. Work is due seven days after the last
  verified upload. Deferrals retry in subsequent windows; manual login also
  requests the first run immediately.
- Ignition, HDD policy, and the backup lock registry apply: the worker holds
  the `bigboi` disk and both transfer slots through upload and download
  verification, and the
  Borg repository lock only while copying the repository, so local Borg and
  EXFAT backups run alongside an upload ([CONCURRENCY.md](CONCURRENCY.md)).
  There is no total-duration cutoff: healthy transfers may continue beyond four hours.
  A configurable **15-minute no-progress watchdog** stops stalled commands.
  It uses rclone's actual bytes/check/list counters, streamed download bytes,
  or local Borg/rsync process-tree I/O. Elapsed-time/error messages do not count
  as transfer progress. Interactive login is exempt from this watchdog.
- The upload no longer yields to the daily local-backup window: local jobs own
  different resources. If Borg needs the repository while the worker is still
  copying it, Borg waits up to `BORG_REPO_LOCK_WAIT_SECONDS`; if the worker
  needs it while Borg runs, the worker defers to its next hourly timer.
- When freezing a new generation, the latest Pi Borg success must be no more
  than 48 hours old. Resuming an already frozen generation does not require
  another Borg run merely because that source stamp has aged.
- The exact labeled backup disk is verified before use. Staging lives in the
  root-only `icloud-weekly/` directory on that disk, not on the boot SD card.
- `borg with-lock` protects the copy. Transient locks are omitted; the copy
  gets a full Borg data-integrity check and a SHA-256 manifest before publication.
  An unfinished local copy may be refreshed; a manifested generation is frozen.
- Destination: `icloud:VanRecovery/vanpi/weekly/<generation>/`. rclone copies
  immutable data, then downloads and hashes every file. `_COMPLETE.json` is
  published last and read back before recording success.
- Verification checkpoints live in `<generation>/verification.json`, outside
  the uploaded payload. Each file is streamed through SHA-256 and checked
  against the frozen manifest before its checkpoint is atomically saved. A retry
  skips already verified files only when the manifest digest and remote file
  identity/size/modification time still match. Changed metadata invalidates
  the affected checkpoint; remote inventory is checked again before completion.
- Interrupted uploads may restart the current file, but completed uploads are
  skipped. Interrupted verification restarts only the unfinished file; completed
  verification checkpoints survive timeouts, local-backup yields and restarts.
  Weekly generations remain independent full repository copies.
- Retention affects only this job's validated, completed generation directories.
  Eight complete generations are retained. Older completed local staging copies
  are removed only after the corresponding remote retention operation succeeds.
  Unverified remote partials and stale abandoned staging generations are retained
  for inspection, not silently deleted. Repeated stale partials may need cleanup.
  Success is recorded before retention runs, so the worker also records
  `retention_done_for` once retention finishes. A pass that never started, or
  stopped before purging (a dropped route, a reboot), is finished by the next run
  that has nothing pending, instead of waiting for a later copy to verify. A due
  copy runs it first, before claiming staging space, because the leftover
  generation may be what leaves too little headroom; an ordinary failure there is
  logged and the copy continues, while a stop-now condition (pause, ignition,
  priority yield, uplink change, shutdown, rejected login) still ends the run.
  A copy that cannot start claims no pending name. The resume first reads the
  newest generation's `_COMPLETE.json` and refuses, deleting nothing, unless it is
  this job's; this store has no `OWNER.json`. A deferred or refused resume leaves
  success history, the weekly cadence and any Back up now request untouched and
  sends no "verified" alert. It does not recover a local directory left after its
  remote purge finished, or a generation whose `_COMPLETE.json` was removed
  mid-purge: retention no longer lists either one.
- Damaged stage: rsync resumes by size and mtime, so it can keep an unreadable
  file indefinitely. The worker rejects an unpublished copy only when Borg
  reports a repository or archive integrity failure, or the worker encounters
  EIO (an I/O error) while opening, reading, listing, or checking metadata in
  the staged repository. An EIO from Borg, with or without a pathname, triggers
  an independent read sweep: if the sweep reads the stage cleanly, the worker
  keeps it and reports `disk_error`. The same pending stage waits before
  retrying rsync and Borg check until a readable local Borg success stamp is
  newer than the one saved at rsync start (or newer than the sweep itself
  if that baseline was unavailable). Restarting the worker does not bypass
  the wait. A successful stage or a rejection clears it, and it does not apply
  to another generation. An rsync write error also reports `disk_error`.
  Other check failures (including lock errors, warning-only exits, and stops)
  keep the stage.
  Before deleting, the worker saves the rejected generation and count in
  `stage_rejected` as `discarding`. Cleanup stays within the verified backup
  mount, never follows symlinks or crosses nested or bind mounts, and refuses
  a generation with `payload/manifest.json` or `_COMPLETE.json`. If cleanup
  fails or is interrupted, the next admitted run retries only that cleanup
  before doing any more copy or check work. After deletion, including on a
  resumed cleanup, the worker records the rejected generation and reports
  `stage_unreadable` (ntfy “vanpi backup disk read error”) or `stage_check_failed`
  before clearing `pending`. An attempt that waits without claiming a
  generation does not use the last verified generation's name.
  A first rejection with a known Borg success stamp can restage at the next
  due run. From the second rejection in a row, the worker waits for a newer
  stamp than the one saved at rsync start. If that baseline was unavailable,
  even the first rejection waits for a readable stamp newer than the rejection
  time. The replacement inherits a Pi iCloud priority override only if it
  still names the rejected generation; a newer operator selection is left
  alone. A verified replacement releases that override and clears the rejection.
- Leftover-generation audit: once a week, on a not-due run with nothing pending
  and `retention_done_for` current, the worker lists the remote read-only
  (`lsjson`/`cat` only; no mount, no delete) and treats every directory that is
  not one of this job's complete generations (own `_COMPLETE.json`) as stray,
  for example an abandoned upload or a half-purged generation. It records
  `orphan_audit` in `state.json` (`checked_at`, `generation`,
  `stray_generations`, `unreferenced_objects` and `unreferenced_bytes` counting
  the files inside the strays, `error`) and, above 5 GiB, sends one alert,
  "vanpi iCloud leftover files". It never changes the job's phase, `last_error`
  or attempt history; a deferral skips it silently, and a failed audit logs one
  stderr line, records `error` and retries after a day. To act on an alert,
  inspect the listed directories with `rclone lsjson` and remove an abandoned one
  yourself (`rclone purge`); the audit never does.
- Copied repositories retain the original encryption key/identity. Treat them
  as restore sources; do not independently create/prune/recreate Borg archives
  in a copy while the original repository is in use.

## Dashboard progress and history

The Backups header's **Backup priority** gear opens a separate dialog. Normal
schedule lets either iCloud job claim both directions. **Mac iCloud until verified**
or **Pi iCloud until verified** gives that iCloud job priority for that
pending/due recovery point; the other cloud job waits for its next eligible start.
Local Borg, EXFAT and clone jobs are never held back by this setting.
The selected cloud is resumed, but the other jobs' manual pause records are not
changed. The menu shows their backup freshness. A current cloud copy cannot
reserve priority for an entire future week; a new Pi capture also requires a
fresh Borg source before it can reserve priority.

The root-private `/var/lib/vanpi-backup-priority/priority.json` override survives
reboots and clears effectively when the selected recovery point is verified.
The worker/minute timer latches completion so later generations cannot reactivate
an old override. Choose **Normal schedule** to cancel it. Existing cloud switching
refuses to conflict with the selected priority; change priority in the menu first.
Ignition, storage policy, mount identity, network-path and Starlink checks still
apply. This setting never force-releases any backup lock.

The same dialog offers a separate, explicit **Stop current Mac backup for
capture** action. It is available only with a fresh capable Mac coordinator and
when a frozen capture is needed. Permission expires after 30 minutes and is
consumed once against a live worker's capture nonce. The Mac validates its active
destination before stopping; normal idle/detach/Samba checks still gate capture.
It never disables automatic Time Machine scheduling. The action is unnecessary
and disabled while a completed frozen copy is uploading. See the
[Mac coordinator installation](TIME_MACHINE_ICLOUD.md#installation-and-recovery).

The Backups tile and pane include **Pi offsite · iCloud**. Running means a live
systemd worker exists; a saved `uploading` phase without that worker is reported
as interrupted, not running. Paused attempts show their last saved progress and
a safe explanation, plus the next timer check. A timer check is not a promised
start time: the uplink, disk policy and both transfer slots still apply.

Failed, interrupted and sign-in attempts have a clickable **details** link in
both cloud cards and their histories. The popup shows the selected attempt's
timing, stage and recognized service-journal failure reasons with explanations.
The read-only endpoint accepts only a known job and retained attempt ID; it reads
at most 200 journal records from that attempt's time range with a five-second
timeout. It never publishes arbitrary journal text, credentials or provider
responses. Missing/rotated logs and older errors without a recorded cause are
identified explicitly. Opening or retrying the popup does not resume a backup.

Both cloud cards offer **Resume now** and **Pause for** (15/30 minutes,
1/4/12/24 hours, seven days, or indefinitely). Each has its own root-private `pause.json`;
pausing Pi recovery does not pause Time Machine replication. Stops are graceful,
and existing uploaded files and verification checkpoints are retained. Pending
Pi generations continue after a long pause even when older than the weekly
interval. Resume queues behind the other cloud job (or a restore) and checks each minute
until the worker holds both slots. An active offsite job alone does not prove
which transfer slot is occupied.

**Run this instead** pauses the other cloud job indefinitely and queues the
selected job. Both control records are locked before either changes; a concurrent
control is rejected without partial intents. The peer receives a graceful stop
before the selected service receives a start request. No backup lock
is ever deleted, replaced or forcibly unlocked, and local jobs are never stopped.
If stopping is delayed, the selected job remains queued for the minute timer.
The other cloud job stays paused until explicitly resumed. `paused_until` is a
timestamp for timed holds/queued resumes, or the literal `indefinite`; old readers
reject the latter rather than accidentally expiring the hold.

`icloud_backup_control.py` and `time_machine_icloud_control.py` are fixed CLI
entry points backed by `cloud_backup_control.py`. Their separate `*-resume.timer`
units enforce durable deadlines across reboots. All ignition, disk, local-backup
priority, image-consistency and uplink checks still apply after manual resume.

- Upload progress is an **estimate**: matching-size objects already on iCloud
  plus bytes sent by this attempt. Retries may inflate it; 100% is not proof of
  a restorable copy. Download verification is displayed separately, counting only
  files whose complete SHA-256 check has passed. The current file's downloaded
  bytes are shown separately and credited only when it passes.
- Upload time remaining is estimated from remaining bytes and a fresh positive
  upload rate; it excludes download verification and is hidden for paused,
  stalled, stale or non-uploading jobs. The pane shows the worker phase, heartbeat freshness,
  byte/file counters, last verified recovery point, next eligibility check,
  weekly cadence and retention. An unverified first copy is explicitly warned.
- Cloud rows on the tile highlight manual pauses and safety deferrals in amber;
  failed/interrupted jobs and stalled transfers in red. Stalled means a live,
  fresh upload or verification worker reports at least two minutes without
  progress. Stale progress is labeled separately; it does not prove a stall.
- Root-private `history.json` retains the latest 100 attempts and 52 historical
  verification successes. Tracking starts with the first run after this feature
  is deployed; earlier attempts remain in the systemd journal. History is not
  a cloud inventory: retention may already have removed older successful copies.
- `icloud_status.py` is a fixed read-only helper called by the dashboard. It
  reads local root-private status and systemd metadata only, exports safe reasons
  and numeric counters, and never reads Apple credentials. Dashboard polling
  does not contact iCloud, inspect the router, mount disks or start jobs. The
  pane polls every 2.5 seconds while backups run, otherwise every 10 seconds;
  worker counters normally update every five seconds plus uplink-probe latency.
- Local Borg and EXFAT jobs, and the dashboard's **Run now** and **Clone now**,
  stay available while a cloud worker runs; only the Borg repository and the
  two transfer slots are exclusive (see `CONCURRENCY.md`). The cloud controls are
  the **Resume now**, **Pause for**, priority and Mac-stop actions described above.

Read the same safe status directly on the Pi:

```sh
sudo /usr/bin/python3 /home/pi/scripts/backup/icloud_status.py
```

## Starlink exclusion

The job inspects the router's selected IPv4 policy and every selected member.
For the antenna path it reads the actual UBNT association. For wireless client
uplinks it reads the router's actual station SSID. Only the van's own Starlink
SSID blocks, matched exactly by `connectivity_status.is_starlink_ssid`
(`STARLINK_SSID`, now `denlink`); other networks named Starlink are allowed. A mixed policy containing Starlink is also
blocked; a non-Starlink selected hotspot is allowed even if a standby antenna
is associated with Starlink.

Unknown/stale evidence, unknown policy members, additional source routing rules,
unexpected Pi gateways/interfaces, and VPN exit routes defer the job. Rename the
Starlink SSID only after updating `STARLINK_SSID` in `pi/scripts/connectivity_status.py`
and deploying it; the Codex update job reads the same judgment from the uplink evidence.

Each rclone operation binds to the verified Pi IPv4 address and ignores proxy
environment overrides. The route is checked before every cloud operation and
every five seconds during it, including retries, verification, and retention.
The client is paused during the inspection, then terminated if evidence
indicates Starlink or another metered uplink, is unknown, or shows any
route/association change. An unknown verdict holds the job for
`uplink_unknown_grace_seconds` (default 90) with no client running, then
restarts the command if the uplink is verified again; see the uplink section of
`TIME_MACHINE_ICLOUD.md`, which both workers share. Restarting even for
an allowed route change prevents an existing connection from remaining pinned
to the old uplink through connection tracking. This is a polling guard: it cannot guarantee zero bytes
in flight during an abrupt uplink switch. Detection includes the sampling gap
and probe latency. It does not modify router routing/firewalls, and does not
control another device's independent iCloud downloads.

## Authentication

rclone 1.75.1 was installed from the official Linux arm64 release after SHA-256
verification. iCloud Drive support requires the regular Apple account password
and 2FA, not an app-specific password. Tokens typically need renewal around
30 days. Credentials are confined to a root-owned mode-0600 file,
`/root/.config/rclone/vanpi-icloud.conf`; rclone password obscuring is not
encryption. Never put credentials in Git, logs, chat, or command arguments.

Run from a private Terminal session:

```sh
ssh -t pi@vanpi 'sudo /bin/bash /home/pi/scripts/backup/icloud_backup.sh --login'
```

In rclone's interactive menu, create a remote named **icloud**, type
**iclouddrive**, service **drive**. Enter your Apple credentials and approve 2FA
privately. Save, then quit the menu. The helper performs a tiny upload/download
canary, removes that canary, and requests the initial backup. For an existing
authenticated remote, the same helper invokes rclone's reconnect flow directly
and repeats the canary. No weekly transfer runs before the first canary succeeds.

If setup saves credentials but the cloud test fails, do not treat the saved
cookies/token as proof of a usable session. The helper reports recognized Apple
authentication errors without printing cookies or server response bodies.
"Trust token expired" can mean Apple requests fresh 2FA, even after recent setup;
it is not proof that 30 days elapsed. A recorded authentication failure defers
weekly retries until the login helper completes its cloud test successfully.
If the same failure happens immediately after entering a valid 2FA code, check
iCloud Drive in a browser for an account approval or updated-terms prompt before
repeating authentication. The missing-web-session-cookie failure has been
[reported upstream](https://github.com/rclone/rclone/issues/9658), including
cases involving pending terms and disabled web access; neither cause should be
assumed solely from the error text.

On macOS, open the account check with:

```sh
/usr/bin/open https://www.icloud.com/iclouddrive
```

Account terms and web access are user decisions; the backup script does not
accept terms or change Apple security settings. On iOS 26.4+, web access is under
Settings → your name → iCloud → icloud.com → Allow Data Access. On earlier iOS,
the toggle is Access iCloud Data on the Web. There is no supported CLI toggle;
see [Apple's web-access instructions](https://support.apple.com/102630).

Retry just the test, without requesting another login, with:

```sh
ssh pi@vanpi 'sudo /bin/bash /home/pi/scripts/backup/icloud_backup.sh --verify-login'
```

Before relying on recovery, keep the Borg passphrase and Apple account recovery
material somewhere accessible after loss of every van device. The Borg
passphrase stored inside an encrypted backup cannot unlock that backup.

## Settings, status, and recovery

Defaults live in `pi/configs/icloud-backup.json`. The active root-only file is
`/etc/vanpi-icloud-backup.json`; deployment adds missing defaults while preserving
existing settings. `no_progress_timeout_seconds` defaults to 900. The former
`local_backup_window_*` settings are ignored.

```sh
ssh pi@vanpi 'sudo /bin/bash /home/pi/scripts/backup/icloud_backup.sh --preflight'
ssh pi@vanpi 'sudo /bin/bash /home/pi/scripts/backup/icloud_backup.sh --status'
ssh pi@vanpi 'systemctl list-timers vanpi-icloud-backup.timer --all'
ssh pi@vanpi 'sudo journalctl -u vanpi-icloud-backup.service -n 40 --no-pager'
```

Status is `/var/lib/vanpi-icloud-backup/state.json`, with active transfer counters,
verification file/byte totals and current-file progress. Upload `command_bytes`
counts this attempt's traffic, not previously uploaded files. Stale errors are
cleared when a new attempt begins. Login/transfer problems notify through the
existing backup ntfy mechanism. Consecutive notices with the same title are
limited to once per day; a previous failure does not suppress the later
verified-success notice.
Recognized expired-session responses, including Apple's `Invalid global session`,
raise a shared sign-in warning on both cloud cards. The ntfy login notice and
dashboard warning include the exact Mac Terminal SSH command for renewing the
login privately. The authentication gate prevents further cloud requests until
the login helper's canary succeeds; local backups continue normally.
`last_success_at` requires verified remote data, not just a queued upload.

Restore only a generation with a valid `_COMPLETE.json`. Download its entire
directory and follow its `RESTORE.txt`, including manifest checks and Borg data
verification. Use the [recovery playbook](RESTORE.md) for replacement Pi storage
and hardware. A full restore/boot test is still required before declaring the
offsite recovery plan proven.

Deploy scripts, configuration defaults and units with:

```sh
/bin/bash /Users/jacobr/dev/scripts/pi/deploy_icloud_backup.sh
```

The installer requires a verified iCloud-capable rclone at `/usr/local/bin/rclone`
and refuses to update code during an active/activating offsite run. It preserves settings
and credentials and enables the timer, not an immediate unauthenticated upload.

References: [rclone iCloud authentication](https://rclone.org/iclouddrive/),
[Borg locked repository copies](https://borgbackup.readthedocs.io/en/1.2-maint/usage/lock.html),
[rclone download verification](https://rclone.org/commands/rclone_check/).
