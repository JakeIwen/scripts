# Time Machine replication to iCloud

This is separate from [Pi/Borg iCloud recovery](ICLOUD.md). It preserves the
native **encrypted** `m4mac0.sparsebundle`, including its existing Time Machine
snapshots, as a reconstructable offsite store at
`icloud:VanRecovery/m4mac/time-machine`. The initial image was approximately
388 GB (362 GiB). Upload and first download verification together transfer
roughly twice that amount; a completed transfer is not yet a Mac restore test.

## Capture without copying a live disk image

1. The Pi requires a fresh heartbeat from the functioning Mac helper before
   requesting any capture gate; a missing/asleep helper leaves ordinary backups
   enabled. It holds its own job lock, the `mbp2tbkup` disk lock and both
   transfer slots for upload and verification ([CONCURRENCY.md](CONCURRENCY.md)) and verifies the exact
   `mbp2tbkup` filesystem. The existing Samba preexec drain gate blocks NEW
   Time Machine connections; other shares are unaffected.
2. A small Mac root LaunchDaemon checks every two minutes. Only on an explicit,
   current Pi capture request, it checks Time Machine is idle, identifies the
   matching encrypted image through `hdiutil info`, and detaches it WITHOUT
   force. It first unmounts leftover nested Time Machine snapshot mounts belonging
   to that image, never its primary volume or another device; a busy detach gets
   one fresh mount check and retry, always using non-forced `diskutil`/`hdiutil`.
   Each poll logs one line with fixed failure-step labels, exit codes and bounded
   local-tool reasons (including unmount dissenters), never SSH stderr or accounts.
   Normally active backups are left to finish. An explicit dashboard
   capture-stop request can authorize one `tmutil stopbackup` after the coordinator
   verifies the active destination ID belongs to the configured Pi SMB share.
   That permission expires after 30 minutes and is consumed against the live
   capture nonce before the command. A later poll must establish idle state;
   busy/unknown images are never forced off. It acknowledges the exact
   request nonce only after confirming the image is no longer attached. Once the
   Pi reports that nonce acknowledged, later polls keep sending heartbeats but do
   not repeat image operations or acknowledgements while capture is in progress.
3. After clean-detach acknowledgement, the Pi allows up to 90 seconds for
   deferred SMB file CLOSEs (`smb_handle_drain_seconds`, configurable). It still
   requires **zero image handles** and fails closed on probe/gate errors; it
   never forces live image handles closed. The dashboard shows this drain phase
   separately from waiting for the Mac. It then closes only the now-idle
   `mbp2tbkup` tree connections. It continuously checks the drain gate, mount,
   Samba handles, ignition and local-backup priority during capture. With zero
   image handles and an intact gate, a momentary refused tree connection is
   re-sampled up to three times, two seconds apart; persistent trees or any
   reopened image handle stop capture. The initial post-close check still
   requires zero handles and zero tree connections.
4. Files are copied and hashed into root-private immutable objects under
   `/mnt/mbp2tbkup/archive/icloud-time-machine-v1`. They are NEVER hard-linked
   from the live image: Time Machine overwrites bands in place. Previously
   captured files are reused only when source and object inode/size/nanosecond
   mtime/ctime evidence still matches. An end-to-end source inventory check
   rejects a source that changed during capture. The transient `lock` file is
   excluded; `mapped`, token, metadata and every band are included.
5. The gate is released immediately after capture, or on any error/shutdown.
   Normal Mac backups can resume while upload/verification works exclusively
   from the frozen objects. The initial local copy can take several hours;
   later captures copy only changed bands. Capture waiting is bounded to 30
   minutes; capture itself to six hours. No total-duration limit applies to
   healthy network transfers. ExecStopPost releases this job's orphaned gate,
   and never removes another disk-shutdown job's marker.

