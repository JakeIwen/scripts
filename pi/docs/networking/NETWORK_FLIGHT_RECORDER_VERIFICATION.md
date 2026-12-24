# Network flight recorder measurements

[Operations and semantics](NETWORK_FLIGHT_RECORDER.md) · [Pi documentation index](../../README.md)

Measured on 2026-09-30 and 2026-10-01 UTC. These are observed values, not
guarantees; Mac and Pi throughput are not interchangeable. The
[verification record](#verification-record) below holds the integrity, recovery
and acceptance results with their releases and times. Raw evidence is in the
primary Mac checkout under ignored `tmp/network-flight-recorder/`; it is
untracked, so this file is the only tracked copy of these figures.

## Load and latency

| Measurement | Result and scope |
| --- | --- |
| 50,000 synthetic observations, M4 MacBook, Python 3.13 | Exactly 50,000 events / 5,000 incidents; ingestion 6.322 s; full-range reports with 200 displayed rows 86.6–89.4 ms; 50-observation export 49.3 ms; database and sidecars 43,036,672 bytes. |
| Same fixture on the Pi, separate temporary database | Same counts; ingestion 134.852 s; full-range reports 767–833 ms; database and sidecars 39,358,464 bytes; RSS 78,340 KiB. |
| Live Pi report latency | 1-hour 139 ms; 24-hour 181 ms; 30-day 429 ms for 8,719 observations / 276 incidents (database 8,318,976 bytes). At 35,541 observations / 788 incidents, 660 ms (database and sidecars 32,388,216 bytes; recorder RSS 22,028 KiB). Both during historical backfill. |
| Live Pi on flash, about 61.5 MiB database | Ten-minute interval: CLI 1.37 s, HTTP 2.91 s. |
| Pi steady state, isolated copy | 0.435 CPU-seconds including SSH children over 61.131 s (about 0.71% of one core); RSS 22,836 KiB. Ordinary passes 16–161 ms, minute-context passes 1.12–1.15 s. |
| First collector pass on the Pi, isolated | 15.124 s wall / 9.631 s user CPU for the bounded syslog backlog, monitor import and antenna read. Startup work, not steady state. |
| Initial service pass under the 20% CPU quota | 22.24 CPU-seconds in about 120 s; RSS 23,516 KiB; 5,436 imported observations. Startup and backfill, not steady state. |
| Rotation on Pi rsyslog 8.2302 | At a 4 KiB test threshold, a 450-message burst left seven files totaling 30,919 bytes. |
| Count and age limits | 1,500 records into a 1,000-event limit retained exactly 1,000; an expired age policy removed everything. |
| Byte pressure | 4,000 large observations under a 4 MiB main/WAL/SHM budget retained 250 in 1,232,896 bytes. |

At the observed volume the database held about seven days of searchable
history: storage pressure had evicted 98,986 older imported observations. The
configured 30 days is an upper age limit, not a guaranteed span.

The Pi kernel exposes no memory cgroup controller, so `MemoryMax=128M` is
configured but not enforced. The CPU quota and the database, spool and
source-read bounds are active.

Readiness after a recorder update can take minutes when RAM replay runs under
the 20% CPU quota: one healthy replay outlasted a 180-second allowance, so the
installer allows ten minutes.

## Clock evidence

One structured record had receipt `2026-09-29T20:34:52-06:00` while rsyslog
parsed the classic source timestamp as `2026-09-30T02:34:52-06:00`, six hours
later. Classic syslog omits the timezone, so this is consistent with receiver
timezone inference, not proof of device clock drift. Ordering and freshness use
receipt time; both original strings stay in provenance. The antenna's wall clock
read July 2019 in September 2026.

## Known gaps in the recorded history

- Router evidence is missing between **2026-09-30 13:21:25.674 UTC and
  22:19:14.244 UTC**: unreadable rotated RAM spool files aged out before they
  could be mirrored. This is a monitoring gap, not proof of a network outage.
- One automatic recorder restart occurred at 2026-09-30 09:20:47 UTC with a
  `ValueError`; collection recovered by 09:20:53. The journal kept no code frame,
  so its origin is not proven. A preemption race between two monotonic clock
  reads could cause it, so both collector wait loops read the clock once per
  calculation.
- One flash record kept its earlier receipt/import/backfill metadata when RAM
  evidence was recovered on 2026-10-01; its fingerprint is present. The safety
  copy of that recovery is `ram-recovery-20261001T0945Z/` on flash, a one-time
  artifact.

Every bundle states the remaining observability limits: no every-client
association or end-to-end proof; no WAN/lifiwan gateway/public decomposition;
unknown UDP loss and possible antenna rotation loss; unrecoverable historical
source timestamps; approximate UBNT anchoring; bounded context, import and
retention; and no exact cross-device causal order. There is no automatic
recovery.

## Verification record

Times are UTC. Evidence filenames are relative to
`tmp/network-flight-recorder/`.

### Releases

| Release | Role |
| --- | --- |
| `network-20260930T015418Z-e164e3ea` | Initial recorder. |
| `network-20260930T021028Z-87126f5d` | Second recorder release. |
| `network-20260930T022426Z-10d451d2` | Recorder release of the installation checks. |
| `network-storage-20260930T090204Z-e02b828b` | Migration to verified flash with bounded RAM fallback. |
| `network-storage-20260930T093830Z-fba885dc` | Timer correction, active at 09:40:16; migration disabled, data not recopied. |
| `network-storage-20261001T102241Z-0dc55a92` | Spool permission and replay repair; checked live at 10:24–10:25 on October 1. |

What can still be rolled back is in
[operations](NETWORK_FLIGHT_RECORDER.md#targeted-installation-update-and-rollback).

### Installation, September 30

- A recorder-only restart stopped in 7.855 seconds, resumed eight current
  source/probe streams and reported zero automatic restarts. The database held
  28,987 rows before and 28,984 after. All 28,984 retained rows were
  byte-for-byte identical to the pre-restart copy; the other three had passed the
  30-day cutoff. SQLite `quick_check` passed. Evidence: `restart-verified.json`,
  `pi-measurements.json`, `steady-canary-final.json`.
- The interval 01:54:00–01:57:00 gave exactly 10 observations and zero incidents,
  with identical event IDs, in the browser, HTTP API and SSH CLI. The downloaded
  bundle for retained incident `6e549b26183cdfab1308525b` was valid schema 1,
  7,705 bytes.
- At 07:03 the same process had run about 4 hours 37 minutes with zero automatic
  restarts, and historical import was caught up. The preceding four hours held
  1,763 router observations, 240 heartbeats (mean interval 60.01 seconds, longest
  70.51) and four antenna observations. The database held 59,810 events in
  61.6 MiB with sidecars, passed `quick_check`, and its oldest retained event was
  2026-09-23 13:05:10. A six-hour report took 0.60 seconds; CLI and API agreed on
  a one-hour range of 624 observations and 22 incidents. Evidence:
  `check-after-hours-20260930.json`.

### Flash migration, September 30

- **Integrity:** all 60,743 pre-migration observations were preserved, none missing
  or changed. A final comparison of every stored event column against the frozen
  original again found zero missing or changed; the flash database then held
  60,803 observations. `quick_check` passed and 1,383 legacy incident aliases were
  retained. Evidence: `flash-deployment-verified-all-fields.json`.
- **Aliases:** legacy link `6e549b26183cdfab1308525b` resolved to canonical incident
  `02c28d8d18539791f546f2cf` with its unknown-end state and 64 evidence/context
  observations.
- **Agreement:** the report reader and HTTP API agreed on 329 observations and four
  incidents over 08:05:06–09:05:06, including physical record identities. The
  first flash report took 1.44 seconds, a later one 1.01. The flash data footprint
  was 87,275,310 bytes and runtime RAM data 51,907 bytes. At 09:10 all ten coverage
  entries were current; the 24-hour view held 8,496 observations and 116 incidents.
- **No SD writes:** 36 retired SD files watched for 65.159 seconds had no size or
  modification-time change, and no managed recorder writer descriptor targeted SD.
  Database, WAL and SHM descriptors pointed to flash and the collector lock to
  tmpfs, while observations rose from 60,812 to 60,817. This covers the managed
  recorder paths, not unrelated Pi services. Evidence:
  `storage-write-locations-verified.json`.
- **Borg exclusions:** a dry run with the deployed exclusion array and an isolated
  tmpfs repository excluded both retired SD paths, selected no descendant of
  `/mnt/EXFAT512` or `/run`, and selected the positive control `/etc/hostname`. The
  walk was limited to the verification paths; no archive was created and the
  production repository was untouched. The backup that began at 03:00 local time
  predated the migration and may include the frozen SD copies once. Evidence:
  `borg-storage-exclusions-verified.json`.
- **Fallback:** 28/28 storage cases passed on the Pi in an isolated checkout
  (45.918 seconds, peak RSS 42,576 KiB). A canary on the real flash and tmpfs
  filesystems with simulated availability loss kept four observations and two
  incidents with stable IDs through a restart replay in 1.505 seconds. No real USB
  unmount was tested. Evidence: `storage-acceptance-JvaGux.json`,
  `flash-runtime-canary.json`.
- **Timer correction:** after `fba885dc` the same PID stayed active for 120.040
  seconds with zero additional automatic restarts, flash mode selected and all ten
  coverage entries current. This is a bounded sample, not an uptime guarantee.
  Evidence: `flash-stability-after-timer-fix.json`.

### Permission and replay repair, October 1

- **Cause:** rotated RAM spool files were `root:root 0640`, unreadable to the
  collector (`pi` with supplementary `adm`), although flash was mounted read/write
  with 39 GiB free. A separate root receiver and unprivileged reader reproduced it
  with rsyslog 8.2302. The spool directory is `02750 root:adm` so files inherit
  `adm`; the repair preserved the contents of all eight active and rotated files.
- **Recovery:** 164 observations evicted from RAM between replay batches were
  restored from the safety copy under the recorder's writer lock, and all 3,242
  saved fingerprints were verified present on flash. Every field matches for the
  3,241 newly recovered records; the remaining one is the record listed under known
  gaps. `quick_check` passed and no physical record was duplicated. Evidence:
  `ram-recovery-20261001.json`, `snapshot-records-restored.json`.
- **Replay order:** two cases on the Pi took 17.6 seconds at 37.9 MiB peak RSS:
  1,001 pending records survived a further 1,001-record burst, and a failed replay
  resumed RAM capture and then recovered all 1,002 records. Evidence:
  `replay-order-pi-5Wrd9Z.json`.
- **Deployment:** the first update exceeded its 180-second readiness allowance and
  rolled its code back, keeping the evidence and repaired permissions. The final
  update was ready in 4.1 seconds with zero pending RAM records. Retired SD file
  sizes and modification times were unchanged. Evidence:
  `ram-repair-deployment-final.json`, `storage-repair-before.json`,
  `storage-repair-final.json`.
- **Agreement:** CLI and HTTP reports of one fixed ten-minute interval agreed on 84
  observations and two incidents. Evidence: `repair-report-agreement-final.json`.

### Test runs

- Recorder acceptance: 53/53 locally and 53/53 on the Pi (64.107 seconds, peak
  RSS 47,104 KiB). An earlier Pi run took 20.189 seconds to ingest 10,000 records,
  over a 15-second hang guard sized for the Mac; the guard is 60 seconds. Evidence:
  `pi-acceptance-*.json`.
- Dashboard history backend: 13/13 on the Pi, including the Linux mount guards that
  are skipped on macOS.
- October 1 repair: 151 local tests, 145 passed and six platform skips; all 28
  installer cases passed on the Pi.
