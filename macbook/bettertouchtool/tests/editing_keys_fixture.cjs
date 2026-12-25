const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const {firefoxEditor} = require('./firefox_editor_fixture.cjs');
const {PLAIN_TEXT, array:nsArray, Item, pasteboardFake} = require('./pasteboard_fixture.cjs');

const LINE_TYPE = 'com.jacobr.editing-keys.line';

// Cmd-X / Cmd-C / Cmd-V with no selection, run through runEditingKey against a modelled
// focused field, its app's Edit menu (found by the real text_menu_paste.js) and
// the general pasteboard (written by its real writeClipboardText). Elements
// carry ids so they stay distinct under the Firefox model's by-value equality.
function editMenu() {
    const bar = {id:'menu bar'}, appMenu = {id:'app menu'}, edit = {id:'edit'}, menu = {id:'edit menu'};
    const cut = {id:'cut'}, copy = {id:'copy'}, paste = {id:'paste'};
    const attributes = new Map([
        [bar, {AXChildren:nsArray([appMenu, edit])}],
        [appMenu, {AXChildren:nsArray([])}],
        [edit, {AXChildren:nsArray([menu])}],
        [menu, {AXRole:'AXMenu', AXChildren:nsArray([cut, copy, paste])}],
        ...[[cut, 'X'], [copy, 'C'], [paste, 'V']].map(([item, key]) =>
            [item, {AXRole:'AXMenuItem', AXMenuItemCmdChar:key, AXMenuItemCmdModifiers:0}])
    ]);
    return {bar, cut, copy, paste, attributes};
}

// `field` is the focused element's model: `attribute(name)`, `set(name, value)`
// for AX writes and `press(write)` for the app's Cut. A second field,
// `state.other` (all of its text selected), can take focus; the Edit menu acts
// on whichever field is focused when it is pressed. `onAttribute` (every AX
// read) and `beforePress` (the final ownership check) let the user act mid-run.
function keyFixture(field, {bundle = 'com.apple.TextEdit', enabled = true, clipboard:items = [{[PLAIN_TEXT]:'earlier'}],
    onAttribute, beforePress, onDelay} = {}) {
    const system = {id:'system'}, app = {id:'app'}, menu = editMenu();
    const other = cocoaField('IMPORTANT', 0, {id:'other field'});
    other.selection = {location:0, length:other.text.length};
    const {board, native:clipboard, contents} = pasteboardFake({items, changeCount:7});
    // An app's own Cut.
    const write = text => { board.clearContents; board.writeObjects([new Item({[PLAIN_TEXT]:text})]); };
    const state = {focused:field.element, other, presses:[], board, clock:0};
    const fields = [field, other];
    let selectionWrites = 0, selectionReads = 0;
    const attribute = (element, name, options) => {
        // Run interleaving hooks at the final ownership check, not a stale menu flag.
        if (selectionWrites > 0 && element === field.element && name === 'AXValue' && ++selectionReads === 2) {
            if (beforePress) beforePress(state);
        }
        if (onAttribute) onAttribute(state, element, name);
        const owner = fields.find(candidate => candidate.element === element);
        let value;
        if (element === system) value = {AXFocusedApplication:app, AXFocusedUIElement:state.focused}[name];
        else if (element === app) value = {AXMenuBar:menu.bar}[name];
        else if (owner) value = name === 'AXRole' ? (owner.role || 'AXTextArea') : owner.attribute(name);
        else if (element === menu.cut && name === 'AXEnabled') {
            if (beforePress) beforePress(state);
            return enabled;
        } else if (menu.attributes.has(element)) value = menu.attributes.get(element)[name];
        if (value !== undefined) return value;
        if (options && options.optional) return null;
        throw new Error('Unexpected attribute ' + name);
    };
    const native = value => value;
    Object.assign(native, field.native, clipboard, {
        kAXErrorAttributeUnsupported:-25205, kAXErrorNoValue:-25212,
        AXIsProcessTrusted:() => true,
        AXUIElementCreateSystemWide:() => system,
        CFEqual:field.equal || ((a, b) => a === b),
        NSFileManager:{defaultManager:{fileExistsAtPath:() => false}},
        AXUIElementSetAttributeValue(element, name, value) {
            assert.equal(element, field.element);
            selectionWrites++;
            return field.set(name, value);
        },
        AXUIElementPerformAction(element, action) {
            assert.equal(action, 'AXPress');
            assert.ok(element === menu.cut || element === menu.paste);
            state.presses.push(element === menu.cut ? 'cut' : 'paste');
            const target = fields.find(candidate => candidate.element === state.focused);
            if (element === menu.cut) target.press(write);
            else target.paste(board.text);
            return 0;
        }
    });
    const context = vm.createContext({$:native, Ref:() => [],
        // A fake clock for the runtime's Date.now() deadlines: only delay() and
        // tests (slow attempts) advance it.
        delay(seconds) { state.clock += seconds * 1000; if (onDelay) onDelay(state, seconds); },
        Date:class extends Date { static now() { return state.clock; } },
        ObjC:{import() {}, castRefToObject:x => x, unwrap:x => x}});
    for (const file of ['text_selection.js', 'text_editing_keys.js'])
        vm.runInContext(fs.readFileSync(path.join(__dirname, '..', file), 'utf8'), context);
    Object.assign(context, {
        selectionAttribute:attribute,
        selectionOffsets:range => ({location:range.location, length:range.length}),
        selectionRangeValue:(location, length) => ({location, length}),
        selectionApplicationBundle:() => bundle,
        // The real Edit-menu and marker sources, as BTT loads them.
        selectionReadSource:file => fs.readFileSync(path.join(__dirname, '..', path.basename(file)), 'utf8')
    });
    const run = (kind, options = {}) => JSON.parse(context.runEditingKey({kind, directory:'/fixture', ...options}));
    return {run, state, board, contents, context};
}

