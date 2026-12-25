const test = require('node:test');
const assert = require('node:assert/strict');

const {PLAIN_TEXT, Item} = require('./pasteboard_fixture.cjs');
const {LINE_TYPE, keyFixture, cocoaField, THREE} = require('./editing_keys_fixture.cjs');

const TRACK_CLIPBOARD = {lineClipboardVariable:'fixture'};
const TAGGED_LINE = [{[PLAIN_TEXT]:'copy\n', [LINE_TYPE]:'1'}];

test('P4: a menu-less field releases interception if the runtime is reached', () => {
    const field = cocoaField(THREE, 5);
    field.role = 'AXTextField';
    const {run, state} = keyFixture(field, {clipboard:TAGGED_LINE, onAttribute:(_s, _e, name) => {
        if (name === 'AXMenuBar') throw new Error('Cannot read AXMenuBar (-25212).');
    }});
    const result = run('paste-line', TRACK_CLIPBOARD);
    assert.equal(result.ok, false);
    assert.equal(result.lineClipboard, false);
    assert.equal(field.text, THREE);
    assert.deepEqual(state.presses, []);
});

test('P1: unsupported fields fall back once and release interception even with the tag', () => {
    for (const role of ['AXTextField', 'AXComboBox', 'AXTextArea']) {
        const field = cocoaField('search terms', 7);
        field.role = role;
        const attribute = field.attribute;
        if (role === 'AXTextArea') field.attribute = name => name === 'AXValue' ? 123 : attribute(name);
        const {run, state} = keyFixture(field, {clipboard:TAGGED_LINE});
        assert.deepEqual(run('paste-line', TRACK_CLIPBOARD), {ok:true, result:'pasted normally', lineClipboard:false});
        assert.equal(field.text, 'search copy\nterms');
        assert.equal(field.writes, 0);
        assert.deepEqual(state.presses, ['paste']);
    }
});

test('Cut waits for a later clipboard tick and tags the app’s rich items without losing formats', () => {
    for (const lag of [0, 1, 8]) {
        const field = cocoaField(THREE, 5), press = field.press;
        let pending, ticks = 0;
        field.press = () => press(text => { pending = text; });
        const publish = state => {
            if (pending && ticks++ >= lag) {
                state.board.clearContents;
                state.board.writeObjects([new Item({[PLAIN_TEXT]:pending, 'public.rtf':'rich', 'public.html':'<b>two</b>'}),
                    new Item({'custom/type':'second'})]);
                pending = null;
            }
        };
        const {run, contents} = keyFixture(field, {onAttribute:lag === 0 ? publish : undefined, onDelay:publish});
        assert.deepEqual(run('cut-line', TRACK_CLIPBOARD), {ok:true, result:'cut line', lineClipboard:true});
        assert.equal(field.text, 'one\nthree');
        assert.deepEqual(contents(), [{[PLAIN_TEXT]:'two\n', 'public.rtf':'rich', 'public.html':'<b>two</b>', [LINE_TYPE]:'1'},
            {'custom/type':'second'}]);
    }
});

test('only an in-flight copy waits for a tag; stale native copies paste without delay', () => {
    for (const waitForTag of [true, false]) for (const arrives of [true, false]) {
        const field = cocoaField(THREE, 5);
        let ticks = 0;
        const {run, state} = keyFixture(field, {onDelay:state => {
            if (++ticks === 3 && arrives) {
                state.board.clearContents;
                state.board.writeObjects(TAGGED_LINE.map(values => new Item(values)));
            }
        }});
        const result = run('paste-line', {...TRACK_CLIPBOARD, waitForTag});
        const tagged = waitForTag && arrives;
        assert.equal(result.result, tagged ? 'pasted line' : 'pasted normally');
        assert.equal(result.lineClipboard, tagged);
        assert.equal(field.text, tagged ? 'one\ncopy\ntwo\nthree' : 'one\ntearlierwo\nthree');
        assert.equal(ticks, waitForTag ? (arrives ? 3 : 20) : 0);
        assert.deepEqual(state.presses, ['paste']);
    }
});

