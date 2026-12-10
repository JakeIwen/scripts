// Runtime for the dictation key (install_dictation_key.py): presses the frontmost
// app's Edit > Start Dictation (or Stop Dictation, whichever the menu offers) through
// Accessibility. The menu item sends DictationIM an explicit start, which skips the
// checks that drop a Globe double-tap. A second press right after the first is ignored,
// so a double-tap made out of Globe habit counts once. BTT's JXA engine runs it after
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
var DICTATION_MENU_ACTIONS = {'Start Dictation': 'start', 'Stop Dictation': 'stop', 'Cancel Dictation': 'cancel'};
// A press this soon after the previous one is ignored. Two starts in a row leave the app's
// item stuck on "Cancel Dictation" (seen in iTerm2, macOS 27.0.1), and a start then a stop
// would do nothing useful either. Globe's own double-tap window is 0.5 s.
var DICTATION_REPEAT_MS = 600;
// How long a pressed "Cancel Dictation" may take to turn back into "Start Dictation" (1.5 s seen).
var DICTATION_RESET_WAIT_S = 2.5;
// Where the previous press time is kept (~/Library/Preferences/<suite>.plist). A script global is
// not enough: a press that arrives while another is still waiting runs in a second script context.
var DICTATION_STATE_SUITE = 'com.jacobr.dictation-key';
var DICTATION_LAST_PRESS_KEY = 'lastPressMs';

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

function dictationStampPress(now) {
    const state = $.NSUserDefaults.alloc.initWithSuiteName(DICTATION_STATE_SUITE);
    const previous = Number(state.doubleForKey(DICTATION_LAST_PRESS_KEY));  // 0 when never set
    state.setDoubleForKey(now, DICTATION_LAST_PRESS_KEY);
    return previous;
}

function dictationRepeatPress(clock) {
    // Every press moves the window, so a held key or a triple tap still counts once.
    const now = clock(), previous = dictationStampPress(now);
    return previous > 0 && now >= previous && now - previous < DICTATION_REPEAT_MS;
}

function dictationPress(found) {
    if ($.AXUIElementPerformAction(found.item, $('AXPress')) !== 0)
        throw new Error('The app refused its ' + found.title + ' command.');
}

function dictationStartAfterCancel(application) {
    // The title changes a moment after the press; poll until the item offers a start again.
    for (let waited = 0; waited < DICTATION_RESET_WAIT_S; waited += 0.1) {
        delay(0.1);
        const found = findDictationItem(dictationEditMenuItems(application));
        if (found && found.action === 'start') return found;
    }
    return null;
}

function dictationOutcome(options) {
    if (!options.brave) throw new Error('The dictation runtime was not given the Brave bundle id.');
    if (!$.AXIsProcessTrusted()) throw new Error('BetterTouchTool needs Accessibility access.');
    const clock = options.clock || Date.now;
    const front = dictationFrontmost();
    const outcome = {app: front.bundle, item: null, action: null};
    const done = note => Object.assign(outcome, {note}, options.dryRun ? {would_press: false} : {pressed: false});
    if (!options.dryRun && dictationRepeatPress(clock)) return done('repeat press ignored');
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
    dictationPress(found);
    Object.assign(outcome, {pressed: true});
    if (found.action !== 'cancel') return outcome;
    // An app shows "Cancel Dictation" when its item is out of step with DictationIM (a session
    // that is running shows Stop). Cancelling resets it; the key was pressed to dictate, so start.
    const start = dictationStartAfterCancel(application);
    dictationStampPress(clock());  // a press queued behind the wait above counts as a repeat
    if (!start) return Object.assign(outcome, {note: 'cancelled; the item did not offer a start again'});
    if (dictationFrontmost().pid !== front.pid) return Object.assign(outcome, {note: 'cancelled; the frontmost app changed'});
    dictationPress(start);
    return Object.assign(outcome, {then: start.title});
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
