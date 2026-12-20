# Session history

In Claude Code's terminal, Up and Ctrl+P recall this session's prompts, newest
first, then those of its nearest `+ho` handoff parent, then earlier parents
(up to five, only if their transcripts are accessible in this project). Down
and Ctrl+N step back toward the draft and restore its text and caret. A new
session, `/clear` or `/resume` doesn't inherit the previous session's prompts.

Only a launcher's exact handoff-copy path, accepted as the first prompt, links
two sessions. The mod keeps the newest 25 links in its own store, IDs only.
It reads the native history and paste cache without changing either. A snapshot
is pinned during each browse. Until one loads, or if no entry matches, Up does
nothing. A read failure gives one warning per session.

## Limits

- Up no longer takes back queued messages or restores a Ctrl+C-cleared draft.
  On the first logical line, even a lower wrapped row, Up starts history rather
  than moving the caret up. On later lines it still moves the caret.
- At the first line Up leaves a draft alone if it contains a chip, hidden or
  control characters (except tabs and newlines), isn't in NFC, or exceeds
  1,000 UTF-16 units. Editing a recalled entry makes it the new draft.
- The mod scans the last 16 MiB, skips malformed, incomplete and over-1-MiB
  lines, and keeps at most 500 entries. It omits images, inline pastes, missing
  or unsafe cache entries, pasted command prefixes, text with invisible code
  points that fill may strip, and oversized prompts. The
  budgets are 256 KiB per reconstruction, 4 MiB retained and 4 MiB of paste
  reads per refresh. Claude Code 2.1.348 also collapses fills above 10,000
  UTF-16 units *after* reporting success; those entries are omitted so the
  resulting chip cannot displace the saved draft.
- Ctrl+R stays native, including omitted entries. In fullscreen Ctrl+S in that
  dialog selects this session; classic inline search stays all-projects.
- Terminal keys read together can bypass `ui.key`. Keys unanswered within
  50 ms also go to native history. This is a convenience, not an access control.

## Revert on either machine

On the Mac run `nano ~/.claude/settings.json`. To edit the Pi from the Mac run
`ssh -t vanpi 'nano ~/.claude/settings.json'`. Back up the file on the machine
being edited first. Choose one of these changes, preserving other settings:

1. **Disable**: set `pluginConfigs` → `session-history` → `options` → `enabled`
   to the JSON boolean `false` (default `true`). With this `userConfig` option
   off the mod registers no hooks. Set it back to `true` to re-enable it.
2. **Unregister**: in `env.CLAUDE_CODE_PLUGIN_DIRS` remove only the matching
   path and its adjacent `:` separator. Keep every other path. The Mac entry
   is `~/dev/scripts/shared/claude-mods/session-history`; the Pi entry is
   `~/.local/share/claude-mods/session-history` (the home directory may be
   spelled out). If it was the only entry, remove that environment key.

Save with Ctrl+O, Enter, Ctrl+X. Check the JSON on the Mac with
`python3 -m json.tool ~/.claude/settings.json >/dev/null` or on the Pi with
`ssh vanpi 'python3 -m json.tool ~/.claude/settings.json >/dev/null'`. Run
`/restart` in each open session on the changed machine. Don't rely on
`/reload-plugins` to pick up an environment change.

Neither change deletes the bounded link store, the checkout, the installed Pi
copy under `~/.local/share/claude-mods/session-history/`, or text the mod has
already filled into a prompt box.
