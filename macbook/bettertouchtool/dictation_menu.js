// Runtime for the dictation key (install_dictation_key.py): presses the frontmost
// app's Edit > Start Dictation (or Stop Dictation, whichever the menu offers) through
// Accessibility. The menu item sends DictationIM an explicit start, which skips the
// checks that drop a Globe double-tap. BTT's JXA engine runs it after
// text_selection.js, whose selectionAttribute helper it uses. Menu titles are matched
// in English only.
//
// This is a second Edit-menu lookup, deliberately unlike text_menu_paste.js's: that one
// recognises the menu by its unmodified Cmd-X and Cmd-C so it works in any language, but
// an app whose Copy shortcut differs would then hide a dictation item that exists.
// Here the menu is the menu-bar item titled "Edit", so nothing depends on shortcuts.
ObjC.import('AppKit');

// BTT keeps one script context across presses and loads this file again at each one, so a
// top-level const or let fails every press after the first ("duplicate variable"). Top-level
// names here are var or functions.
var DICTATION_MENU_ACTIONS = {'Start Dictation': 'start', 'Stop Dictation': 'stop'};

function dictationAction(title) {
    // Apps spell the item with a trailing ellipsis ("Start Dictation…") or three dots.
    const bare = String(title || '').trim().replace(/(…|\.\.\.)$/, '').trim();
    return Object.prototype.hasOwnProperty.call(DICTATION_MENU_ACTIONS, bare) ? DICTATION_MENU_ACTIONS[bare] : null;
}

function dictationEditMenuItems(application) {
    const bar = selectionAttribute(application, 'AXMenuBar', {optional: true});
    const tops = bar && selectionAttribute(bar, 'AXChildren', {optional: true});
    for (let index = 0; tops && index < Number(tops.count); index++) {
        const top = tops.objectAtIndex(index);
        if (ObjC.unwrap(selectionAttribute(top, 'AXTitle', {optional: true})) !== 'Edit') continue;
        const menus = selectionAttribute(top, 'AXChildren', {optional: true});
        return menus && Number(menus.count) === 1
            ? selectionAttribute(menus.objectAtIndex(0), 'AXChildren', {optional: true}) : null;
    }
    return null;
}

function findDictationItem(items) {
    for (let index = 0; items && index < Number(items.count); index++) {
        const item = items.objectAtIndex(index);
        const title = ObjC.unwrap(selectionAttribute(item, 'AXTitle', {optional: true}));
        const action = dictationAction(title);
        if (action) return {item, title, action};
    }
    return null;
}

function dictationFrontmost() {
    // NSWorkspace names the frontmost app even where the system-wide element's
    // focused application is unavailable (osascript run outside BTT).
    const front = $.NSWorkspace.sharedWorkspace.frontmostApplication;
    return {pid: Number(front.processIdentifier), bundle: ObjC.unwrap(front.bundleIdentifier)};
}

function dictationOutcome(options) {
    if (!options.brave) throw new Error('The dictation runtime was not given the Brave bundle id.');
    if (!$.AXIsProcessTrusted()) throw new Error('BetterTouchTool needs Accessibility access.');
    const front = dictationFrontmost();
    const outcome = {app: front.bundle, item: null, action: null};
    const done = note => Object.assign(outcome, {note}, options.dryRun ? {would_press: false} : {pressed: false});
    // BTT's condition keeps the key out of Brave; this also covers Brave coming forward after it fired.
    if (front.bundle === options.brave) return done('Brave keeps F16 for Van TV');
    const application = $.AXUIElementCreateApplication(front.pid);
    const found = findDictationItem(dictationEditMenuItems(application));
    if (!found) return done('no dictation item in the Edit menu');
    Object.assign(outcome, {item: found.title, action: found.action});
    // AXEnabled is informational: macOS validates a menu lazily, so a closed menu's flag can be stale.
    outcome.enabled = ObjC.unwrap(selectionAttribute(found.item, 'AXEnabled', {optional: true})) === true;
    if (options.dryRun) return Object.assign(outcome, {would_press: true});
    if (dictationFrontmost().pid !== front.pid) return done('the frontmost app changed; nothing pressed');
    if ($.AXUIElementPerformAction(found.item, $('AXPress')) !== 0)
        throw new Error('The app refused its ' + found.title + ' command.');
    return Object.assign(outcome, {pressed: true});
}

function runDictationMenu(options) {
    // The result is one line of JSON, which is also what --dry-run prints.
    let outcome;
    try {
        outcome = {ok: true, result: JSON.stringify(dictationOutcome(options || {}))};
    } catch (error) {
        outcome = {ok: false, error: String(error.message || error)};
    }
    return JSON.stringify(outcome);
}
