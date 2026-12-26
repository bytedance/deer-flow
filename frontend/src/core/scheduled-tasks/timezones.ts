const FALLBACK_TIMEZONES = [
  "Asia/Shanghai",
  "Asia/Tokyo",
  "Asia/Singapore",
  "Europe/London",
  "Europe/Berlin",
  "America/New_York",
  "America/Chicago",
  "America/Los_Angeles",
];

/** Like Date.parse, but a wall time must never inherit the viewer's timezone. */
export function instantMs(value: string | null | undefined): number {
  return value && /(?:Z|[+-]\d{2}:?\d{2})$/i.test(value)
    ? Date.parse(value)
    : NaN;
}

/** Intl also accepts numeric offsets, which are not ZoneInfo keys. */
export function timeZoneFormatter(
  timeZone: string,
  options: Intl.DateTimeFormatOptions = {},
): Intl.DateTimeFormat | null {
  if (typeof timeZone !== "string" || !timeZone || /^[+-]/.test(timeZone)) {
    return null;
  }
  try {
    return new Intl.DateTimeFormat("en-US", { ...options, timeZone });
  } catch (error) {
    if (error instanceof RangeError) return null;
    throw error;
  }
}

/** Trust Intl's own list. Only probe an extra saved or detected name. */
export function timezoneOptions(initial: string): string[] {
  let zones: string[] | undefined;
  try {
    if (typeof Intl.supportedValuesOf === "function") {
      zones = Intl.supportedValuesOf("timeZone");
    }
  } catch (error) {
    if (!(error instanceof RangeError)) throw error;
  }
  const names =
    Array.isArray(zones) && zones.length ? zones : FALLBACK_TIMEZONES;
  const options = new Set(["UTC", ...names]);
  if (!options.has(initial) && timeZoneFormatter(initial)) options.add(initial);
  return [...options];
}
