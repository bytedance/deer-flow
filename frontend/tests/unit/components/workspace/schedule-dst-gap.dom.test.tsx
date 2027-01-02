import { afterEach, expect, rs, test } from "@rstest/core";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";

import {
  ScheduledTaskScheduleInput,
  type ScheduleValue,
} from "@/components/workspace/scheduled-task-schedule-input";
import {
  TimePreview,
  useTimePreview,
} from "@/components/workspace/scheduled-tasks/time-preview";
import { fetch } from "@/core/api/fetcher";
import { I18nProvider } from "@/core/i18n/context";

rs.mock("@/core/api/fetcher", () => ({ fetch: rs.fn() }));

const initial: ScheduleValue = {
  schedule_type: "once",
  schedule_spec: { run_at: "2027-03-14T06:30:00+00:00" },
  timezone: "America/New_York",
};

function Draft() {
  const [value, setValue] = useState(initial);
  const preview = useTimePreview(
    value.timezone,
    value.onceEdited ? value.schedule_spec.run_at : undefined,
  );
  return (
    <>
      <ScheduledTaskScheduleInput
        initial={initial}
        onChange={setValue}
        invalidOnceTime={preview.invalid}
      />
      <TimePreview preview={preview} timezone={value.timezone} field="once" />
    </>
  );
}

afterEach(() => {
  cleanup();
  rs.mocked(fetch).mockReset();
  document.cookie = "locale=; max-age=0; path=/";
});

test.each([
  ["en-US", "This local time does not exist"],
  ["zh-CN", "所选时区中不存在这个本地时间"],
] as const)(
  "the Gateway rejects a gap and the preview recovers in %s",
  async (locale, message) => {
    document.cookie = `locale=${locale}; path=/`;
    rs.mocked(fetch)
      .mockResolvedValueOnce(
        Response.json(
          { detail: { code: "invalid_schedule", message: "gap" } },
          { status: 422 },
        ),
      )
      .mockResolvedValueOnce(
        Response.json({
          run_at: "2027-03-14T07:30:00Z",
          local_time: "2027-03-14T03:30:00-04:00",
        }),
      );
    const { container } = render(
      <I18nProvider initialLocale={locale}>
        <Draft />
      </I18nProvider>,
    );
    const input = container.querySelector<HTMLInputElement>(
      'input[type="datetime-local"]',
    )!;
    expect(input.value).toBe("2027-03-14T01:30");
    expect(fetch).not.toHaveBeenCalled();
    fireEvent.change(input, { target: { value: "2027-03-14T02:30" } });
    expect((await screen.findByRole("alert")).textContent).toContain(message);
    expect(input.getAttribute("aria-invalid")).toBe("true");
    expect(fetch).toHaveBeenCalledWith(
      expect.stringContaining("/preview-time"),
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({
          timezone: initial.timezone,
          time: "2027-03-14T02:30",
        }),
      }),
    );
    fireEvent.change(input, { target: { value: "2027-03-14T03:30" } });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(await screen.findByText(/07:30 UTC/)).toBeTruthy();
    fireEvent.change(input, { target: { value: "" } });
    expect(screen.queryByRole("status")).toBeNull();
  },
);
