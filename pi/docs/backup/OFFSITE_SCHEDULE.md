# Unattended SMB backups

The optional Pi timer runs **one due source at a time** against one registered,
seeded SMB repository. Each of the four sources is due once a week after its
last **scheduled** success. A source needs a completed backup and a verified
encrypted receipt to advance. A manual command, a locally seeded snapshot,
`systemctl` success, or a partial upload does not advance the schedule.

The timer never initializes, prunes, unlocks or repairs remote repositories.
It does not change iCloud settings or restart Tailscale. The existing [on-demand commands](OFFSITE.md)
remain available. The consumer registry's on-demand description predates the
optional timer; the timer uses the same `pi.offsite_backup` consumer, never an
exemption. The native REST receiver is not a scheduled target.

## Source controls

In **Backups → Offsite NAS**, each source has its own controls for the
registered remote schedule. They do not control a local seed or a restore.

- **Run Now** clears that source's hold and requests a backup at the next
  eligible opportunity. It skips the weekly wait, including a successful
  Time Machine capture's weekly reservation, **not** the crash reservation,
  deadline gap, suspension, global retry floor or any admission check below.
  It never interrupts a peer or starts a second upload. Except for the staged fault rotation below, eligible Time Machine
  comes first, then requests awaiting their first attempt, then the normal
  rotation. Repeated requests coalesce until the scheduled worker saves a new
  verified receipt. After the first attempt, an unfulfilled request stays due
  but follows ordinary retry ordering so a broken source can't starve peers.
  `not_before` is a lower bound; the timer, other jobs or network can add time.
- **Pause** cancels that source's pending request, holds future remote backups
  of that source and asks a running single-source upload to stop cooperatively.
  Use the arrow for a duration (requires a synchronized clock). Otherwise the
  hold lasts until cleared. A multi-source plan cannot be stopped one source
  at a time: use the separate target-wide pause for that plan. A clean source
  pause restores the previous failure count and sets a one-minute retry floor.
  An older worker already running at upgrade uses its own ordinary pause
  backoff of 30 minutes to four hours instead.
- **Resume schedule** or **Cancel request** returns the source to normal timing.
  Neither clears the target-wide hold. Target Resume cannot launch a selection
  that contains a held source. Ordinarily it runs the last plan, not the scheduler;
  a pending staged Time Machine capture is an exception described below.

The schedule has one bounded, private `schedule-controls.json` in the offsite
state directory, not a growing queue. It holds four records and their shared
revision. A request names the scheduled receipt at request time (or `none`);
only while it still matches is work pending. The dashboard reads the effective
state, not this file. The watchdog distinguishes a deliberate indefinite hold
from a stale backup and flags invalid state.

### Operator recovery

After a dashboard rollback, source holds and requests still apply. On the Pi,
read `source_controls` from `dashboard` again **before each change**. Check
`label` and `plan`. To clear one source's hold or request, set `label`,
`control_revision` and `revision` from that object, and `source` to `exfat512`,
`borg`, `time-machine` or `movingparts`:

```sh
backup=/home/pi/scripts/backup/offsite_backup.sh
sudo "$backup" dashboard | jq .source_controls
sudo "$backup" source-control --remote --label "$label" \
  --revision "$control_revision" --source-revision "$revision" \
  --source "$source" --action resume
```

For an early backup use `--action run-now` instead. For a hold use `--action
pause --minutes indefinite` or replace `indefinite` with 15, 30, 60, 240, 720,
1440 or 10080. Check the export again after any uncertain response; do not
replay the command automatically.

If the enabled schedule has no `source_controls`, check the watchdog, clock,
registration, control and progress records before attempting a change. Stop
automatic starts and wait for both job locks to be idle before recovery. Keep
a private copy of the affected records. Restore only a known-good matching
record with its original root ownership and mode 0600, after reconciling holds
and requests with the operator. If no good copy exists, leave scheduling off
unless the operator explicitly approves discarding all four source requests
and holds. For that reset, keep the timer off, quiesce manual starts, verify
registration and the disabled schedule, and hold `operator_lock(cfg)` then
`control_lock(cfg)`. Archive the original private record off the SD card,
then move only the verified regular `schedule-controls.json` out of service.
An absent file means empty intent. Preserve the target-wide control, history
and progress ledger. Verify the four empty rows after opt-in, restore any
required holds and only then restart the timer. Never reset to force admission.

