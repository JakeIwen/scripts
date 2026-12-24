# Metered connections

## Ownership and safety

`shared/metered/` owns Python 3.9+ records, pure decisions, the consumer registry
and configuration transactions. `pi/apps/metered/` is the Python 3.11 Pi adapter.
`pi/deploy_python.py` owns its immutable package and `vanpi-metered.service`.
The flat `/home/pi/scripts/vanpi-metered` launcher is the stable SSH/shell/cloud
boundary; it fixes the Pi home and package import root. It opens no HTTP listener.

The independent service schedules every 10 seconds. Observation, API requests and
graceful-stop deadlines add to that interval. This is not a hard byte or time
cap: a failover and recovery between samples is invisible, and router connection
tracking may retain old flows. Observed route/association changes stop and resume
owned peer sessions before allowing traffic again; failure to confirm a reset
falls back to process termination. Live TCP/uTP failover validation is a release
check. A hard cap requires router enforcement, not a faster dashboard poll.

Unknown routing, association or freshness is closed for cost gating. A temporary
cloud approval bypasses only cost: source/VPN, IPv6, rule-name, association and
freshness failures remain denied. LAN Time Machine and local backups are not gated.

## Persistent records

Definitions and validation are in `shared/metered/records.py`.

- Shared config: `/home/pi/.config/vanpi/metered.json`. First-run defaults come
  only from `config.first_run_config`; rules read the record. Only the Pi writes
  this authoritative copy. SSID comparisons preserve exact case and whitespace.
- Pi permissions: `/home/pi/.config/vanpi/metered-policy.json`. Permissions never
  synchronize to another host. Timed approvals and forced-unmetered mode expire;
  all durations are at most 24 hours. Episode approvals end on an observed return
  to unmetered. Unknown preserves the current metered episode.
- Pi state: `/home/pi/.local/state/vanpi-metered/state.json`. `config_revision`
  and `policy_revision` invalidate cached admission after edits. `route_signature`
  records the last successfully enforced torrent-route identity, not merely the
  most recent read. Decision-only CLI calls cannot consume a pending route reset.
  An old or future-dated state is not permission to run. External consumers must
  also require a numeric, future `valid_until`; this deadline never outlives the
  current proof or the next mode/approval expiry. `permitted` alone is not a lease.
- Last Mac report: `mac-report.json` beside the Pi state. The status response uses
  `null` until one arrives. Reports are telemetry only; stale/future/older reports
  cannot replace a recent one or control Pi permissions.
- Torrent fallback ownership: `torrent-fallback.json` beside the Pi state. The
  adapter only requests process recovery when metering stopped that process,
  and delegates startup to the existing disk/torrent policy service.

Stores use file locks, compare-and-swap revisions, private atomic publication and
file/directory synchronization. Receipt writes and config changes are one
transaction. Only `add_ssid` may replay offline. Reused operation ids with different
content are rejected; remembered ids are acknowledged without reapplying, even if
that SSID was subsequently removed. There are at most 4096 receipts and 256 SSIDs;
capacity exhaustion refuses new edits rather than forgetting old receipts.

The registry distinguishes desired permission from actual enforcement. Consumers
without an integration are `unprotected`. `advisory` never
claims a process was stopped. Torrent `stopped_manually` means stopped outside
metering ownership, including storage/ignition policy—not necessarily a human
pressing Pause. A Low Data Mode adapter constrains the interface
when the protective consumer is *not* permitted; `permits` is a data permission,
not an instruction to turn Low Data Mode on. Python `rules.permits(...)` returns
`ConsumerState`; callers use its `.permitted` boolean, not record truthiness.

## Public commands

Run the installed launcher, not an internal Python file:

