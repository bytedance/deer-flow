/**
 * Human time formatting for scheduled tasks: "Tomorrow 09:00", "Fri 09:00",
 * "Oct 9 09:00". Pure functions; the relative-day words come from
 * `t.scheduledTasks.time` so this module never bundles a locale itself.
 */

import { instantMs, timeZoneFormatter } from "./timezones";
import type { ScheduledTask } from "./types";

/** `t.scheduledTasks.time`: "{time}" templates for relative days and the viewer's own time. */
export type TaskTimeLabels = {
  today: string;
  tomorrow: string;
  yesterday: string;
  yourTime: string;
};

export type FormatTaskTimeOptions = {
  /** IANA zone the time is shown in. */
  timeZone: string;
  /** The Gateway's projection of this same instant into the task zone. */
  serverLocal?: string;
  /** App locale ("en-US", "zh-CN"); anything starting with "zh" formats as Chinese. */
  locale: string;
  labels: TaskTimeLabels;
  now?: Date;
};

const DAY_MS = 24 * 60 * 60 * 1000;

type ZonedParts = {
  year: number;
  month: number;
  day: number;
  hour: number;
  minute: number;
  weekday: number;
};

const WEEKDAY_INDEX: Record<string, number> = {
  Sun: 0,
  Mon: 1,
  Tue: 2,
  Wed: 3,
  Thu: 4,
  Fri: 5,
  Sat: 6,
};

// A history page shares one zone. Reuse the formatter, never its date parts.
let lastZoneFormat:
  | { zone: string; formatter: Intl.DateTimeFormat }
  | undefined;

function zonedParts(date: Date, timeZone: string): ZonedParts {
  if (lastZoneFormat?.zone !== timeZone) {
    lastZoneFormat = {
      zone: timeZone,
      formatter: new Intl.DateTimeFormat("en-US", {
        timeZone,
        hourCycle: "h23",
        year: "numeric",
        month: "numeric",
        day: "numeric",
        hour: "numeric",
        minute: "numeric",
        weekday: "short",
      }),
    };
  }
  const parts = lastZoneFormat.formatter.formatToParts(date);
  const get = (type: Intl.DateTimeFormatPartTypes) =>
    parts.find((part) => part.type === type)?.value ?? "";
  return {
    year: Number(get("year")),
    month: Number(get("month")),
    day: Number(get("day")),
    hour: Number(get("hour")) % 24,
    minute: Number(get("minute")),
    weekday: WEEKDAY_INDEX[get("weekday")] ?? 0,
  };
}

function pad2(value: number): string {
  return String(value).padStart(2, "0");
}

function wallMinute(p: ZonedParts): string {
  return `${p.year}-${pad2(p.month)}-${pad2(p.day)}T${pad2(p.hour)}:${pad2(p.minute)}`;
}

/** Compare wall readings of one instant, including the date across midnight. */
export function browserTimeDifference(
  iso: string,
  local: string,
  timeZone: string,
): string | null {
  try {
    const wall = wallMinute(zonedParts(new Date(instantMs(iso)), timeZone));
    return wall === local.slice(0, 16) ? null : wall.replace("T", " ");
  } catch (error) {
    if (!(error instanceof RangeError)) throw error;
    return null;
  }
}

/** Keep the server's wall clock and fractional seconds even when Intl disagrees. */
export function scheduleTimeText(
  iso: string,
  local: string,
  compact = false,
): string {
  const clock = (value: string) =>
    (compact
      ? value.slice(0, 16)
      : value.replace(/(T\d\d:\d\d):00$/, "$1")
    ).replace("T", " ");
  const offset = /(?:Z|[+-]\d\d:\d\d)$/.exec(local)?.[0] ?? "";
  const wall = clock(local.slice(0, local.length - offset.length));
  const utc = clock(iso.replace(/(?:Z|\+00:00)$/, ""));
  if (offset === "Z" || offset === "+00:00") return `${wall} UTC`;
  const shortUtc = wall.slice(0, 10) === utc.slice(0, 10) ? utc.slice(11) : utc;
  return `${wall}${compact ? "" : ` (UTC${offset})`} · ${shortUtc} UTC`;
}

