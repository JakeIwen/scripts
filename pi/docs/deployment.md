# Pi Python deployment

The owner performs the live cutover after review/merge. Local tests and dry-runs
are not evidence of Pi health. **Never delete or write the existing
`/home/pi/scripts/python-automation/` tree:** it is the frozen flat rollback copy.

## Architecture and ownership

`pi/deploy_python.py` resolves its checkout from `__file__`, records Git commit,
branch, checkout and dirty status, and transfers an allowlisted source release
with one SSH invocation to `pi@vanpi`. `--dry-run` and `--list-units` are local
only. The broad `pi/sync_scripts.sh` also runs the van-compute installer, whose
default target is still `pi@vanpi.lan` (its worker LaunchAgent shares that host),
so that step needs the van LAN. Only systemd operations and unit installation use sudo; it does not install
dependencies. Review dirty sources and provenance before deploying.

Allowlisted inputs are immediate Python modules in:

- `pi/apps/{audiobooks,bme280,iptorrents_watch,media_organizer,metered,video_library}`;
- `pi/apps/video_library/players` and `shared/metered`;
- `pi/scripts/python` and `shared/python`;
- explicit `pi`, `pi/apps`, `pi/scripts`, and `shared` initializers plus
  `pi/package_runtime.py`;
- audiobook `templates/audiobooks.html`, video `templates/video_library.html` and
  `static/{video_library.js,video_library.css}`;
- the units named in the installer's `SERVICES` table.

There is no recursive transfer of `pi/`. Secrets, configs, tests, frontend builds,
node_modules, caches, bytecode, system-monitor code and the sibling `van_compute/`
package are not inputs. Source symlinks are rejected. Python 3.11+ is required, including the
existing BME280 venv (currently 3.11.2).

```text
/home/pi/scripts/python-packages/
  releases/<24-hex-digest>/manifest.json
  releases/<24-hex-digest>/{pi,shared}/...
  current -> releases/<digest>
  previous -> releases/<prior-digest>
  .install.lock
  activated.json                            # host activation gate (every completed unit)
  service-state/<unit>.json                  # completed service dependency digest
  pending-restarts/<unit>.json               # durable reload/restart intent
  pre-package-units/<unit>.backup/<unit>     # first flat unit, saved once
  pre-package-units/<unit>.backup/<unit>.d/   # effective local drop-ins, if any
  pre-package-units/van-dashboard.service    # scripts-era dashboard backup; nothing reads it
/home/pi/scripts/python-automation/          # frozen recovery copy, never written
```

The receiver validates regular-file paths, hashes, completeness and Python syntax
before publishing an immutable release. It serializes installation and collection
under `.install.lock`. `current`/`previous` are atomically replaced. Identical
inputs/provenance verify the existing release; provenance-only differences can
publish a release without restarting any service.

### Consumers