```sh
/home/pi/scripts/vanpi-metered status --json
/home/pi/scripts/vanpi-metered config --json
/home/pi/scripts/vanpi-metered is-metered -v
/home/pi/scripts/vanpi-metered allows pi.torrents -v
/home/pi/scripts/vanpi-metered ssid add 'Exact SSID'
/home/pi/scripts/vanpi-metered ssid remove 'Exact SSID' --revision 2
/home/pi/scripts/vanpi-metered mode metered --for 1h
/home/pi/scripts/vanpi-metered mode unmetered --for 1h
/home/pi/scripts/vanpi-metered mode auto
/home/pi/scripts/vanpi-metered approve pi.torrents 1h
/home/pi/scripts/vanpi-metered approve pi.icloud_backup episode
/home/pi/scripts/vanpi-metered revoke pi.torrents
/home/pi/scripts/vanpi-metered exempt pi.torrents off
```

`is-metered` exits 0 for metered/unknown, 1 for verified unmetered. `allows` exits
0 only for permission, and 1 for denied/invalid/missing state. Revision conflicts
on mutations exit 75; other invalid mutations exit 2. Status, config, mutations,
`sync` and `admit` print JSON. `status` is read-only and performs no network probes.
Admission refreshes stale evidence. `run` is the supervised loop; `tick` performs
real enforcement once and must not be used as a read-only check.

Run-time consumers: `pi.codex_update`, `pi.claude_update`, `mac.codex_update`,
`mac.claude_update` (independent weekly adapters in `shared/sh/codex_update.py`)
and `pi.ytdlp_update` (weekly controller cron) require host-local `allows` permission;
missing, failing or timed-out permission commands defer. Every scheduled Claude
check first atomically merges only `env.DISABLE_AUTOUPDATER="1"` into its existing
regular `~/.claude/settings.json`, even when denied or not due; invalid JSON is
left untouched and that adapter fails. CLI/state paths and six-hour cron entries
remain stable; flat legacy Codex state retains its cadence. Marketplace updates
remain unmanaged: `claude plugin marketplace update [name]` supports on-demand
refresh, but the inspected CLI exposes no auto-update toggle. The supported
`extraKnownMarketplaces.<name>.autoUpdate` setting and `known_marketplaces.json`
flags are intentionally unchanged rather than silently broadening the settings
merge beyond its owned environment key.

`metered_shell.bash` provides `isMetered`, `meteredAllows`, and `vanpi-metered`.
`startor [1h|4h|episode]` grants a temporary Pi torrent approval (default 1h);
`startorx` revokes it. Neither changes the global torrent/disk switches.

qBittorrent holds tag active torrents before stopping them. Only tagged torrents
resume. Removing `metered-hold` from a stopped torrent makes its stop manual;
merely stopping an already held torrent cannot distinguish user ownership.
The adapter supports qBittorrent 4 pause/resume and 5 stop/start endpoints.

## JSON boundaries

SSH sync runs `/home/pi/scripts/vanpi-metered sync`, JSON on stdin/stdout:

```json
{"ops":[{"op_id":"unique-operation-id","op":"add_ssid","ssid":"Exact SSID"}],"mac_report":null}
```

The response is `SyncResponse`: `{config, pi_state, applied}`. Use bounded,
noninteractive SSH with the configured `vanpi` alias; no second HTTP sync transport
or approval replay protocol exists. A lost response is retried with the same ids.
The Mac keeps the Pi's revision unchanged in its cache and overlays unacknowledged
restricting additions locally; it must not invent a new authoritative revision.

`GET /api/metered` returns `{ok:true, ...MeteredStatus}`: shared config, Pi policy,
Pi state, registry and the optional last Mac report.

`POST /api/metered/ssids` takes `SSIDChange`:

```json
{"op":"add","ssid":"Exact SSID","revision":0}
```

`op` is `add` or `remove`. `POST /api/metered/policy` takes `PolicyChange`:

```json
{"op":"approve","revision":0,"consumer":"pi.torrents","value":"until","seconds":3600}
```

Other operations: `approve` with `value:"episode"` and no seconds; `revoke` with
consumer; `mode` with `value:"auto"|"metered"|"unmetered"` and optional seconds
(required for unmetered); `exempt` with consumer and boolean `enabled`. All
mutations require the current revision. Foreign-host consumers are rejected.
Browser requests retain `X-Van-Dashboard: 1` and same-origin requirements. Invalid
input returns 400, stale revisions 409. CLI equivalents `edit-ssids` and
`edit-policy` accept the same records on stdin.

