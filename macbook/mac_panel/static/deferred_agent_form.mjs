// Validation and request shaping for the Add agent job form; pure, so Node can test it. Mirrors
// deferred_adapter.add_agent, which checks everything again before anything is staged.
import {NAME, NAME_PROBLEM} from './deferred_form.mjs';

export const Host = Object.freeze({MAC: 'mac', VANPI: 'vanpi'});
// The Mac pick list's "Full model ID…" entry; never a model, so it is refused until the text field replaces it.
export const FULL_ID = 'full-id';
export const AGENT_FIELDS = ['host', 'due', 'name', 'description', 'prompt', 'pi_prompt_path', 'model', 'effort',
  'cwd', 'ready', 'attempts', 'timeout', 'run_timeout'];
// Rows shown only for vanpi jobs, and only for Mac jobs: a vanpi job starts at most one Pi run by itself, so
// it has no attempts to set.
export const VANPI_ONLY = ['pi_prompt_path', 'run_timeout'];
export const MAC_ONLY = ['attempts'];
// deferred.zsh mac_model_ok: a Mac model is a listed alias or a full ID of this form, optionally [1m].
const MAC_FULL_MODEL = /^claude-[a-z0-9.-]+$/;
const MODEL_LIMIT = 64;
const PATH_LIMIT = 1024;
const READY_LIMIT = 500;
// deferred.zsh refuses a shorter vanpi --timeout: a pass must launch and read the run once (deferred_adapter.PI_MIN_TIMEOUT).
export const PI_MIN_TIMEOUT = 390;
// A vanpi job with a ready condition needs this much more, for the pass that first runs it (deferred_adapter.PI_READY_ALLOWANCE).
export const PI_READY_ALLOWANCE = 30;
const NUMBERS = ['attempts', 'timeout', 'run_timeout'];
// The server's wording per field, tried in order (run_timeout before timeout, the Pi path before prompt).
const SERVER_FIELD = [['due', /\bdue\b/i], ['name', /\bjob name\b|\bname must\b/i], ['run_timeout', /run_timeout|run-timeout/i],
  ['attempts', /\battempts\b/i], ['timeout', /\btimeout\b/i], ['pi_prompt_path', /Pi prompt path|vanpi: prompt/i],
  ['prompt', /\bprompt\b/i], ['model', /\bmodel\b/i], ['effort', /\beffort\b/i], ['cwd', /\bcwd\b|working directory/i],
  ['ready', /\bready\b/i], ['host', /\bhost\b/i], ['description', /\bdescription\b/i]];

const positive = text => /^\d+$/.test(text) && Number(text) > 0;
const oneLine = (text, limit) => !/[\0\r\n]/.test(text) && text.length <= limit;
const absolutePath = text => text.startsWith('/') && oneLine(text, PATH_LIMIT);
const isVanpi = values => values.host === Host.VANPI;
const piTimeoutFloor = values => PI_MIN_TIMEOUT + (values.ready ? PI_READY_ALLOWANCE : 0);

function promptProblems(values, problems) {
  const hasText = values.prompt.trim() !== '';
  const hasPath = isVanpi(values) && values.pi_prompt_path !== '';
  if (hasText && hasPath) problems.prompt = 'Paste the prompt or give a Pi prompt file, not both.';
  else if (!hasText && !hasPath) problems.prompt = isVanpi(values) ? 'Paste the prompt or give a Pi prompt file.' : 'Paste the prompt.';
  if (values.prompt.includes('\0')) problems.prompt = 'The prompt cannot contain NUL characters.';
  if (hasPath && !absolutePath(values.pi_prompt_path)) problems.pi_prompt_path = `An absolute path on vanpi, one line, at most ${PATH_LIMIT} characters.`;
}

/** The form of a Mac model name, never that the model exists. */
function macModelOk(model, aliases) {
  const base = model.replace(/\[1m\]$/, '');
  return model.length <= MODEL_LIMIT && (aliases.includes(base) || MAC_FULL_MODEL.test(base));
}

function modelProblem(values, choices) {
  if (!values.model) return undefined;
  const models = choices.models[values.host] ?? [];
  if (isVanpi(values)) return models.includes(values.model) ? undefined : `Choose ${models.join(', ')}.`;
  if (values.model === FULL_ID) return 'Enter the full model ID.';
  return macModelOk(values.model, models) ? undefined
    : `Use ${models.join(', ')}, or a full model ID starting claude- (lower-case letters, digits, dots, hyphens), optionally ending [1m].`;
}

/** values: the form's strings; choices: the payload's agent_choices. Returns {field: message} for what is wrong,
 * empty when the form can be sent. */
export function validateAgent(values, choices) {
  const problems = {};
  if (!Object.values(Host).includes(values.host)) problems.host = 'Choose where the prompt runs.';
  if (!values.due) problems.due = 'Choose when the job is due.';
  if (!NAME.test(values.name)) problems.name = NAME_PROBLEM;
  promptProblems(values, problems);
  const model = modelProblem(values, choices);
  if (model) problems.model = model;
  if (!choices.efforts.includes(values.effort)) problems.effort = 'Choose an effort.';
  if (values.cwd && !absolutePath(values.cwd)) problems.cwd = `An absolute path, one line, at most ${PATH_LIMIT} characters.`;
  if (values.ready && !oneLine(values.ready, READY_LIMIT)) problems.ready = `One line, at most ${READY_LIMIT} characters.`;
  NUMBERS.forEach(key => {
    if ((key === 'run_timeout' && !isVanpi(values)) || (key === 'attempts' && isVanpi(values))) return;
    if (values[key] && !positive(values[key])) problems[key] = 'Must be a positive whole number.';
  });
  const floor = piTimeoutFloor(values);
  if (isVanpi(values) && !problems.timeout && values.timeout && Number(values.timeout) < floor) {
    problems.timeout = values.ready
      ? `On vanpi with a ready condition, at least ${floor} seconds: a check must run it, launch the run and read it once.`
      : `On vanpi, at least ${floor} seconds: a check must launch the run and read it once.`;
  }
  return problems;
}

/** The request body for values that passed validateAgent; empty optional fields leave the CLI default. */
export function agentBody(values) {
  const body = {action: 'add-agent', host: values.host, name: values.name, due: values.due.replace('T', ' '),
    description: values.description, effort: values.effort, confirmed: true};
  if (isVanpi(values) && values.pi_prompt_path) body.pi_prompt_path = values.pi_prompt_path;
  else body.prompt = values.prompt;
  ['model', 'cwd', 'ready'].forEach(key => { if (values[key]) body[key] = values[key]; });
  NUMBERS.forEach(key => {
    const skipped = isVanpi(values) ? key === 'attempts' : key === 'run_timeout';
    if (values[key] && !skipped) body[key] = Number(values[key]);
  });
  return body;
}

/** Maps a server error message to {field: message}; a message that names no field comes back under `form`. */
export function agentProblemsFromError(message) {
  const match = SERVER_FIELD.find(([, pattern]) => pattern.test(message));
  return {[match ? match[0] : 'form']: message};
}
