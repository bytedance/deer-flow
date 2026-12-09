/** Keeps the HTTP status so callers can show localized copy per failure class. */
export class CapabilityRequestError extends Error {
  constructor(
    readonly status: number,
    readonly detail: string | null,
  ) {
    super(detail ?? `Capability request failed (${status})`);
    this.name = "CapabilityRequestError";
  }
}
