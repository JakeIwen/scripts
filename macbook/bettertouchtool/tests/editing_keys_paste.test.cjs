const test = require('node:test');
const assert = require('node:assert/strict');

const {PLAIN_TEXT, Item} = require('./pasteboard_fixture.cjs');
const {LINE_TYPE, keyFixture, cocoaField, firefoxField, THREE} = require('./editing_keys_fixture.cjs');

test('tagged Cmd-V inserts above the line and keeps the original character under the caret', () => {
    for (const [text, caret, expected, position] of [
        [THREE, 5, 'one\ncopy\ntwo\nthree', 10],
        [THREE, 4, 'one\ncopy\ntwo\nthree', 9],
        ['one\n', 4, 'one\ncopy\n', 9],
        ['one\ntwo', 6, 'one\ncopy\ntwo', 11],
        ['one\r\ntwo\r\n', 6, 'one\r\ncopy\ntwo\r\n', 11],
        ['', 0, 'copy\n', 5]
    ]) {
        const field = cocoaField(text, caret);
        const {run, state, contents} = keyFixture(field, {clipboard:[{[PLAIN_TEXT]:'copy\n', [LINE_TYPE]:'1'}]});
        assert.deepEqual(run('paste-line'), {ok:true, result:'pasted line'}, JSON.stringify([text, caret]));
        assert.equal(field.text, expected);
        assert.deepEqual(field.selection, {location:position, length:0});
        assert.deepEqual(state.presses, ['paste']);
        assert.deepEqual(contents(), [{[PLAIN_TEXT]:'copy\n', [LINE_TYPE]:'1'}]);
    }
});

test('untagged Cmd-V uses native Paste once at the current selection', () => {
    const field = cocoaField(THREE, 5);
    const {run, state} = keyFixture(field);
    assert.deepEqual(run('paste-line'), {ok:true, result:'pasted normally'});
    assert.equal(field.text, 'one\n' + 't' + 'earlier' + 'wo\nthree');
    assert.deepEqual(state.presses, ['paste']);
});

test('a tagged paste whose selection changed uses normal Paste once', () => {
    const field = cocoaField(THREE, 5);
    field.selection.length = 2;
    const {run, state} = keyFixture(field, {clipboard:[{[PLAIN_TEXT]:'copy\n', [LINE_TYPE]:'1'}]});
    assert.deepEqual(run('paste-line'), {ok:true, result:'pasted normally'});
    assert.equal(field.text, 'one\ntcopy\n\nthree');
    assert.deepEqual(state.presses, ['paste']);
});

test('P2: a user caret moved to line start before select is not mistaken for ours', () => {
    for (const change of [(state, field) => { field.selection.location = 9; },
        (state, field) => { field.selection.location = 4; },
        state => { state.focused = state.other.element; }]) {
        const field = cocoaField(THREE, 5);
        let menuRead = false, moved = false;
        const {run, state} = keyFixture(field, {clipboard:[{[PLAIN_TEXT]:'copy\n', [LINE_TYPE]:'1'}],
            onAttribute:(state, element, name) => {
                if (name === 'AXMenuBar') menuRead = true;
                if (menuRead && !moved && element === field.element && name === 'AXSelectedTextRange') {
                    moved = true; change(state, field);
                }
            }});
        assert.equal(run('paste-line').ok, false);
        assert.deepEqual(state.presses, []);
        assert.equal(field.writes, 0);
    }
});

test('a newer clipboard before Paste restores the caret and pastes that copy normally', () => {
    const field = cocoaField(THREE, 5);
    const {run, contents, state} = keyFixture(field, {clipboard:[{[PLAIN_TEXT]:'copy\n', [LINE_TYPE]:'1'}],
        beforePress:state => { state.board.clearContents; state.board.writeObjects([new Item({[PLAIN_TEXT]:'new'})]); }});
    assert.deepEqual(run('paste-line'), {ok:true, result:'pasted normally'});
    assert.equal(field.text, 'one\ntnewwo\nthree');
    assert.deepEqual(contents(), [{[PLAIN_TEXT]:'new'}]);
    assert.deepEqual(state.presses, ['paste']);
});

test('P3: a late paste lands at the line start after confirmation times out', () => {
    const field = cocoaField(THREE, 5), paste = field.paste;
    let pending;
    field.paste = text => { pending = text; };
    const {run, state} = keyFixture(field, {clipboard:[{[PLAIN_TEXT]:'copy\n', [LINE_TYPE]:'1'}]});
    assert.deepEqual(run('paste-line'), {ok:false, error:'The app did not confirm the paste; check the text.'});
    assert.equal(field.text, THREE);
    assert.deepEqual(field.selection, {location:4, length:0});
    assert.deepEqual(state.presses, ['paste']);
    paste(pending);
    assert.equal(field.text, 'one\ncopy\ntwo\nthree');
});

test('Firefox pastes at the native paragraph start and restores a marker caret', () => {
    for (const breakLeaves of [false, true]) for (const [paragraphs, node, offset] of [
        [['first', 'middle', 'last'], 1, 3], [['first', 'middle', 'last'], 1, 0], [['first', ''], 1, 0]]) {
        const field = firefoxField(paragraphs, node, offset, {breakLeaves});
        const {run} = keyFixture(field, {bundle:'org.mozilla.firefox',
            clipboard:[{[PLAIN_TEXT]:'copy\n', [LINE_TYPE]:'1'}]});
        assert.deepEqual(run('paste-line'), {ok:true, result:'pasted line'});
        assert.deepEqual(field.document.texts(), [...paragraphs.slice(0, node), 'copy',
            ...(breakLeaves ? ['\n'] : []), ...paragraphs.slice(node)]);
        const target = node + (breakLeaves ? 2 : 1);
        assert.deepEqual(field.document.state.selection, {start:{node:target, offset}, end:{node:target, offset}});
    }
});