test('a failed copy does not keep interception armed by an old tag', () => {
    const field = cocoaField(THREE, 5);
    field.selection.length = 1;
    const {run} = keyFixture(field, {clipboard:TAGGED_LINE});
    assert.equal(run('copy-line', TRACK_CLIPBOARD).lineClipboard, false);
});

test('a failed rich cut tag restores every app item without the tag', () => {
    const field = cocoaField(THREE, 5), press = field.press;
    const {run, board, contents} = keyFixture(field);
    const rich = [{[PLAIN_TEXT]:'two\n', 'public.rtf':'rich'}, {'custom/type':'second'}];
    field.press = () => press(() => { board.clearContents; board.writeObjects(rich.map(value => new Item(value))); });
    const write = board.writeObjects;
    let writes = 0;
    board.writeObjects = function (items) { return ++writes === 2 ? false : write.call(this, items); };
    const outcome = run('cut-line', TRACK_CLIPBOARD);
    assert.equal(outcome.ok, true);
    assert.equal(outcome.lineClipboard, false);
    assert.match(outcome.warning, /Line cut/);
    assert.deepEqual(contents(), rich);
});

test('a Cut with no clipboard publication does not retag an older matching copy', () => {
    const field = cocoaField(THREE, 5), press = field.press;
    field.press = () => press(() => {});
    let ticks = 0;
    const previous = [{[PLAIN_TEXT]:'two\n', [LINE_TYPE]:'1'}];
    const {run, contents} = keyFixture(field, {clipboard:previous, onDelay:() => ticks++});
    const result = run('cut-line', TRACK_CLIPBOARD);
    assert.equal(result.ok, true);
    assert.equal(result.lineClipboard, false);
    assert.match(result.warning, /Line cut/);
    assert.equal(ticks, 20);
    assert.deepEqual(contents(), previous);
});

test('a native copy between the tag wait and version capture pastes inline', () => {
    const field = cocoaField(THREE, 5);
    const {run, board, state} = keyFixture(field, {clipboard:TAGGED_LINE});
    const read = board.stringForType;
    let changed = false;
    board.stringForType = function (type) {
        const value = read.call(this, type);
        if (type === LINE_TYPE && !changed) {
            changed = true; this.clearContents; this.writeObjects([new Item({[PLAIN_TEXT]:'native\n'})]);
        }
        return value;
    };
    assert.equal(run('paste-line', TRACK_CLIPBOARD).result, 'pasted normally');
    assert.equal(field.text, 'one\ntnative\nwo\nthree');
    assert.deepEqual(state.presses, ['paste']);
});

test('Cut with a leading non-text item is normalized instead of duplicating the text', () => {
    const field = cocoaField(THREE, 5), press = field.press;
    const {run, board, contents} = keyFixture(field);
    field.press = () => press(text => { board.clearContents; board.writeObjects([
        new Item({'custom/type':'metadata'}), new Item({[PLAIN_TEXT]:text, 'public.rtf':'rich'})]); });
    assert.equal(run('cut-line', TRACK_CLIPBOARD).result, 'cut line');
    assert.deepEqual(contents(), [{[PLAIN_TEXT]:'two\n', [LINE_TYPE]:'1'}]);
});

// An app whose clipboard moves while we read it: `onSnapshot` runs once, the
// first time the pasteboard's items are read (the tag's snapshot), the way a
// second publish or someone's copy lands between our poll and our write.
function movingAtSnapshot(board, onSnapshot) {
    const items = Object.getOwnPropertyDescriptor(board, 'pasteboardItems').get;
    let moved = false;
    Object.defineProperty(board, 'pasteboardItems', {get() {
        if (!moved) { moved = true; onSnapshot(); }
        return items.call(this);
    }});
}