| Consumer | Owner and runtime |
| --- | --- |
| `van-dashboard.service` | Not a package unit: the van-dashboard repo (`~/dev/van-dashboard`) deploys, restarts and rolls back its backend and React releases under `/home/pi/van_dashboard/`. Its `PYTHONPATH` puts `current` second, for `pi.apps.metered`, `shared.metered`, `pi.package_runtime` and the media organizer records; it records its pinned release in `/run/van-dashboard/package-release`, and GC keeps that release (`EXTERNAL_CONSUMERS`). A package update never restarts it. `--activate`/`--update` and broad sync's preflight accept only `/usr/bin/test` prechecks and `/usr/bin/python3 -P -m van_dashboard[.<submodule>]` launches, with separate tokens and optional arguments, in systemd's effective commands and every non-empty on-disk Exec directive. Unknown launchers, pending reloads, unreadable files and incomplete state refuse; genuinely absent units pass. The explicit property query excludes ExecMain status metadata. |
| `video-library.service` | Package; `/usr/bin/python3 -P -m pi.apps.video_library`; port 8789; DISPLAY and DBUS set for Sonos/VLC. |
| `audiobooks.service` | Package; `/usr/bin/python3 -P -m pi.apps.audiobooks`; port 8787. |
| `bme280-mqtt.service` | Package; `/home/pi/pyvenv/bin/python -P -m pi.apps.bme280`. |
| `pi/.bashrc` | Package-root/utility PYTHONPATH and current-release `ipinfo`, VLC and Sonos helper paths; installed by broad sync. |
| `pi/sns.sh` | Sonos wrapper; preserves an inherited import path (including the saved flat video unit on rollback) and supplies package utility paths for clean interactive use. Runs shared argv validation without ALSA changes; the exec-only movie check remains compatible with frozen rollback. |
| `pi/scripts/log_position.sh` | Calls the current release's VLC helper; installed by broad sync. |
| `system_event_monitor.py` and `system_monitor/`, other script services/cron/timers | Coherent broad-sync layout under `/home/pi/scripts`, not a package release. The shim retains the script/package switch for `main` and recorder `redact_log_message`; `system_monitor` internals use relative imports in both layouts. |
| `van_compute` | Coupled independent Mac/Pi installer from `/Users/jacobr/dev/van-compute`; no package copy. |
| `youtube-cast.service` | Not a Python package release or broad-sync input. castit's `youtube/receiver/deploy.sh` (`~/dev/castit`) owns `/home/pi/youtube-cast/`; YouTube DIAL port 8794, LAN/loopback status and TV-code page port 8795. |
| historical `raspbian_setup.sh` and archived path-repair tools | Not package bootstrap or deployment paths. Do not use them to refresh the frozen flat directory. |

`-P` removes the unsafe working-directory import entry. Each unit sets
`PYTHONPATH=/home/pi/scripts/python-packages/current`; video additionally
includes `current/shared/python` for the `sns.sh` subprocess. `pi.__path__` (and `shared.__path__`) pins the resolved release
at import time. Bytecode writing is disabled for every package service and the shell
utility entrypoints, so interactive imports cannot dirty releases with `__pycache__`.

The video unit's Python/asset prechecks point into the package tree, including
nested `players/` and `shared/python/sonos_tasks.py`; it also checks
`/home/pi/sns.sh` and `/usr/bin/vlc`. `players/` is a namespace subpackage; video
imports are package-only. `video_library_server.py` holds the package entrypoint's
`main` dispatch and `video_asset_catalog.py` its public `__all__` exports; both
files must stay for the unit's readability prechecks.

Each service has its own digest: its entire allowlisted app (video includes assets
and players), common Pi initializers/record helper, and for video the Sonos helper
and shared initializers. A unit-only change reloads/restarts that service. An unrelated
app change does not restart it. Selection with `--service` affects unit installation
and restarts, not release contents: all allowlisted sources are staged and the
shared `current` changes. Utilities use current at each invocation.

## Cutover and retry policy

Default deployment **stages only**. First switch of **each** flat service requires
`--activate --service <unit>`; ordinary `--update` refuses an unactivated or
flat-restored selected service. This explicit gate makes the supervised service
order deliberate and prevents a future broad sync from undoing a rollback.
Omitting `--service` selects every package unit; the option may be repeated.

Before any link/unit changes, all selected services are checked. First activation
requires the exact expected flat ExecStart interpreter and script, not a comment
containing a familiar pathname. The live unit and effective local drop-ins are
saved once. Symlinked units/drop-ins, nonlocal or stale effective drop-ins and
drop-ins overriding package launch/runtime settings are refused for operator
review, never silently ignored. Existing unrelated drop-ins are left untouched.

Changed active services restart; deliberately inactive services stay inactive,
**even on first activation**. A restart intent is persisted before changing
`current` or copying any selected unit. A failed reload/restart leaves per-service
pending state; repeat the same activation/update command. A formerly active
service still retries if the failed restart left it inactive. Successful services
save their own digests immediately, so a failure later in a multi-service deploy
does not cause completed services to restart again. Matching unit bytes do not
hide an unfinished daemon-reload. Do not erase pending state to claim success; use the rollback below.

