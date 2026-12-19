/**
 * Errors already surfaced by the thread stream.
 *
 * `sendMessage` rejects a refused run so the composer can retain its draft,
 * while the stream's `onError` also shows the localized toast. Callers that
 * also toast on rejection would report the same failure twice and expose the
 * raw server detail; they check this marker instead.
 */
const shownErrors = new WeakSet<object>();

export function markStreamErrorShown(error: unknown): void {
  if (typeof error === "object" && error !== null) {
    shownErrors.add(error);
  }
}

export function isStreamErrorShown(error: unknown): boolean {
  return typeof error === "object" && error !== null && shownErrors.has(error);
}
