const test = require('node:test'), assert = require('node:assert/strict');
const fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const dir = path.join(__dirname, '../bettertouchtool');
const script = fs.readFileSync(path.join(dir, 'play_status.js'), 'utf8');
const previous = `async function itemScript() {
    const cli = "/Users/x/media_scrub.py";
    return runShellScript({script: cli + ' status --text --wait 2 || echo __BTT_PLAY_STATUS_UNAVAILABLE__'});
}`;
const legacy = `async function itemScript() {
    return runShellScript({script: '/usr/bin/ssh pi@vanpi play_status || echo __BTT_PLAY_STATUS_UNAVAILABLE__'});
}`;
const installer = fs.readFileSync(path.join(dir, 'tune_media_status.js'), 'utf8');
const helpers = require('./btt_test_support.cjs').withCommon(fs.readFileSync(path.join(dir, 'fix_menu_sizes.js'), 'utf8'));

test('PPause leaves the native icon alone and never polls, even on repeated refreshes', async () => {
    const calls = [];
    const context = vm.createContext({runShellScript: async options => calls.push(options)});
    vm.runInContext(script, context);
    for (let tick = 0; tick < 3; tick++) {
        assert.deepEqual(JSON.parse(await context.itemScript('unused')), {BTTMenuItemText: ''});
    }
    assert.deepEqual(calls, []);
});

function fixture(failure) {
    // Legacy installed menu for migration/rollback coverage, not a connection default.
    const original = {BTTUUID:'D9B0ED12-C4BE-4E74-B0DA-0CC3BE092289', BTTTriggerType:767,
        BTTMenuConfig:{BTTMenuVerticalSpacing:5,BTTMenuHorizontalSpacing:5,BTTMenuDisableDrag:0,
            BTTMenuSizingBehavior:3,BTTMenuModifierKeys:1835008},
        BTTMenuItems:[{BTTUUID:'BDFEAEF1-6961-4B05-9A62-E70C54332C4C',BTTTriggerType:773,BTTOrder:6,
            BTTMenuConfig:{BTTMenuElementIdentifier:'PPause',BTTMenuItemScriptActive:1,
                BTTMenuScriptUpdateInterval:2,BTTMenuItemMinWidth:80,BTTMenuItemMaxWidth:250,
                BTTMenuScriptSettings:{BTTScriptType:3,BTTAppleScriptString:legacy,
                    BTTScriptFunctionToCall:'itemScript',BTTScriptLocation:0}},
            BTTMenuItemActions:[{BTTUUID:'play-action',BTTNamedTriggerToTrigger:'PlayPause'}]},
            {BTTUUID:'submenu',BTTTriggerType:774,BTTMenuItems:[{BTTUUID:'child'}]}]};
    let current=structuredClone(original),reads=0;const events=[];
    const context=vm.createContext({ObjC:{import(){}}});vm.runInContext(helpers+'\n'+installer,context);
    const btt={get_trigger(){reads++;if(failure==='race'&&reads===2)current.BTTMenuConfig.BTTMenuHorizontalSpacing=7;
        return JSON.stringify([current]);},update_menu_item(uuid,{json,persist}){
        assert.equal(persist,true);events.push('write');
        const item=uuid===current.BTTUUID?current:current.BTTMenuItems.find(x=>x.BTTUUID===uuid);
        Object.assign(item.BTTMenuConfig,JSON.parse(json));
        if(failure==='readback')current.BTTMenuItems[0].BTTMenuItemActions=[];
    },update_trigger(){throw Error('must not replace trigger trees');}};
    return {original,current:()=>structuredClone(current),events,
        run(inspect=false){return context.statusApply(btt,snapshot=>{
            events.push('backup');assert.deepEqual(JSON.parse(JSON.stringify(snapshot.media)),current);
            if(failure==='backup')throw Error('backup failed');return '/private/backup.json';
        },context.sizeFingerprint,inspect,script);},
        setSpacing(value){current.BTTMenuConfig.BTTMenuVerticalSpacing=value;},
        setScript(text){current.BTTMenuItems[0].BTTMenuConfig.BTTMenuScriptSettings.BTTAppleScriptString=text;}};
}
test('backup before one spacing write; PPause is left alone; rerun does not halve again',()=>{
    const f=fixture();f.run();
    assert.deepEqual(f.events,['backup','write']);
    const expected=structuredClone(f.original);expected.BTTMenuConfig.BTTMenuVerticalSpacing=2.5;
    assert.deepEqual(f.current(),expected,'the old ssh script is neither replaced nor rewritten');f.run();
    assert.deepEqual(f.events,['backup','write']);
});
for (const [name, source] of [['local CLI', previous], ['icon only', script]]) {
    test('spacing preserves the ' + name + ' PPause script and its action on both runs', () => {
        const f = fixture();
        f.setScript(source);
        const expected = f.current();
        expected.BTTMenuConfig.BTTMenuVerticalSpacing = 2.5;
        f.run();
        f.run();
        assert.deepEqual(f.current(), expected);
        assert.deepEqual(f.events, ['backup', 'write']);
    });
}
test('an unrelated PPause script is refused even if it mentions one of the old filenames', () => {
    for (const source of ['return "hello"', 'return "play_status"', '// media_scrub.py', script + 'other();',
        '// was ssh pi@vanpi play_status\nreturn 1;', '/* media_scrub.py status --text */ return 2;']) {
        const f = fixture();
        f.setScript(source);
        assert.throws(() => f.run(), /Unexpected playback-status script/);
        assert.deepEqual(f.events, []);
    }
});
test('inspect is read-only',()=>{const f=fixture();assert.equal(JSON.parse(f.run(true)).changes,1);assert.deepEqual(f.events,[]);});
for(const failure of ['race','backup'])test(failure+' prevents mutations',()=>{
    const f=fixture(failure);assert.throws(()=>f.run());assert.deepEqual(f.events,['backup']);
});
test('unexpected manual spacing is not overwritten',()=>{
    const f=fixture();f.setSpacing(7);assert.throws(()=>f.run());assert.deepEqual(f.events,[]);
});
test('lost action fails readback',()=>{const f=fixture('readback');assert.throws(()=>f.run());});