Cloud workers submit their freshly collected legacy probe envelope to
`vanpi-metered admit pi.icloud_backup` or `admit pi.time_machine_cloud`, receiving
`{allowed, reason}`. The short-lived package reader avoids pinning a package
release for a potentially multi-day flat cloud worker. The guarded workers still
pause transfers during probes and restart on a changed routing signature. A
refusal whose reasons are all in `icloud_uplink.UNKNOWN_UPLINK_REASONS` (no
verdict could be reached) is held, never permitted: the worker kills any running
client and re-probes for `uplink_unknown_grace_seconds` (90 s by default), like
the Mac side's 90 s grace for late Pi evidence. Every other refusal defers at
once. `pi/tests/backup/test_icloud_uplink.py` fails when a new refusal literal
appears in the shared rules without a classification.

## Mac controller

`macbook/metered/mac-metered` is the stable checkout launcher (system Python
3.9). It mirrors status/config/is-metered/allows/ssid/mode/approve/revoke/exempt
and adds `sync`, `tick`, and `low-data-mode on|off|restore`. Status and admission
are read-only: no Wi-Fi probe, SSH, tick or sudo. Missing, corrupt, expired,
future-dated or revision-mismatched state denies `allows` (exit 1) and counts
as metered (exit 0). Mutation conflicts exit 75; invalid mutations exit 2.
`status` and successful `sync` return `{config, policy, state, registry,
pi_state, pending, sync, fresh, config_cached, low_data_mode}`; `config` is the
local overlaid SharedConfig and `tick` returns HostState. The stored config file
remains the exact authoritative Pi record. `ssid add` returns
`{queued: AddSSID, pending_sync: true}`; policy mutations return HostPolicy.

`com.jacobr.metered` is a GUI LaunchAgent (Location needs a login session),
RunAtLoad plus every 15 seconds. From the checkout, install with
`zsh macbook/metered/install.zsh install`; use `prepare`, `status`, `stop`,
`start` or `uninstall` with the same script. No job is loaded by tests.
State, authoritative config cache, Pi telemetry, sync metadata and pending
operations live under `~/.local/state/metered/`; Mac permissions alone live
in `~/.config/jacobr/metered.json`. Queueing an SSID add immediately invalidates
cached admission; the next tick overlays it, without changing the Pi revision.
Remove requires `--revision` and a live Pi acknowledgement after replay.
Only confirmed gateway IP **and MAC** allow syncs every tick; elsewhere attempts
are at most once per 15 minutes (explicit `sync` bypasses this rate limit).

Mac-local observations have a 75-second lease (`STATE_TTL`), bounded by local
mode/approval expiry. On the home network, a known Pi verdict may outlive its Pi
lease and 30-second evidence freshness window, but only until its original
`evidence_at + 90 seconds` (`HOME_GRACE`). This tolerates evidence already aged
when received plus late launchd ticks; a graced verdict reports its evidence age
in the reason. Failed syncs never renew that evidence deadline. Missing/future
timestamps, missing lease deadlines, foreign hosts, config revision mismatches
and pending metered SSIDs remain rejected. The Pi's own unknown verdict is never
overridden, and each fresh Pi response replaces the cached record immediately,
including unknown or metered responses. Pi policy deadlines do not bound Mac
admission: the Mac consumes the Pi verdict, not Pi approvals or mode overrides.

The 90 seconds is an **admission deadline, not an enforcement guarantee**.
CONSTRAINED changes only during ticks; a stalled controller can leave it as-is
longer. Cached admission after a direct switch to a metered SSID lasts until the
next tick, up to `STATE_TTL` (75 seconds); that tick detects the direct SSID
regardless of home grace. If the Pi's own uplink fails over to metered while its
evidence cannot be refreshed, the Mac can learn up to approximately 90 seconds
late. `sync` refreshes decisions but never changes interface flags; `tick` is
the enforcing command. The Mac Panel shows Pi state read-only with age.

