"use client";

import { useEffect, useMemo, useState } from "react";

import { Button } from "@/components/ui/button";
import { GatewayApiError } from "@/core/api/errors";
import { useI18n } from "@/core/i18n/hooks";
import {
  previewScheduleTime,
  type ScheduleTime,
} from "@/core/scheduled-tasks/api";
import {
  browserTimeDifference,
  scheduleTimeText,
} from "@/core/scheduled-tasks/format";

import { fill } from "./shared";

type PreviewInput = Parameters<typeof previewScheduleTime>[0];

export function savedTime(
  run_at?: string | null,
  local_time?: string,
): ScheduleTime | undefined {
  return run_at && local_time ? { run_at, local_time } : undefined;
}

export function useTimePreview(
  timezone: string,
  value?: string | null,
  { cron = false, stored }: { cron?: boolean; stored?: string } = {},
) {
  const input = useMemo(
    () =>
      value
        ? cron
          ? { timezone, cron: value }
          : { timezone, time: value, stored }
        : null,
    [timezone, value, cron, stored],
  );
  const [attempt, setAttempt] = useState(0);
  const [result, setResult] = useState<{
    input: PreviewInput;
    time?: ScheduleTime;
    error?: unknown;
  } | null>(null);

  useEffect(() => {
    if (!input) return;
    const controller = new AbortController();
    const timer = setTimeout(() => {
      void previewScheduleTime(input, controller.signal).then(
        (time) => {
          if (!controller.signal.aborted) setResult({ input, time });
        },
        (error: unknown) => {
          if (!controller.signal.aborted) setResult({ input, error });
        },
      );
    }, 250);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [input, attempt]);

  // Invalidate the old result during render, before effect cleanup or a late reply.
  const current = result?.input === input ? result : null;
  return {
    ready: !input || !!current?.time,
    pending: !!input && !current,
    // croniter draws R, R(a-b) and R/step fields afresh on each evaluation.
    sample: cron && /(?:^|\s)R\b/i.test(value ?? ""),
    invalid:
      current?.error instanceof GatewayApiError && current.error.status === 422,
    time: current?.time,
    error: current?.error,
    retry: () => {
      setResult(null);
      setAttempt((previous) => previous + 1);
    },
  };
}

export function TimePreview({
  preview,
  timezone,
  saved,
  field,
}: {
  preview: ReturnType<typeof useTimePreview>;
  timezone: string;
  saved?: ScheduleTime;
  field: "once" | "cron" | "end";
}) {
  const { t } = useI18n();
  const st = t.scheduledTasks;
  const labels = st.timePreview;
  if (preview.pending) {
    return (
      <p role="status" className="text-muted-foreground text-sm">
        {labels.loading}
      </p>
    );
  }
  if (preview.error) {
    const error = preview.error;
    const message = !preview.invalid
      ? labels.failed
      : error instanceof GatewayApiError && error.code === "invalid_timezone"
        ? st.apiErrors.invalidTimezone
        : field === "cron"
          ? st.apiErrors.invalidSchedule
          : field === "end"
            ? st.form.invalidEndAt
            : st.fields.invalidRunAt;
    return (
      <div role="alert" className="text-destructive text-sm">
        {message}
        {!preview.invalid && (
          <Button
            type="button"
            variant="link"
            size="sm"
            onClick={preview.retry}
          >
            {labels.retry}
          </Button>
        )}
      </div>
    );
  }
  const time = preview.time ?? saved;
  if (!time) return null;
  const device = browserTimeDifference(time.run_at, time.local_time, timezone);
  let label = labels.scheduled;
  if (field === "end") label = labels.end;
  if (field === "cron" && preview.time) {
    label = preview.sample ? labels.random : labels.next;
  }
  return (
    <div role="status" className="text-sm tabular-nums">
      <p>
        {fill(label, { time: scheduleTimeText(time.run_at, time.local_time) })}
      </p>
      {device && (
        <p className="font-medium">
          {fill(labels.different, { time: device })}
        </p>
      )}
    </div>
  );
}
