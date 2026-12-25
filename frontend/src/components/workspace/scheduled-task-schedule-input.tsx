"use client";

import { useEffect, useId, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { useI18n } from "@/core/i18n/hooks";
import {
  describeSchedule,
  clampIntervalAmount,
  intervalToSeconds,
  maxIntervalAmount,
  minIntervalAmount,
  onceRunAtInstant,
  pad2,
  parseCron,
  secondsToInterval,
  serializeCron,
  storedWallMinute,
  utcToZonedLocalInput,
  WEEKDAYS,
  validZonedLocalToUtcIso,
  type CronParts,
  type CronPreset,
  type IntervalUnit,
  type ScheduleLocale,
  type ScheduleSpec,
  type ScheduleType,
  type Weekday,
} from "@/core/scheduled-tasks/cron";
import { browserTimeZone, storedTimeText } from "@/core/scheduled-tasks/format";
import { timezoneOptions } from "@/core/scheduled-tasks/timezones";

export type ScheduleValue = {
  schedule_type: ScheduleType;
  schedule_spec: ScheduleSpec;
  timezone: string;
};

function parseInitialInterval(initial: ScheduleValue): {
  amount: number | null;
  unit: IntervalUnit;
} {
  const raw = initial.schedule_spec.every_seconds;
  if (typeof raw === "number" && Number.isInteger(raw) && raw > 0) {
    return secondsToInterval(raw);
  }
  return {
    amount: initial.schedule_type === "interval" ? null : 60,
    unit: "minutes",
  };
}

const PRESETS: CronPreset[] = [
  "hourly",
  "daily",
  "weekly",
  "monthly",
  "custom",
];

export function ScheduledTaskScheduleInput({
  initial,
  onChange,
  scheduleTypeLocked = false,
  minIntervalSeconds,
}: {
  initial: ScheduleValue;
  onChange: (value: ScheduleValue) => void;
  scheduleTypeLocked?: boolean;
  /** Server floor for intervals (`/api/features`); the default when unknown. */
  minIntervalSeconds?: number;
}) {
  const { t, locale } = useI18n();
  const schedLocale: ScheduleLocale = locale.startsWith("zh") ? "zh" : "en";
  const labels = t.scheduledTasks;

  const [scheduleType, setScheduleType] = useState<ScheduleType>(
    initial.schedule_type,
  );
  const initialCron =
    initial.schedule_spec.cron ??
    (initial.schedule_type === "cron" ? "" : "0 9 * * *");
  const [preset, setPreset] = useState<CronPreset>(
    () => parseCron(initialCron).preset,
  );
  const [parts, setParts] = useState<CronParts>(
    () => parseCron(initialCron).parts,
  );
  const [timezone, setTimezone] = useState<string>(
    () => initial.timezone || browserTimeZone(),
  );
  const [timezones] = useState(() => timezoneOptions(timezone));
  const unavailable = !timezones.includes(timezone);
  const zoneHint = useId();

  // Minute-precision wall time cannot retain seconds or identify the later
  // occurrence of a repeated DST time. Keep the mounted task's original
  // instant while its schedule fields match, even if the parent echoes edits
  // back through initial. Task switches remount this component with a key.
  const [initialOnce, setInitialOnce] = useState(() => {
    const runAt = initial.schedule_spec.run_at;
    if (initial.schedule_type !== "once" || !runAt) return null;
    const local = utcToZonedLocalInput(
      onceRunAtInstant(runAt, timezone),
      timezone,
    );
    return { runAt, local, timezone };
  });
  const [runAtLocal, setRunAtLocal] = useState(initialOnce?.local ?? "");

  function changeTimezone(next: string) {
    if (initialOnce?.local === null) {
      // The first usable zone reveals an explicit instant. A stored wall time
      // keeps its clock reading and must pass gap validation in the new zone.
      const { runAt } = initialOnce;
      const local =
        storedWallMinute(runAt) ??
        utcToZonedLocalInput(onceRunAtInstant(runAt, next), next);
      setInitialOnce({ runAt, local, timezone: next });
      setRunAtLocal(local ?? "");
    }
    setTimezone(next);
  }
  const initialInterval = parseInitialInterval(initial);
  const [intervalAmount, setIntervalAmount] = useState(initialInterval.amount);
  const [intervalAmountText, setIntervalAmountText] = useState(
    initialInterval.amount === null ? "" : String(initialInterval.amount),
  );
  const [intervalUnit, setIntervalUnit] = useState<IntervalUnit>(
    initialInterval.unit,
  );
  const [intervalEdited, setIntervalEdited] = useState(false);

  const onceRunAt = runAtLocal
    ? validZonedLocalToUtcIso(runAtLocal, timezone)
    : null;
  const invalidOnceTime = scheduleType === "once" && !!runAtLocal && !onceRunAt;

  // Hold the latest onChange in a ref so the effect below does not depend on
  // it. This avoids a re-render loop: if the parent passes an inline
  // onChange (new reference each render), depending on it directly would
  // re-fire the effect every render and call onChange again, looping.
  const onChangeRef = useRef(onChange);
  onChangeRef.current = onChange;

  // Emit on every change including mount. On mount this syncs the parent with
  // the browser-detected timezone and the canonicalized cron, so the submitted
  // value always matches what the user sees in the preview.
  useEffect(() => {
    if (scheduleType === "once") {
      const unchanged =
        timezone === initialOnce?.timezone &&
        (initialOnce.local === null ||
          (onceRunAt && runAtLocal === initialOnce.local));
      const runAt = unchanged ? initialOnce.runAt : onceRunAt;
      onChangeRef.current({
        schedule_type: "once",
        schedule_spec: runAt ? { run_at: runAt } : {},
        timezone,
      });
      return;
    }
    if (scheduleType === "interval") {
      if (intervalAmount === null) {
        onChangeRef.current({
          schedule_type: "interval",
          schedule_spec: {},
          timezone,
        });
        return;
      }
      // Existing API-approved intervals may be below the default UI floor.
      // Preserve their cadence on edit/duplicate until the amount or unit is
      // explicitly changed; the server owns the configurable minimum.
      const amount = intervalEdited
        ? clampIntervalAmount(intervalAmount, intervalUnit, minIntervalSeconds)
        : intervalAmount;
      onChangeRef.current({
        schedule_type: "interval",
        schedule_spec: {
          every_seconds: intervalToSeconds(amount, intervalUnit),
        },
        timezone,
      });
      return;
    }
    const cron =
      preset === "custom" ? (parts.raw ?? "") : serializeCron(preset, parts);
    onChangeRef.current({
      schedule_type: "cron",
      schedule_spec: cron ? { cron } : {},
      timezone,
    });
  }, [
    scheduleType,
    preset,
    parts,
    onceRunAt,
    runAtLocal,
    timezone,
    initialOnce,
    intervalAmount,
    intervalUnit,
    intervalEdited,
    minIntervalSeconds,
  ]);

  function updateParts(patch: Partial<CronParts>) {
    setParts((prev) => ({ ...prev, ...patch }));
  }

  function changePreset(next: CronPreset) {
    setParts((prev) => {
      const merged = { ...prev };
      if (next === "weekly" && (merged.weekdays ?? []).length === 0) {
        merged.weekdays = ["mon"];
      }
      if (next === "monthly" && merged.dayOfMonth == null) {
        merged.dayOfMonth = 1;
      }
      if (next === "custom" && preset !== "custom") {
        // Open the current schedule, not a daily fallback or an older draft.
        merged.raw = serializeCron(preset, prev);
      }
      return merged;
    });
    setPreset(next);
  }

  function toggleWeekday(w: Weekday) {
    setParts((prev) => {
      const set = new Set(prev.weekdays ?? []);
      if (set.has(w)) {
        if (set.size <= 1) {
          return prev;
        }
        set.delete(w);
      } else {
        set.add(w);
      }
      return { ...prev, weekdays: WEEKDAYS.filter((d) => set.has(d)) };
    });
  }

  const preview = describeSchedule(
    {
      scheduleType,
      preset,
      parts,
      runAtLocal,
      intervalAmount: intervalAmount ?? undefined,
      intervalUnit,
      timezone,
    },
    schedLocale,
  );

  return (
    <div className="flex flex-col gap-2" data-testid="schedule-input">
      {!scheduleTypeLocked && (
        <div className="flex flex-wrap gap-2">
          <Button
            variant={scheduleType === "cron" ? "default" : "outline"}
            size="sm"
            aria-pressed={scheduleType === "cron"}
            onClick={() => setScheduleType("cron")}
          >
            {labels.scheduleType.cron}
          </Button>
          <Button
            variant={scheduleType === "once" ? "default" : "outline"}
            size="sm"
            aria-pressed={scheduleType === "once"}
            onClick={() => setScheduleType("once")}
          >
            {labels.scheduleType.once}
          </Button>
          <Button
            variant={scheduleType === "interval" ? "default" : "outline"}
            size="sm"
            aria-pressed={scheduleType === "interval"}
            onClick={() => setScheduleType("interval")}
          >
            {labels.scheduleType.interval}
          </Button>
        </div>
      )}

      {scheduleType === "cron" ? (
        <>
          <Select
            value={preset}
            onValueChange={(v) => changePreset(v as CronPreset)}
          >
            <SelectTrigger
              aria-label={labels.preset.label}
              className="w-full"
              data-testid="schedule-preset"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {PRESETS.map((p) => (
                <SelectItem key={p} value={p}>
                  {labels.preset[p]}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>

          {preset === "hourly" && (
            <Input
              type="number"
              min={0}
              max={59}
              value={parts.minute ?? 0}
              onChange={(e) => updateParts({ minute: Number(e.target.value) })}
              aria-label={labels.fields.minute}
            />
          )}

          {(preset === "daily" ||
            preset === "weekly" ||
            preset === "monthly") && (
            <Input
              type="time"
              value={`${pad2(parts.hour ?? 9)}:${pad2(parts.minute ?? 0)}`}
              onChange={(e) => {
                const [h, m] = e.target.value.split(":").map(Number);
                updateParts({ hour: h, minute: m });
              }}
              aria-label={labels.fields.time}
            />
          )}

          {preset === "weekly" && (
            <div className="flex flex-wrap gap-1">
              <span className="text-muted-foreground w-full text-sm">
                {labels.fields.weekday}
              </span>
              {WEEKDAYS.map((w) => {
                const active = (parts.weekdays ?? []).includes(w);
                return (
                  <Button
                    key={w}
                    variant={active ? "default" : "outline"}
                    size="sm"
                    onClick={() => toggleWeekday(w)}
                    aria-pressed={active}
                  >
                    {labels.weekdays[w]}
                  </Button>
                );
              })}
            </div>
          )}

          {preset === "monthly" && (
            <Input
              type="number"
              min={1}
              max={31}
              value={parts.dayOfMonth ?? 1}
              onChange={(e) =>
                updateParts({ dayOfMonth: Number(e.target.value) })
              }
              aria-label={labels.fields.dayOfMonth}
            />
          )}

          {preset === "custom" && (
            <div className="flex flex-col gap-1">
              <Input
                value={parts.raw ?? ""}
                onChange={(e) => updateParts({ raw: e.target.value })}
                placeholder={labels.fields.cronPlaceholder}
                aria-label={labels.fields.cron}
              />
              <a
                href="https://crontab.guru/"
                target="_blank"
                rel="noreferrer"
                className="text-muted-foreground text-xs hover:underline"
              >
                {labels.cronHelp} ↗
              </a>
            </div>
          )}
        </>
      ) : scheduleType === "interval" ? (
        <div className="flex gap-2">
          <Input
            type="number"
            min={minIntervalAmount(intervalUnit, minIntervalSeconds)}
            max={maxIntervalAmount(intervalUnit)}
            value={intervalAmountText}
            onChange={(e) => {
              // Do not clamp on every keystroke: typing 90 would otherwise
              // become 9 -> 60, then 600. Emit/blur still apply the floor.
              const raw = e.target.value;
              setIntervalEdited(true);
              setIntervalAmountText(raw);
              const next = Number(raw);
              if (!Number.isInteger(next) || next <= 0) {
                return;
              }
              setIntervalAmount(next);
            }}
            onBlur={() => {
              if (
                !intervalEdited ||
                (intervalAmount === null && !intervalAmountText)
              )
                return;
              const next = clampIntervalAmount(
                Number(intervalAmountText),
                intervalUnit,
                minIntervalSeconds,
              );
              setIntervalAmount(next);
              setIntervalAmountText(String(next));
            }}
            aria-label={labels.fields.intervalAmount}
          />
          <Select
            value={intervalUnit}
            onValueChange={(value) => {
              const unit = value as IntervalUnit;
              setIntervalEdited(true);
              setIntervalUnit(unit);
              if (intervalAmount === null) return;
              const next = clampIntervalAmount(
                intervalAmount,
                unit,
                minIntervalSeconds,
              );
              setIntervalAmount(next);
              setIntervalAmountText(String(next));
            }}
          >
            <SelectTrigger
              aria-label={labels.fields.intervalUnit}
              className="w-36"
              data-testid="schedule-interval-unit"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="seconds">
                {labels.fields.intervalUnitSeconds}
              </SelectItem>
              <SelectItem value="minutes">
                {labels.fields.intervalUnitMinutes}
              </SelectItem>
              <SelectItem value="hours">
                {labels.fields.intervalUnitHours}
              </SelectItem>
            </SelectContent>
          </Select>
        </div>
      ) : (
        <Input
          type={unavailable ? "text" : "datetime-local"}
          value={
            unavailable ? storedTimeText(initialOnce?.runAt ?? "") : runAtLocal
          }
          disabled={unavailable}
          className="disabled:opacity-75"
          aria-describedby={unavailable ? zoneHint : undefined}
          onChange={(e) => setRunAtLocal(e.target.value)}
          aria-label={labels.fields.runAt}
          aria-invalid={invalidOnceTime}
        />
      )}

      <Select value={timezone} onValueChange={changeTimezone}>
        <SelectTrigger
          aria-label={labels.fields.timezone}
          aria-describedby={unavailable ? zoneHint : undefined}
          className="w-full"
          data-testid="schedule-timezone"
        >
          <SelectValue>{timezone}</SelectValue>
        </SelectTrigger>
        <SelectContent>
          {timezones.map((tzOption) => (
            <SelectItem key={tzOption} value={tzOption}>
              {tzOption}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>

      {unavailable && (
        <p id={zoneHint} role="status" className="text-sm">
          {scheduleTypeLocked
            ? labels.fields.unsupportedTimezone
            : labels.fields.chooseTimezone}
        </p>
      )}
      {invalidOnceTime && (
        <p role="alert" className="text-destructive text-sm">
          {labels.fields.invalidRunAt}
        </p>
      )}
      {!(unavailable && scheduleType === "once") && (
        <div
          className="text-muted-foreground text-sm"
          data-testid="schedule-preview"
        >
          {scheduleType === "interval" && intervalAmount === null
            ? labels.apiErrors.invalidSchedule
            : preview}
        </div>
      )}
      {scheduleType === "interval" &&
        (intervalUnit === "seconds" ||
          minIntervalAmount(intervalUnit, minIntervalSeconds) > 1) && (
          <div
            className="text-muted-foreground text-xs"
            data-testid="schedule-interval-min-hint"
          >
            {labels.fields.intervalMinHint.replace(
              "{n}",
              String(minIntervalAmount("seconds", minIntervalSeconds)),
            )}
          </div>
        )}
    </div>
  );
}
