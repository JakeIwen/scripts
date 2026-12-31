// The page's timers. Nothing is polled or re-stamped while the tab is hidden; returning to it runs one
// catch-up in place of every tick that was skipped.
export const POLL_MS = 15000;
const TIME_TICK_MS = 5000;

export function startPolling({poll, stamp}) {
  const whenVisible = work => () => { if (!document.hidden) work(); };
  setInterval(whenVisible(poll), POLL_MS);
  setInterval(whenVisible(stamp), TIME_TICK_MS);
  document.addEventListener('visibilitychange', whenVisible(() => { poll(); stamp(); }));
}
