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

/** Enumerate once per editor. Keep the original spelling even if Intl resolves an alias. */
export function timezoneOptions(initial: string): string[] {
  let zones: string[] = [];
  try {
    if (typeof Intl.supportedValuesOf === "function") {
      zones = Intl.supportedValuesOf("timeZone");
    }
  } catch (error) {
    // Some runtimes expose the method but don't support the timeZone key.
    if (!(error instanceof RangeError)) throw error;
  }
  const options = new Set(["UTC"]);
  function add(zone: string) {
    if (!options.has(zone) && timeZoneFormatter(zone)) options.add(zone);
  }
  if (Array.isArray(zones)) zones.forEach(add);
  if (options.size === 1) FALLBACK_TIMEZONES.forEach(add);
  add(initial);
  return [...options];
}