## What permits a transfer

- Require a synchronized Pi clock, ignition off, no deployment fence or manual
  hold, normal cloud priority and no outstanding cloud backup-now request.
  The existing job, upload slot and source locks apply. The readiness check
  can briefly contend for a lock; a busy resource defers work rather than
  waiting under the cloud lock. Borg yields to the local backup window.
- Require fresh proof for every uplink that could carry traffic. IPv4
  `balanced` can use any combination of `wan`, `clientwan`, and `lifiwan`
  with positive shares totaling 100%. `starwan` must be down and unselected,
  even if its network is not listed as metered. A selected antenna must report
  one valid associated AP, with its driver SSID matching its configured target.
  Every selected or up router station must be associated to a verified SSID.
  Outside the window a non-selected antenna may be up only with its tracker
  offline and its radio proven unassociated. Established flows can keep using an uplink outside the
  current policy, so an up standby station must also pass its identity check.
  By default none of the associated networks may be in the live metered SSID
  list. Only the [Starlink upload window](#starlink-upload-window) below can
  authorize a listed network for scheduled uploads.
  The guard rechecks metering policy after the last network probe. An observed
  association newly listed as metered stops the transfer. Other SSID list edits
  during a pass stop it with `metered-status:changed`; unrelated approval expiry
  does not invalidate the pass.
  Any unlisted SSID that passes these checks is treated as unmetered; add
  paid networks to the list with `vanpi-metered edit-ssids`.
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

## Starlink upload window

Only with explicit authorization, use the [root operator session](#opt-in-disable-or-reset)
with the registered schedule enabled and clock synchronized. Compute the absolute
Unix expiry in the operator's intended time zone. Run
`offsite_schedule.grant_upload_window(cfg, until=expiry_epoch)` once. It refuses
an expiry more than 24 hours away or within the two-minute stop margin, a second
live grant, or malformed state. The single private `upload-window.json` record
is bound to this schedule, repository and Pi boot. Read it via
`offsite_schedule.active_upload_window(cfg, offsite_schedule.load_schedule(cfg))`;
`None` means no usable permission. Do not print the schedule or network names.

Only scheduled uploads (including Run Now) and their readiness checks can use
this grant. It neither switches networks nor sets a byte limit. A worker frozen
before support was installed still applies the old rule; let it finish or stop
naturally. Manual commands, restores, other consumers, the metered list and
cloud policy are unchanged. A normal metering approval is **not** a grant.

A verified selected Starlink association on `wan`, `clientwan` or `lifiwan`
can share a route with verified unmetered members. During a grant only, the
internal `--offsite-upload-window` probe also permits checking an online,
unselected `wan` when selected shares total 100%. That standby must prove a
connected, listed Starlink association with the same driver/target checks as
a selected antenna. This does not change route selection. Other metered
associations, including standby router stations, and an up or selected
`starwan` still block. For selected Starlink, the live metering CLI must report
exactly its cost hold after checking all evidence (`shared/metered/admission.py`
returns unknowns before cost). With Starlink only on standby, the CLI must
report unmetered selected routes.
Ordinary approval, forced mode, exemption, stale data and unknown identity
cannot authorize it. The guard rereads the full metered list and the grant
before admitting or resuming the payload.

Both elapsed time since issue (including suspend) and wall time bound use.
Paid passes stop being authorized two minutes before expiry to allow for the
sampled guard and shutdown; there is no packet-level cutoff. Reboot, loss of
clock synchronization or unreadable state denies the exception. Default admission then applies: an online
standby antenna blocks even if the selected path is unmetered. Revoke early with
`offsite_schedule.revoke_upload_window(cfg)`; this writes an inert `null`
under the control lock and does not require a good clock. Revoke **before**
disabling or downgrading: re-enabling the same schedule preserves its original
`enabled_at` and could reuse an unexpired grant. Expiry needs no cleanup job.

## Retries and interruptions

The timer wakes five minutes after boot and about one minute after the preceding
service exits (five-second timer accuracy). The hourly fallback wakes the same
service if a startup condition leaves no inactive transition. The managed Bash
condition skips without launching Python while the root-owned
`/run/vanpi-offsite/next-check` stamp is valid and in the future. A network wait
or ignition skip sets it one minute ahead; other skips set it 15 minutes ahead,
or at an earlier future ledger floor when not due or in backoff. A passing
condition clears it so the first tick after the worker exits checks again. A
missing or invalid stamp runs the full check; it never bypasses admission.
`schedule-ready` is read-only.

When no payload is active, the worker repeats the full admission check once immediately
with fresh evidence and normal probe timeouts after a probe timeout or the strict
guard's `uplink:stale-evidence`, unless a stop is requested. An inner antenna SSH
timeout counts as `antenna:timeout`; if standby antenna SSH fails while a
station outage already rules out admission, that outage remains the reason. It also retries
`uplink:clientwan-disconnecting` with `clientwan` at 100%, or with a connecting
tracker and an `unreachable` policy. Other transition shapes,
`uplink:clientwan-offline`, `uplink:uplink-offline`, other classified collector
exits, and `metered:stale-evidence` are not retried. Readiness shares a 60-second
budget across both passes and won't retry after it runs out.

Only an active transfer in the dedicated `vanpi-offsite-auto.service` or
`vanpi-offsite.service` systemd cgroup can pause for fresh checks and resumes
only on an in-budget pass. During an identity-verified transfer the same paused
retry also covers the transition shapes excluded from the idle retry and
`uplink:clientwan-offline` and `uplink:uplink-offline`. A known metered route
(`uplink:metered-uplink`) stops the transfer, even during the first paused check
and even if another member is offline. The waits are five seconds before the first retry,
ten before the second, then 15 between checks while the latest refusal is still
retryable. The [paused probe timeouts and 240-second window](OFFSITE.md#dashboard-data)
bound the pause from before proof that the payload stopped. Stop requests are checked
at most one second apart during settling. These units kill remaining cgroup
processes if the supervisor dies. Direct CLI runs interrupt on the first refusal
once a payload is active. Restic, rclone and their descendants produce no new
bytes while paused, though already-queued kernel socket data may still drain.
A fresh verdict does not retroactively cover bytes sent before the pause. SMB
timeouts can still abort a transfer and leave partial packs. Live DSM behavior
has not been verified.

A non-retryable refusal or exhausted retries stop the transfer and release
resources; the next eligible tick starts from a new code snapshot and rechecks
everything. A sealed staged Time Machine capture is retained for that retry;
it does not need a new live-image capture. A Tailscale control connection may take 15–17 minutes to
recover. The job does not reset unrelated connections to speed this up.

A crash retains the backoff recorded when the attempt began. Faults back off
for 30 minutes, one hour, two hours and then four hours. A verified success
resets the failure count and keeps the 15-minute floor. An ignition stop or
network refusal (`network-refused`) restores the pre-attempt failure count and
sets a one-minute retry floor. An ignition stop does not earn sticky retry
priority, and no attempt can start while ignition is on. Only the following
stage/reason pairs are network waits:

| Stage | Reasons |
|---|---|
| `uplink` | `timeout`, `stale-evidence`, `clientwan-disconnecting`, `clientwan-offline`, `uplink-offline`, `metered-uplink`, `policy-rejected`, `local-route-failed`, `router-ssh-timeout`, `router-ssh-failed` |
| `metered` | `timeout`, `stale-evidence`, `incomplete-default-policy`, `uplink-offline`, `identity-unknown`, `policy-hold`, `incomplete-evidence`, `router-unreachable` |
| `metered-status` | `timeout`, `changed` |
| `tailscale-status` | `timeout`, `backend-not-running`, `peer-missing`, `peer-offline`, `self-offline`, `self-and-peer-offline` |
| `tailscale-ping` | `timeout` |
| `route` | `timeout`, `wrong-device` |
| `antenna` | `timeout` |

A ping that exits unsuccessfully retains the corresponding Tailscale offline
reason. Other bracketed refusals count as faults. In particular, an enforced
override (`metered-status:invalid-response`) or an unlisted but associated offline-tracked
standby antenna (`antenna:exit`) can wait through backoff. An online standby
that fails the window-specific proof still gets `uplink:policy-rejected`
(`wan-not-tracked-offline`) or `uplink:metered-uplink` for another listed
network, both one-minute network waits. `metered:incomplete-evidence-or-invalid-policy`
is a fault because it also covers unreadable or invalid local policy.
`uplink:policy-rejected` is intentionally retried even when caused by a malformed
router report; the journal prints `offsite: router policy check failed: <token>`.
`tailscale-status:backend-not-running` (including `NeedsLogin` and `NeedsMachineAuth`),
`tailscale-status:peer-missing`, and `route:wrong-device` can persist after a
configuration change. They are still rechecked each minute as network waits;
none permits a transfer. A recorded cleanup error uses fault backoff even
after a network interruption or ignition stop; harmless cleanup notes do not
change the result.
These classifications never decide whether a paused payload can resume.

Time Machine normally goes first when eligible. After a staged failure, stall
or crash, the next check after backoff prefers a due peer for one turn.
If no peer is available it still retries the stage. Within each priority group of other
sources, the next eligible tick prefers the uniquely most recently attempted
source if it is due and has either stalled (`no-progress`) with one or two
failures, or had no more than two consecutive network refusals for that source.
The private `schedule-network.json` sidecar records those refusals separately;
its counter saturates at three. A missing or stale hint, a tie, or three
refusals restores ordinary oldest-attempt-first rotation. A blocked first
choice yields to other due sources in the same tick; only one attempt starts.
A link that repeatedly passes admission then drops may restart a run every
minute. The bound limits priority, not how often a run is attempted.

Repeating the upload is not a byte-offset resume. Restic can reuse
indexed data; interrupted uploads can leave unused files and require rereading
or resending data. A crash after receipt publication but before local progress
is saved can cause another backup. Do not automatically remove remote locks,
leftover packs or incomplete snapshots. The [local staging lock rule](#local-staging-locks)
does not apply to remote repositories. `restic:repository-locked` is a run
cause, not a separate schedule state or alert. Normal fault backoff and
watchdog alerts apply; see
[manual lock recovery](OFFSITE_NAS.md#completion-and-recovery).

A scheduled transfer stops after an hour without increasing processed bytes
or files. The service has a 48-hour outer limit. Time Machine has tighter
limits: the Mac must release its image naturally. The Pi never forces a detach
or disables the Mac's hourly backups. For the direct path, the Samba gate
keeps the share unavailable throughout the copy and capture reserves the week
in case the worker crashes without recording an outcome. For the staged path,
the gate is held only for the local capture; a two-hour crash floor replaces
the weekly reservation and is cleared after sealing. A recorded early stop
uses the one-minute network or ignition floor, or the ordinary fault backoff.
An attempt that reaches the 18-hour deadline waits at least two hours so the
Mac can run its own hourly backups. Only deadlines without increasing processed bytes or files count
toward suspension. Two such deadlines suspend **only Time Machine** until an
operator resets the count; a verified Time Machine success also clears it.
If handles never close, this source cannot start.
After an unclean shutdown, follow [the gate recovery procedure](OFFSITE.md)
before attempting another capture. Never delete a gate just because it is old.

## Staged Time Machine capture

Staging is a separate opt-in for the registered scheduled SMB target, including
Run Now. Manual one-shots and local seeds retain their direct path. Initial
admission still requires the normal locks, ignition, network policy and verified
remote identity; the remote is checked again before copying. Local maintenance
runs before quiescing the image. The worker captures a verified, quiesced image
into a private local restic repository on `bigboi`, releases the Samba gate
and source disk, syncs and seals the snapshot, then copies it to the NAS. A verified
remote snapshot and read-back receipt are required for success. A retry after
sealing uses that same capture; an interrupted unsealed capture must be made
again. Copy retries reuse indexed data, not a byte offset, and may resend data.
The retained successful local snapshot is the next capture's parent.

Capture, copy and receipt are separate phases. Copy's initial and per-attempt
missing-byte estimates may be unavailable or rounded; transfer bytes measure
transport activity, not verified delivery. Processed logical bytes are not NAS
bytes added. The 18-hour attempt limit, two-hour deadline gap and one-hour
no-progress rule still apply. After verified receipt, weekly due age is measured
from the capture start, not receipt time; a delayed receipt can leave another
capture due at the next normal tick. Receipt and history retain completion time.
Run Now is satisfied by the pending capture's new receipt, not a second capture.

The image inventory is limited to 900 GiB; the local store is limited to
980 GiB, with 200 GiB free reserved and additional safety and repack headroom.
Space is checked before and during capture. A proven numeric capacity refusal
in unsealed preparation or capture ends the attempt with ordinary fault backoff
and records a persistent capacity warning. After that, eligible scheduled work
uses the direct path until an explicitly approved reset; it must hold the live
image gate for the transfer again. Missing or unsafe disks, I/O failures, policy
refusals and corrupt state do not authorize fallback, and a sealed pending
capture is never bypassed. The watchdog repeats the capacity warning weekly.

A pending staged capture blocks an entire direct remote manual selection that
includes Time Machine for that label. Check the scheduled stage before using
`offsite_tm_refresh.zsh --remote`, which detaches the Mac first. Target Resume
still verifies and clears its hold, but a matching pending staged capture is
left to the next eligible scheduled check rather than launching a direct pass.
A disabled or retargeted schedule with a retained active stage blocks manual
Time Machine and target Resume plans containing it until the original schedule
is restored or the operator resolves the stage. Other manual selections are
unaffected. Pausing a source cancels Run Now even after sealing. On resume,
weekly timing applies again; use Run Now again to finish early. A copy-phase
deadline keeps the same two-hour gap even though the Mac is no longer gated.

### Local staging locks

A killed copy can leave a shared restic lock on its local source. Other reads
can succeed until the next capture needs exclusive maintenance. A killed
maintenance command can itself leave an exclusive lock. Recovery is limited
to scheduled preparation of the verified, private `bigboi` stage. Never expose
this store to other hosts, other PID namespaces or writers outside the
`job-offsite` lock. This proof would not work on a shared repository.

Before retention, the worker checks the exclusive job and shared disk holds,
mount, checkpoint, marker and local repository identity. It authenticates each
lock with the pinned local restic, checks its file hash, ownership and exact
record shape, and requires the local host and user, a dead PID in the host
namespace and at least 30 minutes of age by both record and file. It checks
all locks before removing any. Each removal rechecks the remaining inventory,
owner absence and file identity, then flushes the directory. An interruption
can leave a smaller set for the next attempt. The journal reports a count
when possible. The usual lock-taking commands still have to succeed.

A young lock can age into eligibility. A reused PID may require operator
investigation: the worker refuses the whole batch while that PID exists,
even if the new process is unrelated. Never kill a process to clear a lock.
Investigate if a lock cannot be proved abandoned, the inventory exceeds 256,
or an interrupted write left restic temporaries or a mode-0600 lock instead
of the finished mode-0400 file. Retrying alone will not fix those files.
Recovery never removes those files or establishes data integrity. Check for
blockers before an approved manual reset: reset does not run this recovery,
and a blocked reset requires operator intervention. Never bypass a refusal by
removing live locks or discarding a pending stage.

### Staging opt-in and recovery

After the guarded provider and dashboard releases are installed, use the same
root operator Python session and `cfg` described in [Opt in](#opt-in-disable-or-reset)
to call `offsite_schedule.enable_tm_stage(cfg)` against the enabled registered
schedule. It only sets the bound flag; a direct worker already running may
finish normally. It does not itself start or convert a capture.

First initialization uses a private `bootstrap.<nonce>` inside the marked
staging directory. Before the local ID is recorded, retry or confirmed reset
can remove only the checked init config and key files there (including restic
init temporaries), never snapshot, index or pack data. After the ID is durable,
retry verifies and publishes the same empty repository instead of starting over.
A published repository with no recorded identity, foreign entries, an unmarked
root or inconsistent state fails closed; other due sources remain eligible.
The daily watchdog flags an unreadable or inconsistent private JSON checkpoint
separately. It does not mount or inspect the staging disk: on-disk faults such
as foreign files appear in failed attempts and the ordinary overdue alert.
If the clock moves behind the capture timestamp, verification refuses until
the clock catches up; do not change the saved time.

Power loss or SIGKILL during the first directory creation can leave no valid
owner marker. Do not adopt it. With explicit operator approval, parked, paused,
under the same maintenance and disk locks as reset, check the exact `bigboi`
mount, no nested mounts, a preparing checkpoint with no local ID, and a real
root-owned mode-0700 `.vanpi-tm-stage` on that mount. Only if verified empty
may the directory be removed with `rmdir` before retry. If the sole entry is
a partial private `owner.json`, preserve the directory by moving it aside to
a new, unused sibling on the verified mount without overwriting anything.
With a valid marker or any other contents, stop and investigate instead.

Reset discards the local staged payload and pending capture, not NAS backups,
receipts, the schedule ledger or iCloud data. It requires an explicit operator
decision and approval. Stop automatic starts, pause the original target (or
disable the schedule), quiesce workers and verify both job locks are idle.
Read the current store nonce from the root-private `tm-stage.json`; do not use
a stale or guessed value. The guarded command is
`offsite_backup.sh tm-stage-reset --confirm <store nonce>` as root, through the
normal launcher. It checks the nonce, parking, locks, original binding and exact
mounted store, journals reset, and prunes only the verified local repository.
An interrupted reset remains fail-closed; wrong identity or corrupt state needs
investigation, not manual deletion. Reset clears the opt-in and capacity flag;
re-enable staging deliberately after resolving capacity and verifying the same
binding. For a changed target, keep the schedule paused and arrange a reviewed
move of the verified empty stage aside before enabling against the new target.

Before downgrading, pause and quiesce, decide explicitly whether a pending
capture may be discarded, and perform the approved reset on the current guarded
release before installing the predecessor. Older code cannot understand a
retained stage. Never reset or downgrade merely to bypass an unsafe state.

## Check the result

On the Pi:

```sh
systemctl list-timers --all vanpi-offsite-auto.timer
systemctl show vanpi-offsite-auto.timer -p TimersMonotonic
sudo journalctl -u vanpi-offsite-auto.service -n 40 --no-pager
sudo /home/pi/scripts/backup/offsite_backup.sh dashboard
sudo cat /var/lib/vanpi-offsite/schedule-progress.json
sudo cat /run/vanpi-offsite/next-check  # absent after a passing condition
```

When nothing is due, expect minute gate skips without Python and a full
condition about every 15 minutes. During a network wait, expect the next full
condition around one minute later.

A successful service exit means the tick was handled, not necessarily that a
backup completed. Check per-source `last_ok` and `receipt` in the progress
record. The dashboard records individual runs. The independent backup watchdog
checks for invalid state, timer failures, exhausted captures and sources more
than eight days overdue since enablement or the last success. New issues are
grouped; persisting problems get weekly reminders. Normal skips and recorded
interruptions do not trigger per-tick alarms.

Use [manual pause and resume](OFFSITE.md#manual-remote-pause-and-resume) for a
hold across ticks. Resume ordinarily starts a fresh worker, not a timer restart;
a pending staged capture instead waits for the next eligible scheduled check.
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
  and the exact SSID of a known unmetered hotspot independently. Do not use the
  current connection as a default. The required `ssid` field is retained for
  rollback; it does not gate current admission. Never print `schedule.json`.
- Before `offsite_schedule.disable(cfg)`, stop the timer, wait for the service
  to be inactive and [clear each outstanding request and hold](#operator-recovery).
  Disable refuses outstanding, controllable source intent. If the opt-in itself
  is valid but its control data can't be read or reconciled, disabling is still
  possible. It preserves progress and source intent, and removes the schedule's
  strict network policy for manual backups. It does not bypass source holds or
  invalid source intent. Resolve broken state before enabling again.
- `offsite_schedule.reset_tm_deadlines(cfg)` after stopping the units clears
  only the exhausted deadline count. Use it after resolving the cause. It
  does not clear a hold or change the retry floor.

Schedule enable, disable and deadline reset require both offsite job locks to be
idle; the staging enable above is flag-only and may coexist with a running direct
worker. Do not race an installer.
After opt-in, or after a reset with the opt-in still enabled, run
`sudo systemctl enable --now vanpi-offsite-auto.timer`. Check the next trigger
and the service journal, not just the enable symlink. `offsite_backup.sh
schedule-ready` checks eligibility without a NAS transfer (0 ready, 75 normal
skip; unexpected errors are not normal skips).

For rollback, revert the dashboard first. Stop the timer and wait for idle,
reconcile and clear source controls, then disable the private opt-in as above.
Never downgrade over unresolved intent: older workers ignore source holds.
Let the current watchdog reconcile its alert ledger first: an older watchdog
cannot read `held-<source>` or `source-intent-invalid` alert keys.
Use a reviewed guarded predecessor deployment. An older manifest
may leave the disabled units behind. Before removing them, verify that the
regular files in `/etc/systemd/system/` named `vanpi-offsite-auto.service` and
`vanpi-offsite-auto.timer` still match the installed revision and have no other
owner or drop-ins; remove only those files and reload systemd. The preceding
15-minute timer and condition ignore `/run/vanpi-offsite/next-check` and
`schedule-network.json`; either can remain. The progress ledger format itself
is unchanged. Retain progress, receipts and repository data. Rolling back
cannot undo transfers.
