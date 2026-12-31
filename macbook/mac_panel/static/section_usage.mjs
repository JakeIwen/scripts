// Usage: allowance left in each window as gauges against the even-spend line, the routing the usage-budget
// script chose, and the sampled history. Shows only what the sanitized facts carry; no account identity.
import {gauge} from './charts.mjs';
import {lineChart} from './line_chart.mjs';
import {api} from './panel_api.mjs';
import {historyPanel} from './history_panel.mjs';
import {card, emptyState, fieldError, info, kv, loadError, node, tag, timeNode} from './panel_dom.mjs';
import {refresh} from './panel_sections.mjs';
import {MODE_COPY, USAGE_COPY as COPY, USAGE_SETTINGS_TOOL} from './section_copy.mjs';
import {toolCard} from './settings_card.mjs';
import {stageAction} from './search_actions.mjs';
import {goTo} from './shell.mjs';
import {Level, status, worst} from './status_cell.mjs';
import {APPLY_KEY, MODE_ANCHOR, modeBlock} from './usage_mode.mjs';

const SECTION = 'usage';
const PERCENT = 100;
const LOW_PERCENT = 10;
const MINUTES_PER_HOUR = 60;
const HISTORY_MAX_GAP = 3600;
const percent = value => `${Math.round(value)}%`;
const AVAILABILITY_LEVEL = {ok: Level.OK, constrained: Level.WARN, out: Level.ERROR, unknown: Level.UNKNOWN};
const FAMILY = {claude: 'Claude', gpt: 'Codex'};
// Routing text keys the usage tool has sent; any other string key still shows under its own name.
const ROUTE_LABELS = {workers: 'Workers', builders: 'Builders', review: 'Review', parents: 'Parents'};
// A window with no percentage is one the adapter knows only as used up or nearly so.
const usedUp = window => window.left === null;
const isLow = window => usedUp(window) || window.left < LOW_PERCENT;
const MODELS_NOTE = 'models: ';
const lineLeft = (data, spec) => (spec.position ? data[spec.position]?.line_left : undefined);

// One entry per allowance window; `key` is the facts field and, with `_left`, the history series.
const WINDOWS = [
  {key: 'claude_weekly', label: 'Claude, this week', position: 'claude_position'},
  {key: 'claude_session', label: 'Claude, five-hour window'},
  {key: 'fable_weekly', label: 'Fable, this week'},
  {key: 'codex_weekly', label: 'Codex, this week', position: 'gpt_position'},
  {key: 'codex_session', label: 'Codex, session window'},
];

function windowMeter(spec, data) {
  const window = data[spec.key];
  if (usedUp(window)) return node('p', `${spec.label}: ${COPY.usedUp}`, 'warning');
  return gauge({value: window.left, max: PERCENT, marker: lineLeft(data, spec), label: spec.label, format: percent});
}

function windowGauge(spec, data) {
  const window = data[spec.key];
  if (!window) return null;
  const result = node('div');
  result.append(windowMeter(spec, data));
  if (window.resets_at) {
    const caption = node('p', 'Resets ', 'muted small');
    caption.append(timeNode(window.resets_at));
    result.append(caption);
  }
  return result;
}

// Credits have no fixed size, so the gauge compares them with what the daily allowance would use to expiry.
function creditsGauge(credits) {
  const wanted = (credits?.allowance_per_day ?? 0) * (credits?.days_left ?? 0);
  if (credits?.left === undefined || !(wanted > 0)) return null;
  return gauge({value: Math.min(credits.left, wanted), max: wanted, label: 'Credits to expiry',
    format: value => String(Math.round(value))});
}

function creditsRows(credits) {
  const number = value => (value == null ? undefined : String(Math.round(value * 10) / 10));
  const days = credits.days_left == null ? '' : ` (${Math.round(credits.days_left)} days)`;
  return kv([
    ['Credits left', number(credits.left)],
    ['Allowance per day', number(credits.allowance_per_day)],
    ['Burn per day', number(credits.burn_per_day)],
    ['Expires', credits.expires ? `${credits.expires}${days}` : undefined],
  ]);
}

function titled(text, help) {
  const title = node('span', text);
  title.append(info(help));
  return title;
}

function budgetsCard(data) {
  const body = node('div');
  WINDOWS.forEach(spec => {
    const drawn = windowGauge(spec, data);
    if (drawn) body.append(drawn);
  });
  if (!body.childElementCount) body.append(emptyState(COPY.noData));
  if (data.credits) {
    const credits = creditsGauge(data.credits);
    if (credits) body.append(credits);
    body.append(creditsRows(data.credits), node('p', COPY.creditsInfo, 'muted small'));
  }
  return card({title: titled(COPY.budgetsTitle, COPY.budgetsInfo), body, anchor: 'budgets'});
}

function withInfo(content, help) {
  const result = node('span');
  result.append(content, info(help));
  return result;
}

function modelsRow(models) {
  if (!models) return undefined;
  const noticed = models.candidates.length || models.mismatched.length;
  return node('span', models.line, noticed ? 'warning' : null);
}

