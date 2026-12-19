// Chat streams and usage reads also run in browsers without AbortSignal.any.
export function combineAbortSignals(
  ...signals: Array<AbortSignal | undefined>
): AbortSignal | undefined {
  const active = signals.filter(
    (signal): signal is AbortSignal => signal != null,
  );
  if (active.length === 0) return undefined;
  if (active.length === 1) return active[0];
  if (typeof AbortSignal.any === "function") {
    return AbortSignal.any(active);
  }
  const controller = new AbortController();
  function onAbort(this: AbortSignal) {
    for (const signal of active) signal.removeEventListener("abort", onAbort);
    controller.abort(this.reason);
  }
  for (const signal of active) {
    if (signal.aborted) {
      onAbort.call(signal);
      return controller.signal;
    }
    signal.addEventListener("abort", onAbort, { once: true });
  }
  return controller.signal;
}