test('Firefox blank tagged paste falls back to native Paste instead of swallowing Cmd-V', () => {
    const field = firefoxField(['first', 'middle'], 1, 2);
    const {run, state} = keyFixture(field, {bundle:'org.mozilla.firefox',
        clipboard:[{[PLAIN_TEXT]:'\n', [LINE_TYPE]:'1'}]});
    assert.equal(run('paste-line', {lineClipboardVariable:'v'}).ok, true);
    assert.deepEqual(state.presses, ['paste']);
    assert.deepEqual(field.document.texts(), ['first', 'mi', 'ddle']);
});

test('a failed cut tag write preserves the app clipboard and reports a successful cut with warning', () => {
    const field = cocoaField(THREE, 5);
    const {run, board, contents} = keyFixture(field);
    const write = board.writeObjects;
    let writes = 0;
    board.writeObjects = function (items) { return ++writes === 2 ? false : write.call(this, items); };
    const message = 'Line cut, but Cmd-V will paste it inline.';
    assert.deepEqual(run('cut-line'), {ok:true, result:message + ' Could not write the clipboard.', warning:message});
    assert.equal(field.text, 'one\nthree');
    assert.deepEqual(contents(), [{[PLAIN_TEXT]:'two\n'}]);
});

test('the line clipboard state is returned for BTT to update its custom condition variable', () => {
    const {context, board} = keyFixture(cocoaField(THREE, 5));
    const run = kind => JSON.parse(context.runEditingKey({kind, directory:'/fixture', lineClipboardVariable:'fixture'}));
    assert.equal(run('copy-line').lineClipboard, true);
    board.clearContents;
    board.writeObjects([new Item({[PLAIN_TEXT]:'native'})]);
    assert.equal(run('paste-line').lineClipboard, false);
});

test('a native copy after Cut is preserved instead of overwritten by the line tag', () => {
    const field = cocoaField(THREE, 5);
    let copied = false;
    const {run, contents} = keyFixture(field, {onAttribute:(state, element, name) => {
        if (!copied && state.presses.includes('cut') && name === 'AXValue') {
            copied = true;
            state.board.clearContents;
            state.board.writeObjects([new Item({[PLAIN_TEXT]:'newer copy'})]);
        }
    }});
    const outcome = run('cut-line');
    assert.equal(outcome.ok, true);
    assert.equal(outcome.warning, 'Line cut, but Cmd-V will paste it inline.');
    assert.equal(outcome.result, outcome.warning + ' The app did not publish the cut line.');
    assert.equal(field.text, 'one\nthree');
    assert.deepEqual(contents(), [{[PLAIN_TEXT]:'newer copy'}]);
});

test('a newer caret or focus before Paste is left alone without pressing Paste', () => {
    for (const change of [(state, field) => { field.selection.location = 10; },
        state => { state.focused = state.other.element; }]) {
        const field = cocoaField(THREE, 5);
        const {run, state} = keyFixture(field, {clipboard:[{[PLAIN_TEXT]:'copy\n', [LINE_TYPE]:'1'}],
            beforePress:state => change(state, field)});
        const outcome = run('paste-line');
        assert.equal(outcome.ok, false);
        assert.match(outcome.error, /left as it is/);
        assert.equal(field.text, THREE);
        assert.deepEqual(state.presses, []);
    }
});

test('Firefox leaves the line-start caret after an unconfirmed Paste', () => {
    const field = firefoxField(['first', 'middle', 'last'], 1, 3);
    field.paste = () => {};
    const {run} = keyFixture(field, {bundle:'org.mozilla.firefox',
        clipboard:[{[PLAIN_TEXT]:'copy\n', [LINE_TYPE]:'1'}]});
    assert.deepEqual(run('paste-line'), {ok:false, error:'The app did not confirm the paste; check the text.'});
    assert.deepEqual(field.document.state.selection, {start:{node:1, offset:0}, end:{node:1, offset:0}});
});

test('a confirmed paste remains successful if the app refuses the restored caret', () => {
    const field = cocoaField(THREE, 5);
    const set = field.set;
    field.set = (name, value) => field.text === THREE ? set(name, value) : -25200;
    const {run} = keyFixture(field, {clipboard:[{[PLAIN_TEXT]:'copy\n', [LINE_TYPE]:'1'}]});
    assert.deepEqual(run('paste-line'), {ok:true, result:'pasted line'});
    assert.equal(field.text, 'one\ncopy\ntwo\nthree');
    assert.deepEqual(field.selection, {location:9, length:0});
});

test('Firefox leaves the insertion caret if forward steps would cross a paragraph boundary', () => {
    const field = firefoxField(['first', 'middle', 'last'], 1, 6);
    const {run} = keyFixture(field, {bundle:'org.mozilla.firefox',
        clipboard:[{[PLAIN_TEXT]:'copy\n', [LINE_TYPE]:'1'}]});
    assert.deepEqual(run('paste-line'), {ok:true, result:'pasted line'});
    assert.deepEqual(field.document.state.selection, {start:{node:2, offset:0}, end:{node:2, offset:0}});
});

test('a clipboard that loses the private tag restores the previous data', () => {
    const {run, board, contents} = keyFixture(cocoaField(THREE, 5));
    const write = board.writeObjects;
    let first = true;
    board.writeObjects = function (items) {
        const result = write.call(this, items);
        if (first) { first = false; this.items[0].values.delete(LINE_TYPE); }
        return result;
    };
    assert.deepEqual(run('copy-line'), {ok:false, error:'The line clipboard tag did not read back. Nothing was copied.'});
    assert.deepEqual(contents(), [{[PLAIN_TEXT]:'earlier'}]);
});