function routingCard(data) {
  const body = node('div');
  const availability = node('span', null, 'actions');
  Object.entries(data.availability).forEach(([family, state]) => {
    availability.append(tag(`${FAMILY[family] ?? family}: ${state}`, AVAILABILITY_LEVEL[state]));
  });
  const route = Object.entries(data.route ?? {}).map(([key, text]) => [ROUTE_LABELS[key] ?? key, text]);
  body.append(kv([
    ['Lean', data.lean ? tag(data.lean) : undefined],
    ...route,
    [COPY.modelsLabel, modelsRow(data.models)],
    ['Availability', withInfo(availability, 'out or constrained means that provider gets no new workers until its window resets.')],
    ['Mode source', data.mode_source],
    ['Expires', data.expires_at],
    ['Snapshot', snapshotAge(data)],
  ]));
  const mode = node('div');
  mode.dataset.anchor = MODE_ANCHOR;
  mode.append(titled(MODE_COPY.title, MODE_COPY.info), modeBlock(data, SECTION));
  body.append(mode);
  // The Models row carries that note's whole text; without the row the note stays.
  const lines = (data.lines ?? []).filter(line => !(data.models && line.startsWith(MODELS_NOTE)));
  const notes = [...lines, ...(data.reasons ?? [])];
  if (notes.length) {
    const list = node('ul', null, 'findings');
    notes.forEach(text => list.append(node('li', text)));
    body.append(list);
  }
  return card({title: titled(COPY.routingTitle, COPY.routingInfo), body, anchor: 'routing'});
}

function snapshotAge(data) {
  const result = node('span');
  result.append(timeNode(data.fetched_at), ` (${Math.round(data.age_minutes)} min old)`);
  return result;
}

// ---- usage-budget settings (the form moved here from Settings) ----

// Not reused from the Settings payload: a save there or here changes the revision, and a stale one would only conflict.
export async function load() {
  const [usage, settings] = await Promise.all([
    // A usage failure renders in the allowance blocks only: the settings card and the hosted llm-restore
    // section (its own load) stay usable.
    api('/api/usage').catch(error => ({error: error.message})),
    api('/api/settings').catch(() => null),
  ]);
  const tool = settings?.tools.find(entry => entry.tool === USAGE_SETTINGS_TOOL);
  return {...usage, budget_settings: tool ? {tools: [tool]} : null};
}

// Settings cards that are real forms, as opposed to the "settings unavailable" placeholder.
const editableSettings = new WeakSet();

function settingsCard(data) {
  const tool = data.budget_settings?.tools[0];
  if (!tool || tool.error) {
    return card({title: COPY.settingsTitle, body: fieldError(tool?.error ?? COPY.settingsUnavailable), anchor: COPY.settingsAnchor});
  }
  const result = toolCard(tool, SECTION);
  result.dataset.anchor = COPY.settingsAnchor;
  editableSettings.add(result);
  return result;
}

// ---- history ----

// Two charts: the percentage windows share one 0-100 axis, credits get a count axis of their own.
const ALLOWANCE_SERIES = [
  {key: 'claude_weekly_left', color: 'accent'},
  {key: 'claude_session_left', color: 'series-2'},
  {key: 'codex_weekly_left', color: 'text'},
  {key: 'claude_line_left', color: 'muted', dashed: true},
];
const CREDITS_HEADROOM = 1.1;
const count = value => Math.round(value).toLocaleString();

function historyLines(series, keys) {
  return keys.map(spec => ({...spec, label: COPY.historySeries[spec.key],
    // Older samples hold credit-adjusted positions below zero; no allowance is negative.
    points: (series[spec.key] ?? []).filter(point => point.value !== null && point.value >= 0)})).filter(entry => entry.points.length);
}

function drawHistory(series, window) {
  const charts = [];
  const allowance = historyLines(series, ALLOWANCE_SERIES);
  if (allowance.length) {
    charts.push(node('h4', COPY.historyAllowanceTitle), lineChart({series: allowance, ...window, yMin: 0, yMax: PERCENT,
      yFormat: percent, yLabel: COPY.historyAllowanceUnit, maxGap: HISTORY_MAX_GAP}));
  }
  const credits = historyLines(series, [{key: 'credits', color: 'accent'}]);
  if (credits.length) {
    const peak = Math.max(...credits[0].points.map(point => point.value));
    charts.push(node('h4', COPY.historyCreditsTitle), lineChart({series: credits, ...window, yMin: 0, yMax: peak * CREDITS_HEADROOM,
      yFormat: count, yLabel: COPY.historyCreditsUnit, maxGap: HISTORY_MAX_GAP}));
  }
  return charts;
}

function historyCard() {
  const body = historyPanel({id: SECTION, section: 'usage', draw: drawHistory, emptyText: COPY.noHistory});
  return card({title: titled(COPY.historyTitle, COPY.historyInfo), body, anchor: 'history'});
}

// ---- section contract ----