const EN_WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const ZH_WEEKDAYS = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];
const EN_MONTHS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];

function isZh(locale: string): boolean {
  return locale.toLowerCase().startsWith("zh");
}

/** Read-only text when the browser cannot calculate the task's local time. */
export function storedTimeText(value: string): string {
  return value.replace(/T/i, " ").replace(/(?:Z|\+00:00)$/i, " UTC");
}

/**
 * Calendar-day label of `date` relative to `now`, both read in `timeZone`;
 * null for a plain date. Without `labels` there are no relative words, so
 * today/tomorrow/yesterday read as a plain date.
 */
function dayPart(
  date: ZonedParts,
  now: ZonedParts,
  {
    locale,
    labels,
  }: { locale: string; labels?: FormatTaskTimeOptions["labels"] },
): { relative: string | null; absolute: string } {
  const diff = Math.round(
    (Date.UTC(date.year, date.month - 1, date.day) -
      Date.UTC(now.year, now.month - 1, now.day)) /
      DAY_MS,
  );
  const zh = isZh(locale);
  if (labels) {
    if (diff === 0) return { relative: labels.today, absolute: "" };
    if (diff === 1) return { relative: labels.tomorrow, absolute: "" };
    if (diff === -1) return { relative: labels.yesterday, absolute: "" };
  }
  if (labels && diff > 1 && diff < 7) {
    const weekday = (zh ? ZH_WEEKDAYS : EN_WEEKDAYS)[date.weekday] ?? "";
    return { relative: null, absolute: weekday };
  }
  const sameYear = date.year === now.year;
  if (zh) {
    return {
      relative: null,
      absolute: `${sameYear ? "" : `${date.year}年`}${date.month}月${date.day}日`,
    };
  }
  const month = EN_MONTHS[date.month - 1] ?? "";
  return {
    relative: null,
    absolute: sameYear
      ? `${month} ${date.day}`
      : `${month} ${date.day}, ${date.year}`,
  };
}

function render(
  iso: string,
  options: Omit<FormatTaskTimeOptions, "labels"> & {
    labels?: FormatTaskTimeOptions["labels"];
  },
): {
  day: string;
  time: string;
  text: string;
  wall?: string;
  fallback?: boolean;
  serverLocal?: string;
} | null {
  const date = new Date(instantMs(iso));
  if (Number.isNaN(date.getTime())) {
    return null;
  }
  let parts: ZonedParts;
  let nowParts: ZonedParts;
  try {
    parts = zonedParts(date, options.timeZone);
    const local = options.serverLocal;
    if (local && wallMinute(parts) !== local.slice(0, 16)) {
      // Even the day can differ. Relative dates based on Intl would mislead.
      const day = local.slice(0, 10);
      const time = local.slice(11, 16);
      return {
        day,
        time,
        text: `${day} ${time}`,
        wall: local.slice(0, 16),
        serverLocal: local,
      };
    }
    nowParts = zonedParts(options.now ?? new Date(), options.timeZone);
  } catch (error) {
    if (!(error instanceof RangeError)) throw error;
    // An explicit instant is still known. Label it instead of guessing a zone.
    const utc = date.toISOString();
    const day = utc.slice(0, 10);
    const time = `${utc.slice(11, 16)} UTC`;
    return { day, time, text: `${day} ${time}`, fallback: true };
  }
  const time = `${pad2(parts.hour)}:${pad2(parts.minute)}`;
  const wall = wallMinute(parts);
  const { relative, absolute } = dayPart(parts, nowParts, options);
  if (relative !== null) {
    return {
      day: relative,
      time,
      wall,
      text: relative.replace("{time}", time),
    };
  }
  return { day: absolute, time, wall, text: `${absolute} ${time}` };
}

/**
 * "Today 09:00", "Tomorrow 09:00", "Yesterday 09:00", "Fri 09:00" (within the
 * week ahead), else "Oct 9 09:00" / "10月9日 09:00" (the year only when it
 * differs). 24-hour time, read in `timeZone`. Returns "" for an invalid value.
 */
