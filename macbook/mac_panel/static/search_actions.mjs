// What a search result's action button does: go to the row and get its button ready, never press it for you.
import {arm as armButton} from './dom_core.mjs';
import {goTo} from './shell.mjs';

const WAIT_MS = 3000;
const POLL_MS = 100;
const RETRY_MS = 400;

// Staging from the keyboard moves focus onto an armed button while Enter may still be down; its auto-repeat
// would click it, which is the confirmation this is meant to leave to the reader.
function ignoreRepeatedEnter(event) {
  if (event.key === 'Enter' && event.repeat) event.preventDefault();
}

/**
 * Opens `section` at `anchorId`, then focuses the control with data-key `key`. With `arm` (for a button that
 * asks for confirmation) it idempotently arms "Confirm: ..." without a click. Only the reader can act.
 * `onMissing` runs when no such control ever appeared (the row changed identity or left), so the reader is told nothing was armed.
 */
export function stageAction(section, anchorId, key, {arm = false, onMissing} = {}) {
  goTo(section, anchorId);
  const deadline = Date.now() + WAIT_MS;
  const attempt = () => {
    const target = document.querySelector(`#${CSS.escape(section)} [data-key="${CSS.escape(key)}"]`);
    if (target && !target.closest('[hidden]') && !target.disabled) {
      target.addEventListener('keydown', ignoreRepeatedEnter);
      target.focus({preventScroll: true});
      if (arm) armButton(target);
      // A refresh that began before navigation can replace the button; try once more if it vanished.
      if (arm) setTimeout(() => { if (!target.isConnected && target.classList.contains('armed') && Date.now() < deadline) attempt(); }, RETRY_MS);
    } else if (Date.now() < deadline) {
      setTimeout(attempt, POLL_MS);
    } else if (!target) {
      onMissing?.();
    }
  };
  setTimeout(attempt, POLL_MS);
}