// A Cocoa text view: AXValue holds the breaks and ranges are numeric. Options
// model an app that ignores or alters a range write, or whose Cut does nothing.
function cocoaField(text, caret, {id = 'field', selectAs = range => range, refuseCaret = false, cuts = true, pastes = true} = {}) {
    const field = {element:{id}, text, selection:{location:caret, length:0}, writes:0};
    const selected = () => field.text.slice(field.selection.location, field.selection.location + field.selection.length);
    return Object.assign(field, {
        attribute:name => ({AXValue:field.text, AXSelectedText:selected(),
            AXSelectedTextRange:{...field.selection}})[name],
        set(name, value) {
            assert.equal(name, 'AXSelectedTextRange');
            field.writes++;
            if (refuseCaret && value.length === 0) return -25200;
            field.selection = {...selectAs(value)};
            return 0;
        },
        paste(text) {
            if (!pastes) return;
            const {location, length} = field.selection;
            field.text = field.text.slice(0, location) + text + field.text.slice(location + length);
            field.selection = {location:location + text.length, length:0};
        },
        press(write) {
            if (cuts) {
                write(selected());
                const {location, length} = field.selection;
                field.text = field.text.slice(0, location) + field.text.slice(location + length);
                field.selection = {location, length:0};
            }
        }
    });
}

const THREE = 'one\ntwo\nthree';

// Firefox: the field's model from firefox_editor_fixture.cjs. Its numeric
// selection writes throw, so passing proves lines go through text markers.
// Its Cut serializes a selection ending at the next block's start with a break.
function firefoxField(paragraphs, node, offset, options = {}) {
    const document = firefoxEditor({paragraphs, node, start:offset, end:offset, ...options});
    return {element:document.editor, document, native:document.native, equal:document.equal,
        attribute:name => document.attribute(name),
        set:(name, value) => document.native.AXUIElementSetAttributeValue(document.editor, name, value),
        paste:text => document.pasteText(text),
        press(write) {
            const {start, end} = document.state.selection;
            write(document.rangeText(document.state.selection) + (end.node > start.node && end.offset === 0 ? '\n' : ''));
            document.replaceSelection('');
        }};
}

module.exports = {LINE_TYPE, keyFixture, cocoaField, firefoxField, THREE};
