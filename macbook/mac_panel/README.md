# Mac Panel

Open <http://127.0.0.1:8769/> or run `macpanel` in Jacob's interactive shell.
The BTT menu-bar item and shortcut open the same page.

## Install and control

From `/Users/jacobr/dev/scripts`:

```sh
zsh macbook/mac_panel/install.zsh
```

The installer creates a standard-library-only Python environment at
`~/.local/share/mac-panel/venv` from `/opt/homebrew/bin/python3`, preserving a
broken previous environment beside it. Re-running it safely regenerates the
LaunchAgent, including after an interpreter-path change. No sudo is used.

Use these commands from any directory. `prepare` only generates and lints
configuration; it does not install a job. `status` is read-only and exits nonzero
unless installed configuration, enabled registration, launchd PID, HTTP health
and the private ownership record all agree.

```sh
~/.local/share/mac-panel/venv/bin/python /Users/jacobr/dev/scripts/macbook/mac_panel/panel_service.py prepare
~/.local/share/mac-panel/venv/bin/python /Users/jacobr/dev/scripts/macbook/mac_panel/panel_service.py install
~/.local/share/mac-panel/venv/bin/python /Users/jacobr/dev/scripts/macbook/mac_panel/panel_service.py status
~/.local/share/mac-panel/venv/bin/python /Users/jacobr/dev/scripts/macbook/mac_panel/panel_service.py start
~/.local/share/mac-panel/venv/bin/python /Users/jacobr/dev/scripts/macbook/mac_panel/panel_service.py stop
~/.local/share/mac-panel/venv/bin/python /Users/jacobr/dev/scripts/macbook/mac_panel/panel_service.py restart
~/.local/share/mac-panel/venv/bin/python /Users/jacobr/dev/scripts/macbook/mac_panel/panel_service.py verify
~/.local/share/mac-panel/venv/bin/python /Users/jacobr/dev/scripts/macbook/mac_panel/panel_service.py uninstall
```

`stop` disables and unloads the agent until `start`. `restart` and `verify` request
an authenticated graceful exit and prove KeepAlive starts a different PID and
instance. `uninstall` removes only registration; data and the environment remain.
Uninstall before moving the checkout. The agent starts at GUI login, not before
login at boot.

- Job: `gui/<uid>/com.jacobr.mac-panel`.
- Installed plist: `~/Library/LaunchAgents/com.jacobr.mac-panel.plist`.
- Prepared plist: `tmp/mac-panel/com.jacobr.mac-panel.plist` in the repository.
- Log: `tmp/mac-panel/panel.log` (private).
- Ownership record: `tmp/mac-panel/ownership.json` (mode 600; includes the instance
  token; do not paste it into reports). Written only after a successful bind and
  removed by its owning instance on exit.

Python edits take effect only after a restart. When `/healthz` reports
`source_changed`, the page header offers the same confirmed restart as the services
table. That check watches only `*.py` directly under `macbook/mac_panel/`, not
`shared/python/`. Static files are read per request.

## Sections and owners

Sections are grouped in the sidebar; the hash opens one. Each row names the owner
CLI or module that holds the section's state. The panel only relays validated
requests to it.

