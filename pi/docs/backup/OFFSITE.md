# Offsite backups

Seed an encrypted restic repository on a borrowed USB HDD while it is attached to
vanpi, then move it to a friend's Synology. Local v1 remains independent of the NAS.
Remote backups use Tailscale with a [shared folder](#shared-folder-target-no-nas-admin)
or the [native REST receiver](OFFSITE_NAS.md). Only a registered SMB repository
can opt into the [weekly schedule and automatic retries](OFFSITE_SCHEDULE.md).
There is no automatic retention or prune. The actual loaner is the **5 TB
FORT-MPLS-5TB**, priority 10; the later 14 TB drive uses priority 20. Capacity figures
are nominal, not a fit guarantee. A running seed executes from its own frozen code
snapshot, so the backup cohort may be deployed forward during it; see
[deploying during a run](#deploying-during-a-run) for the limits. The preparation
examples below are for a new drive, not the already-seeded loaner.

## Install

Requires Debian 12 arm64, Python 3.11, util-linux (`lsblk`, `findmnt`, `wipefs`,
`sfdisk`), e2fsprogs, udev, Samba JSON `smbstatus`, curl and bzip2. The existing
backup cohort, disk policy/mount tools, ntfy sender and Samba preexec drain gate
must already be installed. New files travel in both targeted backup deployment
plans; deployment is separate from running this tool. Do not copy one entry
script without its sibling modules. See [deployment](../deployment.md) and
[backup concurrency](CONCURRENCY.md).

On the Pi, after the reviewed cohort has been deployed:

```sh
sudo /home/pi/scripts/backup/install_restic.sh
```

The installer pins restic **0.19.1**, archive `restic_0.19.1_linux_arm64.bz2`,
from the [official release](https://github.com/restic/restic/releases/tag/v0.19.1).
Its archive SHA-256 from that release's `SHA256SUMS` is
`a5f64aaab53d51e311fa3829124c5b703f2d14cf187d8640b6be3b2b49376465`.
The installed binary is also hash-verified; a matching installation needs no
network download. Hash mismatch aborts before replacement. This script does not
install apt packages or start a service.

## Prepare a disk — destructive

Park the van. Plug in the borrowed disk and inspect it, keeping the known disks
attached so their identities can be checked. Never substitute a guessed `/dev/sdX`.

```sh
ls -l /dev/disk/by-id/
lsblk -b -o NAME,MODEL,SERIAL,SIZE,FSTYPE,LABEL,MOUNTPOINTS
```

Replace `usb-REPLACE_WITH_EXACT_DISK_ID` below with the actual whole-disk by-id
name, not a `-part1` link. First omit confirmation: the tool prints model, serial,
size and partition layout, then exits nonzero **without erasing anything**.

```sh
sudo /home/pi/scripts/backup/offsite_backup.sh prepare-disk \
  --device /dev/disk/by-id/usb-REPLACE_WITH_EXACT_DISK_ID \
  --label FORT-MPLS-5TB --priority 10
```

Only after reviewing that layout, supply the exact serial it printed:

```sh
sudo /home/pi/scripts/backup/offsite_backup.sh prepare-disk \
  --device /dev/disk/by-id/usb-REPLACE_WITH_EXACT_DISK_ID \
  --label FORT-MPLS-5TB --priority 10 --erase-confirm REPLACE_WITH_EXACT_SERIAL
```

This destroys that disk's existing contents. It refuses mounted partitions,
swap, root/boot devices, duplicate/empty serials, non-USB disks, non-offsite policy
or hotspare labels, already registered offsite labels, reused labels and ambiguous
discovery. Existing mount-directory contents are never removed. The new label must
be 1–16 ASCII letters/digits/dot/underscore/hyphen, starting with a letter or digit.

Before preparing a new label, deploy its explicit entries in disk policy
`OFFSITE_LABELS`, `MANUAL_MOUNT_LABELS` and `HDD_LABELS`, `policyctl`'s managed
labels, and `backup_locks.py`'s disk registry. Regenerate the shell registry and
tmpfiles configuration with `python3 -m pi.generate_backup_lock_registry`, then
use the owning deployment paths. These are safety prerequisites, not auto-discovery:
without them the label is refused or the ignition drain cannot claim its disk
(`test_backup_lock_registry.py` fails while the disk policy and lock registry disagree).
`FORT-MPLS-5TB` already has these entries; a future 14 TB label does not yet.

It creates one GPT Linux partition and ext4 with zero reserved percentage,
explicitly excluding `orphan_file` and `metadata_csum_seed`. Remaining features
are Debian defaults. Actual compatibility with this friend's NAS must still be
tested: Synology model/kernel support can vary. It mounts `/mnt/FORT-MPLS-5TB`,
initializes `/mnt/FORT-MPLS-5TB/vanpi-restic`, then writes the marker and private
registration. A failed preparation is **not** a registered usable backup; inspect
its journal/error and disk layout before any repeat erasure. Preparation leaves
the verified mount available for the seed run.

For the 14 TB drive, use its own unique by-id and serial, label `offsite-14tb`
and `--priority 20`. Do not reformat an existing registered drive to refresh it.

### Local repository permissions

Local preparation, backups (including ordinary failed attempts) and successful checks add
cross-uid SMB access while the target remains locked (preparation's exclusive
legacy hold, otherwise the shared target disk lock): directories have at
least **0777**, regular files at least **0666**. Existing permission bits are never
removed. DSM's non-root SMB user has a different uid from Pi root, so restic's
root-owned private modes would otherwise prevent access after moving the drive.
Only `vanpi-restic/` is changed; the mount root and DSM directories are untouched,
and `.vanpi-offsite` stays 0644. Symlinks, filesystem boundaries and unexpected
file types/hard links are refused and reported, not followed. A sharing error
fails the operation (backup status records `cleanup_errors`).

While mounted on the Pi the repository is world-writable to local Pi users. Its
contents are encrypted and authenticated, but this does not prevent deletion;
the SMB transport is not append-only anyway. Remote operations do not change
local modes. A stop/ignition drain skips or interrupts sharing rather than
holding up disk release; the next local backup or check retries the whole walk.
Run a successful local check before handing the drive over.

## Save the password independently

The first preparation generates the shared password with Python `secrets` at
`/root/.config/restic/vanpi-offsite.password` (root, mode 0600). Later drives use
the same password. It is never put into arguments, status, markers or logs.
Do not regenerate it: losing it loses access to every offsite drive. The tool
refuses to create a replacement when repositories are already registered.

From the Mac, copy it into a new private file without printing it:

```sh
umask 077
ssh vanpi 'sudo cat /root/.config/restic/vanpi-offsite.password' \
  > "$HOME/vanpi-offsite.password"
chmod 600 "$HOME/vanpi-offsite.password"
pbcopy < "$HOME/vanpi-offsite.password"
```

Paste into the password manager, verify the saved entry, clear the clipboard
(`pbcopy < /dev/null`), then remove only that temporary copy:
`rm "$HOME/vanpi-offsite.password"`. Keep the native Time Machine image password
and Borg passphrase independently too; restic encryption does not replace them.

## Run detached, with journal logging

A full seed may take days (the 14 TB drive about a week). The run holds only the
narrow locks of the resources it touches ([Locks](#locks)): nightly Borg, the EXFAT
snapshot and hotspare clones keep running, while iCloud uploads wait. A busy lock
refuses the command with its cause; retry after that job finishes and never delete
lock files. Ignition-on refuses new work and interrupts a running job through the
existing disk-abort path, which also unmounts and spins down the offsite drive.

For a Time Machine-only refresh, run from the repository root on the Mac:

```sh
zsh macbook/scripts/offsite_tm_refresh.zsh --label FORT-MPLS-5TB
```

It pauses the hourly LaunchAgent, waits for any backup, cleanly unmounts the
snapshots, image and SMB share, and waits for zero Pi-side image handles before
starting the detached run. It reloads the agent when the Pi gate is up or the
run ends, including on exit. `sudo tmutil disable` does not pause this agent.
The Pi refuses open image handles rather than forcing them closed.
Add `--remote` to copy to the label's registered NAS target instead of the local
drive; the Pi then applies the [remote admission rules](OFFSITE_NAS.md). Before
using it, check for a pending [scheduled Time Machine stage](OFFSITE_SCHEDULE.md#staged-time-machine-capture):
the helper detaches the Mac first, and the Pi refuses a direct selection containing
Time Machine while that stage is pending.

For the other sources, on the Pi, select `exfat512`, `movingparts` or `borg`:

```sh
sudo systemd-run --unit=vanpi-offsite --collect --service-type=exec \
  --property=KillMode=mixed --property=TimeoutStopSec=120 \
  /home/pi/scripts/backup/offsite_backup.sh backup --label FORT-MPLS-5TB --only exfat512
```

`KillMode=mixed` sends TERM to the Python owner first, allowing it to stop/reap
restic, remove only its Samba gate, release owned source mounts and publish the
outcome. The systemd cgroup remains the final bound on shutdown. SSH disconnects
do not stop the unit. Use the same command to resume after an interruption; restic
reuses uploaded chunks. No source is marked successful on partial-copy exit 3.

Repeat `--only` for several non-Time Machine sources. Run `time-machine` separately
with the Mac script above; omitting `--only` selects all sources, including it.

```sh
journalctl -u vanpi-offsite -f
sudo /home/pi/scripts/backup/offsite_backup.sh status
sudo systemctl stop vanpi-offsite
```

Status JSON contains source, bytes done/total, percent, mean rate, ETA, timestamps,
last result and individual source outcomes. Rate/ETA are estimates from processed
bytes, not physical disk throughput. Percent stays below 100 until successful
snapshot confirmation. A stopped/killed process does not make old progress live:
check `updated`, `finished` and the unit state. One final ntfy reports each source
and real errors; notification failures also appear in status/journal.

`packed_bytes_finished_items` (int, or null until the running source's first counted
item) is the number of bytes restic has packed for the files and folders it has
finished in that source: data and metadata, as stored in the repository (a format 2
repository always compresses metadata and compresses data only where the source does,
which Time Machine's does not; a format 1 repository, which `--adopt` can register,
compresses neither). It is read from restic's per-item
`verbose_status` lines (`backup --verbose=2`), never their paths, and saved with the
next progress update. It is not delivered or uploaded bytes: restic can count an item
before its pack is queued or uploaded (a partial pack waits for a flush), and a
stopped run may never have stored them.
Nor is 0 or null proof that nothing is uploading, since a large unfinished file
uploads while its count is still zero. A source that ends any way other than success
keeps the figure in its outcome, `last_result` and history entry; a success carries
the summary's `newly_added_packed_bytes` instead.

### Failure causes

Every failure text that is stored or sent (`cause`, `last_result`, source outcomes,
`history.json`, `cleanup_errors`, `cleanup_notes`, `notification_error`,
`history_error`, check and restore-test evidence, the ntfy body) is a fixed form per
kind of error, built by `offsite_repository.persisted_cause`. No command's raw output
(restic's status `current_files`, error `item` and message, `findmnt`, `smbstatus`)
and no file name discovered during a backup (a Python filesystem error's file names)
reaches those texts, and nothing is shortened verbatim. Fixed-form texts can name
configured operational names: source roots, mount points, labels, registry and
record paths, and helper binary paths (for example `<mount point> is not mounted
from exact label <label>`). The forms:

- a failed restic command: `restic exited <rc>`, plus `: input-output-error` or
  `: no-space` when restic reported that errno: a text ending with `: input/output
  error` or `: no space left on device`, any letter case, in a JSON error event's
  `error.message`, in a line of a JSON `exit_error` event's `message` (restic's final
  fatal message), or in a plain line other than restic's normal restore and init
  headers, which end with a caller-supplied path. Only the ending counts, so a file
  name holding those words elsewhere in the text sets none; with both, the I/O error
  is named. Lines are split at LF only, as on the wire. The category is a hint read
  from restic's wording, not proof of the errno: a restore target whose name contains
  a line break followed by text ending in one of those phrases sets it on an unrelated
  failure, and so does a diagnostic line whose own path ends in one. Exit 11 on a
  remote stays `restic:repository-locked`;
- any other failed command (mount helper, `smbstatus`, ntfy sender): `<name> exited <rc>`;
- a filesystem error: `<ErrorClass>: <strerror>` (or the errno name), never its file names;
- admission refusals, stops and pauses: their fixed text, byte for byte, which the
  scheduler and the dashboard match exactly; busy-lock refusals keep their fixed
  explanation (it names a lock, not a file);
- anything else: its message when at most 500 characters (`MAX_CAUSE`), otherwise
  `<ErrorClass>: detail withheld (too long)`. A label (`bigboi: …`) counts toward the
  limit; a labelled text over it becomes `<label>: detail withheld (too long)`.

Outside that guarantee: a manual run's journal and stderr. It prints restic's plain
lines and JSON error events as they arrive, redacted for secrets only, and CLI errors
print their in-memory message. Scheduled runs print no restic lines. In memory, a
streamed restic command keeps a 64 KiB tail of its non-JSON lines for diagnostics;
restic's JSON messages are never retained.

### Dashboard data

```sh
sudo /home/pi/scripts/backup/offsite_backup.sh dashboard
sudo /home/pi/scripts/backup/offsite_backup.sh rates exfat512
```

Both commands require root and print one sorted-key JSON line. They are read-only:
no backup lock, ignition check, mount, receiver request or state writes. For a remote
target, `dashboard` reads local Tailscale status and route evidence with two-second
bounds; it never runs restic or fetches receiver data merely to render a page. `status`
retains its existing output. `dashboard` returns `{schema: 1, status, history, controls,
availability, evidence: {check, restore_test}}`; history is empty when absent, and missing
evidence is null. Evidence passes through all fields from `remote-check.json` and
`remote-restore-test.json`. The added controls and availability fields are optional
for older consumers. `availability` is null for local targets (the dashboard uses its
validated block-device inventory instead), or `{state, reason}` for remote targets:
`unavailable/not-configured`, `unavailable/network-offline`, `unknown/probe-failed`,
or `unknown/target-unverified`. When Tailscale lists the peer or the Pi itself offline
but the address routes through `tailscale0`, it also reports `unknown/target-unverified`,
since admission pings the peer (Resume stays available). An online Tailscale peer is never proof that the
receiver has the correct disk; full target verification remains a run-time guard.

For `Remote offsite admission denied or unknown`, read the bracketed
`[phase:stage:reason]` before explicitly retrying. The phase says whether this
run had already verified the decrypted repository ID. The stage identifies
what to check:

- `transport`, `registration`, `password`: check the private config, registered
  record or encryption-password file. `reread-failed` means the guarded reread
  failed; `changed` means a successful reread no longer matched.
- `uplink`, `metered`: check fresh uplink collection and the metered decision.
  `uplink-offline` and `identity-unknown` describe evidence gaps that can occur
  during handover; `policy-hold` means policy refused on a metered or unknown network.
  A [scheduled target](OFFSITE_SCHEDULE.md) requires every usable uplink to
  be freshly verified against the metered SSID list, and denies `starwan`
  whether it is carrying a share or just up. Only a [temporary Starlink upload
  window](OFFSITE_SCHEDULE.md#starlink-upload-window) can authorize a verified
  Starlink route or online Starlink antenna on standby for scheduled uploads.
  `uplink:metered-uplink` identifies
  that denial or a known metered association, including on an up standby;
  it wins over another member's outage and never lets a paused transfer retry.
  The required schedule SSID is rollback metadata. The strict collector reports
  `uplink:uplink-offline` for a non-clientwan outage, and `clientwan-disconnecting` for an active
  connecting or disconnecting tracker with otherwise eligible router/radio
  evidence, and `clientwan-offline` for a confirmed offline tracker, down
  interface (also with a tracker disabled after an ifdown), zero-BSSID radio, or
  a station reporting no SSID, whatever its netifd carrier says
  ([link-down shapes](OFFSITE_NAS.md)). In these states only, the IPv4 `balanced`
  policy may be empty, `unreachable`, or contain only a reduced `clientwan`
  share. None of these snapshots authorizes a transfer. `policy-rejected` is a
  hard refusal; the journal names the failed check without raw router data and,
  when available, a `clientwan evidence`, `lifiwan evidence`, or `wan evidence`
  line naming the link state, tracker state and radio shape or failed radio field,
  never an SSID or MAC address.
  `local-route-failed` means the Pi route commands did not yield usable evidence. `router-ssh-timeout`, `router-ssh-failed`
  and `remote-query-failed` distinguish a timed-out router SSH call, a failed SSH
  launch/connection and a router query that started but exited unsuccessfully.
  An unrecognized collector error still reports `uplink:exit`.
  `restore-test` uses ordinary uplink evidence, not the scheduled upload policy.
  Its frozen collector (`--offsite-restore`) also distinguishes the inner
  `router-ssh-timeout`. Run the restore in `vanpi-offsite.service` for supervised
  retries; a direct command or `vanpi-offsite-read` cannot pause. Only a verified
  restore with a proven paused payload can retry that timeout. An idle guard
  (even after the restore finishes) cannot retry it. Other collector exits,
  including an antenna timeout, still report `uplink:exit` and stop.
  A restore starts over after interruption; scheduled uploads already have a
  network retry floor. This extra pause does not apply to `check --remote`:
  killing a paused check could leave an exclusive repository lock blocking
  backups. A killed restore can leave a shared lock blocking checks. Never
  remove a lock automatically.
  `router-unreachable` means the collector could not reach the router;
  `incomplete-evidence-or-invalid-policy` means the admission CLI could not
  evaluate the evidence or policy. `denied` is a negative verdict with no
  recognized public reason, not a failed command.
- `tailscale-status`, `route`: check the local Tailscale backend, local/peer
  online flags, unique peer match or route device. Both flags are sessions
  with Tailscale's coordination server (the Pi's own is false from each map-poll
  reconnect until control answers), which can drop for minutes or hours while
  the tunnel works, so when either is listed offline the peer is pinged
  (`tailscale ping --tsmp`, stage `tailscale-ping`, up to three 2 s tries,
  stopping at the first answer, so one lost packet does not stop a run);
  `peer-offline`, `self-offline` and `self-and-peer-offline` mean that ping
  failed: three unanswered tries, or an immediate error such as no matching
  peer. `peer-missing` means no
  matching peer, including when `Peer` is null or an empty map. `wrong-device`
  is a route to a different interface; `invalid-response` means the reply
  could not be used.

For command failures, `exit` means a nonzero exit, `timeout` the output-reader
deadline, `os-error` an OS error, and `other-command-error` a separate runtime
failure. When no payload is active the guard makes one immediate retry with
normal timeouts after a command timeout, `uplink:stale-evidence`, or
`uplink:clientwan-disconnecting` with `clientwan` at 100% (or a connecting
tracker with an `unreachable` policy). Other transition shapes and confirmed
offline snapshots do not get an idle retry.
During a transfer, only `vanpi-offsite-auto.service` and `vanpi-offsite.service`
can retry: they must first prove all payload threads are stopped. They allow
up to 10 seconds for that proof so a thread blocked on disk I/O can finish its
read and stop. An unproved pause stops the transfer without retrying. After
proof they wait five seconds before the first fresh check and, if it still
times out (including a verified restore's `uplink:router-ssh-timeout`), finds
stale uplink evidence or sees `uplink:clientwan-disconnecting` or either strict
offline reason, ten seconds before the second, then 15 seconds
between checks while the latest refusal remains retryable. The transition
shapes excluded from the idle retry and the strict offline reasons are retryable
only during an identity-verified transfer with a proven pause.

In `restore-test` only, `metered:incomplete-default-policy` can keep an
identity-verified payload paused while the router rebuilds its default route.
It cannot start a pause: as the first refusal it stops the restore immediately.
It neither resets the 240-second window nor permits a resume. A fresh full
admission must pass before the payload runs again. `metered:policy-hold`
still stops the restore immediately.

The paused checks allow up to 15 seconds
each for metered admission, metered status and antenna; 10 each for Tailscale
status and route; and the usual 35 for the uplink collector. All paused checks
must finish with uplink evidence no more than 30 seconds old, measured from both
the collector timestamp and the monotonic start of that check. The 240-second
window starts before pause proof and caps settling and probe time. DSM tolerance
of a client paused this long is unverified; a timeout can still break the connection. A confirmed pause
does not count toward the restic
command's execution timeout; advisory and schedule deadlines still run.
Other runs, including `vanpi-offsite-resume.service` and direct commands, stop
the transfer on the first refusal. See [unattended backups](OFFSITE_SCHEDULE.md).
Retry diagnostics are emitted as a batch after the pause/retry outcome, never
between a refusal and pause proof or between a passing check and resuming.
On Linux they go to stderr (the unit journal), without command output or exception
text. Writes are best effort: a blocked, closed, or unsupported sink can drop
or truncate the batch. Regular-file redirections do not receive these lines.
Times are seconds; `stages` shows subprocess time for each probe attempted
(including a probe that timed out), or `none`.

```text
offsite: admission retry starting [phase:stage:reason] elapsed=0.000s stages uplink=0.000s ...
offsite: payload pause idle
offsite: payload pause confirmed elapsed=0.000s
offsite: payload pause not-proved reason=TOKEN elapsed=0.000s unstopped D=2 S=1
offsite: admission retry attempt=N settle=0.000s paused=0.000s result=RESULT stages uplink=0.000s ...
offsite: admission retry gave up attempts=N paused=0.000s [phase:stage:reason]
offsite: admission check retried after [phase:stage:reason] (attempt N)
```

`TOKEN` is `deadline`, `threads-running`, `identity-changed`, `os-error`, or
`not-service`. The last proof pass counts observed unstopped thread states
(`none` if none were observed); a deadline may cut that scan short. `RESULT`
is `ok` or `phase:stage:reason`; a late `ok` still cannot authorize resume
past the deadline. `paused` measures time since confirmed pause, not time
spent proving it, and is zero on the idle path or when proof fails. Stops
such as ignition or a remote hold still take precedence over admission results.
On Linux the guard launches only its probe children at nice 0 and best-effort
I/O class 2, level 4; their descendants inherit those priorities. The unit's
cgroup weights and restic/rclone priorities do not change. If the Linux
priority adjustment is unavailable, the probe still runs at inherited priority
without a priority warning. On macOS the adjustment is a no-op.

The two remote evidence files keep only the latest attempt of each operation and are overwritten by
later attempts; consult captured command output or the unit journal for older
refusals from logged runs.

The root-private `/var/lib/vanpi-offsite/history.json` retains each label/source's
`latest` terminal outcome and `last_ok` (null until success). Entries include the
source outcome, `finished` epoch and `target_kind` (`local` or `remote`), preserving
previous sources across separate units and previous drive labels. Updates happen
under the run's exclusive `job-offsite` lock with the durable atomic writer. An
unreadable or malformed history is left untouched; status records `history_error`,
and backups continue.
The dashboard command reports that read error rather than pretending history is empty.

`rates <source>` accepts `exfat512`, `movingparts`, `borg` or `time-machine` and
returns `{schema: 1, source, samples: [[epoch_seconds, bytes_per_second], ...]}`.
Each source has a private `rates/<source>.bin` under the same state directory,
using `upload_speed_log.py`'s little-endian `<II` format and 30-day retention.
Samples average logical source bytes processed per second over a minute, **not
network or disk throughput**. A new sampler starts for each source because restic's
counter resets; missing files return empty samples. History and rate failures
never stop a backup. A killed process cannot publish a terminal history entry.

## Manual remote pause and resume

After a remote backup has run with the controls-capable provider, `dashboard.controls`
is `{supported: true, label, revision, paused}`. The label and 32-character revision
are read from that response, not guessed. Otherwise it reports `{supported: false,
reason}`: `local-target`, `older-run` or `unknown`; the dashboard additionally uses
`older-provider` when the installed CLI has no such contract.

```sh
sudo /home/pi/scripts/backup/offsite_backup.sh pause --remote \
  --label LABEL_FROM_DASHBOARD --revision REVISION_FROM_DASHBOARD
sudo /home/pi/scripts/backup/offsite_backup.sh dashboard
sudo /home/pi/scripts/backup/offsite_backup.sh resume --remote \
  --label LABEL_FROM_DASHBOARD --revision FRESH_REVISION_FROM_DASHBOARD
```

Pause durably writes a per-label hold in root-private
`remote-control-LABEL.json`, serialized by `remote-control.lock`. A new remote backup
refuses that hold. An active controls-capable worker polls it through the existing
latched cancellation path, stops/reaps only its own child processes, releases its
Samba gate and resource descriptors, and records interrupted source history. The
control never signals the PID in status and never stops another cloud/local job.
A saved hold means **stop requested**, not proof cleanup has finished.

Resume normally launches one transient `vanpi-offsite-resume.service` with `KillMode=mixed`,
using the normal launcher and its `resume-run --remote` worker boundary. Resume
itself creates no timer. The [separate schedule](OFFSITE_SCHEDULE.md) respects
manual holds and never clears one. The worker must acquire `job-offsite`,
take its frozen code snapshot and normal resource locks, match the stored repository
ID and original source selection, and pass fresh remote identity/network admission
before clearing the hold. A newer pause invalidates a pending resume by revision.
A busy job, ignition, unconfigured transport, denied uplink or unavailable receiver
leaves the hold intact; inspect `journalctl -u vanpi-offsite-resume` and retry explicitly
after resolving the cause. Later source/Samba failures keep normal failed-attempt
bookkeeping and also require an explicit retry. Restic may reread unfinished sources.
Local seeds and check/receipt/restore commands are intentionally not paused here.
Mac Time Machine settings and existing iCloud policies are never changed.
For a matching pending scheduled Time Machine stage, Resume verifies and clears
the hold but leaves the staged transfer to the next eligible scheduled check;
it does not launch a direct Time Machine pass.

The dashboard sends form POSTs to `/api/backups/offsite/pause` or `/resume` with exactly
`label` and `revision`, behind the existing origin/header guards. Accepted requests
return HTTP 202; stale, unsupported, refused or unconfirmed requests return 409. It
refreshes authoritative state after either outcome and never replays a mutation.

Deploy the complete scripts cohort (both new modules are in `backup_deploy_plan.sh`
and `FROZEN_IMPLEMENTATION`) before the dashboard consumer. Runs already executing
older snapshots cannot adopt cooperative holds; their controls stay unsupported.
Do not downgrade the provider while remote holds are relied on: older workers can
read the additive status but do not enforce these holds. No NAS setup is performed
by this feature.

## Shared-folder target (no NAS admin)

### What it is and when to use it

Remote `kind: "smb"` sends the same restic repository to a plain DSM shared folder
(`Jake_Share`, user `jake`, non-admin, 3 TB quota) over Tailscale, with no software
on the NAS. restic's `rclone` backend runs the Pi's own `rclone` using its SMB backend.
The receiver in [OFFSITE_NAS.md](OFFSITE_NAS.md) remains the preferred design; use this
only because the NAS owner grants no admin access. Backup, check, receipts,
restore-test, pause and resume behave as for the receiver: `backup` and `check`
select the remote target with `--remote`; `receipts` and `restore-test` always use it.
For a monitored read on an unmetered link, see [parallel SMB reads](OFFSITE_NAS.md#parallel-smb-reads).

### What it gives up

- Not append-only on the server. The Pi's rclone runs `serve restic --stdio
  --append-only`, which stops the Pi's own tooling from deleting or replacing
  objects, but a compromised Pi can bypass it and delete the copy.
- Credentials are not bound to a repository id. A replaced folder is detected only
  by the fresh `cat config` check before each operation; a replacement after that
  check is not detected.
- `jake`'s DSM password lives in `remote.json`, root-only on the Pi, readable by Pi
  root exactly like the restic key.
- The share's 3 TB quota caps the repository; the 14 TB drive swap does not apply.
- `remote.json` is global: once its kind is `smb`, every `--remote` run for every
  label goes to the share.

### remote.json for kind smb

Keys are exactly `schema` (1), `kind` (`"smb"`), `address` (the NAS's Tailscale
IPv4), `port` (445), `share`, `path` (a relative directory inside the share;
recommended `vanpi-restic`), `user` and `password` (16 to 127 printable
characters). The file is root-owned 0600. Do not write it by hand: that puts the
password in a shell history. First set `jake`'s DSM password to a long random one
(DSM, Personal, Account). Then:

```sh
sudo /home/pi/scripts/backup/offsite_backup.sh configure-smb \
  --address NAS_TAILSCALE_IPV4 --share Jake_Share --path vanpi-restic --user jake
```

It reads the password from the terminal (or one line on stdin, for scripts), never
argv, before taking any lock, and validates every field. Its `configure-smb-run`
worker then excludes both offsite identities, checks that the
installed rclone is the pinned version and can obscure the password, and writes the
file. `--port N` overrides 445. configure-smb replaces the file atomically and can be
rerun to change a field; its JSON summary lists the labels registered in `repos.json`.

### Setup order

1. Trent shares the NAS node in Tailscale (admin console, machine, Share) and
   confirms SMB is on (DSM Control Panel, File Services, SMB).
2. Jacob accepts the share and finds the NAS's Tailscale IPv4:
   `tailscale status`, then `tailscale ip -4 NODE`.
3. Run `configure-smb` as above.
4. Create the repository, either:
   ```sh
   sudo /home/pi/scripts/backup/offsite_backup.sh init-remote \
     --label LABEL --priority 20
   ```
   which creates an empty repository on the share, registers it in `repos.json`
   and then checks the new registration as every remote run does. `20` is only an
   example (0 to 2147483647; the NAS watcher's drive choice does not apply to a
   share). It refuses a label already registered or named in `disk_policy.sh`, and
   a repository id another label already has. If the path already holds a
   repository, it prints that repository's id and registers nothing; if it is
   yours (for example init succeeded but registration did not),
   `init-remote --label LABEL --priority 20 --adopt REPO_ID` skips init and
   registers it only when its decrypted id equals `REPO_ID`. Or use the mirrored
   seed below.
5. Run the live acceptance checklist.

### Mirrored seed

This copies a drive's repository file for file, keeping its repo id, so it is used
under the drive's existing label (for example `FORT-MPLS-5TB`). The share is trusted
only after every gate below passes, in this order:

1. Mount the source drive read-only and keep it unwritable by any job: hold the
   cloud and offsite jobs as in [Locks](#locks), use the exact-label mount helper
   and do not start `backup`, `check` or a clone for that label. Leave no writer
   on either side for the whole copy. The destination `path` in the share must be
   empty.
2. The drive's repository passes the local structural check and data sample in
   [Check and hand over](#check-and-hand-over), before it leaves the van.
3. Copy on a fast link, never over a metered uplink, with `rclone copy` (never
   `sync`), excluding `locks/`, from the drive's `vanpi-restic` directory to the
   share path. Prove it byte-identical on that same link, with zero differences:
   `rclone check --download DRIVE/vanpi-restic :smb:SHARE/PATH --exclude 'locks/**'`.
   That one-off needs `RCLONE_SMB_HOST`, `RCLONE_SMB_USER` and `RCLONE_SMB_PASS` in
   the environment (or an `rclone config` entry) on the copying machine; on the Mac
   `RCLONE_SMB_PASS` takes the obscured form from `rclone obscure -`, fed on stdin.
   Never put the password in argv.
4. From the Pi, over the transport, run `configure-smb`, then
   `check --remote --label LABEL` (structure and metadata, which also compares the
   decrypted id with the registration), then
   `check --remote --label LABEL --read-data-subset FRACTION`. The subset downloads
   that share of the repository's data, so size it to the uplink: 2% of a 500 GB
   repository is 10 GB.
5. Run `backup --remote --label LABEL --only SMALL_SOURCE`, then `receipts --label
   LABEL` and `restore-test --label LABEL --receipt RECEIPT --path PATH --target
   EMPTY_DIR` on that receipt. That restore through the transport is the proof the
   share restores.
6. Only then begin routine `backup --remote` runs.

A locally seeded snapshot has no completion receipt (only a `backup --remote` run
writes one), so no `restore-test` of the drive's own snapshots exists today; steps 3
and 4 are what vouch for them. A `restore-test --snapshot ID` mode is a follow-up.

### Live acceptance checklist

This is the only proof of the SMB path. Run it with Jacob watching and record each
result in the handoff note:

1. `configure-smb`, then `init-remote --label L --priority N`.
2. `backup --remote --label L --only SMALL_SOURCE`.
3. `receipts --label L`.
4. `check --remote --label L`, then `restore-test --label L --receipt RECEIPT
   --path PATH --target EMPTY_DIR` with a receipt from step 3.
5. Start a backup and interrupt it (Ctrl-C, or `pause --remote --label L --revision R`
   with the revision from `dashboard`, as in
   [Manual remote pause and resume](#manual-remote-pause-and-resume)); confirm no
   restic or rclone process remains (`pgrep -a 'restic|rclone'`) and the next run
   resumes.
6. Run a command with a wrong label and confirm it is refused.

### Updates

Updates are Pi-side only; there is nothing on the NAS to patch. `RCLONE_VERSION` in
`offsite_config.py` pins the rclone version (`1.75.1`, without a `v`). The frozen code
snapshot copies rclone into `bin/` beside restic only for commands that reach the
remote target (`init-remote`, `receipts`, `restore-test`, `resume-run`, and `backup`
or `check` with `--remote`) while `remote.json` is kind `smb`; local seeds never copy it.

## Sources and consistency

| Tag | Paths | Treatment |
| --- | --- | --- |
| `time-machine` | `/mnt/mbp2tbkup/m4mac0.sparsebundle` | Compression off; owned nonempty Samba drain blocks new connections, zero handles required before closing idle trees; gate/handles/mount monitored; source inventory rechecked at end; transient `lock` excluded. |
| `exfat512` | `/mnt/EXFAT512` | Excludes `van-tv/` like the existing EXFAT snapshot, plus `System Volume Information/` and all `vanpi-network/`. Backed up with `--ignore-inode` (below). |
| `movingparts` | `/mnt/movingparts/Jake`, `music`, `guitar_tab_archive` | One snapshot containing those three directories, not the movie/torrent tree. |
| `borg` | `BORG_REPO` from `backup_conf.sh` (currently `/mnt/bigboi/borg/vanpi-encrypted`) | Holds `data-borg-repo` exclusively, so Borg jobs never write it mid-copy; a busy repository moves this source to the end of the run ([Locks](#locks)). Mounts bigboi through the exact-label helper and releases a mount it created. |

**Diagnostic recorder history under `vanpi-network/` is deliberately omitted in
v1**: it includes a live SQLite database. No live database/WAL copy and no online
snapshot staging are attempted. The existing `exfat_snapshot.sh` is unchanged.
Other EXFAT/media files can change while copied; these are file backups, not a
cross-filesystem application transaction. Stop editing important source files
while seeding. Restic's unreadable/changed-file errors are failures, not success.

**`exfat512` alone is backed up with restic's `--ignore-inode`** (`Source.ignore_inode`
in `offsite_config.py`). On 2026-12-19 restic re-read the whole drive each run (about
3.5 hours for 429 GiB) while uploading almost nothing. The likely cause, not confirmed
on the Pi, is that Linux's exFAT driver does not keep inode numbers stable, so restic's
default change test (modification time, ctime, size and inode) sees every file as
changed. With the flag, a file whose size and
modification time match the parent snapshot is taken as unchanged. The trade-off: a
file on EXFAT512 whose content changes while its size and modification time stay the
same is not re-read, so that change is not backed up until its size or modification
time changes. The ext4 sources and the Time Machine sparsebundle keep the default test.

Every source gets its own snapshot with `--host vanpi`, its source tag,
`--one-file-system` and `--no-cache`. Restic starts it with `offsite-incomplete`.
Local v1 removes that tag only after restic succeeds and consistency checks pass;
remote v2 retains it and publishes a separate encrypted completion receipt instead
([receipt rules](OFFSITE_NAS.md#completion-and-recovery)). Interrupted/rejected snapshots
without completion evidence are **not recovery points**. No automatic retention runs.
No restic cache fills the Pi rootfs; in-memory index cost still depends on repo size.

All source mounts are verified against the exact expected label/source, including
nested source paths. A source mount created by this run is released at the end of
that source's phase (if the run is stopping, at its end instead), and only when no
other job holds the disk. Pre-existing source
mounts stay mounted. A target mounted by the backup run is released at exit; on
SIGTERM even a pre-existing verified offsite target is released. Offsite drives are manually mounted, like bigboi, and
explicitly included in HDD ignition unmount/spindown policy and the disk lock
registry. `FORT-MPLS-5TB` is already configured this way. Unplug only after a
verified ordinary unmount; never rely on the absence of an active backup alone.

## Locks

The run conflicts only with jobs that touch the same resources. The registry,
conflict matrix and drain behavior are in [backup concurrency](CONCURRENCY.md).

| Command | Whole command | Per source phase |
| --- | --- | --- |
| `backup --remote`, `scheduled --remote`, `resume-run` | `job-offsite`, upload | source disk shared; `data-borg-repo` exclusive for `borg` |
| `receipts` | `job-offsite-read`, download | none |
| `restore-test` | `job-offsite-read`, download; target disk shared if managed | none |
| `check --remote` | both jobs, download | none |
| local `backup` / `check` | both jobs, upload by policy; target disk shared | backup as for remote |
| `init-remote` / `configure-smb-run` | both jobs; upload by policy for init only | none |
| `prepare-disk` | exclusive legacy lock and both jobs | none |

Only a remote backup and one reader may overlap. A check needs exclusive
repository access even though it downloads. A job needing both directions
claims upload then download before transfer, never switching at phase changes.
A second claim used only for exclusion never overwrites the other PID.

- `offsite_backup.sh` takes the command's job identity on fd 10 with a PID
  record, then shares the legacy lock only during the [code snapshot](#code-snapshot).
  The worker verifies the identity against the parsed command, claims the
  remaining policy locks before work, then takes disk locks. Only the Borg
  wait blocks. Never create registry inodes at runtime.
- Disks are locked before mounting, and the ignition flag is rechecked after the
  lock and before the mount, as Borg and EXFAT do. An exclusively held disk lock
  (a drain or maintenance) fails that source, or the whole run for the target.
- Borg: if `data-borg-repo` is busy, the `borg` source moves to the end of the
  run, then waits up to 3 hours, checking TERM and ignition every second. Still
  busy, only `borg` fails, with that cause, and the run result is failed. That
  wait holds no `disk-bigboi` lock, only the job, target and slot locks, so a
  finishing nightly Borg can still unmount bigboi and a bigboi drain during the
  wait leaves the run alone. With the repository held, the run takes bigboi
  shared without waiting (a drain holding it fails `borg` with that cause),
  rechecks ignition and mounts it if needed. An unmount of bigboi during the
  active `borg` phase still stops the run, as it stops Borg itself.
- Children inherit every held descriptor, so an orphaned restic still holds the
  disk and the emergency drain finds it. Release is by close, never unlock. The
  mount helper's `release` is the exception: it inherits only `job-offsite`, so a
  stalled unmount holds no other disk.
- Ending a phase, the worker closes its disk descriptor, then the mount helper
  unmounts what this run mounted only if it can take the disk lock exclusively.
  Helper exit 3 (flock reported another holder: left mounted) and exit 4 (already
  unmounted, e.g. by a drain) are recorded in the status's `cleanup_notes`, not
  errors; any other failure, a flock error included, is a `cleanup_errors` entry
  that fails the run.
- A stopping run (TERM, ignition) holds no disk, data or slot lock while
  anything is released: a phase that ends with a stop leaves its release to the
  end of the run, and a stop that arrives while a release runs closes the run's
  remaining descriptors at once. At the end, every disk, data and slot
  descriptor closes first; only then do the deferred source releases, the target
  release and the ntfy run. The ordinary drain waits only 60 s for the target, an
  unmount can stall, and ntfy can block without an uplink. The PID-bearing job
  lock (fd 10) stays held until exit.
- A stop is final once seen, even an ignition flag that clears again: the run's
  disk, data and slot descriptors may already be closed, so it starts no further
  source. A stop
  seen only during the last source's release still ends the run `interrupted`
  (exit 143), and the target is released as for any stop.
- `restore-test` locks the disk whose mounted filesystem (`findmnt -T`) holds
  `--target`; any target that is neither on such a disk nor on the root
  filesystem is refused, and so is a root-filesystem target inside `/mnt`: it
  sits in an unmounted disk's mount point, which that disk would cover (unlocked)
  once mounted. Keep the target separate from configured sources, repository
  trees and offsite state. The reader rechecks the mount and the empty
  directory's identity after fetching the receipt, before writing.
- Ignition with `umount_disks.sh --spindown` drains every attached HDD, the offsite
  drive included, so it stops the run, then unmounts and spins the drive down. A
  remote run reading only the `EXFAT512` flash drive is not drained by spindown;
  its own guard (every 5 seconds) stops it on ignition.

Policy constants in `offsite_config.py`, each a one-line change:

- `HOLD_CLOUD_SLOT = True`: local backup/check and remote initialization
  reserve upload by policy. Both iCloud jobs need upload **and** download,
  so this keeps them out of local seeds without treating local I/O as WAN
  traffic. It would not exclude a future download-only cloud job.
- `EXCLUDED_LOCAL_JOBS = ()`: the out-of-memory fallback. Setting it to
  `('borg', 'exfat')` makes a run also hold those job locks, so nightly Borg and
  the EXFAT snapshot cannot overlap it (they find their job lock busy and exit
  as for an already-running job), and a run refuses to start while either runs.
- `BORG_WAIT_SECONDS`: the Borg-phase wait budget (3 hours).

## Code snapshot

Each mutating run except `prepare-disk` executes from a private copy of its own
code, so installers can publish new code during a days-long seed. While holding
its job lock exclusively and the legacy lock shared, the launcher runs
`offsite_snapshot.py create`, which:

1. collects stale entries only for that identity: `/var/lib/vanpi-offsite/code/`
   for `job-offsite`, sibling `code-read/` for `job-offsite-read`. At most
   one copy per identity fits the 256 MiB state budget with the pinned tools.
   It walks by descriptor, never
   following a symlink, never crossing a mount or filesystem;
2. copies `FROZEN_IMPLEMENTATION` from `offsite_config.py` (every module and
   helper the run imports, runs or sources) into that directory’s `<run id>/`, laid out like
   `/home/pi/scripts/`, root-owned, directories 0700, files 0700 or 0600;
3. copies `/usr/local/bin/restic` to `bin/restic` after matching the binary
   SHA-256 pinned in `install_restic.sh` (the pin's one declaration), since each
   source starts a new restic. Only a run that reaches a kind smb remote
   (`create --remote`) also copies rclone to `bin/rclone`, verified by SHA-256 and
   pinned version; local runs never copy it;
4. re-hashes every live source and refuses if any changed during the copy;
5. writes `manifest.json` (file and restic hashes, run id, time; the deployed
   revision is null, since the cohort records none yet) and prints the root.

The launcher then closes the legacy lock and execs the snapshot's
`offsite_backup.py`; the worker refuses to run from anywhere else. The run deletes
its snapshot as its last step; a snapshot left by a killed run goes at the next
start of the same job kind. `test_offsite_snapshot_closure.py` rescans the sources and fails when the
declared closure misses a file or frozen code names a live scripts path. Live
data (secrets, state, hooks, `/etc`) and live boundaries (the metering `admit`
CLI, which imports the current package release by design) are declared
separately and never copied. Remote admission pins `backup/icloud_uplink.py`
and `connectivity_status.py` in the snapshot. The collector checks IPv4 and
IPv6 routing as root, the user running the backup, and runs only router and
antenna SSH as `pi` for the SSH identity. Those SSH children inherit neither
the root environment nor backup lock descriptors and do not multiplex
connections; the existing iCloud collector running entirely as `pi` still
uses its private connection cache.

`status`, `dashboard` and `rates` run live code without locks. They must read
what an older running snapshot writes, and a rollback's older readers what a newer
one writes. So `status.json`, `history.json`, `rates/*.bin`, `repos.json` and the
evidence files are additive-only: new fields are optional and readers ignore
unknown ones. `test_offsite_state_compat.py` checks both directions against v2
(`5ed7311`).

`remote.json` is the exception: once `configure-smb` writes `kind: smb`, code
from before the smb transport rejects it, so after a rollback remote runs refuse
and the dashboard shows the target as unknown. That fails safe; rerun the
targeted installer from the newer revision (or restore the REST record) to
return to remote runs.

### Deploying during a run

- Use the [guarded rollout and rollback rules](CONCURRENCY.md#offsite-code-snapshot-and-its-limits).
  The registry check refuses to unregister held locks. Never downgrade while
  either job is active or apply a pre-directional installer to a running reader.
- With pre-granular drain code installed, the emergency ignition path still frees
  the drive (it kills holders of the disk lock file), but the normal path refuses
  to unmount it.

## Check and hand over

A seed is not verified merely because its snapshots finished. Run the structural
check, then a data sample (or cycle disjoint subsets to cover the whole repository):

```sh
sudo /home/pi/scripts/backup/offsite_backup.sh check --label FORT-MPLS-5TB
sudo /home/pi/scripts/backup/offsite_backup.sh check \
  --label FORT-MPLS-5TB --read-data-subset 5%
```

`1/10` through `10/10` cover every pack once across ten checks; `5%` is a random
sample, not full coverage. A long check can use the same transient-unit prefix as
backup, replacing its subcommand and options. Local check excludes both jobs, holds the target
disk and the upload reservation, verifies registration/repository ID and uses no cache. It never initializes a repo.
Perform a small restore test to a separate destination before relying on the drive.

Before unplugging, verify the mount and unmount it if still mounted:

```sh
findmnt -M /mnt/FORT-MPLS-5TB -o SOURCE,TARGET,FSTYPE
sudo umount /mnt/FORT-MPLS-5TB
findmnt -M /mnt/FORT-MPLS-5TB
```

The last `findmnt` should exit 1 with no output. Any other error is not proof of
unmount. Do not use force/lazy unmount or recursive removal to work around a busy
disk. The marker is `.vanpi-offsite` at the filesystem root:

```json
{"schema":1,"label":"FORT-MPLS-5TB","repo_id":"<64 hex characters>","repo_path":"vanpi-restic","priority":10,"created":"<UTC timestamp>"}
```

It has no password. The [NAS watcher](OFFSITE_NAS.md) chooses the unique
highest-priority mounted marked drive. The Pi's root-only
`/var/lib/vanpi-offsite/repos.json` binds labels to these exact marker records and
restic IDs. Local and remote backup/check refuse mismatches and never call
`restic init`. Preserve this state with the password during Pi recovery; do not
hand-edit records merely to silence an unknown-repository refusal.

A normal failure or TERM clears only this process's populated Samba gate. SIGKILL
or power loss cannot run cleanup (reboot clears `/run`). If a gate remains without
a live unit, inspect `/run/lock/vanpi-samba-drain/mbp2tbkup` and its owner/PID before
removing it; never remove a shutdown gate or another capture worker's gate.