The sparsebundle remains intact and its encryption password is not read or stored.
No filesystem conversion, block snapshot, forced disconnect of an attached image,
or global Samba restart is used. Samba documents its share-specific
[preexec gate](https://www.samba.org/samba/docs/current/man-html/smb.conf.5.html#PREEXECCLOSE)
and [close-share operation](https://www.samba.org/samba/docs/current/man-html/smbcontrol.1.html).

## Local staging space and first-copy recovery

Before starting a new frozen capture, the job-lock-owning worker reclaims local
SHA-256 objects that are unreachable from the capture index, pending manifest,
all local generation manifests, upload list and verification checkpoints. This
also runs before the first verified cloud copy, so interrupted captures cannot
accumulate old band versions indefinitely while waiting for cloud retention.

The planner validates the exact mounted filesystem, store owner, private
directories and all reference metadata. Apply re-plans, pins the objects directory,
then checks mount/path/reference/file identity immediately before every unlink.
Unknown paths, malformed or changing references, writable/shared objects and
symlinks fail closed. There is no recursive deletion, cloud deletion, live image
mutation, archive removal or reduction of the configured free-space reserve.

A killed worker or storage interruption can leave an unpublished `.capture-`
temporary file. Cleanup recognizes only the worker's exact temporary-name format,
on the same filesystem, owned by the store owner, regular and singly linked,
with mode 0400 or 0600. The exclusive `time-machine` job lock excludes a live writer. These
unreferenced temporaries can be recovered even before the first capture index
exists; arbitrary writable objects still stop cleanup.

The existing wrapper exposes `--staging-gc-plan` and `--staging-gc-apply`; both
require its usual job and disk locks and the disk/ignition guards. Plan prints candidate
count and allocated bytes without deleting objects. Apply makes a fresh plan;
it does not trust an old candidate list. The worker records cleanup totals in
its private state and journal.

Before the first verified Mac cloud copy, temporary deferrals and recognized
disk I/O, missing-file, read-only-filesystem, helper-check/timeout and transfer
stall failures schedule a retry in five minutes through the existing minute
timer. After a verified copy exists, the same five-minute retry still applies
to a dropped connection during the transfer (rclone exit 5, or a network error
in its private detail), to a changed uplink during the transfer, and to a
recognized failure in the checking phase before any transfer (for example the
backup disk still remounting after a drive): at most three such quick retries
in a row, reset once a transfer client starts, then the hourly timer resumes.
The verifier child passes rclone's error text back to the parent's journal
line. Public status explains these failures without exposing private command
output. The retry remains pending
while another transfer holds either slot, and explicit timed/indefinite manual
pauses always take precedence. Authentication, permission, full-disk and invalid
staging metadata failures still require attention rather than rapid retries.

## Incremental cloud layout and retention

`objects/<sha256>` contains immutable encrypted bands and image metadata.
`generations/<tm-timestamp-id>/manifest.json` maps image filenames to objects.
Unchanged objects are shared by generations, so weekly replication does not
re-upload the entire image. The store is not directly mountable; use the
included offline assembler to recreate a native `.sparsebundle`.

Every new object is streamed back and SHA-256 checked. Completed checks are
checkpointed and reused only while remote ID/size/mtime still match; a final
inventory detects objects changed during verification. Manifest and completion
marker are uploaded and read back last. Only `_COMPLETE.json` marks a verified
recovery point. Interrupted uploads/checks resume without changing prior points.

The Mac uploader overlaps upload and download verification by default. One
lower-priority verifier first checks objects already present when the attempt
starts, then follows rclone's completed-copy events. Merely observing an in-flight
object in a listing never admits it to this background queue. Rclone v1.75.1 emits
these [completion events after its copy/rename checks](https://github.com/rclone/rclone/blob/v1.75.1/fs/operations/copy.go#L331-L355).
Unrecognized/missed events fall back to the exhaustive post-upload check.

The verifier inherits the same job lock and both transfer slots, has its own guarded rclone
client and no-progress watchdog, and stops if its parent disappears. Parent
shutdown stops both clients. Only the parent writes dashboard state; the child
writes the existing `verified-objects.json` after a complete matching download.
Verification batches up to 128 admitted chunks through one
[`rclone hashsum --download SHA256`](https://rclone.org/commands/rclone_hashsum/)
client with one download at a time. Each complete hash report is checked against
the frozen manifest before saving that chunk's proof. Partial lines, unknown
objects, wrong hashes and incomplete batches cannot complete verification.
The downloads are hashed as they stream, without retaining a second local copy.
The dashboard's rolling minute rate includes connection and network-check waits;
its activity text distinguishes downloading, waiting for data, checking the route,
checking inventory and waiting for completed uploads.

Fresh network checks still stop each transfer every configured guard interval.
The collector combines router routing/SSID inspection in one query and inspects
the antenna association whenever that uplink is selected. It skips unrelated
dashboard diagnostics and unused antenna probes, without caching route evidence
or extending the permitted transfer interval. A verified metered verdict
(Starlink included), ignition, HDD policy, priority yield or SIGTERM stops the
worker at once, and so does a changed route. An *unknown* verdict (the set in
`icloud_uplink.UNKNOWN_UPLINK_REASONS`: identity unknown, helper failure, stale
or incomplete evidence, unreachable router) never permits anything: a running
client is killed at its first unknown verdict and no new client starts, but the
worker holds and re-probes every five seconds for `uplink_unknown_grace_seconds`
(default 90, 0-300; 0 means defer at once), re-checking parking and priority
between probes and immediately before any client starts or resumes, then
deciding again on the same evidence as the last step (after any activity
callback), so a slow parking check cannot let proof past the metering
freshness limit start or resume work. If the
uplink is verified again in time, the killed command restarts from scratch
(`icloud_uplink_hold.RESTART_EXITS`; a restarted `deletefile` that finds its
object already gone counts as done, and a restarted batch `delete` re-lists
with only its unconfirmed names and a matching cap; `hashsum` batches are not
restarted). After every client is reaped, its remaining complete log records
are still read, so a completion logged just before exit or while the client
was being stopped is never lost. Its grace
counts from its first loss, so a flapping uplink cannot restart it forever. An expired
hold defers with `UplinkUnknown`, retried after five minutes at most three runs
in a row without durable advancement (an object uploaded or deleted, or a new
proof in the verification checkpoint file, compared before and after the
attempt so a verifier failure cannot hide it).
While holding, `uplink_hold` in the state file keeps the status non-stale and
shows "Paused: checking the uplink". The parallel verifier starts no new
command while the uploader holds. Login, verify-login and `--preflight` keep the
plain three-probe check with no hold and no parking check.
The read-only probes reuse SSH connections for up to 30 seconds idle through a
validated, private `.vanpi-icloud-uplink` directory in the probe user's home.
Every invocation executes fresh commands; no routing or association results are
cached. This avoids repeating slow antenna key exchange at each safety check.

The same checkpoints survive an interrupted upload or a return to sequential
verification. Downloaded contents stream through bounded memory, not another HDD
copy. The final inventory and completion-marker checks are still mandatory.

`overlap_verification` defaults to true; false retains sequential behavior.
`verification_bandwidth_limit` defaults to the existing per-client bandwidth
limit, independently of the uploader. The dashboard shows separate upload and
verification progress/rates. Upload ETA still estimates upload time; any remaining
verification continues afterward. Total network bytes are unchanged by overlap.

Retain **two verified recovery points** by default. Remove old manifests and
unreferenced objects only AFTER a new point passes verification. A private
retirement journal makes metadata deletion resumable. Unknown paths/proofs
stop retention. Partial generations are preserved/referenced, not purged.
Success is recorded before retention runs, so the worker also records
`retention_done_for` once cleanup finishes. Object cleanup interrupted after
verification (for example a dropped route) resumes on the next admitted run,
even when no new copy is due and never while a capture is pending; until then
the leftover objects count against the store budget. The resumed cleanup first
reads the cloud store's owner marker and refuses, deleting nothing, when it is
missing or foreign; it never claims a store. The state file's
`retention_progress` records the cleanup step (retiring, listing, deleting,
local, complete), the listing's start, end, duration and live count, and the
planned, deleted and remaining objects and bytes, accumulated across
interrupted runs of one episode (generation plus `keep_generations`). The status
text shows "Deleting unused cloud files: N / M (X GiB left)". The counts are
advisory: `retention_done_for` alone records completion.

**Batched object deletion** (`time_machine_orphan_delete.py`). Unreferenced
objects are deleted with one `rclone delete --files-from-raw <list>
--max-delete <n>` call per chunk of at most 100, instead of a `deletefile`
per object: on iclouddrive each `deletefile` lists the whole objects folder
three times (about 30 s per listing on 13k objects, so about 90 s per object),
while a batch lists it once and then trashes each listed object. Never add `--no-traverse` here: with a file
list it makes iclouddrive list the folder once per name. The list holds only
validated SHA-256 names from the same listing that found them unreferenced,
and lives in the volatile `/run/vanpi-time-machine-icloud/` (removed after
each cleanup, gone at boot). rclone's file list matches exact names only; the
cap stops a call (exit 7) beyond its list; a "Deleted" record for any name
outside the chunk stops cleanup at once. After every chunk a fresh listing
settles the counts, then must show every name processed so far gone and every
other object of the first listing still present; any mismatch ("failed
removal or inventory inconsistency", "inventory inconsistency or unexpected
disappearance") stops cleanup as an error with the attention alert, never a
retry. That comparison exists only within one worker run: if the worker dies
or the run ends between a chunk's delete and its check listing, the next
run's fresh listing is the new baseline. Trashed objects stay in iCloud
Drive's Recently Deleted for about 30 days. The real-rclone cases in
`pi/tests/backup/test_time_machine_orphan_delete.py` pin these semantics to
the Pi's rclone version (they run in the Linux lane); rerun them whenever the
Pi's rclone changes.

**Leftover-file audit.** Once a week, on an ordinary run where no copy is due
(and cleanup is settled: nothing pending, `retention_done_for` current, no newer
staged capture, an empty `retiring.json`), the worker lists the store read-only
(`lsjson`/`cat` only, after the same owner-marker check) and compares the objects
with the union of every present generation's validated manifest. Objects nobody
references, and generation directories without `_COMPLETE.json`, are recorded in
`state.json` as `orphan_audit` (`checked_at`, `generation`,
`unreferenced_objects`, `unreferenced_bytes`, `stray_generations`, `error`).
Above 5 GiB unreferenced it sends one phone alert, "Mac Time Machine iCloud
leftover files". It never deletes, claims or writes anything remote, and never
changes the job's phase, `last_error`, `failure_code` or attempt history: a
deferral (route, pause, ignition) skips it silently until the next tick, and a
failed audit logs one stderr line, records `error` and retries after a day. To
act on an alert, read `orphan_audit` with `--status`; an interrupted cleanup is
normally already resumed, so unreferenced objects that persist need a manual,
reviewed deletion of exactly those names (the audit lists none by design).

The existing rclone iCloud backend reports `About=false`: account-wide free
space cannot be queried through it. A configurable **900 GiB dedicated-store
budget** limits new uploads; this is NOT an iCloud quota reservation. Leave
room for Pi copies and other account data. Provider quota errors stop the job
and preserve existing copies; the job never deletes good copies to make room
for an unverified replacement. Local staging retains at least **100 GiB** free.

## Schedule, status and Starlink

`vanpi-time-machine-icloud.timer` checks hourly at :37 plus up to five minutes
of jitter. A new capture is due seven days after the last verified copy. A frozen
pending generation is resumed even if its initial upload takes over a week.
The newest local completed Time Machine snapshot must be at most 72 hours old
when captured. The job requires its source disk already mounted; it does not
mount an arbitrary path or stage on the Pi's boot card.

All cloud commands reuse the existing Pi uploader's fail-closed route/SSID,
ignition, HDD policy and no-progress guards. Starlink is excluded, including
mixed policies; network-path changes interrupt the connection. This is the same
polling guard, not a promise of zero in-flight bytes during a sudden route switch.
Local Borg and EXFAT backups run alongside this job; Pi iCloud and offsite transfers
compete with it for one or both directions.
The **Backup priority** dialog can temporarily put this cloud job first until
verification. Only scheduling order changes;
the storage, ignition, network and source-consistency guards remain mandatory.

The Backups pane tracks the Mac copy separately from Pi/Borg: local capture,
upload estimate, downloaded verification, last success and attempt history.
Failed attempts include a **details** popup with the recorded service-journal
diagnosis and attempt timing/stage, including retained historical attempts. See
[dashboard failure details](ICLOUD.md#dashboard-progress-and-history) for limits.
Capture shows both byte and file counts. Byte progress is capped at 99.9% until
the complete source inventory is revalidated and the pending manifest is saved;
rounded byte totals alone do not establish a finished frozen copy.
Both iCloud cards show rclone's current upload rate while uploading; stale or
inactive counters are never presented as a live speed. **Resume now** retries
saved work through the normal safety checks. If the other cloud job holds the upload
slot, the request stays queued and is retried each minute until admitted.
**Pause for** offers 15/30 minutes, 1/4/12/24 hours or seven days. It stops the
worker gracefully, preserves saved work and records a durable deadline in
`pause.json`, separately from worker state. The minute resume timer honors that
deadline across reboots; the Mac heartbeat and hourly timer cannot bypass it.
The card distinguishes **Manually paused** from **Waiting to retry** and shows
the automatic resume time. Manual resume never bypasses ignition, storage,
local-backup priority, image consistency or the Starlink exclusion.

Mount reconciliation clears only empty shutdown drain markers. A populated
capture marker is published atomically and only the capture worker releases it.
Disk shutdown can still replace it and interrupt capture safely. Once capture
finishes, hourly Mac backups and cloud upload proceed independently; upload
and verification reuse previously completed work.

Settings are root-private `/etc/vanpi-time-machine-icloud.json`. State/history
are under `/var/lib/vanpi-time-machine-icloud`; Apple credentials and sign-in
renewal reuse the existing Pi job, with no additional Apple login.

```sh
ssh pi@vanpi 'sudo /usr/bin/python3 /home/pi/scripts/backup/time_machine_icloud_status.py'
ssh pi@vanpi 'systemctl list-timers vanpi-time-machine-icloud.timer --all'
ssh pi@vanpi 'sudo systemctl start --no-block vanpi-time-machine-icloud.service'
ssh pi@vanpi 'sudo systemctl stop vanpi-time-machine-icloud.service'
```

## Installation and recovery

Deploy the Pi with `bash pi/deploy_time_machine_icloud.sh`. It checks live shared
code and gate hashes, runs tests, preserves settings, refuses active workers,
and keeps rollback copies. Dashboard module/UI deployment is separate.

For safe target verification without deploying services, run from the checkout:

```sh
bash pi/deploy_time_machine_icloud.sh --check
```

Both modes accept an optional SSH target (default `pi@vanpi`); `--check`
may precede or follow it. They require the checkout's `.local/test-venv/bin/python`
and run the canonical `run_tests.py` gate first (parallel, with its existing
pass cache/coalescing), plus registry-drift and wrapper-syntax checks. A missing
test environment fails before SSH; no suite is silently skipped.

`pi/time_machine_deploy_checks.py` defines the target tests and their staged
sources once. Its `--files` output combines check-only dependencies with the
existing `local_backup_sources tm` allowlist; it does not maintain a second
published-payload map or stage the Pi-only profile. The target runs, uncached,
with at most three tests concurrently:

- Root `pi.tests.backup.test_time_machine_runtime`: native tmpfiles creation and
  repeated setup under a private `--root`.
- `pi/tests/storage/test_backup_job_lock.sh` and `test_backup_locks.sh`: real
  Linux lock/process behavior in independent temporary registries.
- `pi.tests.backup.test_backup_admission`: Linux fdinfo/descriptor validation,
  real client inheritance and public worker admission. This remains on the Pi
  because its Linux assertions skip on the Mac.
- `pi.tests.backup.test_offsite_deploy`: verify the staged offsite units and
  their readiness wrapper without installing them or enabling a timer.

Every command's name, output and failure status are reported; failures stop
before publication. Metered admission, generated registry validation, installed
Samba/connectivity helper hashes, `testparm`, `systemd-analyze verify` and
`backup_schedule.py --check` still run against the target. Check-only mode
then prints its private stage and exits **before `local_backup_begin`**: it does
not take the deployment fence, stop timers, publish files, apply schedules,
request capture or activate services. It creates only a disposable target stage
and the isolated tests' temporary fixtures; it is not a redeployment. Stages
are retained for inspection, as with ordinary deployment.

Cloud/store/settings/priority, stubbed Samba-control and other portable checks
are no longer repeated on the target. Some removed commands also contained
target-only coverage: held-lock staging, pipeline admission, Time Machine
process evidence, Python resource-lock inheritance/enumeration and deployment
preflight smokes require Linux, as does the OpenWrt schedule suite. The iCloud
worker's Borg round-trip and real-rclone cases also skip on the Mac; download
integration needs rclone too. A Mac suite pass does **not** cover these cases.
They run in the optional Mac-hosted Lima Linux lane with
`macbook/linux_test_lane/linux-test-lane test` (see
[Linux test lane](../../../AGENTS.md#linux-test-lane)). That lane supplies the
Linux tools and runs the broader Pi/shared suites; its ordinary unprivileged
run still skips root-only runtime/spool checks, which need a separate privileged
run. Neither plain `run_tests.py` nor this deployer starts the lane automatically,
so a deployment pass alone does **not** certify those broader Linux regressions.
The targeted commands above are not a replacement for that coverage.

One-time Mac installation (run from Jacob's normal Terminal, with sudo):

```sh
sudo /usr/bin/python3 /Users/jacobr/dev/scripts/macbook/scripts/time_machine_offsite_coordinator.py --install
```

The root-owned coordinator is installed under
`/Library/Application Support/vanpi-time-machine-offsite`, with LaunchDaemon
`com.jacobr.time-machine-offsite`. SSH runs as the installing Mac user, using
the existing Pi login; no new keys or passwordless-sudo rules are installed.
The installer verifies this SSH path first. Its log is `coordinator.log` in
that installation directory. Existing Time Machine scheduling/preferences are
unchanged. If the Mac is asleep/offline, the Pi safely defers capture and retries.

The cloud root includes [TIME_MACHINE_ICLOUD_RESTORE.txt](../../scripts/backup/TIME_MACHINE_ICLOUD_RESTORE.txt)
and `time_machine_store.py`. Download the store, select a completed generation,
and assemble into a NEW destination. The assembler validates the completion
proof and all objects and never hard-links bands into the writable restored
image. Then attach read-only on a Mac, enter the image password privately,
verify APFS and restore a test file before relying on Migration Assistant.
Keep that encryption password somewhere recoverable after losing all van devices.

## Dashboard settings and on-demand copies

The Backups gear opens **Backup settings**. Settings cover both cloud copies,
Borg/EXFAT schedules and retention, hotspare refresh cadence, alerts and cloud
priority. Inputs display units; help is available on hover, focus or tap. Save
uses a revision check to prevent overwriting another dashboard's newer changes.
Preferences live in `/etc/vanpi-backup-settings.json`, separately from credentials
and native configuration, and take effect at the next run. Card capacity and
priority use their existing immediate controls. Cloud safety checks remain fixed.

**Back up now** queues a new recovery point without waiting for the weekly date.
An unfinished generation resumes first. The durable request survives deferrals
and reboot, repeated clicks coalesce, and one new verified generation satisfies
it. This does not modify `last_success_at` or existing verification proofs. A
queued copy retains **Resume now** for an immediate retry. Manual pauses on the
selected job are removed by the explicit request; other jobs' holds stay intact.

Local Borg/EXFAT checks run hourly at :00, and independent router exports at :10.
The configurable Pi-time window gates these scheduled starts; existing work
finishes normally, and manual force actions keep their existing semantics.
The scoped installers preflight the two owned root-cron entries, then migrate
only those entries after committing the worker cohort. A private `schedule-before-`
crontab in `/var/lib/vanpi-backup-priority/` retains the previous table. Restore
that reviewed table too if rolling back to workers without `--scheduled` support.
