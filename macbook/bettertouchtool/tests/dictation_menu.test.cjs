const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const {array} = require('./pasteboard_fixture.cjs');

const BRAVE = 'com.brave.Browser';

// The dictation key's runtime against a stubbed menu bar: which Edit-menu item it picks and
// whether it presses it. Accessibility and NSWorkspace are stubbed; nothing here drives an app.
// `later` is the frontmost app seen from the second read on (the app changing before the press).
// Each run's clock is 10 s after the last unless a test passes its own; `onDelay(items, waits)`
// runs at each wait, so a test can retitle an item the way an app does after a press. `state` is
// the saved press time; two fixtures given the same Map stand for two of BTT's script contexts.
function dictationFixture({extra = [], edit = true, enabled = true, bundle = 'com.example.app', bar = true,
                           pressStatus = 0, copyKey = 'c', later = null, otherMenus = [], onDelay = null,
                           state = new Map()} = {}) {
    const application = {}, menuBar = {}, editTop = {}, menu = {}, presses = [];
    const standard = [['Cut', 'x'], ['Copy', copyKey], ['Paste', 'v']].map(([title, key]) => ({title, key}));
    const items = [...standard, ...extra.map(title => ({title, enabled}))].map(item => ({enabled: true, ...item}));
    const tops = [...otherMenus.map(title => ({title, menu: {items: [{title: 'Start Dictation…', enabled: true}]}})),
                  ...(edit ? [{title: 'Edit', menu: {items}}] : [])];
    const menus = new Map(tops.map(top => [top, {}]));
    for (const top of tops) top.menuElement = menus.get(top);
    let reads = 0;
    const native = value => value;
    Object.defineProperties(native, {NSWorkspace: {value: {sharedWorkspace: {get frontmostApplication() {
        reads += 1;
        const seen = reads > 1 && later ? later : {pid: 4242, bundle};
        return {processIdentifier: seen.pid, bundleIdentifier: seen.bundle};
    }}}}});
    Object.assign(native, {
        AXIsProcessTrusted: () => true,
        AXUIElementCreateApplication: pid => { assert.equal(pid, 4242); return application; },
        AXUIElementPerformAction(element, action) { presses.push({element, action}); return pressStatus; },
        NSUserDefaults: {alloc: {initWithSuiteName(suite) {
            assert.equal(suite, 'com.jacobr.dictation-key');
            return {doubleForKey: key => state.get(key) ?? 0, setDoubleForKey: (value, key) => state.set(key, value)};
        }}},
    });
    const waits = [];
    let fakeNow = 1e9;
    const context = vm.createContext({$: native, ObjC: {import() {}, unwrap: x => x, castRefToObject: x => x},
                                      delay(seconds) { waits.push(seconds); if (onDelay) onDelay(items, waits); }});
    for (const file of ['text_selection.js', 'dictation_menu.js'])
        vm.runInContext(fs.readFileSync(path.join(__dirname, '..', file), 'utf8'), context);
    context.selectionAttribute = (element, name) => {
        if (element === application) return name === 'AXMenuBar' && !bar ? null : menuBar;
        if (element === menuBar) return array(tops);
        const top = tops.find(candidate => candidate === element);
        if (top) return name === 'AXTitle' ? top.title : array([top.menuElement]);
        const owner = tops.find(candidate => candidate.menuElement === element);
        if (owner) return array(owner.menu.items);
        return {AXTitle: element.title, AXEnabled: element.enabled}[name] ?? null;
    };
    const run = options => JSON.parse(context.runDictationMenu({brave: BRAVE, clock: () => (fakeNow += 10000), ...options}));
    return {run, presses, items, waits, runRaw: options => JSON.parse(context.runDictationMenu(options))};
}

const result = outcome => JSON.parse(outcome.result);

