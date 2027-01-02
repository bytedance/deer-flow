import { afterAll, afterEach, describe, expect, rs, test } from "@rstest/core";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import {
  ScheduledTaskScheduleInput,
  type ScheduleValue,
} from "@/components/workspace/scheduled-task-schedule-input";
import { I18nProvider } from "@/core/i18n/context";
import * as timezones from "@/core/scheduled-tasks/timezones";

// Playwright covers the full menu. Only mount the selected option here.
const menu = rs
  .spyOn(timezones, "timezoneOptions")
  .mockImplementation((zone) => [zone]);
afterAll(() => menu.mockRestore());
afterEach(cleanup);

describe("ScheduledTaskScheduleInput", () => {
  test.each(["2026-12-07T09:00.5", "2026-12-07T09:00,5"])(
    "opens a stored fractional timestamp without seconds: %s",
    (runAt) => {
      const emitted: ScheduleValue[] = [];
      const { container } = render(
        <I18nProvider initialLocale="en-US">
          <ScheduledTaskScheduleInput
            initial={{
              schedule_type: "once",
              schedule_spec: { run_at: runAt },
              timezone: "Asia/Shanghai",
            }}
            onChange={(value) => emitted.push(value)}
          />
        </I18nProvider>,
      );
      expect(
        container.querySelector<HTMLInputElement>(
          'input[type="datetime-local"]',
        )?.value,
      ).toBe("2026-12-07T09:00");
      expect(emitted.at(-1)?.schedule_spec.run_at).toBe(runAt);
    },
  );

  test.each([
    "2026-12-12T09:30:00+08",
    "2026-12-12T09:30:00+08:00",
    "2026-12-12T09:30:00,5+08",
    "2026-12-12T09:30.5+08",
    "2026-12-12T09:30,5+08",
    "2026-12-12t09:30:00+08",
  ])(
    "opens an explicit-offset timestamp without changing its stored spelling: %s",
    (runAt) => {
      const emitted: ScheduleValue[] = [];
      const { container } = render(
        <I18nProvider initialLocale="en-US">
          <ScheduledTaskScheduleInput
            initial={{
              schedule_type: "once",
              schedule_spec: { run_at: runAt },
              timezone: "Asia/Shanghai",
            }}
            onChange={(value) => emitted.push(value)}
          />
        </I18nProvider>,
      );
      expect(
        container.querySelector<HTMLInputElement>(
          'input[type="datetime-local"]',
        )?.value,
      ).toBe("2026-12-12T09:30");
      expect(emitted.at(-1)?.schedule_spec.run_at).toBe(runAt);
    },
  );

  test("opens an hour-precision offset without rewriting the stored time", () => {
    const runAt = "2026-12-12T09+08";
    const emitted: ScheduleValue[] = [];
    const { container } = render(
      <I18nProvider initialLocale="en-US">
        <ScheduledTaskScheduleInput
          initial={{
            schedule_type: "once",
            schedule_spec: { run_at: runAt },
            timezone: "Asia/Shanghai",
          }}
          onChange={(value) => emitted.push(value)}
        />
      </I18nProvider>,
    );
    expect(
      container.querySelector<HTMLInputElement>('input[type="datetime-local"]')
        ?.value,
    ).toBe("2026-12-12T09:00");
    expect(emitted.at(-1)?.schedule_spec.run_at).toBe(runAt);
  });

  async function selectPreset(name: string) {
    fireEvent.keyDown(screen.getByTestId("schedule-preset"), {
      key: "ArrowDown",
    });
    fireEvent.click(await screen.findByRole("option", { name }));
  }

  function renderCron(cron: string) {
    const emitted: ScheduleValue[] = [];
    render(
      <I18nProvider initialLocale="en-US">
        <ScheduledTaskScheduleInput
          initial={{
            schedule_type: "cron",
            schedule_spec: { cron },
            timezone: "UTC",
          }}
          onChange={(value) => emitted.push(value)}
        />
      </I18nProvider>,
    );
    return emitted;
  }

  test.each([
    ["Daily", "15 9 * * *"],
    ["Weekly", "15 9 * * 1"],
    ["Monthly", "15 9 1 * *"],
  ])(
    "previews the default time when switching from Hourly to %s",
    async (preset, cron) => {
      const emitted = renderCron("15 * * * *");

      await selectPreset(preset);

      expect(screen.getByLabelText("Time")).toHaveProperty("value", "09:15");
      expect(emitted.at(-1)?.schedule_spec).toEqual({ cron });
      expect(screen.getByTestId("schedule-preview").textContent).toContain(
        "09:15",
      );
    },
  );

  test("keeps 00:15 when set explicitly on a daily schedule", async () => {
    const emitted = renderCron("15 * * * *");

    await selectPreset("Daily");
    fireEvent.change(screen.getByLabelText("Time"), {
      target: { value: "00:15" },
    });

    expect(screen.getByLabelText("Time")).toHaveProperty("value", "00:15");
    expect(screen.getByTestId("schedule-preview").textContent).toContain(
      "00:15",
    );
    expect(emitted.at(-1)?.schedule_spec).toEqual({ cron: "15 0 * * *" });
  });

  test.each(["15 * * * *", "30 14 * * *", "30 14 * * 1,3,5", "30 14 21 * *"])(
    "keeps %s when opening the custom cron editor",
    async (cron) => {
      const emitted = renderCron(cron);

      await selectPreset("Custom cron");

      expect(
        screen.getByRole("textbox", { name: "Cron expression" }),
      ).toHaveProperty("value", cron);
      expect(emitted.at(-1)?.schedule_spec).toEqual({ cron });
    },
  );

  test("reopening custom cron uses the current preset instead of a stale expression", async () => {
    const emitted = renderCron("*/10 * * * *");

    await selectPreset("Weekly");
    fireEvent.change(screen.getByLabelText("Time"), {
      target: { value: "16:45" },
    });
    expect(emitted.at(-1)?.schedule_spec).toEqual({ cron: "45 16 * * 1" });

    await selectPreset("Custom cron");

    expect(
      screen.getByRole("textbox", { name: "Cron expression" }),
    ).toHaveProperty("value", "45 16 * * 1");
    expect(emitted.at(-1)?.schedule_spec).toEqual({ cron: "45 16 * * 1" });

    fireEvent.change(screen.getByRole("textbox", { name: "Cron expression" }), {
      target: { value: "*/10 * * * *" },
    });
    expect(emitted.at(-1)).toEqual({
      schedule_type: "cron",
      schedule_spec: { cron: "*/10 * * * *" },
      timezone: "UTC",
    });
  });

  test.each([1, 30, 59])(
    "preserves an existing %s-second interval until explicitly edited",
    (everySeconds) => {
      const emitted: ScheduleValue[] = [];
      render(
        <I18nProvider initialLocale="en-US">
          <ScheduledTaskScheduleInput
            initial={{
              schedule_type: "interval",
              schedule_spec: { every_seconds: everySeconds },
              timezone: "UTC",
            }}
            onChange={(value) => emitted.push(value)}
          />
        </I18nProvider>,
      );

      const amountInput = screen.getByRole<HTMLInputElement>("spinbutton");
      expect(amountInput.value).toBe(String(everySeconds));
      expect(emitted.at(-1)?.schedule_spec.every_seconds).toBe(everySeconds);

      fireEvent.focus(amountInput);
      fireEvent.blur(amountInput);
      expect(amountInput.value).toBe(String(everySeconds));
      expect(emitted.at(-1)?.schedule_spec.every_seconds).toBe(everySeconds);

      fireEvent.change(amountInput, { target: { value: "9" } });
      expect(amountInput.value).toBe("9");
      expect(emitted.at(-1)?.schedule_spec.every_seconds).toBe(60);
      fireEvent.blur(amountInput);
      expect(amountInput.value).toBe("60");
    },
  );

  test("keeps interval text editable until blur applies the floor", () => {
    const emitted: ScheduleValue[] = [];

    render(
      <I18nProvider initialLocale="en-US">
        <ScheduledTaskScheduleInput
          initial={{
            schedule_type: "interval",
            schedule_spec: { every_seconds: 90 },
            timezone: "UTC",
          }}
          onChange={(value) => emitted.push(value)}
        />
      </I18nProvider>,
    );

    const amountInput = screen.getByRole("spinbutton");
    expect((amountInput as HTMLInputElement).value).toBe("90");
    expect(emitted.at(-1)?.schedule_spec.every_seconds).toBe(90);

    fireEvent.change(amountInput, { target: { value: "9" } });
    expect((amountInput as HTMLInputElement).value).toBe("9");
    expect(emitted.at(-1)?.schedule_spec.every_seconds).toBe(60);

    fireEvent.change(amountInput, { target: { value: "" } });
    expect((amountInput as HTMLInputElement).value).toBe("");
    expect(emitted.at(-1)?.schedule_spec.every_seconds).toBe(60);

    fireEvent.blur(amountInput);
    expect((amountInput as HTMLInputElement).value).toBe("60");
    expect(emitted.at(-1)?.schedule_spec.every_seconds).toBe(60);
  });
});