test('a cut the app publishes in two steps is tagged by retrying within the same wait', () => {
    const field = cocoaField(THREE, 5);
    let ticks = 0;
    const {run, board, contents} = keyFixture(field, {onDelay:() => ticks++});
    const second = {[PLAIN_TEXT]:'two\n', 'public.html':'<b>two</b>'};
    // The second publication lands between our poll and our snapshot.
    movingAtSnapshot(board, () => { board.clearContents; board.writeObjects([new Item(second)]); });
    const outcome = run('cut-line', TRACK_CLIPBOARD);
    assert.deepEqual(outcome, {ok:true, result:'cut line', lineClipboard:true});
    assert.equal(field.text, 'one\nthree');
    assert.deepEqual(contents(), [{...second, [LINE_TYPE]:'1'}]);
    assert.equal(ticks, 1, 'the first snapshot failed and one tick later the retry tagged the second publication');
});

test('a clipboard replaced after the cut is left alone and the reason is reported', () => {
    const field = cocoaField(THREE, 5);
    const {run, board, contents} = keyFixture(field);
    movingAtSnapshot(board, () => { board.clearContents; board.writeObjects([new Item({[PLAIN_TEXT]:'unrelated secret'})]); });
    const outcome = run('cut-line', TRACK_CLIPBOARD);
    const warning = 'Line cut, but Cmd-V will paste it inline.';
    assert.deepEqual(outcome, {ok:true, result:warning + ' The clipboard changed.', warning, lineClipboard:false});
    assert.equal(field.text, 'one\nthree');
    assert.deepEqual(contents(), [{[PLAIN_TEXT]:'unrelated secret'}]);
});

test('a moving clipboard is retried only while it still holds the line, and only until one elapsed second', () => {
    for (const [replacement, slow, attemptsAllowed] of [['two\n', 300, 4], ['two\n', 0, 21], ['unrelated', 300, 1]]) {
        const field = cocoaField(THREE, 5);
        const {run, board, state} = keyFixture(field);
        const items = Object.getOwnPropertyDescriptor(board, 'pasteboardItems').get;
        let snapshots = 0, started = null;
        // The clipboard changes under every snapshot, and each snapshot is slow
        // (promised data): with the line's text on it every retry is allowed, so
        // only the elapsed-time deadline can stop them.
        Object.defineProperty(board, 'pasteboardItems', {get() {
            snapshots++;
            if (started === null) started = state.clock;
            state.clock += slow;
            board.clearContents;
            board.writeObjects([new Item({[PLAIN_TEXT]:replacement})]);
            return items.call(this);
        }});
        const outcome = run('cut-line', TRACK_CLIPBOARD);
        assert.equal(outcome.result, 'Line cut, but Cmd-V will paste it inline. The clipboard changed.');
        assert.equal(outcome.lineClipboard, false);
        assert.ok(snapshots <= attemptsAllowed, snapshots + ' attempts');
        assert.ok(state.clock - started <= 1000 + slow + 50, 'at most one attempt past the deadline: ' + (state.clock - started));
    }
});

test('a tag whose write read back as ours is not retried', () => {
    const field = cocoaField(THREE, 5);
    const {run, board} = keyFixture(field);
    const write = board.writeObjects;
    let writes = 0;
    board.writeObjects = function (items) {
        const result = write.call(this, items);
        if (++writes === 2) this.items[0].values.delete(LINE_TYPE);
        return result;
    };
    const outcome = run('cut-line', TRACK_CLIPBOARD);
    assert.equal(outcome.result, 'Line cut, but Cmd-V will paste it inline. The line clipboard tag did not read back.');
    assert.equal(writes, 3, 'the cut, the tag and the restore of the app’s clipboard; no second tag attempt');
});

