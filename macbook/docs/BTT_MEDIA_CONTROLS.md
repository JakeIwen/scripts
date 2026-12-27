# Media controls recovery and diagnostic screenshot

## Black main-bar text and original Sonos icons

```zsh
/usr/bin/python3 -B ~/dev/scripts/macbook/bettertouchtool/btt.py style main --apply
```

This mode colors the text of every direct Media button/submenu launcher black,
including hover and dark appearances. Native macOS attributed-text conversion
preserves the characters, fonts, point sizes, alignment, and line breaks instead
of rebuilding the labels. The center PPause button also gets an explicit black
SF Symbol tint, including hover/dark states. Its content script and icon shape
and size are unchanged. The adjacent Web View styles its own text. Color emoji
retain their native artwork.

It also installs the original Touch Bar image assets for the four main speaker
controls: four arrows pointing inward for Sonos join, four pointing outward for
unjoin, and the old volume-down/up speaker icons, all tinted black. Only icon/text
appearance fields are changed. Fonts/sizing bounds, padding, actions, order,
backgrounds, spacing, modifier behavior, and the main menu's position are retained.
Nested submenu rows and independent dropdowns are not recolored; Notes dropdowns
keep their charcoal/off-white palette.

Like the transport-only mode below, it makes a full verified configuration backup
first, checks the full Media tree for unintended changes, and verifies saved
properties. Omit `--apply` for a read-only plan. No import or restart is needed.

The partymode/join button is explicitly centered: its old asymmetric horizontal
padding (left 8, right −9) is reset to zero on both sides, with centered icon
placement and no image offset. Its 40×40 sizing bounds are not changed. This is
the one intentional padding adjustment in `--main-style`.

BTT may convert embedded images (icon type 1) into PNG preset files (type 7).
The updater accepts that conversion only after decoding and comparing image
dimensions and pixels: alpha masks when both configurations tint the image,
full RGBA otherwise. It restricts file reads to the verified preset bundle.
Other configuration fields and action trees are still checked strictly. This
avoids false readback errors and repeated reinstallation of unchanged icons.

The status style command updates only the native PPause button's icon and label styling.

```zsh
/usr/bin/python3 -B ~/dev/scripts/macbook/bettertouchtool/btt.py style status --apply
```

## Original Touch Bar transport icons

```zsh
/usr/bin/python3 -B ~/dev/scripts/macbook/bettertouchtool/btt.py style transport --apply
```

The original Touch Bar entries still contain monochrome PNG/TIFF icon data.
This updater reads those records without changing them, backs up the full BTT
database and Media export, and replaces the eight stop/resume/previous/seek/next
emoji labels with the saved artwork. Floating-menu image mode tints the artwork
black in both light and dark appearances, with matching black captions. No external icon files are required
after installation: the original bytes are embedded in the item configuration.

Five-minute seeks were long-press actions on the original rewind/forward buttons,
so they have no separate artwork. Their floating buttons reuse the arrow icon
with a small `5m` caption underneath; short seeks get `20s` below the arrows.
The current VLC named triggers use offsets of ±20,000,000 microseconds (20 seconds).
Tooltips
identify every action. The main play/status widget already uses a native symbol
and is left alone, as are power, volume, and the rest of the menu.

Only icon, label, and tooltip appearance properties are updated through
`update_menu_item(..., persist:true)`. Actions, button sizing bounds/padding,
identifiers, order, colors, row spacing, and drag/modifier behavior are preserved.
The complete exported tree is checked for unintended changes, and saved icon
properties are verified in SQLite. No restart, import, or media action is run.
`btt.py style transport` lists the proposed buttons without contacting BTT's scripting API.

## RPS link and Escape dismissal

```zsh
cd ~/dev/scripts
/usr/bin/python3 -B macbook/bettertouchtool/btt.py repair rps --with-escape --apply
```

The RPS repair restores only its missing `Sync RPi Scripts` action, preserving
the original action UUID. It verifies the named trigger resolves uniquely in
active presets and points to `pi/sync_scripts.sh`. It creates the action as an
individual child record, never replacing the Media tree. Full SQLite and API
exports are backed up privately first, then the API and saved database are checked.
It **does not press RPS, run the sync, deploy files, or restart BTT**.

`--with-escape` also installs one plain-Escape keyboard shortcut. Its advanced
condition limits it to when Recent Notes, Pinned Notes, Performance Audio, or
Lighting Colour is visible. The action hides all four without activating a hovered item; it leaves
the main modifier-held Media bar alone. When those dropdowns are hidden, the
original Escape event passes through to the foreground app. The installer rejects
an existing active plain-Escape binding rather than replacing it. It creates the
new shortcut disabled, validates the condition with macOS Foundation and verifies
the saved settings, then enables it. This addition has its own full configuration
backup. Other dropdowns are not automatically included.

Omit `--with-escape` to restore RPS alone. Omit `--apply` for read-only checks.
The agent cannot exercise actual keyboard dispatch from its sandbox; saved
configuration checks do not represent a live sync or physical-key test.

