// Header search: results popover under the input, arrow/Enter/Escape, and Cmd-K / Ctrl-K from anywhere.
import {node} from './panel_dom.mjs';
import {sections, state} from './panel_sections.mjs';
import {buildIndex, search} from './search.mjs';
import {GROUPS, groupOf} from './section_copy.mjs';
import {closeDrawer, goTo} from './shell.mjs';

const KIND_LABEL = {section: 'Section', group: 'Group', action: 'Action', item: '', setting: 'Setting'};

function liveIndex() {
  const entries = sections().map(entry => ({
    id: entry.id, title: entry.title, group: groupOf(entry.id)?.title, searchItems: entry.searchItems,
  }));
  return buildIndex({sections: entries, groups: GROUPS, payloadOf: id => state[id]?.payload});
}

// Two results can share a title (log basenames, cron programs); their actions need the subtitle to tell them apart.
const repeatedTitles = items => new Set(items.map(item => item.title).filter((title, at, all) => all.indexOf(title) !== at));

// One listbox entry per thing Enter or a click can do. An action is its own option, never a button nested in its
// result's option: the input keeps focus, so only options are reachable with Up and Down.
const choicesOf = items => {
  const repeated = repeatedTitles(items);
  return items.flatMap(item => [{item}, ...(item.actions ?? []).map(action => ({item, action, ambiguous: repeated.has(item.title)}))]);
};

// Running an option with Enter moves focus to a real control while the key is still down, and its auto-repeat would
// arm it, press it or submit its field. Controls are replaced by redraws, so the block sits on the window instead:
// no Enter gets past it until that key is released. Returns the call that starts a block.
function enterGuard() {
  let held = null;
  addEventListener('keydown', event => {
    if (held === null || event.key !== 'Enter') return;
    event.preventDefault();
    event.stopImmediatePropagation();
  }, true);
  addEventListener('keyup', event => { if (event.key === 'Enter' && event.code === held) held = null; }, true);
  addEventListener('blur', () => { held = null; }); // a key released in another window sends no keyup here
  return event => { held = event.code; };
}

function optionRow({item, action, ambiguous}, index) {
  const row = node('div', null, action ? 'search-result search-action' : 'search-result');
  row.id = `search-result-${index}`;
  row.setAttribute('role', 'option');
  row.setAttribute('aria-selected', 'false');
  row.dataset.index = index;
  const text = node('div', null, 'search-text');
  text.append(node('span', action ? `${action.label}: ${item.target ?? item.title}` : item.title, 'search-title'));
  if (item.subtitle && (!action || ambiguous)) text.append(node('span', item.subtitle, 'search-subtitle'));
  row.append(text);
  const kind = !action && KIND_LABEL[item.kind];
  if (kind) row.append(node('span', kind, 'tag'));
  return row;
}

export function setupSearch() {
  const input = document.getElementById('search');
  const list = document.getElementById('search-results');
  let shown = [];
  let active = -1;
  const holdEnter = enterGuard();

  const rows = () => [...list.querySelectorAll('.search-result')];
  function close() {
    list.hidden = true;
    input.setAttribute('aria-expanded', 'false');
    input.removeAttribute('aria-activedescendant');
    shown = []; // nothing left for Enter or a stray click to run
    active = -1;
  }
  function highlight(index) {
    active = index;
    rows().forEach((row, at) => {
      row.classList.toggle('active', at === index);
      row.setAttribute('aria-selected', String(at === index));
    });
    if (index >= 0) {
      input.setAttribute('aria-activedescendant', `search-result-${index}`);
      rows()[index].scrollIntoView({block: 'nearest'});
    } else {
      input.removeAttribute('aria-activedescendant');
    }
  }
  // An action only stages the real control (opens its section, arms it); the reader still presses it there.
  function choose({item, action}) {
    close();
    input.value = '';
    input.blur();
    if (action) action.run();
    else goTo(item.section, item.anchor);
  }
  function render() {
    shown = choicesOf(search(liveIndex(), input.value));
    list.replaceChildren(...shown.map(optionRow));
    if (!shown.length && input.value.trim()) list.append(node('div', 'No matches', 'search-empty'));
    list.hidden = !input.value.trim();
    input.setAttribute('aria-expanded', String(!list.hidden));
    highlight(shown.length ? 0 : -1);
  }

  input.addEventListener('input', render);
  input.addEventListener('focus', () => { if (input.value.trim()) render(); });
  input.addEventListener('keydown', event => {
    if (list.hidden && event.key !== 'Escape') return;
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      if (shown.length) highlight((active + (event.key === 'ArrowDown' ? 1 : -1) + shown.length) % shown.length);
    } else if (event.key === 'Enter' && shown[active]) {
      event.preventDefault();
      holdEnter(event);
      choose(shown[active]);
    } else if (event.key === 'Escape') {
      if (input.value) input.value = '';
      close();
      input.blur();
    }
  });
  // mousedown (not click) so the input keeps focus long enough for the choice to register.
  list.addEventListener('mousedown', event => event.preventDefault());
  list.addEventListener('click', event => {
    const row = event.target.closest('.search-result');
    if (row) choose(shown[Number(row.dataset.index)]);
  });
  input.addEventListener('blur', close);
  document.addEventListener('keydown', event => {
    if (event.key.toLowerCase() !== 'k' || !(event.metaKey || event.ctrlKey)) return;
    event.preventDefault();
    closeDrawer(); // the search box is inert behind an open drawer
    input.focus();
    input.select();
  });
}