Ticks emit JSON lines to stderr for failed Pi syncs (`metered_sync_failed`, with
attempt time, elapsed sync seconds and the stored sync error) and total durations
over 10 seconds (`metered_tick_slow`, with `tick_seconds`). Stdout and state.json
remain HostState records. Both `launchd.stdout.log` and `launchd.stderr.log` in
`~/.local/state/metered/` are discovered by the existing hourly log rotator:
by default each rotates above 10 MiB with five gzip archives retained. This is
an hourly rotation threshold, not a hard instantaneous size cap; per-file
policies can override it.

Low Data Mode defaults **OFF** (`shared/settings/metered-mac.json`, separate
from HostPolicy). Run `zsh macbook/metered/install_low_data_mode_sudoers.zsh`
yourself; it verifies the LAN, installs narrowly scoped sudoers, tests the
Pi SMB Time Machine destination and restores the prior flag. A pass requires
exit 0, idle Time Machine, a **new** latest completed backup and CONSTRAINED
still set before restoration. Only then enable in the panel or run
`macbook/metered/mac-metered low-data-mode on --confirm`.
The adapter reads `ifconfig -v` (CONSTRAINED is an **extended** flag), never
sets expensive, and clears automatically when permitted, but only a flag it set
and has seen stay set since (ownership survives sleep, roaming and network
changes, so an orphaned flag never pins an unmetered network). A flag set
without its record is native per-network Low Data Mode and stays untouched; the
bit cannot name its writer, so don't combine native Low Data Mode with this
control on a network it manages. `low-data-mode restore` just applies now. Disabling
control does not clear a flag. iCloud remains advisory, not independently held.

## Deployment sequence

The Pi and Mac rollout finished on 2026-10-31; this order is for a rebuilt host or
a change to the whole cohort. Stored `policy.json` is version 2.

1. Run the whole suite from the checkout:
   `.local/test-venv/bin/python run_tests.py`. Review live hashes/units and retain
   private previous copies of the flat cohort and `policy.json`. Resolve any
   live/check-out drift before installing; preserve independent cloud pauses.
2. Preview and install the package-owned unit, initially inactive:
   `python3 pi/deploy_python.py --dry-run --activate --service vanpi-metered.service`,
   then the same command without `--dry-run`. This supports genuine unit absence;
   it refuses foreign/vendor units and overrides. It does not fabricate a flat
   predecessor or enable an inactive service.
3. Stage these non-backup files over `vanpi`: `pi/scripts/vanpi-metered`,
   `pi/scripts/metered_shell.bash`, `pi/scripts/connectivity_status.py`,
   `pi/scripts/policyctl`, and `pi/scripts/internet_switches.sh`.
   Preserve each live original before installing. Publish the CLI and connectivity
   collector first (mode 755 for executables; 644 for the sourced shell helper).
4. Keep the package unit inactive and retain a protective torrent-policy hold;
   save the pre-deploy requested policy for restoration.
   Use the scoped cloud deployers, in their documented guarded workflow:
   `bash pi/deploy_icloud_backup.sh`, then `bash pi/deploy_time_machine_icloud.sh`.
   Their cohort includes both `internet_switches.sh` and the reconciler's flat
   `/home/pi/scripts/backup/icloud_uplink.py` probe, so this is one rollout: neither
   the probe nor the gate can be treated as an independent preparatory update.
   An older probe lacks `ipv6_defaults` and verified radio-identity fields and
   makes the reconciler fail closed even on an unmetered uplink.
   The deployers must see the new connectivity collector and package CLI; an exact
   staged live file satisfies their revision check. Use the documented
   `VANPI_BACKUP_PREVIOUS_REVISION` for reviewed older live files. Do not copy
   individual cloud workers/helpers around their owner deployers. Preserve
   independent cloud pauses and resource locks. Never kill an active upload to
   deploy: wait up to 30 minutes, checking sparsely, then stop and report if its
   existing fence and inactive-worker checks still cannot admit deployment.