## Playback status and track position

The main Media menu has a 60×40 native PPause button and a 300×40 playback
status bar. Click the icon to play or pause. Drag the slider below the title
and release to seek. The Web View alone polls the local watcher. It shows
Connecting… for up to three seconds on open, Nothing playing when idle, and
Status unavailable when the feed goes stale.

Run from the main checkout. Inspect first, then keep the private `backup.json`
path printed by the install.

```zsh
cd ~/dev/scripts/macbook/bettertouchtool
/usr/bin/python3 -B install_media_scrub.py --inspect
/usr/bin/python3 -B install_media_scrub.py --apply
```

### Undo the status bar update

For an update to an existing slider, **undo before reverting the code** from
the same checkout and revision used to install. Enter the absolute path to
that update's private `backup.json` at the prompt, without shell quotes.

```zsh
cd ~/dev/scripts/macbook/bettertouchtool
python3 -B -c 'import install_media_scrub as m; m.undo_install(input("> "))'
```

The function requires a healthy Guard checkpoint. It reconstructs the installed
targets, rejects mismatched backup edits or later changes, and checks the saved
store before writing. It takes another backup and uses the same guarded installer
to restore both widths, the prior PPause script and the prior slider page. It
verifies runtime and waits for the saved store before requesting a checkpoint.
Check for both the verification and Guard checkpoint messages. A first install
that added a new item cannot be undone with this recipe.

## Compact row spacing

```zsh
/usr/bin/python3 -B ~/dev/scripts/macbook/bettertouchtool/btt.py status --apply
```

This makes a verified private full Media backup and reduces the main menu's
vertical spacing from 5 to 2.5. It preserves actions, submenus, positions, sizes,
horizontal spacing, and the working drag/modifier settings. Reruns do not halve the
spacing again. No restart or menu import. This command leaves PPause's script and
the playback status bar untouched.
`btt.py status` reports the proposed changes without writing a backup or modifying BTT.

## Persistent submenu recovery

To repair persistence and the screen/content layout, run from Terminal:

```zsh
cd ~/dev/scripts
/usr/bin/python3 -B macbook/bettertouchtool/btt.py repair persistence --apply
```

API readback alone does not establish that restored descendants survive a restart:
a nested menu import can look fixed in memory and still lose them. So the workflow:

- Plans each missing submenu row and action as an individual `add_new_trigger`
  operation with its own UUID and explicit parent. Existing records are checked
  for their saved parent, preset, type, and action before any writes.
  Compact action-only exports are normalized into floating-menu action records
  (including the trigger class); the original action payload and UUID stay intact.
- Backs up the complete SQLite configuration through SQLite's consistent backup
  API, as well as the full Media/dropdown exports and repair plan, under
  `tmp/btt-persistent-backup-*`. The live database is read-only to the helper.
- Saves appearance changes with `update_menu_item(..., persist:true)`.
  Reruns skip records and layout keys that are already correctly saved, but still
  verify the complete expected configuration after restarting.
- Anchors Media to the top-left of the screen containing the pointer, not the
  focused window. Uses content sizing for Media and the two Notes/Performance
  Audio dropdowns, capped by the usable screen dimensions.
  Leaves drag handling alone: `BTTMenuDisableDrag=1` broke normal held-modifier
  clicks on BTT 6.826, and Jacob confirmed that reverting only that setting to `0`
  restored them. Top-left positioning is configured independently.
- Quits and reopens BTT normally (never force-quits), then checks the saved
  database again and exercises both Notes launchers. It does not claim success
  based only on BTT's in-memory trigger export.

The script restarts BTT as part of this test. If native content sizing still
does not produce the desired dropdown height, use Jacob's requested fallback:

```zsh
cd ~/dev/scripts
/usr/bin/python3 -B macbook/bettertouchtool/btt.py repair persistence --full-height-dropdowns --apply
```

This uses 100% of the usable screen height for the three standalone dropdowns;
Media itself remains content-sized. Omitting `--apply` checks the plan without changing
configuration or restarting BTT. A repair that fails persistence checks reports
the missing/incorrect record IDs and its backup location.

## Capture usage

Hold the modifier keys that show Media and click **Screen Cap**. Capture happens
immediately, without the normal screenshot-selection UI or a fixed delay.
`capture_btt_menu.zsh` saves PNGs in a private capture directory under
`~/dev/scripts/tmp/btt-screenshots/`, then copies the first screen PNG to the
clipboard. On multiple displays, additional screen files remain in that directory.
Release the menu keys afterward and paste the screenshot into chat if desired.
Nothing is uploaded or opened automatically.

Capture needs BTT's Screen Recording permission. If a capture fails, the shell action reports an error; a successful file
capture is retained even if copying to the clipboard fails.

Agent GUI and Apple Events access is blocked, so installation and screen capture
must run in the user's Terminal/BTT session.
