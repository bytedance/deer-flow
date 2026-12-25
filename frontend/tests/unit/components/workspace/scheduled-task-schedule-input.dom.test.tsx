import { afterAll, afterEach, describe, expect, rs, test } from "@rstest/core";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import {
  ScheduledTaskScheduleInput,
  type ScheduleValue,
} from "@/components/workspace/scheduled-task-schedule-input";
import { I18nProvider } from "@/core/i18n/context";

// Also covers implementations that enumerate zones at module load.
const zones = rs.hoisted(() =>
  rs.spyOn(Intl, "supportedValuesOf").mockReturnValue(["Europe/London"]),
);
afterAll(() => zones.mockRestore());
afterEach(() => {
  cleanup();
  rs.unstubAllGlobals();
});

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

  function renderCron(cron: string, timezone = "UTC") {
    const emitted: ScheduleValue[] = [];
    render(
      <I18nProvider initialLocale="en-US">
        <ScheduledTaskScheduleInput
          initial={{
            schedule_type: "cron",
            schedule_spec: { cron },
            timezone,
          }}
          onChange={(value) => emitted.push(value)}
        />
      </I18nProvider>,
    );
    return emitted;
  }

  test.each(["UTC", "Etc/UTC", "US/Eastern", "US/Pacific", "Asia/Kolkata"])(
    "keeps %s selectable by its saved name after switching zones",
    async (timezone) => {
      const emitted = renderCron("0 9 * * *", timezone);
      const picker = screen.getByTestId("schedule-timezone");
      expect(picker.textContent).toBe(timezone);
      for (const name of ["Europe/London", timezone]) {
        fireEvent.keyDown(picker, { key: "ArrowDown" });
        fireEvent.click(await screen.findByRole("option", { name }));
        expect(emitted.at(-1)?.timezone).toBe(name);
      }
    },
  );

  test.each([
    undefined,
    false,
    () => [],
    () => ["Not/AZone"],
    () => {
      throw new RangeError();
    },
  ])(
    "retains the fallback list and the detected browser alias without enumeration (%#)",
    async (supportedValuesOf) => {
      const options = Intl.DateTimeFormat().resolvedOptions();
      const browser = rs
        .spyOn(Intl.DateTimeFormat.prototype, "resolvedOptions")
        .mockReturnValue({ ...options, timeZone: "US/Eastern" });
      rs.stubGlobal(
        "Intl",
        Object.create(Intl, {
          supportedValuesOf: { value: supportedValuesOf },
        }),
      );
      try {
        renderCron("0 9 * * *", "");
        const picker = screen.getByTestId("schedule-timezone");
        expect(picker.textContent).toBe("US/Eastern");
        fireEvent.keyDown(picker, { key: "ArrowDown" });
        await screen.findByRole("option", { name: "Asia/Shanghai" });
        expect(screen.getAllByRole("option", { name: "UTC" })).toHaveLength(1);
      } finally {
        browser.mockRestore();
      }
    },
  );

  test.each(["Not/AZone", "+08:00"])(
    "shows %s for repair but never offers it as a named timezone",
    async (timezone) => {
      zones.mockReturnValueOnce([
        "Europe/London",
        "UTC",
        timezone,
        "Europe/London",
        "UTC",
      ]);
      renderCron("0 9 * * *", timezone);
      const picker = screen.getByTestId("schedule-timezone");
      expect(picker.textContent).toBe(timezone);
      expect(screen.getByText(/this browser/i)).toBeTruthy();
      fireEvent.keyDown(picker, { key: "ArrowDown" });
      await screen.findByRole("option", { name: "Europe/London" });
      expect(screen.getAllByRole("option", { name: "UTC" })).toHaveLength(1);
      expect(screen.queryByRole("option", { name: timezone })).toBeNull();
    },
  );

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
