# Repair conflicting Media menu sizes

`macbook/bettertouchtool/fix_menu_sizes.js` repairs explicit positive minimum
item dimensions that exceed their maximum dimensions, using BTT's scripting API.
It reads the complete Media tree through `get_trigger`, including nested menus.
It does not query a filtered child list or edit BTT's SQLite database.

Valid heights and valid widths, including the Notes buttons, Tools button,
and variable-width media status, are preserved, as are the root menu dimensions,
row break, item order, fonts, text, actions, scripts, visibility, and padding. The
valid separate Notes/Performance Audio dropdowns are outside this repair's scope.
A button may change visibly if BTT resolved its contradictory bounds differently.

On 2026-09-18, BTT 6.826 (2026091506) had 64 conflicting widths; the repair keeps
each minimum width, a conservative fallback to the established button sizes.

Conflicting bounds are not proven to cause BTT hangs: the one hang sample taken
implicated main-thread UI observer bookkeeping.

## Apply

```zsh
cd ~/dev/scripts
/usr/bin/python3 -B macbook/bettertouchtool/btt.py repair sizes --apply
```

Before editing, the script writes and reads back a full private Media export
and a field-level repair plan in `tmp/btt-sizing-backup-<UUID>/backup.json`.
Directory permissions are 0700 and file permissions 0600. Backup failure or a
concurrent configuration change aborts the operation before updates.

It changes only the conflicting maxima using the persistent menu-property API
(`update_menu_item` with `persist:true`), and compares the complete resulting export with the expected
size-only change. It ignores only change timestamps/UUIDs and serialization
order of UUID-keyed collections. Unexpected changes are reported, not declared
successful. Repeating a successful repair performs no updates.

## Inspect or restore

Read-only inspection:

```zsh
cd ~/dev/scripts
/usr/bin/python3 -B macbook/bettertouchtool/btt.py repair sizes
```

For restoration, use `btt.py restore-sizes BACKUP.json --apply`, substituting the
exact backup path printed during the repair. This restores only changed maximum
dimensions, preserves unrelated later edits, and refuses to overwrite sizes
that were subsequently edited. It makes a new backup before restoring.
Restoration intentionally reinstates the old bounds, including their conflicts.

The source generator `btt_touchbar_folder_to_floating_submenu.py` creates valid
50×40 submenu buttons and 60×40 text items, so generated menus do not introduce
these conflicts.

Applying requires Terminal: it uses Apple Events, which the agent sandbox blocks.
