# Network flight recorder measurements

[Operations and semantics](NETWORK_FLIGHT_RECORDER.md) · [Pi documentation index](../../README.md)

Measured on 2026-09-30 and 2026-10-01 UTC. These are observed values, not
guarantees; Mac and Pi throughput are not interchangeable. Raw evidence is under
ignored `tmp/network-flight-recorder/`.

## Load and latency

| Measurement | Result and scope |
| --- | --- |
| 50,000 synthetic observations, M4 MacBook, Python 3.13 | Exactly 50,000 events / 5,000 incidents; ingestion 6.322 s; full-range reports with 200 displayed rows 86.6–89.4 ms; 50-observation export 49.3 ms; database and sidecars 43,036,672 bytes. |
| Same fixture on the Pi, separate temporary database | Same counts; ingestion 134.852 s; full-range reports 767–833 ms; database and sidecars 39,358,464 bytes; RSS 78,340 KiB. |
| Live Pi report latency | 1-hour 139 ms; 24-hour 181 ms; 30-day 429 ms for 8,719 observations / 276 incidents. At 35,541 observations / 788 incidents, 660 ms. |
| Live Pi on flash, about 61.5 MiB database | Ten-minute interval: CLI 1.37 s, HTTP 2.91 s. |
| Pi steady state, isolated copy | 0.435 CPU-seconds including SSH children over 61.131 s (about 0.71% of one core); RSS 22,836 KiB. Ordinary passes 16–161 ms, minute-context passes 1.12–1.15 s. |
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