### Broad sync and scoped video deployment

`pi/sync_scripts.sh` remains pinned to `/Users/jacobr/dev/scripts`, the primary
trusted checkout, because it publishes ignored private inputs. Its compute phase
uses `VAN_COMPUTE_CHECKOUT`, defaulting to the absolute sibling
`/Users/jacobr/dev/van-compute`. Its read-only
preflight requires `activated.json` and every package unit's service-state marker
before any upload. The block remains until the supervised service cutovers complete and
returns after a rollback. Do not bypass it.

After the preflight, sync waits for home files/hooks/secrets/Samba/tmpfiles/scripts
and non-package units, then runs **only** `deploy_python.py --update`, then the
conditional compute installer from `VAN_COMPUTE_CHECKOUT` last. The package
`SERVICES` table supplies the
local `--list-units` exclusion list; generic service staging cannot install any
package unit. The independent storage exclusion file protects recorder/storage
ownership.

`--legacy-flatten` only fails with an explicit retired/frozen-tree error,
including dry-run. `pi/deploy_video_library.sh` also refuses without connecting
and points to the package installer. Its `--rollback` to v1 is deliberately retired: rewriting
the only frozen fallback or installing a flat unit behind package state is not a
safe escape hatch. Use saved-unit rollback instead. Video database rollback and
v1 migration recovery are separate from package rollback; neither this cutover
nor its rollback restores, replaces or deletes a media database.

## labwc idle blanking

`pi/configs/labwc/autostart` and `pi/configs/labwc/blank-when-idle.sh` are the
source copies for `/home/pi/.config/labwc/`. Like the other user home files,
`pi/sync_scripts.sh` copies them rather than symlinking a Pi checkout. Its
non-Python phase creates the directory and uses `scp -p` to preserve modes
(`autostart` 0644, the hook 0755); it leaves `rc.xml` and other desktop settings
alone. The labwc copy step does not restart labwc or swayidle or operate the
display. Broad sync still performs its other documented deployments.

The autostart runs swayidle with a 600-second timeout. VLC and Van TV's mpv
use Xwayland without a Wayland idle inhibitor, so the hook watches their
processes before blanking through wlopm. castit's receiver relies on the
`pgrep -x mpv` check holding the screen on while its player exists; retain it.

## Swap

zram is the Pi's only swap: `zramswap.service` (package `zram-tools`,
`/etc/default/zramswap`: zstd, 50% of RAM, priority 100). The 2 GiB
`/var/swap` file was removed on 2026-11-14 to free SD space (it had 0 B in
use while zram held about 1.1 GiB): `dphys-swapfile` was disabled and purged,
so no unit recreates the file at boot. Don't reinstall `dphys-swapfile` or
add a swap file on the SD card; if memory runs short, raise zram's share in
`/etc/default/zramswap` instead. The `dphys-swapfile` comment in
`pi/configs/fstab` is historical.

## Orchestrator cutover checklist

The Pi's package services are all activated; this checklist is for reactivating a
service after a flat rollback, or for a rebuilt host that meets the prerequisites
below. Run it **after merge**, from the primary Mac checkout. Stop other
installers/factory smokes first. Recheck live units, dependencies and health; this
runbook is not evidence they match the recorded 2026-10-03 state.

### Rebuilt host prerequisites

The three first switches below do not bootstrap an empty host. Before step 1:

- Restore the flat units for `video-library.service`, `audiobooks.service` and
  `bme280-mqtt.service` to `/etc/systemd/system/`, and the frozen
  `/home/pi/scripts/python-automation/` tree they run. The original units are saved
  as `pre-package-units/<unit>.backup/<unit>` under
  `/home/pi/scripts/python-packages/`. First activation refuses when one of these
  units is missing, or when its `ExecStart` is not the expected flat command.