export function formatTaskTime(
  iso: string,
  options: FormatTaskTimeOptions,
): string {
  const result = render(iso, options);
  return result?.serverLocal
    ? scheduleTimeText(iso, result.serverLocal, true)
    : (result?.text ?? "");
}

/** Interval schedules are displayed in the viewer's zone, independent of the task zone. */
export function formatStoredTime(
  task: ScheduledTask,
  field: "next_run_at" | "end_at",
  locale: string,
  labels: TaskTimeLabels,
  now?: Date,
): string {
  const iso = task[field];
  if (!iso) return "";
  return formatTaskTime(iso, {
    timeZone: displayTimeZone(task),
    serverLocal:
      task.schedule_type === "interval" ? undefined : task.local_times?.[field],
    locale,
    labels,
    now,
  });
}

/**
 * The schedule's own wall clock. Without relative-day labels, use an
 * absolute "Oct 7 09:00" / "10月7日 09:00". Returns "" for an invalid value.
 */
export function formatTaskDateTime(
  iso: string,
  options: Omit<FormatTaskTimeOptions, "labels"> & { labels?: TaskTimeLabels },
): string {
  return render(iso, options)?.text ?? "";
}

/**
 * The time in the task's zone, plus "· {time} your time" when the viewer's
 * browser zone differs (the day is repeated only when it differs too).
 */
export function formatWithViewerTime(
  iso: string,
  taskTimeZone: string,
  options: Omit<FormatTaskTimeOptions, "timeZone"> & {
    viewerTimeZone?: string;
  },
): string {
  const task = render(iso, { ...options, timeZone: taskTimeZone });
  if (!task) {
    return "";
  }
  if (task.fallback) return task.text;
  const viewerTimeZone = options.viewerTimeZone ?? browserTimeZone();
  if (!task.serverLocal && viewerTimeZone === taskTimeZone) {
    return task.text;
  }
  const at = task.serverLocal
    ? scheduleTimeText(iso, task.serverLocal)
    : task.text;
  const viewer = render(iso, {
    ...options,
    serverLocal: undefined,
    timeZone: viewerTimeZone,
  });
  if (!viewer || viewer.fallback || viewer.wall === task.wall) {
    return at;
  }
  const viewerText = viewer.day === task.day ? viewer.time : viewer.text;
  return `${at} · ${options.labels.yourTime.replace("{time}", viewerText)}`;
}

/** The viewer's IANA zone, or "UTC" when the browser cannot tell. */
export function browserTimeZone(): string {
  try {
    const timeZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    return timeZoneFormatter(timeZone) ? timeZone : "UTC";
  } catch (error) {
    if (!(error instanceof RangeError)) throw error;
    return "UTC";
  }
}

/**
 * The zone a task's times are shown in. Interval tasks run on elapsed time,
 * so they use the viewer's zone and never the stored placeholder `UTC` of a
 * task created without a zone; every other task uses its own zone.
 */
export function displayTimeZone(
  task: Pick<ScheduledTask, "schedule_type" | "timezone">,
): string {
  if (task.schedule_type === "interval") {
    return browserTimeZone();
  }
  return task.timezone || browserTimeZone();
}

/**
 * A run summary short enough to quote mid-sentence: its first sentence, no
 * trailing sentence punctuation (the template adds its own), at most `max`
 * characters with an ellipsis. The full text stays in the linked run.
 *
 * The budget counts code points, so an emoji at the cut is never split into a
 * lone surrogate (`conversation-outline.ts` and `tool-detail-preview.ts`
 * follow the same rule for their own limits).
 */
export function briefReason(summary: string, max = 120): string {
  const text = summary.replace(/\s+/g, " ").trim();
  const sentenceEnd = /[。！？]|[.!?](?=\s|$)/.exec(text);
  const first = sentenceEnd ? text.slice(0, sentenceEnd.index + 1) : text;
  const bare = first.replace(/[\s。．.！!？?；;，,、:：]+$/u, "");
  const characters = Array.from(bare);
  if (characters.length <= max) {
    return bare;
  }
  return `${characters
    .slice(0, Math.max(0, max - 1))
    .join("")
    .trimEnd()}…`;
}