test('Start Dictation with its ellipsis is pressed', () => {
    const {run, presses, items} = dictationFixture({extra: ['Start Dictation…']});
    const outcome = run({});
    assert.equal(outcome.ok, true);
    assert.deepEqual(result(outcome), {app: 'com.example.app', item: 'Start Dictation…', action: 'start',
                                       enabled: true, pressed: true});
    assert.deepEqual(presses, [{element: items[3], action: 'AXPress'}]);
});

test('titles match with three dots or no ellipsis, and Stop Dictation is pressed when offered', () => {
    for (const [title, action] of [['Start Dictation...', 'start'], ['Start Dictation', 'start'],
                                    ['Stop Dictation…', 'stop'], ['Stop Dictation', 'stop']]) {
        const {run, presses} = dictationFixture({extra: [title]});
        assert.deepEqual(result(run({})), {app: 'com.example.app', item: title, action, enabled: true, pressed: true});
        assert.equal(presses.length, 1);
    }
});

test('the Edit menu is found by its title, whatever the Copy shortcut is', () => {
    const {run, presses} = dictationFixture({extra: ['Start Dictation…'], copyKey: 'y'});
    assert.equal(result(run({})).pressed, true);
    assert.equal(presses.length, 1);
});

test('a dictation item outside the Edit menu is not pressed', () => {
    const {run, presses} = dictationFixture({edit: false, otherMenus: ['Services']});
    assert.equal(result(run({})).item, null);
    assert.deepEqual(presses, []);
});

test('similar titles are not dictation commands', () => {
    const {run, presses} = dictationFixture({extra: ['Start Dictation Now', 'Dictation', 'Start Dictating…']});
    assert.deepEqual(result(run({})), {app: 'com.example.app', item: null, action: null,
                                       note: 'no dictation item in the Edit menu', pressed: false});
    assert.deepEqual(presses, []);
});

test('an app with no dictation item, no Edit menu or no menu bar is a quiet no-op', () => {
    for (const options of [{}, {edit: false}, {bar: false}]) {
        const {run, presses} = dictationFixture(options);
        const outcome = run({});
        assert.equal(outcome.ok, true);
        assert.equal(result(outcome).item, null);
        assert.equal(result(outcome).pressed, false);
        assert.deepEqual(presses, []);
    }
});

test('a dictation item whose enabled flag reads false is still pressed once', () => {
    // macOS validates a closed menu lazily, so the flag can be stale; the editing keys press regardless.
    const {run, presses} = dictationFixture({extra: ['Start Dictation…'], enabled: false});
    assert.deepEqual(result(run({})), {app: 'com.example.app', item: 'Start Dictation…', action: 'start',
                                       enabled: false, pressed: true});
    assert.equal(presses.length, 1);
});

test('dry run names the item and presses nothing', () => {
    const {run, presses} = dictationFixture({extra: ['Stop Dictation…']});
    assert.deepEqual(result(run({dryRun: true})), {app: 'com.example.app', item: 'Stop Dictation…', action: 'stop',
                                                   enabled: true, would_press: true});
    assert.deepEqual(presses, []);
    assert.equal(result(dictationFixture().run({dryRun: true})).would_press, false);
});

test('Brave is refused in real and dry-run modes, even with a dictation item', () => {
    for (const dryRun of [false, true]) {
        const {run, presses} = dictationFixture({extra: ['Start Dictation…'], bundle: BRAVE});
        assert.deepEqual(result(run({dryRun})), {app: BRAVE, item: null, action: null,
            note: 'Brave keeps F16 for Van TV', ...(dryRun ? {would_press: false} : {pressed: false})});
        assert.deepEqual(presses, []);
    }
});

test('the Brave bundle id must be supplied by the installer', () => {
    const {runRaw, presses} = dictationFixture({extra: ['Start Dictation…']});
    assert.deepEqual(runRaw({}), {ok: false, error: 'The dictation runtime was not given the Brave bundle id.'});
    assert.deepEqual(presses, []);
});