| Group, section (hash) | Reads and commands |
| --- | --- |
| Overview (`#overview`) | Reads light mode from `/api/light-mode` only while Overview is shown (on opening, on returning to the tab, on Refresh, after its switch, and every 15 s), and redraws other sections from the state registry without fetching. Quick controls: Light mode, Low Data Mode, network verdict, llm-restore. |
| Jobs & services, Services (`#services`) | `/bin/launchctl list` plus user `com.jacobr.*` plists; installed system daemons use `launchctl print system/<label>`. A job that `launchctl print-disabled` lists as disabled shows grey "disabled". The inventory carries each log's path, stream and modification time. `GET /api/services/logs/<label>` returns bounded, redacted tails on demand. Confirmed `POST /api/services {action: restart / start / stop, label, confirmed: true}` for user agents: restart is `launchctl kickstart -k`; stop disables then boots out, so KeepAlive cannot undo it; start enables then bootstraps or kicks. Stop and start are refused for `com.jacobr.mac-panel` itself; the header's restart stays. Daemons: restart only, through `sudo -n /bin/launchctl kickstart -k system/<label>`, offered when the sudoers rule below is present. |
| Jobs & services, Deferred jobs (`#deferred`) | `/bin/zsh macbook/scripts/deferred.zsh list --json`; `cancel`, `retry`, `reschedule`, `run-now`, `add` and `add-agent` stay owned by that CLI. See [Deferred jobs](#deferred-jobs). |
| Jobs & services, Crontab (`#crontab`) | `/usr/bin/python3 -B macbook/scripts/crontab_sync.py status --json` reads the tracked and live crontabs. Pause, resume, install and run-now use the same CLI with the displayed revision. Each job carries its next runs for the schedule chart. Log modification times are hints, not proof a job succeeded. |
| Jobs & services, Automations (`#automations`) | `shared/python/tool_automation.py` loads declarations from `shared/automations/`. Each status command prints one validated `status_record`. Declared actions run through the tool's fixed argv and timeout, confirmed when declared. An action declared `async` (the Codex/Claude "Check for updates now", `check-now`) runs as a background task, and its card shows the receipt. |
| LLM, llm-restore cards (`llm-restore`; inside `#usage` under the budgets card, anchor `snapshots`; `#llm-restore` opens LLM) | `/usr/bin/python3 -I -B shared/sh/llm_restore.py --cron --json`; on/off adds `on` or `off`. That CLI owns its crontab block. `--saved --json` lists the saved sets, shown with the automatic restore list. See [llm-restore snapshots](#llm-restore-snapshots). |
| Network, Metered (`#metered`) | `macbook/metered/mac-metered status --json` and its mutations: SSID add (offline) and remove (needs the Pi and its revision), sync, approve, revoke, mode, exempt and Low Data Mode. Pi consumers are approved on the Pi; the panel shows what the Pi reported. A history card plots the verdict, Low Data Mode and each consumer from the history store. |
| Mac, Resources (`#resources`) | `GET /api/resources` and `POST /api/resources` (backend `resources_adapter.py`, no sudo). See [Resources](#resources). |
| Mac, Amphetamine (`#amphetamine`) | `macbook/scripts/amphetamine_control.py status/configure`. The automatic-lock switch and the idle-minutes field save through `configure` with the displayed revision. The battery cutoff is read-only (Amphetamine owns it). |
| Mac, BTT guard (`#guard`) | `/usr/bin/python3 -B macbook/bettertouchtool/btt.py guard`: `checkpoint --list`, `audit` (fresh and read-only on every load), `service status`, `acceptance` (shown as Auto-accept; drift pending acceptance is yellow), `inspect`. Inspect and audit are unconfirmed. The known-good checkpoint (`checkpoint --accept-current`, adding `--replace` only after a fresh active-checkpoint check) is armed and sends `confirmed: true`. Repair is Terminal-only. |
| Mac, ntfy alerts (`#ntfy`) | Reads only routing metadata from `~/.claude/settings.json` hooks and `~/.codex/config.toml` notify; destinations are never read or shown. The one action is a confirmed test through `guard notify-test --send`. |
| Mac, Logs (`#logs`) | `/usr/bin/python3 -B macbook/scripts/log_rotate.py inventory --json` (with `PYTHONPATH=shared/python` through `cli_runner`; no `-I`, which would hide the script's package) lists the logs the Mac's jobs write. The section adds the `com.jacobr.log-rotate` agent's launchd state. See [Logs](#logs). |
| LLM (section id and hash `usage`) | `/usr/bin/python3 -I -B /Users/jacobr/config/mac/usage-budget/usage_budget.py facts --json`, a read-only subcommand that reads the cached snapshot only. Gauges for the Claude, Fable and Codex windows and credits (a Codex week spent into credits is said to be used up, with no percentage), the routing lean, builders, review, parents, models (marked when a newer model or an agent mismatch is found) and availability, and two line charts (allowance left, credits left) from the history store. No account identity is exposed. The usage-budget settings card (fields, Save, Reset, revision conflicts) loads from `/api/settings` on each refresh through the section's `load()`; polling pauses while it has unsaved edits. The usage payload and the llm-restore cards load independently, so a failure in one leaves the other working, and a restore action refreshes only the restore cards, never a half-edited settings form. |
| Settings (`#settings`) | `shared/python/tool_settings.py` loads declarations from `shared/settings/` (plus `~/.config/jacobr/declarations/`) and revision-checked values from `~/.config/jacobr/`. Save checks the revision; a conflict offers Reload. Reset is armed and sends `action: "reset"` with `confirmed: true`. A declaration that cannot be loaded becomes an error card on that tool alone. The usage-budget tool's card is not shown here: a pointer card links to the LLM section, and its fields are searched there (`USAGE_SETTINGS_TOOL` in `section_copy.mjs`). |

A new automation joins the panel by adding its declaration under `shared/automations/`
and a status command that prints a `tool_automation.status_record`. The automation
tool remains the owner of its durable state and of every mutation the declaration
exposes.

### Deferred jobs

- **Run now** returns an asynchronous task receipt shown in the row. Receipts are
  bounded and reset when the panel restarts.
- The add form takes a name, a due time, a description and a script (must start
  with `#!`), plus optional `attempts` and `timeout`. The adapter writes the script
  to a private temporary file for `deferred.zsh add` and deletes it.
- The Add agent job form (`add-agent` action) takes a name, due time, description,
  where it runs (this Mac or vanpi), the prompt as pasted text or, for vanpi, an
  absolute path on the Pi, and optional model and effort (both offered from the listing's `agent_choices`; on the Mac an alias or "Full model ID…"; without the choices the form says it cannot add agent jobs), working folder, Ready
  condition, attempts, timeout and (vanpi) run timeout. The adapter validates every
  field first, then writes pasted text to a private temporary file for
  `deferred.zsh add-agent --host ...` and deletes it.
- Agent jobs show host, model and effort tags and, for vanpi, the Pi run's state
  (`remote_state`) and id.
- A cancel the CLI refuses because a Pi run may still be active answers 409
  `remote-active`, and the row then offers **Abandon job** (`cancel --abandon`).
- **Run now** and **Retry** on a job whose listing carries a `relaunch_id` (its Pi
  attempt may still be active) are armed with a confirmation that names that id and
  says another run starts. They send it as `relaunch` (a launch token or Pi run id,
  passed as `--relaunch ID`). The adapter reads the current listing first and accepts
  `relaunch` only when it equals that job's `relaunch_id`; when the listing names
  none, it accepts none. Otherwise it answers 409 `relaunch-unconfirmed` before
  anything runs. The CLI checks again under the checker lock and has the last word.
- The listing names a `relaunch_id` only for an attempt that may still be active with
  nothing left to collect, so the panel never abandons a run the inventory still
  shows running (for example a job that is `failed` while a Run now started a run
  still `running` on vanpi): that run is collected, not replaced.
- After a 409 the section reloads, so the confirmation is asked again from fresh state.
- A reschedule the CLI refuses because the vanpi job has launched answers 409
  `reschedule-launched`. The row offers no Reschedule for a vanpi job whose
  `remote_state` is not `unlaunched`; the reason sits behind an info icon.
- A Pi run-now whose run is still going (exit 4, message `running ...`) shows "still
  running on vanpi; a later check collects it", not a failure, both when watched from
  the click and when resumed after a reload. The card's receipt line says so only
  while `remote_state` is `running` or `launching`.
- Job names stop at 60 characters. For vanpi the form hides Attempts and the request
  omits it: a vanpi job starts one Pi run by itself, and the adapter answers 400 to
  any `attempts` but 1. The timeout must be at least 390 s, or 420 s with a Ready
  condition.
- A vanpi working folder under this Mac's home, a due time skipped by daylight saving
  and text that is not UTF-8 encodable are 400s before anything is staged.
- A job whose agent or Pi fields contradict each other shows as an invalid row with
  its `problem`; the other rows stay.

### Logs

- The inventory covers every log the Mac's jobs write: LaunchAgent plists, the tracked
  crontab, scanned state folders and added paths. Each row shows size, archives,
  growth per day, policy and state. It reads sizes and paths through the rotator's
  CLI, never log contents.
- Confirmed `POST /api/logs {action: rotate, path?, force?, confirmed: true}` runs
  `rotate --json [--only PATH] [--force]`. `policy`, `add`, `ignore`, `unignore` and
  `adopt` pass the displayed revision to the same-named subcommands. Exit 3 is a 409
  conflict; exit 75 is a 409 with code `busy`. Each answers with the new revision and
  the touched entry, and the page then reloads.
- A rotation with per-log errors exits 1 but still prints its result, so it is a 200
  showing rotated and failed logs together. Any other exit 1 is a 400.
- A row refused with `unrecorded archives; adopt to continue` offers an armed
  **Adopt archives** button. The confirmed request records only eligible existing
  archives and never edits their bytes.
- Confirmation is also required for Adopt archives and for setting retention to zero
  (`policy` with `keep: 0`).
- The needs-attention list is the rotator's `problems` plus the agent's launchd state,
  rendered as sent.
- The chart plots live plus archived bytes from the history store. The page module is
  `static/section_logs.mjs`.
- Each cached inventory is sampled only once. After one cadence the adapter refreshes
  it in its own single-flight daemon thread, without taking a shared action-task slot.

### llm-restore snapshots

- Selecting a row runs its dry run (`--dry-run`, plus `-- PATH`, the listed file of a
  saved set).
- **Restore** (120 s timeout) runs the same command without `--dry-run`.
- **Take snapshot** runs `--save=NAME`. A blank name uses a timestamp. An existing
  name is a 409, never overwritten.
- `POST /api/llm-restore/snapshots` takes `{action: preview|restore|save|delete|overwrite, target: {kind: "auto"} | {kind: "saved", name}, name?, confirmed?}`.
  A saved target must be in the CLI's current list.
- Selecting a saved set also offers **Delete** and **Overwrite** (saved targets only).
- The CLI has no delete, so Delete renames the set's file into
  `~/.local/state/llm-restore/saved/.deleted/<name>-<YYYYmmdd-HHMMSS>.sh`. An
  exclusively created 0600 placeholder is replaced by the atomic rename. The folder
  is 0700 and never a symlink. The CLI lists only `saved/*.sh`, so the set leaves the
  listing.
- Overwrite renames the old version into `.deleted/` the same way, then runs
  `--save=NAME` without `--force`. If the CLI says the name exists (a save landed
  meanwhile), the answer is 409 and both files stay. On any other failure the old
  version is linked back, except after a timeout, when the save may still finish; then
  it stays in `.deleted/`.
- Overwrite refuses a set whose name ends in `.sh`, because the CLI strips that suffix
  and cannot address the set. Delete still works for it.
- The panel refuses a set whose listed path is not a regular `.sh` file directly in
  that folder.
- Nothing is erased. Recover a set with
  `mv ~/.local/state/llm-restore/saved/.deleted/NAME-STAMP.sh ~/.local/state/llm-restore/saved/NAME.sh`.
- Backups are never pruned. The automatic preview regenerates the restore plan, as the
  CLI itself does.

### Resources

- The page draws one snapshot from `GET /api/resources`.
- **System card:** health is the backend's `health.level`, mapped to `Level` and never
  recomputed. Gauges show CPU, memory, swap and disk use, coloured by one threshold
  table; memory is coloured by the backend's pressure value and reads "pressure
  unavailable" when it could not be read. Load, pressure, thermal, power and uptime
  follow. A probe that could not be read shows as unavailable, never zero.
- **LLM sessions card:** sorted by CPU by default, or by Memory or Name from the
  headers. Each session has kind tags, nested sessions indented under their parent, a
  totals line per kind and a process tree. LLM infrastructure rows sit beneath and are
  read-only.
- **m4-compute card:** worker and job rows, read-only; "idle" with no job.
- **Apps and processes card:** By app is read-only. By process offers Terminate, Force
  kill, Pause or Resume (by `stopped`) and Lower priority below nice 10. Sort by CPU or
  Memory, a Paused chip and a text filter run over every process the backend lists, up
  to a cap of 2,000; stopped processes are kept beyond the cap. The page draws the
  first 50 matches and says how many more match. By app lists the union of the top 25
  apps by CPU and the top 25 by memory, up to 50.
- **History card:** CPU and memory by kind, machine memory, swap and CPU from the
  sampler's series.
- Cmd-K search indexes the section's cards and each LLM session (it opens that session
  expanded and can arm Terminate session); processes are found with the list's own
  filter. Every armed button is keyed by the row's pid and start token, so a search
  staged before a poll never arms a replacement process.
- A session whose name the backend could only guess (`name_source` `rollout-time` or
  `fallback`) is marked as an unconfirmed name.
- A row the backend policy blocks shows no buttons, only its reason behind an info
  popover. The page's copy of the policy only explains disabled controls; the server
  re-checks everything.
- Sort, view, filter, the Paused chip, the session sort and expanded sessions survive
  the 15 s poll.
- Memory is resident memory: it differs from Activity Monitor and double-counts shared
  pages when summed. CPU is percent of one core and an estimate.
- The page module is `static/section_resources.mjs`.

### Light mode

**Overview → Quick controls → Light mode** changes the Mac until sunset. Off restores
the previous settings early. It never turns on by itself. **Panel theme** only changes
this page; leave it on System to follow the Mac.

- macOS changes through System Events. Approve its Automation prompt and retry if
  needed. A Mac set to Auto keeps its schedule and refuses the override. iTerm with
  separate light/dark colors, TextEdit and MarkEdit follow system appearance. Apps
  inside iTerm (including Claude Code and Codex) may keep their own colors. No profile,
  tab, editor or shell restart is required.
- Existing Cursor and VS Code default user settings get a temporary
  `workbench.colorTheme` unless automatic color detection is on. Off restores only a
  theme still set to the applied value. Workspace overrides can win; Settings Sync may
  propagate both changes. If settings are invalid, fix them and retry Off. Don't
  remove the private recovery file while a change is active.
- The daytime window uses an offline estimate for the Mac's time-zone city, not live
  GPS. It falls back to the zone's representative city, then 6 am–6 pm local time.
  Travel can shorten the override but never extend it past the original deadline. The
  installed panel checks on startup and every minute, including after sleep. You can
  close the page. Turn the override off before stopping or uninstalling the service:
  a stopped panel can't restore anything until it starts again.

`GET /api/light-mode` reads status; `POST /api/light-mode` takes only an `enabled`
Boolean. Only the default port permits changes and expiry checks. The CLI uses the
panel's Python (3.11+) and keeps its recovery state in
`~/.local/state/mac-panel/light-mode/active.json`. For manual recovery:

```sh
cd ~/dev/scripts
PYTHONPATH=shared/python ~/.local/share/mac-panel/venv/bin/python macbook/scripts/light_mode_control.py off
```

### Amphetamine

Open `http://127.0.0.1:8769/#amphetamine`. Automatic lock operates only during an
active Amphetamine session. Native preferences remain authoritative: the panel reads them on refresh, so edits
made in Amphetamine's own preferences appear here too. The switch saves automatic lock
at once with the saved minutes. The minutes field (1–240) saves with Apply. The session
status distinguishes enabled locking from an active keep-awake session. The page module
is `static/section_amphetamine.mjs`.

Applying restarts Amphetamine under a temporary `caffeinate -i` assertion, which ends
with the controller. It preserves an indefinite open-display session's display and
screen-saver choices. Timed, trigger-based, app/date-based and closed-display sessions
must be ended in Amphetamine first; the controller refuses to replace them. The
low-battery cutoff and lid behavior are unchanged. Saved preferences are revision
checked and backed up privately under `~/.local/state/amphetamine-control/`. The three
edited keys and the session are restored on an apply failure. Native app control
requires the Mac's login session; an unavailable Apple Events connection is reported
instead of claiming the lock is active. No polling agent or parallel settings file is installed; this adds no service or background watcher.

macOS privacy permissions apply separately to this login agent. The controller uses
the panel's own Python interpreter, so there is one Python identity to authorize. If
macOS denies access to Amphetamine's container, that Python process needs approval to
read app data (Full Disk Access is the manual settings route; a background agent gets
no prompt). The controller then exits 4 and the section names the binary macOS checks:
the venv interpreter's resolved Homebrew target, which changes with each Homebrew
Python upgrade, so the grant must be repeated then. Restart the panel after granting
it. Apple Events also needs Automation permission to control Amphetamine. Granting
Full Disk Access covers other scripts using that interpreter; it is not limited to
this tab. These permissions require user action in System Settings and are never
granted, reset or bypassed by the controller. An unreadable preference file is an
error, never a report that automatic locking or the battery cutoff is off.

CLI paths above are relative to `/Users/jacobr/dev/scripts`, except the Usage adapter's
`/Users/jacobr/config/mac/usage-budget/usage_budget.py`, which lives outside the repo.
The server always invokes fixed absolute argv without a shell. Errors stay local to
their section. ntfy configuration remains owner-managed rather than panel-editable.

### Refresh behaviour

Services, Deferred jobs, Automations, Metered and Resources poll every 15 seconds.
While the tab is hidden nothing is polled or re-stamped, and returning runs one
catch-up; task receipts keep polling. Every
section has its own Refresh button and "updated N s ago" line; "Refresh all" refreshes
the rest. A poll (and "Refresh all") skips a section while it has unsaved edits, an
open editor, an armed confirmation or a focused field, and says so in that line.
Nothing a reader typed is replaced by a render. Every 15 seconds while visible the page also reads
`/healthz`: it reports an unreachable panel in the header, renews the token and
refreshes after a panel restart, and offers a restart when the Python on disk is newer
than the running process. Action results show in the section's notice with a
timestamp; successes clear after 20 seconds, errors stay.

Async actions return a task record `{id, job, state, exit_status, message, started_at,
finished_at}` (epoch-second times, nullable exit and finish while running). Each adapter
returns only its own tasks; `GET /api/tasks/<id>` reads one receipt. Completion updates
the notice without replacing unsaved edits. A deferred refresh runs on the next idle
poll, even for a section that does not normally auto-refresh.

Every armed action is two-click, worded `Confirm: <verb phrase>`. The first click arms
it; Escape, blur or 8 seconds disarm it; the second click sends the request with
`confirmed: true`. The server refuses these requests with HTTP 400 without it:

- service start, stop and restart; crontab pause, resume, install and run-now;
- deferred run-now, cancel, add and add-agent;
- Abandon job, offered only after a refused cancel, for the Pi attempt whose stop was refused and sent naming it;
- Retry and Run now on a job whose listing carries a `relaunch_id` (see [Deferred jobs](#deferred-jobs));
- metered SSID removal and Low Data Mode; the BTT guard checkpoint; the ntfy test; settings reset;
- log rotation, Adopt archives and setting retention to zero;
- llm-restore restore, delete and overwrite; applying a usage mode; and confirmed automation actions.

Resources adds six more, all sent as `{action, pid, started, scope, confirmed: true}`:
Terminate (`terminate`), Force kill (`kill`), Pause (`pause`), Resume (`resume`), Lower
priority (`lower-priority`, which the panel cannot undo) and Terminate session
(`terminate` with `scope: tree` on the session's root process). Their confirmations
name the process or session, with snapshot counts ("12 processes seen"). The result
line reports the reply's applied, gone, changed, skipped (members protected by the
policy), refused, unchanged and not-reached (targets left alone because the action
stopped first) counts, leaving out zeros. When the reply's `stopped` (`{code, text}` or
null; codes from `StopCode`) is set, an error notice says the action stopped early and
why. A search result only navigates to the button and arms it. Reschedule opens an
inline editor whose Apply is enabled only once the time differs.

Navigation: the sidebar groups Overview; Jobs & services (Services, Deferred jobs,
Crontab, Automations); Network (Metered); Mac (Resources, Amphetamine, BTT guard, ntfy
alerts, Logs); LLM (id `usage`, which also shows the llm-restore cards under its
budgets); Settings. Below 900 px it is a drawer opened by Menu: while it is
open the page behind is inert and Tab stays inside it, choosing a section focuses its
heading, and Escape or the backdrop returns focus to Menu. A nav entry's state dot
(green fine, yellow needs attention, red failing, grey idle, hollow unknown) and
one-line summary (hover tooltip) show its state; a group heading shows the worst of its
members. The arrow keys, Home and End move between entries. The shell opens the section
named by the URL hash, else the last-viewed section from `localStorage`, else
`#overview`, so in-page links such as crontab's llm-restore link switch sections. A
hosted section (`llm-restore`) has no nav entry: one table in `shell.mjs` maps its id
to the section that shows it, and its problems show on that section's dot. Cmd-K
(Ctrl-K) focuses the header search over sections, settings fields, services, cron and
deferred jobs, metered SSIDs and consumers, and actions such as "restart mac-panel". A
result scrolls to and highlights its row. Each of its actions is its own
option below it (Up/Down, then Enter, or a click), which navigates to the row, focuses
its button and idempotently arms it when confirmation is required. After Enter, further
Enter presses are ignored until the key is released, so holding it never confirms. Search
never clicks an action control or runs the action; only the reader's confirming click
can do that. Every section loads at startup, and the polled ones refresh whether or not
their tab is open, so the dots stay current; history charts are fetched and drawn only
for the section on screen. A section without auto-refresh reloads
when it opens more than 15 seconds after its last load. The open section and theme
(system, light, dark) are kept in the browser's `localStorage` only.

Charts are inline SVG drawn from the panel's own history: service health, cron and
deferred schedules, network metering and usage budgets. History charts have a 24 h /
7 d toggle and a hover or tap tooltip with the exact value and time. Value series (the
LLM section's allowance and credits) are labelled line charts with a grey "recording
since" band where the panel had not started sampling, so a short history is never
stretched across the window. State and schedule strips share one time axis.

### History store

`sampler.py` runs a daemon thread that reads the existing adapters and appends samples
to `~/.local/state/mac-panel/history.sqlite` (directory 700, file 600, WAL; each series name is stored once in `series`, samples in `points`, clustered by series and time). Cadences:

- every 60 s: services, metered, llm-restore and resources (system, per-kind CPU and
  memory, and the health level);
- every 300 s: crontab and deferred;
- every 900 s: usage, and log totals (live plus archived bytes).

Samples are pruned after 30 days. History records only while the panel runs, so gaps
are expected. `MAC_PANEL_STATE_DIR` relocates the store; without it, a non-default `MAC_PANEL_PORT` keeps history in `tmp/mac-panel/port-<port>/`.

`GET /api/history?section=&since=&until=[&key=]` returns
`{series: {key: [{ts, level, value, text}]}, spacing: {key: seconds}}`. It sits behind
the same token guard as `/api/`. Each response is thinned to a target budget of 5000
samples shared across its series, and each series keeps at least its two endpoints, so
the budget can be exceeded by that minimum. `spacing` reports the median retained
spacing for thinned series only; raw sparse series do not redefine gaps as cadence.
Service and Metered strips and the Low Data Mode line allow the greater of five
minutes or three times that spacing before
showing a gap. Cron history stores only its job id, schedule and executable basename,
never command arguments.

### Crontab actions

The Crontab section displays jobs from the whole tracked `macbook/crontab`, including
jobs paused with the exact `#off ` prefix. Pause and Resume submit the revision the page
displayed, edit the tracked file atomically and install it only when no live crontab
lines would be lost. Their confirmation names how many repo-only lines that install
also brings live. The llm-restore rows offer Run now but no Pause or Resume, because `llmrestore
--cron off` and `llmrestore --cron on` own that switch; they link to the llm-restore
cards in the LLM section. The codex-release-cleanup block remains editable here.

**Install macbook/crontab** appears only while the live crontab differs from the tracked
file. It is disabled, with the reason, while live-only lines make installation unsafe;
the page lists those lines and shows `macbook/crontab has uncommitted changes` until
another session commits the edit.

The CLI exits 0 on success, 2 for usage, 75 for a revision conflict or busy lock, 3 for
a refused unsafe/managed/unknown/ambiguous operation, and 1 for another error. The
adapter maps both 75 and 3 to HTTP 409; invalid request bodies are HTTP 400 and
unexpected tool failures are HTTP 502. Run-now checks the current revision before
queuing (a stale request returns 409), and the CLI checks it again at execution time.

## Page

`static/` is served as ES modules with no build step; `server.py` serves `index.html`
at `/` and any `[a-z][a-z0-9_]*.mjs|.css` file that exists there.

- `app.mjs` (`MODULES` table): the section registry (id, renderer, auto-refresh,
  optional `searchItems`, `attentionItems`, `cardExtra`), and the wiring of polling, panel health and Overview redraws.
- `polling.mjs`: the timers, the hidden-tab pause, and which sections a tick or full
  refresh loads. `shown_section.mjs`: holds a chart draw until its section is opened.
- `shell.mjs`: header, grouped sidebar (a drawer below 900 px), section frames, hash
  routing (`goTo(id, anchor)`, `revealAnchor`), theme. `section_copy.mjs`: groups,
  titles, each section's info paragraph and copy. `search.mjs` (pure, Node-tested):
  index and scoring. `search_ui.mjs`: the header popover and Cmd-K.
- `panel_sections.mjs`: `refresh` (GET, keeps disclosure and focus state), `redraw`
  (re-render from the held payload, no fetch), `action`
  (POST, notice, then refresh), the dirty check polls obey, and the state registry
  `state[section] = {payload, summary, level, updatedAt, error}` that nav dots, Overview
  and search read (`onState` subscribes).
- `search_actions.mjs`: navigate to an action row and arm its confirmation without
  clicking it.
- `settings_fields.mjs`: setting labels and anchor ids. `settings_card.mjs`:
  `toolCard(tool, sectionId)`, one tool's settings form (Save, Reset, conflict Reload)
  for whichever section shows it.
- `task_receipt.mjs`: watch/resume async receipts, show outcomes and request edit-safe
  refreshes.
- `deferred_form.mjs`: pure deferred-add validation and request-body conversion.
  `section_deferred_add.mjs`: the add form and inline errors.
- `deferred_agent_form.mjs`: pure Add agent job validation and request-body conversion
  (the same limits as `deferred_adapter.py`). `section_deferred_agent.mjs`: the form;
  Runs on swaps the model control and shows the vanpi-only Pi prompt path and Run
  timeout rows (Attempts is Mac-only).
- `deferred_agent_job.mjs`: an agent job's tags, Pi run state, the relaunch id and
  confirmation, the run-now outcome wording and when Reschedule is withheld.
- `section_services_history.mjs`: cached service history, range controls and
  cadence-aware strips.
- `panel_api.mjs`: the only `fetch`; token header, JSON bodies, token renewal.
- `dom_core.mjs` (element factory, `armed`, idempotent `arm`, `button`), `components.mjs`
  (`info`, `toggle`, `settingRow`, `card`, `kv`, `emptyState`, `loadError`, `fieldError`,
  `tag`, `timeNode`, `anchor`) and `panel_dom.mjs` (tables, disclosures, notices, focus
  keys; re-exports the rest).
- `charts.mjs`: pure geometry (Node-tested) and the SVG renderers `stateStrip`,
  `sparkline`, `gauge`, `scheduleStrip`, `rangeToggle`. `line_chart.mjs`: `lineChart`
  and its pure layout. `chart_axes.mjs`: `timeAxis`, `stateLegend` and the tick drawing
  both share. `chart_scale.mjs`: pure scales, `niceTicks` and `timeTicks`.
  `chart_dom.mjs`: SVG/HTML factories and the tooltip. `history_panel.mjs`: a
  range-toggled block that fetches and briefly caches `/api/history` for a section's
  charts. `tokens.css` (dark theme from the van dashboard palette; light under
  `data-theme="light"`) holds every colour; `style.css` and `charts.css` use only its
  variables.
- `relative_time.mjs`: pure time parsing and wording, tested under Node.
- `status_cell.mjs`: the `Level` vocabulary, status lines and `worst`.
- `section_restore.mjs` and `restore_snapshots.mjs`: the llm-restore section. Its frame
  is moved into the LLM section's left column (`section_usage.mjs`) each time that
  section renders.
- `section_resources.mjs`: the Resources page (`render`, `searchItems`,
  `attentionItems`), built from `resources_system.mjs` (System card, health-to-`Level`
  table), `resources_groups.mjs` (sessions with trees, infrastructure, m4-compute),
  `resources_processes.mjs` (By app / By process, sort, filter; view state in module
  state), `resources_history.mjs` (the `historyPanel` charts), `resources_names.mjs`
  (which `name_source` values count as unproven), `resources_actions.mjs` (request
  bodies, armed buttons, result line), `resources_table.mjs` (right-aligned number
  columns) and `resources_format.mjs` (bytes, percent, durations; pure).
- `section_<name>.mjs`: one renderer per section returning `{node, summary, level}`.

Run a second instance from the checkout to test:
`MAC_PANEL_PORT=8770 PYTHONPATH=shared/python ~/.local/share/mac-panel/venv/bin/python macbook/mac_panel/server.py`
(an interactive shell's own `PYTHONPATH` points at the main checkout). Its ownership
record, scratch files and history live in that checkout's `tmp/mac-panel/port-8770/`;
`MAC_PANEL_STATE_DIR=<dir>` puts the history elsewhere. The Host allowlist follows the
port. From a worktree the BTT guard section returns 502, because the guard refuses to
control another checkout's service. The installed LaunchAgent never sets either
variable, and `panel_service.py` always manages the installed panel, whatever
`MAC_PANEL_PORT` says. The instance runs the real tool CLIs, so use it to look, not to click
actions.

`tests/test_static_page.py` parses every module with Node and checks that each import
names a served file.

## Security

The server binds only `127.0.0.1:<port>` (8769 unless `MAC_PANEL_PORT` is set for a dev
instance). Host headers must be exactly `127.0.0.1:<port>` or `localhost:<port>`; every
API request requires the per-instance page token. Every POST additionally requires a
matching Origin, JSON content type, a body no larger than 64 KiB and, for armed actions,
`confirmed: true`. `/healthz` is token-free but still Host-checked. There are no CORS
headers. A restrictive CSP disallows framing, inline scripts, style attributes and inline
`<style>` blocks. Fixed styles use classes; JS sets only dynamic geometry via CSS custom
properties (CSSOM).

Child tools receive a minimal environment and timeouts. Logs and displayed configuration
are redacted, with all HTTP(S) URLs hidden because arbitrary ntfy topics can be secrets.
Log tails additionally hide MAC addresses and SSID/BSSID/network field values. Service
log tails are read on demand from `GET /api/services/logs/<label>` (30 lines and 65,536
bytes by default); the metered service's tails are withheld because free-text network
names cannot be reliably masked. The Logs section reads log sizes and paths through the
rotator's CLI, never log contents. The only exception is the saved-snapshot moves in
[llm-restore snapshots](#llm-restore-snapshots), which rename files directly. The panel
never reads `pi/secrets/`, displays the Claude settings `env` block, invokes BTT repair,
or edits tool-owned files itself, other than those snapshot moves. The only root action
is the restart of a `com.jacobr.*` system daemon through a rule Jacob installs himself:
`panel_service.py sudoers --print` shows it, and `sudoers --script` prints a zsh
installer that checks it with `visudo -cf` before installing
`/etc/sudoers.d/mac-panel-daemons` (mode 440, root:wheel). It allows only
`launchctl kickstart -k system/com.jacobr.<name>`, and the panel never installs it.

The history store is private (700/600) and holds levels, counts and state words, never
log text or network names beyond what the sections already show. The Add agent job
form's Ready condition is shell text the job runs unattended with `/bin/zsh -c` on this
Mac, the same trust the script form already extends to a pasted script. The prompt is
pasted text or an absolute path on the Pi; the form never accepts a Mac file path, so
the panel cannot be made to read or send a local file. Local processes running as Jacob
can access the page and token; this is a browser-origin boundary, not isolation from
other processes in the same account.

Resources signals only the panel user's own processes, with `os.kill` and
`os.setpriority` and no sudo. It never signals pid ≤ 1, the panel or any process above
or below it, or the protected programs: the system set (`launchd`, `loginwindow`,
`WindowServer`, `Dock`, `Finder`, `SystemUIServer`, `ControlCenter`,
`NotificationCenter`, `coreaudiod`, `cfprefsd`, `runningboardd`, `tccd`) and the
terminal hosts (`iTerm2`, `Terminal`, `tmux`, `screen`, `zellij`, `Ghostty`, `kitty`,
`Alacritty`, `WezTerm`, `Warp`, `Hyper`, `mosh-server`, `sshd`, `login` and their
variants), matched by argv[0] and by the kernel's own (truncated) process name. If the
panel's own row is missing from a table, or the chain above it is broken, nothing is
signalled from that table. A process outside a session that has a terminal, or an LLM
session, gateway or compute root, beneath it is blocked too (`process_hosting.py`),
whatever its name. Each such root counts on its own even when it shares the process's
terminal, so a supervisor of a session is blocked. Shells, known by argv[0] or kernel
name, can be signalled only as members of a session tree. Shared LLM infrastructure and
van-compute rows are read-only.

Roles that decide what may be signalled come from `process_roles.py`, which reads the
arguments the opposite way to the display parse: when unsure, it protects. Outside a
session, a process is the compute worker when its command text contains
`van_compute.worker`, and infrastructure when it contains `llm_switchboard`,
`model-gateway.js`, `claude-code-proxy`, `usage-server.mjs` or `@playwright/mcp` (or its
kernel name is one of them). That is plain substring matching with no option parsing, so
no spelling of the options (`-Bmvan_compute.worker`) hides one, and a command that merely
mentions one is read-only as a result. Inside a session, a process belongs to that
session, with two exceptions that root a group of their own wherever they run. One is a
compute or infra match that also runs as one of the programs those roles run under
(argv[0] or kernel name `python*`/`Python`, `node` or `claude-code-proxy`): a worker or
gateway started from a session is the real thing, while a session's own
`grep model-gateway.js` (or an editor or shell naming it) stays a member. The other is
every Codex process, because `ps` flattens its arguments and a prompt or an option value
can look like a subcommand. Its role decides only how that group is shown and whether it
may be ended. A session needs positive evidence: every option before the first operand
is one of Codex's global options from `codex --help` (with which take a value), and
there is no operand (interactive) or the operand is `exec`, `e` or `resume`. An option
whose value is free text (`-c`, `-m`, `-C`, `-i` and the like) may be empty or hold
spaces, so any word after it leaves the line unread. Everything else is read-only
infrastructure: `Codex app server`, `Codex service` (`exec-server`, `remote-control`,
`responses-api-proxy`, `stdio-to-uds`, `mcp-server`), `Codex command` (any other known
subcommand, such as `mcp` or `login`), or `Codex (role unread)` for an unknown option, a
free-text value with words after it, or an operand no table names. An interactive prompt
given on the command line falls in the last group, since `ps` cannot tell it from a
subcommand newer than the table. Nothing in a `Codex (role unread)` group may be
signalled. A session with any other group's root (a session, a Codex process, infra or
compute) beneath any of its processes has no whole-tree action, and the reason names
those groups.

Before each signal the panel re-reads the whole process table and decides again from it:
same pid, start time and uid; for a session tree, the root still the same session root,
every member one the plan saw (a process that joined the session since stops the action
before any of its ancestors is signalled), the target still a member with every process
up to the root present, no other group nested in it, and the policy still allowing the
process. This narrows the window in which a pid could be reused to milliseconds; it does
not close it. A tree over `signal_policy.TREE_TARGET_LIMIT` (48) processes has no
Terminate session button, and the request is refused with the same reason (one function
decides both). A mutation has a total time budget (`MUTATION_BUDGET`, 8 s), checked again
immediately before each signal or priority change, so nothing is signalled after it.
When an action ends before every target was handled, the reply's `stopped` is
`{code, text}` with code `time-limit`, `session-changed`, `nested-session`, `unreadable`
or `root-changed`. The targets it left alone are counted as `not_reached`, and the page
shows the reason after the counts.

Command lines never leave the backend. A display name is the program's base name plus a
script name or `-m module`, only when the arguments parse with confidence against that
interpreter's own flag table (`process_invocation.py`; an interpreter without one, such as
fish, shows the bare program). It never shows an option or an argument value. argv[0]
with whitespace may be a title carrying arguments, so none of it is shown. The program is
the base name of the file the kernel says the process is running (`proc_pidpath`, in
`executable_name.py`; `Google Chrome Helper (Renderer)`), used only when its first 16
characters are the kernel's short name. Otherwise that short name is used, so the name
shown always comes from the kernel and never from the title. The comparison only rejects
a file name that does not begin with the short name (say, a lookup that reached another
program on a reused pid). Two programs whose names share their first 16 characters pass
it, so it is no general protection against pid reuse. At most `EXECUTABLE_LOOKUP_LIMIT`
(256) lookups run per table read; the full path never leaves the backend. Compute job
rows are named `job · <program>`. A session's `name_source` (`registry`, `rollout-time`
or `fallback`) says how its name was established.

Only `registry`, Claude's own record for that exact process, proves a name. Claude's
record is `~/.claude/sessions/<pid>.json`. A Codex name is never proven: nothing on disk
ties a running Codex process to its conversation (a rollout it has open may be an old
thread it is reading). It is at most the title of the one rollout created near its start
(`rollout-time`), else `codex · <folder>`. lsof is used only for working folders. The page
marks every name that is not `registry` as unconfirmed, and the Terminate session
confirmation then says "name unconfirmed" beside the pid and folder.

## Tests

The repository suite discovers tests in `macbook/mac_panel/tests/`:

```sh
.local/test-venv/bin/python run_tests.py
```

Its import registry supplies the flat panel modules and `shared/python`. Tests use
temporary configuration and fake tool outputs, never live launchd jobs, crontabs, BTT
state or Jacob's settings.