test('a tag failure’s reason names no clipboard text', () => {
    const secret = 'PRIVATE CLIPBOARD TEXT';
    const field = cocoaField(THREE, 5);
    const {run, board} = keyFixture(field, {clipboard:[{[PLAIN_TEXT]:secret}]});
    movingAtSnapshot(board, () => { board.clearContents; board.writeObjects([new Item({[PLAIN_TEXT]:secret + ' 2'})]); });
    const outcome = run('cut-line', TRACK_CLIPBOARD);
    assert.match(outcome.result, /^Line cut, but Cmd-V will paste it inline\. /);
    assert.equal(JSON.stringify(outcome).includes(secret), false);
    assert.equal(JSON.stringify(outcome).includes('two'), false);
});

test('the recorded outcome of a cut whose tag failed carries the reason, not text', () => {
    const field = cocoaField(THREE, 5);
    const {run, board, context} = keyFixture(field);
    const written = [], plain = context.$;
    // Only the report JSON becomes a writable string; AX names stay plain.
    context.$ = Object.assign(value => typeof value === 'string' && value.startsWith('{"time"')
        ? {writeToFileAtomicallyEncodingError(file) { written.push([file, JSON.parse(value)]); return true; }} : value, plain,
        {NSFileManager:{defaultManager:{fileExistsAtPath:() => true, setAttributesOfItemAtPathError() {}}}});
    movingAtSnapshot(board, () => { board.clearContents; board.writeObjects([new Item({[PLAIN_TEXT]:'unrelated'})]); });
    run('cut-line', {directory:'/fixture'});
    const [, report] = written.find(([file]) => file.endsWith('text-transform-last-result.json'));
    assert.equal(report.ok, true, report.error);
    assert.equal(report.result, 'Line cut, but Cmd-V will paste it inline. The clipboard changed.');
    assert.equal(JSON.stringify(report).includes('unrelated'), false);
});

test('a native exception or non-Error is reduced to a fixed sentence in the recorded reason', () => {
    const warning = 'Line cut, but Cmd-V will paste it inline. ';
    for (const thrown of [new Error('NSInvalidArgumentException SENTINEL-9f3 -[NSPasteboard writeObjects:]'), 'SENTINEL-9f3', null,
        new Error('Could not write the clipboard. SENTINEL-9f3 tail')]) {
        const {run, board} = keyFixture(cocoaField(THREE, 5));
        const write = board.writeObjects;
        let writes = 0;
        board.writeObjects = function (items) { if (++writes === 2) throw thrown; return write.call(this, items); };
        const outcome = run('cut-line', TRACK_CLIPBOARD);
        assert.equal(outcome.ok, true);
        assert.equal(JSON.stringify(outcome).includes('SENTINEL'), false);
        assert.equal(outcome.result, warning + (thrown && thrown.message && thrown.message.startsWith('Could')
            ? 'Could not write the clipboard. Unexpected error.' : 'Unexpected error.'));
    }
});

test('a write failure and its failed restore keep both of our own sentences', () => {
    const {run, board} = keyFixture(cocoaField(THREE, 5));
    const write = board.writeObjects;
    let writes = 0;
    board.writeObjects = function (items) { return ++writes >= 2 ? false : write.call(this, items); };
    assert.equal(run('cut-line', TRACK_CLIPBOARD).result, 'Line cut, but Cmd-V will paste it inline. '
        + 'Could not write the clipboard. The previous clipboard could not be restored.');
});

test('tagFailureReason keeps only allowlisted sentences', () => {
    const {context} = keyFixture(cocoaField(THREE, 5));
    const reason = error => context.tagFailureReason(error);
    assert.equal(reason(new Error('The clipboard changed.')), 'The clipboard changed.');
    assert.equal(reason(new Error('Could not write the clipboard. The previous clipboard could not be restored.')),
        'Could not write the clipboard. The previous clipboard could not be restored.');
    assert.equal(reason(new Error('')), 'Unexpected error.');
    assert.equal(reason({message:42}), 'Unexpected error.');
    assert.equal(reason(undefined), 'Unexpected error.');
    assert.equal(reason(new Error('no period at all')), 'Unexpected error.');
});
