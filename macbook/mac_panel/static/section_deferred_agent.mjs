// The "Add agent job" form for Deferred jobs: queues `deferred.zsh add-agent` on this Mac or on vanpi.
// The model control and the vanpi-only rows follow the Runs on choice. The model and effort choices come
// from the payload (deferred.zsh owns them).
import {anchor, button, confirmText, details, fieldError, node, settingRow} from './panel_dom.mjs';
import {action} from './panel_sections.mjs';
import {JOBS_COPY} from './section_copy.mjs';
import {AGENT_FIELDS, FULL_ID, Host, MAC_ONLY, VANPI_ONLY, agentBody, agentProblemsFromError, validateAgent}
  from './deferred_agent_form.mjs';
import {NAME_LIMIT} from './deferred_form.mjs';

const SECTION = 'deferred';
const COPY = JOBS_COPY.deferred.agent;
const UNITS = {timeout: 'seconds', run_timeout: 'minutes'};

function select(choices, value, labels = {}) {
  const result = node('select');
  choices.forEach(choice => {
    const option = node('option', labels[choice] ?? choice);
    option.value = choice;
    option.defaultSelected = choice === value;
    result.append(option);
  });
  result.value = value;
  return result;
}

function textInput(key) {
  const input = node(key === 'prompt' ? 'textarea' : 'input');
  if (key === 'due') input.type = 'datetime-local';
  else if (UNITS[key] || key === 'attempts') {
    input.type = 'number';
    input.min = '1';
  } else if (key === 'prompt') {
    input.rows = 6;
  } else {
    input.autocomplete = 'off';
    if (key === 'name') input.maxLength = NAME_LIMIT;
  }
  if (key !== 'due' && key !== 'name' && key !== 'description') input.spellcheck = false;
  return input;
}

/** The model pick list for a host: the pi-agent tiers on vanpi; on the Mac the aliases and "Full model ID…". */
export function modelControl(host, choices) {
  const models = choices.models[host];
  const listed = host === Host.VANPI ? models : [...models, FULL_ID];
  return select(listed, choices.default_model[host], {[FULL_ID]: COPY.fullModel});
}

/** The text field "Full model ID…" reveals; its `pick` keeps it hidden otherwise. */
function fullModelInput(pick) {
  const input = keyed(textInput('model'), 'model-id');
  input.placeholder = 'claude-…';
  input.setAttribute('aria-label', COPY.fullModelLabel);
  input.hidden = true;
  pick.addEventListener('change', () => { input.hidden = pick.value !== FULL_ID; });
  return input;
}

function control(key, choices) {
  if (key === 'host') return select(Object.values(Host), Host.MAC, COPY.hosts);
  if (key === 'effort') return select(choices.efforts, choices.default_effort);
  if (key === 'model') return modelControl(Host.MAC, choices);
  return textInput(key);
}

function keyed(input, key) {
  input.id = `deferred-agent-${key}`;
  input.dataset.key = `agent-${key}`;
  return input;
}

const disclosure = body => anchor(details(COPY.title, body, 'add-agent-form'), 'add-agent-job');

export function addAgentForm(choices) {
  if (!choices) return disclosure(node('p', COPY.noChoices, 'muted'));
  const form = node('form', null, 'add-job');
  const inputs = {};
  const rows = {};
  const slots = {};
  AGENT_FIELDS.forEach(key => {
    inputs[key] = keyed(control(key, choices), key);
    slots[key] = node('span', null, 'control-slot');
    slots[key].append(inputs[key]);
    const [label, help] = COPY.fields[key];
    rows[key] = settingRow({label, info: help, control: slots[key], unit: UNITS[key]});
    form.append(rows[key]);
  });
  let fullModel;
  const placeModel = (host, pick) => {
    inputs.model = keyed(pick, 'model');
    fullModel = host === Host.MAC ? fullModelInput(pick) : null;
    slots.model.replaceChildren(...[pick, fullModel].filter(Boolean));
  };
  const followHost = () => {
    const host = inputs.host.value;
    VANPI_ONLY.forEach(key => { rows[key].hidden = host !== Host.VANPI; });
    MAC_ONLY.forEach(key => { rows[key].hidden = host === Host.VANPI; });
    placeModel(host, modelControl(host, choices));
    inputs.cwd.placeholder = COPY.cwdPlaceholder[host];
  };
  inputs.host.addEventListener('change', followHost);
  followHost();
  const formError = node('div');
  const show = problems => {
    form.querySelectorAll('.field-error').forEach(element => element.remove());
    Object.entries(problems).forEach(([key, message]) => {
      if (rows[key]) rows[key].after(fieldError(message));
      else formError.append(fieldError(message));
    });
  };
  // Trimmed before the fallback: a blank ID must stay FULL_ID (refused), never drop out and take the default.
  const typed = key => (key === 'model' && inputs.model.value === FULL_ID ? fullModel.value.trim() || FULL_ID : inputs[key].value);
  const values = () => Object.fromEntries(AGENT_FIELDS.map(key => {
    const value = typed(key);
    return [key, key === 'prompt' || value.trim() !== '' ? (key === 'name' ? value.trim() : value) : ''];
  }));
  const submit = async () => {
    const current = values();
    const problems = validateAgent(current, choices);
    show(problems);
    if (Object.keys(problems).length) return;
    await action(SECTION, '/api/deferred', agentBody(current), {
      onError: error => show(agentProblemsFromError(error.message)), reloadOnError: false,
    });
  };
  form.addEventListener('submit', event => event.preventDefault());
  form.append(formError, button('Add agent job', submit, {confirm: confirmText('add this agent job'), key: 'add-agent-job'}));
  return disclosure(form);
}