test('nothing is pressed when the frontmost app changed since the menu was located', () => {
    const {run, presses} = dictationFixture({extra: ['Start Dictation…'], later: {pid: 9, bundle: BRAVE}});
    assert.deepEqual(result(run({})), {app: 'com.example.app', item: 'Start Dictation…', action: 'start',
                                       enabled: true, note: 'the frontmost app changed; nothing pressed', pressed: false});
    assert.deepEqual(presses, []);
});

test('a refused press is an error, not a success', () => {
    const {run} = dictationFixture({extra: ['Start Dictation…'], pressStatus: -25200});
    assert.deepEqual(run({}), {ok: false, error: 'The app refused its Start Dictation… command.'});
});

test('the runtime loads again in a context that already ran it, as BTT does at each press', () => {
    // BTT's script engine keeps its globals between presses; a top-level const made every press after the first fail.
    const context = vm.createContext({$: Object.assign(x => x, {}), ObjC: {import() {}, unwrap: x => x}});
    const load = () => {
        for (const file of ['text_selection.js', 'dictation_menu.js'])
            vm.runInContext(fs.readFileSync(path.join(__dirname, '..', file), 'utf8'), context);
    };
    load();
    assert.doesNotThrow(load);
    assert.equal(typeof context.runDictationMenu, 'function');
});

test('a second press right after the first is ignored, so a double-tap counts once', () => {
    const {run, presses} = dictationFixture({extra: ['Start Dictation…']});
    const at = time => ({clock: () => time});
    assert.equal(result(run(at(50000))).pressed, true);
    assert.deepEqual(result(run(at(50180))), {app: 'com.example.app', item: null, action: null,
                                              note: 'repeat press ignored', pressed: false});
    // A third tap is measured from the second, not the first.
    assert.equal(result(run(at(50700))).pressed, false);
    assert.equal(presses.length, 1);
    assert.equal(result(run(at(51300))).pressed, true);
    assert.equal(presses.length, 2);
});

test('a dry run is never a repeat press and does not count as a press', () => {
    const {run, presses} = dictationFixture({extra: ['Start Dictation…']});
    const at = time => ({clock: () => time});
    assert.equal(result(run({dryRun: true, ...at(50000)})).would_press, true);
    assert.equal(result(run({dryRun: true, ...at(50100)})).would_press, true);
    assert.equal(result(run(at(50200))).pressed, true);
    assert.equal(presses.length, 1);
});

test('a stuck Cancel Dictation item is cancelled, then dictation is started once the item offers it', () => {
    const {run, presses, items, waits} = dictationFixture({
        extra: ['Cancel Dictation'],
        onDelay: (all, waited) => { if (waited.length === 3) all[3].title = 'Start Dictation…'; },
    });
    assert.deepEqual(result(run({})), {app: 'com.example.app', item: 'Cancel Dictation', action: 'cancel',
                                       enabled: true, pressed: true, then: 'Start Dictation…'});
    assert.deepEqual(presses, [{element: items[3], action: 'AXPress'}, {element: items[3], action: 'AXPress'}]);
    assert.equal(waits.length, 3);
});

test('a Cancel Dictation item that never offers a start again is pressed once', () => {
    const {run, presses, waits} = dictationFixture({extra: ['Cancel Dictation']});
    const outcome = result(run({}));
    assert.equal(outcome.pressed, true);
    assert.equal(outcome.note, 'cancelled; the item did not offer a start again');
    assert.equal(presses.length, 1);
    assert.ok(waits.length >= 20 && waits.length <= 30, String(waits.length));
});

test('a press that lands in another script context while one is waiting is still a repeat', () => {
    // BTT ran the second tap of a double-tap in its own context while the first waited on a
    // Cancel Dictation item; both then pressed Start.
    const state = new Map(), at = time => ({clock: () => time});
    const first = dictationFixture({extra: ['Start Dictation…'], state});
    const second = dictationFixture({extra: ['Start Dictation…'], state});
    assert.equal(result(first.run(at(70000))).pressed, true);
    assert.equal(result(second.run(at(70170))).note, 'repeat press ignored');
    assert.deepEqual(second.presses, []);
});