function assess(data) {
  const levels = Object.values(data.availability).map(state => AVAILABILITY_LEVEL[state]);
  if (data.age_minutes > COPY.staleMinutes) levels.push(Level.WARN);
  const low = WINDOWS.some(spec => data[spec.key] && isLow(data[spec.key]));
  if (low) levels.push(Level.WARN);
  return worst(levels);
}

const RESTORE_ID = 'llm-restore';

// The llm-restore section keeps its own frame (load, notices, refresh) and is mounted here, so a restore
// action never re-renders this section and a usage reload never touches the restore cards.
function restoreSlot() {
  const slot = node('div', null, 'usage-restore');
  const frame = document.getElementById(RESTORE_ID);
  if (frame) {
    frame.hidden = false;
    slot.append(frame);
  }
  return slot;
}

// The settings form can hold unsaved edits, so retrying the failed allowance read hands the same form back to the next
// render instead of building a fresh one from the saved values. An error placeholder holds nothing worth keeping, so a
// recovered form replaces it.
let errorSettings = null;
let keptSettings = null;

async function retryAllowance() {
  keptSettings = editableSettings.has(errorSettings) ? errorSettings : null;
  try { await refresh(SECTION); } finally { keptSettings = null; }
}

const settingsFor = data => keptSettings ?? settingsCard(data);

function renderUnavailable(data) {
  const left = node('div', null, 'usage-main');
  left.append(card({title: COPY.budgetsTitle, body: loadError(`Could not load usage: ${data.error}`, retryAllowance), anchor: 'budgets'}), restoreSlot());
  const top = node('div', null, 'usage-top');
  errorSettings = settingsFor(data);
  top.append(left, errorSettings);
  const root = node('div');
  root.append(top);
  return {node: root, summary: 'unavailable', level: Level.ERROR};
}

export function render(data) {
  if (data.error) return renderUnavailable(data);
  const root = node('div');
  const level = assess(data);
  const headline = (name, window) => {
    if (!window) return `${name} n/a`;
    return `${name} ${usedUp(window) ? COPY.usedUpShort : percent(window.left)}`;
  };
  const summary = [headline('Claude', data.claude_weekly), headline('Codex', data.codex_weekly), data.lean].filter(Boolean).join(' · ');
  const line = node('p', null, 'summary-line');
  line.append(status(level, summary));
  root.append(line);
  const left = node('div', null, 'usage-main');
  left.append(budgetsCard(data), restoreSlot());
  const top = node('div', null, 'usage-top');
  top.append(left, settingsFor(data));
  root.append(top, routingCard(data), historyCard());
  return {node: root, summary, level};
}

export function attentionItems(data) {
  const items = [];
  if (data.error) return items;
  Object.entries(data.availability).forEach(([family, state]) => {
    if (state === 'out') items.push({level: Level.ERROR, text: `${FAMILY[family] ?? family} gets no new workers until its window resets`, anchor: 'routing'});
    else if (state === 'constrained') items.push({level: Level.WARN, text: `${FAMILY[family] ?? family} allowance is constrained`, anchor: 'routing'});
  });
  WINDOWS.forEach(spec => {
    const window = data[spec.key];
    if (window && isLow(window)) {
      const amount = usedUp(window) ? COPY.usedUp : `${percent(window.left)} left`;
      items.push({level: Level.WARN, text: `${spec.label}: ${amount}`, anchor: 'budgets'});
    }
  });
  if (data.models?.candidates.length) {
    items.push({level: Level.WARN, text: COPY.newModel(data.models.candidates), anchor: 'routing'});
  }
  if (data.age_minutes > COPY.staleMinutes) {
    items.push({level: Level.WARN, text: `Usage snapshot is ${Math.round(data.age_minutes / MINUTES_PER_HOUR)} h old`, anchor: 'routing'});
  }
  return items;
}

// Overview's card shows the two headline windows small.
export function cardExtra(data) {
  if (data.error) return null;
  const result = node('div');
  WINDOWS.filter(spec => ['claude_weekly', 'codex_weekly'].includes(spec.key) && data[spec.key]).forEach(spec => {
    result.append(windowMeter(spec, data));
  });
  return result.childElementCount ? result : null;
}

export function searchItems() {
  const open = (anchorId, label) => ({label, run: () => goTo(SECTION, anchorId)});
  return [
    {title: MODE_COPY.searchTitle, subtitle: MODE_COPY.searchInfo, keywords: ['mode', 'burn', 'conserve', 'automatic', 'claude-burn', 'gpt-burn'],
      anchor: MODE_ANCHOR, actions: [{label: 'Set mode', run: () => stageAction(SECTION, MODE_ANCHOR, APPLY_KEY, {arm: true})}]},
    {title: 'Usage budgets', subtitle: 'Allowance left in each window', keywords: ['claude', 'codex', 'fable', 'credits', 'gauge'],
      anchor: 'budgets', actions: [open('budgets', 'Open')]},
    {title: 'Usage routing', subtitle: 'Lean, workers and review', keywords: ['lean', 'availability', 'workers'],
      anchor: 'routing', actions: [open('routing', 'Open')]},
  ];
}