5. Immediately install the staged `policyctl` and `internet_switches.sh` together,
   retaining rollback copies. Run `/home/pi/scripts/policyctl --no-reconcile migrate`
   over SSH, without requesting reconciliation yet. Migration preserves disk and
   torrent switches and never grants an approval.
6. Enable and start the independent reconciler:
   `ssh vanpi 'sudo systemctl enable --now vanpi-metered.service'`.
   Verify fresh state, the actual uplink verdict, every Pi consumer's permission
   and several evaluations without tracebacks. Unknown must be held, not permitted.
   Restore the saved requested torrent setting, including after a later failure
   or rollback; when it was enabled, run `/home/pi/scripts/policyctl torrents on`
   and let the policy service start qBittorrent. On a verified unmetered uplink,
   require `pi.torrents` actual `running`, no remaining `metered-hold` tags and
   cleared fallback ownership. Do not leave seeding stopped by a deployment hold.
7. Update the dashboard from its own repo (`~/dev/van-dashboard`,
   `scripts/deploy.py`; it deploys the backend and frontend together).
   Check `http://vanpi:8788/api/metered`, the service journal and registry/state
   decoding, then open the OpenWrt sheet's Metered section in the browser. Neither
   the backend nor reconciler requires a frontend build to start, but the old
   Starlink-only switch must not be presented as a functioning permission control:
   the storage status reports `allow_starlink_torrents` as a constant **false** and
   it cannot grant an exemption.
8. Deploy the updater, pull/review/push only the yt-dlp crontab admission prefix,
   and update only the reviewed `.bashrc` wrapper lines after comparing its live
   version; do not overwrite unrelated live additions. Deploy castit through its
   own receiver deployer only while no cast is playing, then verify the full
   installed CLI, dashboard, updater, cron and receiver cohort.

For a later shared-library change, update `vanpi-metered.service` with the package
updater (its dependency digest includes shared metering code and JSON assets),
then restart the dashboard (`sudo systemctl restart van-dashboard`) or redeploy it
from its repo: it imports the same modules from the package release but keeps the
release it pinned at start. The generic sync excludes this unit; activation
must precede routine all-service updates.

Rollback must restore the flat cloud/admission/policy cohort coherently with the
matching package. Restore the saved policy file only after checking for newer
user edits; never overwrite new approvals/config as incidental code rollback.
Retain a safe torrent hold while replacing enforcement, and preserve all backup
resource locks. A rollback that only stops the reconciler leaves no cost guard.

## Verification

Offline tests cover rules, clock/freshness handling, revisions, replay receipts,
independent reconciliation and expiry, real loopback qBittorrent protocol effects,
manual holds, graceful-stop fallback, CSRF boundaries, cloud separation, shell
admission, new-unit activation/retry and unpacked package imports. Use the whole
repository runner; tests perform no live router or torrent writes.

Live checks still required after an explicitly authorized deployment: dashboard
shutdown/restart independence, hotspot-to-metered failover, return with existing
TCP/uTP peers, manual tagged/untagged holds, process/API failure, approval expiry,
and preservation of ordinary disk/ignition/manual cloud holds.

The Mac needs its own live verification after an install, and again on a rebuilt
Mac:

- **Location:** run `zsh macbook/metered/wifi_helper/verify.zsh`, after
  `zsh macbook/metered/wifi_helper/build.zsh` has installed the
  `~/Applications/MeteredWiFi.app` it launches. It reads the Wi-Fi network through a
  temporary GUI LaunchAgent and fails while Location Services does not allow
  Metered Wi-Fi. Where Location access is still undetermined, first launch the
  helper with `--request-authorization`
  (`open ~/Applications/MeteredWiFi.app --args --request-authorization`), because
  neither `build.zsh` nor `verify.zsh` requests it. `install.zsh install` does not
  check this, so an install can look successful while the SSID stays unreadable; away from the
  verified home network that makes the verdict unknown, which counts as metered.
- **Low Data Mode and LAN Time Machine:** run
  `zsh macbook/metered/install_low_data_mode_sudoers.zsh` on the van LAN and
  require the pass described under [Mac controller](#mac-controller) before
  enabling the control.