- Enable and start the restored units. The installer never enables a unit and
  leaves an inactive one inactive, so the `active` checks below would fail.
- Put `pi/sns.sh` at `/home/pi/sns.sh` by hand, and install VLC and the BME280 venv
  (`/home/pi/pyvenv`). The packaged video unit's `ExecStartPre` checks require
  `/home/pi/sns.sh` to be readable and `/usr/bin/vlc` to be executable. Broad sync
  installs `sns.sh`, but only after every package service is activated.
- Restore a `/home/pi/.bashrc` that matches a version of `pi/.bashrc` in this
  checkout; broad sync's preflight refuses any other.

Before step 4, also activate the fourth package unit, `vanpi-metered.service`,
through the
[metered deployment sequence](networking/METERED_CONNECTIONS.md#deployment-sequence).
It has no flat predecessor, so its first activation requires the unit, its drop-ins
and its saved state to be absent. Until it is activated, `--update` without
`--service` refuses with `explicit --activate --service vanpi-metered.service
required`, and broad sync refuses because it needs `activated.json` and the
`service-state/<unit>.json` marker of every package unit.

### Checklist

```bash
cd /Users/jacobr/dev/scripts
git status --short
python3 pi/deploy_python.py --dry-run
python3 pi/deploy_python.py --dry-run --update
ssh pi@vanpi 'for u in video-library audiobooks bme280-mqtt; do /usr/bin/systemctl cat "$u.service"; /usr/bin/systemctl is-active "$u.service"; done'
ssh pi@vanpi '/usr/bin/python3 --version; /home/pi/pyvenv/bin/python --version; test -r /home/pi/sns.sh; test -x /usr/bin/vlc; test -r /home/pi/scripts/python-automation/video_library_server.py; test -r /home/pi/scripts/python-automation/audiobook_server.py; test -r /home/pi/scripts/python-automation/bme280_mqtt.py'
python3 pi/deploy_python.py
```

Expect the plan to name every package unit and sources solely under this checkout.
Staging prints `RELEASE .../releases/<digest>`, restarts nobody and does not switch
current. Review its provenance/dirty flag. Check Python >=3.11 in both environments.
Do not start parallel media/sensor production workers as a smoke.

**1. Video first switch**, then verify before proceeding.

```bash
python3 pi/deploy_python.py --dry-run --activate --service video-library.service
python3 pi/deploy_python.py --activate --service video-library.service
ssh pi@vanpi '/usr/bin/systemctl is-active video-library.service; /usr/bin/journalctl -u video-library.service -n 60 --no-pager; curl --retry 10 --retry-connrefused --retry-delay 1 -fsS http://127.0.0.1:8789/api/status'
```

Expect `active`, HTTP 200 JSON on 8789, no import/precheck errors, and a saved
`pre-package-units/video-library.service.backup/video-library.service`. Confirm
normal UI/library/resume state. Sonos routing, desktop VLC playback and audio
volume need an intentional owner playback test, not an automated mutation.

**2. Audiobooks first switch**.

```bash
python3 pi/deploy_python.py --activate --service audiobooks.service
ssh pi@vanpi '/usr/bin/systemctl is-active audiobooks.service; /usr/bin/journalctl -u audiobooks.service -n 60 --no-pager; curl --retry 10 --retry-connrefused --retry-delay 1 -fsS http://127.0.0.1:8787/ > /dev/null'
```

Expect `active`, HTTP 200 on 8787 and unchanged audiobook/resume state.

**3. BME280 first switch**.

```bash
python3 pi/deploy_python.py --activate --service bme280-mqtt.service
ssh pi@vanpi '/usr/bin/systemctl is-active bme280-mqtt.service; /usr/bin/journalctl -u bme280-mqtt.service -n 100 --no-pager'
ssh pi@vanpi "/usr/bin/timeout 30 /home/pi/pyvenv/bin/python -c 'import paho.mqtt.subscribe as s; [print(m.payload.decode()) for m in s.simple(\"vanpi/sensors/vanpi_bme280_1/state\", hostname=\"127.0.0.1\", msg_count=2, retained=False)]'"
```

Expect `active`, no import, I2C, broker connection or restart-loop errors, and two
fresh JSON readings with temperature, humidity and pressure roughly ten seconds
apart. The existing publisher does **not** log each publication, so clean journal
lines alone are not proof; the subscription deliberately ignores retained samples.
A timeout or missing samples is a failed verification. Preserve the existing
venv/interpreter.

**4. All records, idempotence, then utility/home-file sync**. All four package
units, `vanpi-metered.service` included, must be activated first.

```bash
ssh pi@vanpi 'for u in video-library audiobooks bme280-mqtt; do /usr/bin/systemctl show -p ActiveState -p MainPID -p InvocationID "$u.service"; /usr/bin/python3 -m json.tool "/run/$u/package-release"; done'
python3 pi/deploy_python.py --update
bash pi/sync_scripts.sh
ssh pi@vanpi '/usr/bin/readlink -e /home/pi/scripts/python-packages/current; /usr/bin/readlink -e /home/pi/scripts/python-packages/previous'
```

Each active record must match systemd PID/invocation and name
`.../releases/<digest>/pi`. The repeated identical update should report
`"restarted": []`. Broad sync supplies the utility shell files (`.bashrc`,
`sns.sh`) without flattening anything. It may independently update non-Python
dependencies/compute; review their own validation. Expect no package-record
warnings.

On a host that already has working shell files, the first switches do not need new
versions of them: the package video unit supplies the Sonos path itself, so it has
no prerequisite on a new `.bashrc` or `sns.sh`, and older interactive helpers keep
using the frozen flat copy until broad sync. The video unit does require a readable
`/home/pi/sns.sh` to exist, which matters on a rebuilt host.

If any step fails, stop and inspect logs. New tracebacks, import errors, missing
prechecks, ownership errors, restart loops or API regressions are rollback
triggers. Retry only understood transient reload/restart failures.

## Per-service flat rollback

These exact commands run from the primary Mac checkout. **Select exactly one**
service; repeat for others only if needed. They hold the installer lock, verify
the saved unit contains the expected flat command, restore it, retire only that
service's activation/retry state, reload systemd and restart it. No release links,
flat files, application data or frontend assets are changed.

For video:

```bash
cd /Users/jacobr/dev/scripts
UNIT=video-library.service
FLAT=video_library_server.py
```

For audiobooks instead:

```bash
UNIT=audiobooks.service
FLAT=audiobook_server.py
```

For BME280 instead:

```bash
UNIT=bme280-mqtt.service
FLAT=bme280_mqtt.py
```

Then execute this single command (not a heredoc):

```bash
ssh pi@vanpi "bash -s -- '$UNIT' '$FLAT'" < pi/rollback_python_service.sh
```

The reviewed rollback script restores `pre-package-units/<unit>.backup/<unit>`.
It prints the retired state directory
and restored unit. Check `active`, logs and the relevant HTTP/MQTT checks above.
Broad sync is now blocked until explicit reactivation; an ordinary package update
also refuses the flat unit even if someone forgot to retire its state marker.

The installer never edits drop-ins. Their saved copies are recovery evidence;
leave current drop-ins in place. The rollback script requires them to match the
saved copies; if a separate owner changed them, stop and reconcile that owner's
version instead of overwriting it. Never
concurrently run package rollback and a network or other service installer.
After diagnosis, run `--activate --service "$UNIT"` explicitly and reverify; the
original flat backup is never replaced.

## Automatic release retention

Every successful stage/activate/update attempts best-effort GC under the same
exclusive lock. It keeps current, previous, just-installed, the newest three
(by directory mtime, digest tie-break), and **the verified running release of
every package service and of each `EXTERNAL_CONSUMERS` unit** (another repo's
service importing this release: `van-dashboard.service`), even if none of the
links points to it. At most 16 retired releases
are removed per install, oldest first. This is a retention target, not a quota.

Each production entrypoint writes its pinned `pi.__path__`, PID and
`INVOCATION_ID` atomically to `/run/<service-name>/package-release` before starting
the original worker; each package unit has `RuntimeDirectory=` and mode 0750,
and the van dashboard writes the same record through `pi.package_runtime`.
Write failure only warns. The record is not an installer's guess based on
current. GC checks PID/invocation against `systemctl show` independently for
every package service and external consumer.

Any missing/unreadable/mismatched record, transitional/unknown state or query
failure skips deletion. Only inactive/failed with MainPID 0 needs no record.
This also deliberately retains everything while an active service still runs
flat during partial cutover or rollback. Immediately after a Type=simple restart,
systemd can return before the entrypoint writes its record; a later install
retries GC. Do not treat an install's success as proof collection ran.

The collector's safety boundary: held lock/inode, canonical
owned root, exact release names, recognized manifests/trees, filesystem identity,
no symlinks/hardlinks/foreign or writable nodes, no unknown files, and complete
mountinfo checks including same-device bind mounts. It revalidates immediately
before fd-safe recursion. Ambiguity keeps everything; a deletion failure never
fails the install. JSON `gc` reports status, kept, removed, reason and any deferred
backlog. It never traverses flat files, backups, state journals, compute or
frontend trees. Do not replace it with a blanket recursive cleanup.

Custom long-lived package consumers must hold a shared `.install.lock` for their
entire lifetime and stop before deployment:

```bash
ssh pi@vanpi '/usr/bin/flock -s /home/pi/scripts/python-packages/.install.lock /bin/bash'
```

Short flat-import utility subprocesses use standalone modules; do not hold the
installer lock inside `sns.sh` invoked by a restarting video service, which
would deadlock that restart.

## Network installer boundary

`deploy_python.py` owns the package releases and package units; the van-dashboard
repo owns the dashboard's backend, unit, `van-dashboard.service.d/network-storage.conf`
drop-in and React releases. The storage installer owns recorder, storage and
logging files only, never package, frozen flat or dashboard files, and never
restarts the dashboard: its readiness check reads the dashboard's
`/api/network-history` endpoint plus a direct recorder CLI report. Use
`deploy_network_storage.py check/apply --recorder-only` for routine
recorder/spool changes.

Historical storage manifests containing any dashboard target (flat backend,
unit, storage drop-in or React release) are rejected in their entirety,
including rollback, before reads/stops/writes. Do not edit manifests or bypass
guards using an old installer. Recover recorder code with a reviewed forward
deployment retaining the current ownership guards. The original recorder
installer, `deploy_network_flight_recorder.py`, is retired and refuses every
action. Neither installer bootstraps package services. See
`networking/NETWORK_FLIGHT_RECORDER.md` for storage/retention, provenance and
manifest-specific rollback safeguards.

For a coupled recorder/dashboard change, ship a backward-compatible recorder
first with the storage installer's recorder-only workflow, verify flash/readiness,
then deploy the dashboard from its repo. Never downgrade a provider underneath a
consumer needing its new contract.

## Verification limits

Offline tests validate archive integrity, frozen-tree preservation, per-service
cutover/retry/idempotence, unit ownership, entrypoint dispatch/records and fail-
closed GC. Application regression suites remain authoritative for behavior.
Python 3.11 grammar checks on another interpreter do not prove Pi dependencies,
GPIO/I2C, MQTT publication, desktop DBUS/VLC/Sonos playback, systemd permissions,
actual frozen-backup freshness or runtime record identity. Those require the
supervised live checklist above.
