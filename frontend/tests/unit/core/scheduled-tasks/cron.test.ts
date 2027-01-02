import { describe, expect, test } from "@rstest/core";

import {
  describeSchedule,
  describeTaskSchedule,
  hasScheduleSpec,
  clampIntervalAmount,
  intervalToSeconds,
  minIntervalAmount,
  onceRunAtInstant,
  parseCron,
  secondsToInterval,
  serializeCron,
  utcToZonedLocalInput,
  zonedLocalToUtcIso,
  type CronParts,
} from "@/core/scheduled-tasks/cron";

describe("serializeCron", () => {
  test("hourly emits minute + star fields", () => {
    expect(serializeCron("hourly", { minute: 30 } as CronParts)).toBe(
      "30 * * * *",
    );
  });

  test("daily emits minute + hour", () => {
    expect(serializeCron("daily", { minute: 0, hour: 9 } as CronParts)).toBe(
      "0 9 * * *",
    );
  });

  test("weekly emits comma-joined weekday numbers in cron order (0=sun)", () => {
    expect(
      serializeCron("weekly", {
        minute: 0,
        hour: 9,
        weekdays: ["mon", "wed"],
      } as CronParts),
    ).toBe("0 9 * * 1,3");
  });

  test("weekly sorts + dedupes out-of-order / duplicate weekdays", () => {
    expect(
      serializeCron("weekly", {
        minute: 0,
        hour: 9,
        weekdays: ["wed", "mon", "wed"],
      } as CronParts),
    ).toBe("0 9 * * 1,3");
  });

  test("weekly maps sunday to 0", () => {
    expect(
      serializeCron("weekly", {
        minute: 0,
        hour: 9,
        weekdays: ["sun"],
      } as CronParts),
    ).toBe("0 9 * * 0");
  });

  test("monthly emits day-of-month", () => {
    expect(
      serializeCron("monthly", {
        minute: 0,
        hour: 9,
        dayOfMonth: 1,
      } as CronParts),
    ).toBe("0 9 1 * *");
  });

  test("custom returns raw expression", () => {
    expect(serializeCron("custom", { raw: "*/5 * * * *" } as CronParts)).toBe(
      "*/5 * * * *",
    );
  });

  test("clamps out-of-range minute / hour / day-of-month", () => {
    expect(serializeCron("daily", { minute: 99, hour: 24 } as CronParts)).toBe(
      "59 23 * * *",
    );
    expect(
      serializeCron("monthly", {
        minute: 0,
        hour: 9,
        dayOfMonth: 32,
      } as CronParts),
    ).toBe("0 9 31 * *");
    expect(
      serializeCron("monthly", {
        minute: 0,
        hour: 9,
        dayOfMonth: 0,
      } as CronParts),
    ).toBe("0 9 1 * *");
  });
});

describe("parseCron", () => {
  test("hourly: M * * * *", () => {
    expect(parseCron("30 * * * *").preset).toBe("hourly");
    expect(parseCron("30 * * * *").parts.minute).toBe(30);
  });

  test("daily: M H * * *", () => {
    const r = parseCron("0 9 * * *");
    expect(r.preset).toBe("daily");
    expect(r.parts).toMatchObject({ minute: 0, hour: 9 });
  });

  test("weekly: M H * * DOW", () => {
    const r = parseCron("0 9 * * 1,3");
    expect(r.preset).toBe("weekly");
    expect(r.parts.weekdays).toEqual(["mon", "wed"]);
  });

  test("weekly maps 0 and 7 to sunday", () => {
    expect(parseCron("0 9 * * 0").parts.weekdays).toEqual(["sun"]);
    expect(parseCron("0 9 * * 7").parts.weekdays).toEqual(["sun"]);
  });

  test("monthly: M H DOM * *", () => {
    const r = parseCron("0 9 1 * *");
    expect(r.preset).toBe("monthly");
    expect(r.parts.dayOfMonth).toBe(1);
  });

  test("non-canonical forms fall back to custom", () => {
    expect(parseCron("*/5 * * * *").preset).toBe("custom");
    expect(parseCron("0 9,10 * * *").preset).toBe("custom");
    expect(parseCron("0 9 * * 1-5").preset).toBe("custom");
    expect(parseCron("garbage").preset).toBe("custom");
    expect(parseCron("garbage").parts.raw).toBe("garbage");
  });

  test.each([
    "60 * * * *",
    "99 9 * * *",
    "0 24 * * *",
    "0 9 0 * *",
    "0 9 32 * *",
  ])("keeps the out-of-range cron %j as custom", (cron) => {
    expect(parseCron(cron)).toEqual({ preset: "custom", parts: { raw: cron } });
  });

  test("accepts inclusive upper bounds for numeric fields", () => {
    expect(parseCron("59 23 * * *").preset).toBe("daily");
    expect(parseCron("0 9 31 * *").preset).toBe("monthly");
  });
});

describe("describeSchedule", () => {
  const baseCron = {
    minute: 0,
    hour: 9,
    weekdays: [],
    dayOfMonth: 1,
  } as CronParts;

  test("once renders wall time + timezone (en)", () => {
    expect(
      describeSchedule(
        {
          scheduleType: "once",
          runAtLocal: "2026-07-02T09:00",
          timezone: "Asia/Shanghai",
        },
        "en",
      ),
    ).toBe("Once at 2026-07-02 09:00 (Asia/Shanghai)");
  });

  test("daily en", () => {
    expect(
      describeSchedule(
        {
          scheduleType: "cron",
          preset: "daily",
          parts: baseCron,
          timezone: "UTC",
        },
        "en",
      ),
    ).toBe("Every day at 09:00 (UTC)");
  });

  test("daily zh", () => {
    expect(
      describeSchedule(
        {
          scheduleType: "cron",
          preset: "daily",
          parts: baseCron,
          timezone: "UTC",
        },
        "zh",
      ),
    ).toBe("每天 09:00 (UTC)");
  });

  test("weekly en lists weekday abbreviations", () => {
    expect(
      describeSchedule(
        {
          scheduleType: "cron",
          preset: "weekly",
          parts: { ...baseCron, weekdays: ["mon", "wed"] },
          timezone: "UTC",
        },
        "en",
      ),
    ).toBe("Every Mon, Wed at 09:00 (UTC)");
  });

  test("weekly zh lists 周X", () => {
    expect(
      describeSchedule(
        {
          scheduleType: "cron",
          preset: "weekly",
          parts: { ...baseCron, weekdays: ["mon", "wed", "fri"] },
          timezone: "UTC",
        },
        "zh",
      ),
    ).toBe("每周 周一、周三、周五 09:00 (UTC)");
  });

  test("weekly with no weekdays falls back to daily wording", () => {
    expect(
      describeSchedule(
        {
          scheduleType: "cron",
          preset: "weekly",
          parts: { ...baseCron, weekdays: [] },
          timezone: "UTC",
        },
        "en",
      ),
    ).toBe("Every day at 09:00 (UTC)");
  });

  test("hourly en", () => {
    expect(
      describeSchedule(
        {
          scheduleType: "cron",
          preset: "hourly",
          parts: { minute: 30 },
          timezone: "UTC",
        },
        "en",
      ),
    ).toBe("Every hour at :30 (UTC)");
  });

  test("monthly en", () => {
    expect(
      describeSchedule(
        {
          scheduleType: "cron",
          preset: "monthly",
          parts: { minute: 0, hour: 9, dayOfMonth: 1 },
          timezone: "UTC",
        },
        "en",
      ),
    ).toBe("On day 1 of every month at 09:00 (UTC)");
  });

  test("custom en echoes the expression", () => {
    expect(
      describeSchedule(
        {
          scheduleType: "cron",
          preset: "custom",
          parts: { raw: "*/5 * * * *" },
          timezone: "UTC",
        },
        "en",
      ),
    ).toBe("Custom: */5 * * * * (UTC)");
  });

  test("interval minutes en/zh omit timezone", () => {
    expect(
      describeSchedule(
        {
          scheduleType: "interval",
          intervalAmount: 90,
          intervalUnit: "minutes",
          timezone: "Asia/Shanghai",
        },
        "en",
      ),
    ).toBe("Every 90 minutes");
    expect(
      describeSchedule(
        {
          scheduleType: "interval",
          intervalAmount: 90,
          intervalUnit: "minutes",
          timezone: "Asia/Shanghai",
        },
        "zh",
      ),
    ).toBe("每 90 分钟");
  });

  test("interval singular hour en", () => {
    expect(
      describeSchedule(
        {
          scheduleType: "interval",
          intervalAmount: 1,
          intervalUnit: "hours",
          timezone: "UTC",
        },
        "en",
      ),
    ).toBe("Every hour");
  });

  test("interval seconds en/zh omit timezone", () => {
    expect(
      describeSchedule(
        {
          scheduleType: "interval",
          intervalAmount: 90,
          intervalUnit: "seconds",
          timezone: "Asia/Shanghai",
        },
        "en",
      ),
    ).toBe("Every 90 seconds");
    expect(
      describeSchedule(
        {
          scheduleType: "interval",
          intervalAmount: 90,
          intervalUnit: "seconds",
          timezone: "Asia/Shanghai",
        },
        "zh",
      ),
    ).toBe("每 90 秒");
  });
});

describe("interval wording for one unit and for more", () => {
  const cases: [number, "seconds" | "minutes" | "hours", string, string][] = [
    [1, "minutes", "Every minute", "每分钟"],
    [2, "minutes", "Every 2 minutes", "每 2 分钟"],
    [1, "hours", "Every hour", "每小时"],
    [3, "hours", "Every 3 hours", "每 3 小时"],
    [1, "seconds", "Every second", "每秒"],
    [45, "seconds", "Every 45 seconds", "每 45 秒"],
  ];
  for (const [amount, unit, en, zh] of cases) {
    test(`${amount} ${unit}: "${en}" / "${zh}"`, () => {
      const state = {
        scheduleType: "interval" as const,
        intervalAmount: amount,
        intervalUnit: unit,
        timezone: "Asia/Shanghai",
      };
      expect(describeSchedule(state, "en")).toBe(en);
      expect(describeSchedule(state, "zh")).toBe(zh);
    });
  }

  const saved = (every_seconds: number) => ({
    schedule_type: "interval" as const,
    schedule_spec: { every_seconds },
    timezone: "Asia/Shanghai",
  });

  test("a saved task's interval of one unit has no number in Chinese", () => {
    expect(describeTaskSchedule(saved(60), "zh-CN").text).toBe("每分钟");
    expect(describeTaskSchedule(saved(3600), "zh-CN").text).toBe("每小时");
    expect(describeTaskSchedule(saved(86400), "zh-CN").text).toBe("每天");
    expect(describeTaskSchedule(saved(60), "en-US").text).toBe("Every minute");
    expect(describeTaskSchedule(saved(3600), "en-US").text).toBe("Every hour");
    expect(describeTaskSchedule(saved(86400), "en-US").text).toBe("Every day");
  });

  test("a saved task's interval of several units keeps the number", () => {
    expect(describeTaskSchedule(saved(120), "zh-CN").text).toBe("每 2 分钟");
    expect(describeTaskSchedule(saved(7200), "zh-CN").text).toBe("每 2 小时");
    expect(describeTaskSchedule(saved(2 * 86400), "zh-CN").text).toBe(
      "每 2 天",
    );
    expect(describeTaskSchedule(saved(120), "en-US").text).toBe(
      "Every 2 minutes",
    );
    expect(describeTaskSchedule(saved(2 * 86400), "en-US").text).toBe(
      "Every 2 days",
    );
    // 36 hours is not a whole number of days: it stays in hours.
    expect(describeTaskSchedule(saved(36 * 3600), "zh-CN").text).toBe(
      "每 36 小时",
    );
  });
});

describe("interval conversion", () => {
  test("minutes and hours convert to seconds", () => {
    expect(intervalToSeconds(90, "seconds")).toBe(90);
    expect(intervalToSeconds(90, "minutes")).toBe(5400);
    expect(intervalToSeconds(2, "hours")).toBe(7200);
  });

  test("whole hours stay in hours; whole minutes stay in minutes", () => {
    expect(secondsToInterval(7200)).toEqual({ amount: 2, unit: "hours" });
    expect(secondsToInterval(5400)).toEqual({ amount: 90, unit: "minutes" });
    expect(secondsToInterval(120)).toEqual({ amount: 2, unit: "minutes" });
  });

  test("edit/duplicate round-trip keeps intervals that are not whole minutes", () => {
    const stored = 90;
    const displayed = secondsToInterval(stored);
    expect(displayed).toEqual({ amount: 90, unit: "seconds" });
    expect(intervalToSeconds(displayed.amount, displayed.unit)).toBe(stored);
  });

  test("seconds unit clamps below the default 60s server floor", () => {
    expect(minIntervalAmount("seconds")).toBe(60);
    expect(minIntervalAmount("minutes")).toBe(1);
    expect(minIntervalAmount("hours")).toBe(1);
    expect(clampIntervalAmount(30, "seconds")).toBe(60);
    expect(clampIntervalAmount(90, "seconds")).toBe(90);
    expect(clampIntervalAmount(1, "minutes")).toBe(1);
  });

  test("a server with a larger floor raises every unit's minimum", () => {
    expect(minIntervalAmount("seconds", 300)).toBe(300);
    expect(minIntervalAmount("minutes", 300)).toBe(5);
    expect(minIntervalAmount("hours", 300)).toBe(1);
    expect(minIntervalAmount("minutes", 90)).toBe(2);
    expect(clampIntervalAmount(2, "minutes", 300)).toBe(5);
    expect(clampIntervalAmount(120, "seconds", 300)).toBe(300);
    // An unknown or broken floor falls back to the default.
    expect(minIntervalAmount("seconds", Number.NaN)).toBe(60);
  });

  test("hasScheduleSpec accepts interval every_seconds", () => {
    expect(hasScheduleSpec({ every_seconds: 90 })).toBe(true);
    expect(hasScheduleSpec({ cron: "0 9 * * *" })).toBe(true);
    expect(hasScheduleSpec({ run_at: "2026-07-02T01:00:00+00:00" })).toBe(true);
    expect(hasScheduleSpec({})).toBe(false);
    expect(hasScheduleSpec({ every_seconds: 0 })).toBe(false);
  });
});

describe("zonedLocalToUtcIso", () => {
  test("Asia/Shanghai is UTC-8 (wall 09:00 -> 01:00Z)", () => {
    expect(zonedLocalToUtcIso("2026-07-02T09:00", "Asia/Shanghai")).toBe(
      "2026-07-02T01:00:00+00:00",
    );
  });

  test("UTC passes through", () => {
    expect(zonedLocalToUtcIso("2026-07-02T09:00", "UTC")).toBe(
      "2026-07-02T09:00:00+00:00",
    );
  });

  test("America/New_York July is EDT (-04:00)", () => {
    expect(zonedLocalToUtcIso("2026-07-02T09:00", "America/New_York")).toBe(
      "2026-07-02T13:00:00+00:00",
    );
  });

  test("America/New_York January is EST (-05:00) — DST season flip", () => {
    expect(zonedLocalToUtcIso("2026-01-15T09:00", "America/New_York")).toBe(
      "2026-01-15T14:00:00+00:00",
    );
  });

  test("Asia/Kolkata half-hour offset UTC+5:30", () => {
    expect(zonedLocalToUtcIso("2026-07-02T09:00", "Asia/Kolkata")).toBe(
      "2026-07-02T03:30:00+00:00",
    );
  });
});

describe("utcToZonedLocalInput", () => {
  test("Shanghai +8: 01:00Z -> 09:00 wall", () => {
    expect(
      utcToZonedLocalInput("2026-07-02T01:00:00+00:00", "Asia/Shanghai"),
    ).toBe("2026-07-02T09:00");
  });

  test("New_York EDT: 13:00Z -> 09:00 wall", () => {
    expect(
      utcToZonedLocalInput("2026-07-02T13:00:00+00:00", "America/New_York"),
    ).toBe("2026-07-02T09:00");
  });

  test("fractional seconds stay in the correct wall minute at a DST boundary", () => {
    expect(
      utcToZonedLocalInput("2026-11-01T06:00:00.123456Z", "America/New_York"),
    ).toBe("2026-11-01T01:00");
  });

  test("invalid -> empty string", () => {
    expect(utcToZonedLocalInput("not-a-date", "UTC")).toBe("");
  });

  test("round-trips with zonedLocalToUtcIso", () => {
    const iso = zonedLocalToUtcIso("2026-07-02T09:00", "Asia/Shanghai");
    expect(utcToZonedLocalInput(iso, "Asia/Shanghai")).toBe("2026-07-02T09:00");
  });
});

describe("zonedLocalToUtcIso DST transitions", () => {
  // Expected instants match scheduler.next_run_at's ZoneInfo(fold=0) reading.
  test.each([
    ["America/Santiago", "2026-09-06T00:00", "2026-09-06T04:00:00+00:00"],
    ["America/Santiago", "2026-09-06T00:30", "2026-09-06T04:30:00+00:00"],
    ["America/New_York", "2026-03-08T02:30", "2026-03-08T07:30:00+00:00"],
    ["Europe/Berlin", "2026-03-29T02:30", "2026-03-29T01:30:00+00:00"],
    ["Europe/Berlin", "2026-10-25T02:30", "2026-10-25T00:30:00+00:00"],
    ["Australia/Lord_Howe", "2026-10-04T02:15", "2026-10-03T15:45:00+00:00"],
    ["Australia/Lord_Howe", "2026-04-05T01:45", "2026-04-04T14:45:00+00:00"],
    ["Pacific/Apia", "2011-12-30T12:00", "2011-12-30T22:00:00+00:00"],
  ])("matches the scheduler at %s %s", (timezone, local, expected) => {
    expect(zonedLocalToUtcIso(local, timezone)).toBe(expected);
    expect(onceRunAtInstant(local, timezone)).toBe(expected);
  });

  // US spring-forward 2026: clocks jump 02:00 -> 03:00 EST->EDT on 2026-03-08.
  test("New_York wall time after spring-forward uses the post-transition offset", () => {
    // 03:30 EDT (-4) is 07:30Z; the stale pre-transition offset (-5) would say 08:30Z.
    expect(zonedLocalToUtcIso("2026-03-08T03:30", "America/New_York")).toBe(
      "2026-03-08T07:30:00+00:00",
    );
  });

  test("New_York wall time before spring-forward keeps the EST offset", () => {
    expect(zonedLocalToUtcIso("2026-03-08T01:30", "America/New_York")).toBe(
      "2026-03-08T06:30:00+00:00",
    );
  });

  // US fall-back 2026: clocks repeat 01:00-02:00 EDT->EST on 2026-11-01.
  test("New_York ambiguous fall-back wall time resolves deterministically", () => {
    expect(zonedLocalToUtcIso("2026-11-01T01:30", "America/New_York")).toBe(
      "2026-11-01T05:30:00+00:00",
    );
  });

  test("create -> edit round-trip survives spring-forward", () => {
    const iso = zonedLocalToUtcIso("2026-03-08T03:30", "America/New_York");
    expect(utcToZonedLocalInput(iso, "America/New_York")).toBe(
      "2026-03-08T03:30",
    );
  });

  test("no-DST timezone is unaffected", () => {
    expect(zonedLocalToUtcIso("2026-03-08T03:30", "Asia/Shanghai")).toBe(
      "2026-03-07T19:30:00+00:00",
    );
  });
});

describe("onceRunAtInstant", () => {
  test("an unavailable zone cannot turn a wall time into a browser-local instant", () => {
    const zone = "Not/AZone";
    for (const value of ["2027-12-07", "2027-12-07T09:00:45.123456"]) {
      expect(onceRunAtInstant(value, zone)).toBe("");
    }
    expect(onceRunAtInstant("2027-12-07T09:00:45.123-05", zone)).toBe(
      "2027-12-07T09:00:45.123-05:00",
    );
    expect(utcToZonedLocalInput("2027-12-07T09:00:00Z", zone)).toBeNull();
  });

  test.each([
    ["2026-12-07T09:00.5", "Asia/Shanghai", "2026-12-07T01:00:00.5+00:00"],
    ["2026-12-07T09:00,5", "Asia/Shanghai", "2026-12-07T01:00:00.5+00:00"],
    [
      "2026-12-07T09:00:45,123",
      "Asia/Shanghai",
      "2026-12-07T01:00:45.123+00:00",
    ],
    ["2026-11-01T01:30.5", "America/New_York", "2026-11-01T05:30:00.5+00:00"],
    [
      "2026-12-07T09:00:45.123456",
      "Asia/Shanghai",
      "2026-12-07T01:00:45.123456+00:00",
    ],
    ["2026-12-07 09:00:45", "Asia/Shanghai", "2026-12-07T01:00:45+00:00"],
    [
      "2026-11-01T01:30:45.123",
      "America/New_York",
      "2026-11-01T05:30:45.123+00:00",
    ],
    [
      "2026-03-08T02:30:45.123",
      "America/New_York",
      "2026-03-08T07:30:45.123+00:00",
    ],
  ])("preserves sub-minute precision for %s in %s", (value, zone, expected) => {
    expect(onceRunAtInstant(value, zone)).toBe(expected);
  });

  test("a run_at without an offset is wall-clock time in the task's zone", () => {
    expect(onceRunAtInstant("2026-10-07T09:00:00", "Asia/Shanghai")).toBe(
      "2026-10-07T01:00:00+00:00",
    );
    expect(onceRunAtInstant("2026-10-07T09:00", "America/New_York")).toBe(
      "2026-10-07T13:00:00+00:00",
    );
  });

  test("a date-only run_at is midnight in the task's zone, as the server runs it", () => {
    // `-07` at the end of a bare date is a day, not a UTC offset.
    expect(onceRunAtInstant("2026-12-07", "Asia/Shanghai")).toBe(
      "2026-12-06T16:00:00+00:00",
    );
    // West of UTC the old reading (UTC midnight) also fell on the previous day.
    expect(onceRunAtInstant("2026-12-07", "America/New_York")).toBe(
      "2026-12-07T05:00:00+00:00",
    );
  });

  test.each([
    ["2026-12-12T09+08", "2026-12-12T09:00:00+08:00"],
    ["2026-12-12t09-05", "2026-12-12T09:00:00-05:00"],
    ["2026-12-12T09+00", "2026-12-12T09:00:00+00:00"],
    ["2026-12-12T09:30:00+08", "2026-12-12T09:30:00+08:00"],
    ["2026-12-12t09:30:00+08", "2026-12-12T09:30:00+08:00"],
    ["2026-12-12t09:30,5-05", "2026-12-12T09:30:00.5-05:00"],
    ["2026-12-12T09:30:00-05", "2026-12-12T09:30:00-05:00"],
    ["2026-12-12T09:30+00", "2026-12-12T09:30:00+00:00"],
    ["2026-12-12T09:30:00,5+08", "2026-12-12T09:30:00.5+08:00"],
    ["2026-12-12T09:30.5+08", "2026-12-12T09:30:00.5+08:00"],
    ["2026-12-12T09:30,5-05", "2026-12-12T09:30:00.5-05:00"],
    ["2026-12-12 09:30:45,123+00", "2026-12-12T09:30:45.123+00:00"],
    ["2026-12-12T09:30:45.123+08", "2026-12-12T09:30:45.123+08:00"],
  ])(
    "normalizes an hour-only UTC offset for browser parsing: %s",
    (value, expected) => {
      expect(onceRunAtInstant(value, "America/New_York")).toBe(expected);
      expect(Date.parse(onceRunAtInstant(value, "America/New_York"))).toBe(
        Date.parse(expected),
      );
    },
  );

  test("a run_at with an offset is already an instant", () => {
    for (const value of [
      "2026-10-07T01:00:00Z",
      "2026-10-07T09:00:00+08:00",
      "2026-10-07T09:00:00-0500",
    ]) {
      expect(onceRunAtInstant(value, "Europe/Berlin")).toBe(value);
    }
  });
});

describe("describeTaskSchedule", () => {
  test.each(["2027-12-07T09:00:45", "2027-12-07T09:00:45Z"])(
    "keeps the saved time and zone visible without a conversion (%s)",
    (run_at) => {
      const { text } = describeTaskSchedule(
        {
          schedule_type: "once",
          schedule_spec: { run_at },
          timezone: "Not/AZone",
        },
        "en-US",
      );
      expect(text).toContain("09:00");
      expect(text).toContain("Not/AZone");
      expect(text.includes("UTC")).toBe(run_at.endsWith("Z"));
    },
  );

  const cronTask = (cron: string, timezone = "Asia/Shanghai") => ({
    schedule_type: "cron" as const,
    schedule_spec: { cron },
    timezone,
  });

  test.each([
    "2026-12-12T09:30:00+08",
    "2026-12-12T09:30:00,5+08",
    "2026-12-12T09:30.5+08",
    "2026-12-12t09:30:00+08",
  ])(
    "shows the same one-time summary for short and full offsets: %s",
    (runAt) => {
      const task = {
        schedule_type: "once" as const,
        schedule_spec: { run_at: runAt },
        timezone: "Asia/Shanghai",
      };
      const summary = describeTaskSchedule(task, "en-US");
      expect(summary).toEqual(
        describeTaskSchedule(
          { ...task, schedule_spec: { run_at: "2026-12-12T09:30:00+08:00" } },
          "en-US",
        ),
      );
      expect(summary.text).toContain("09:30");
    },
  );

  test("Mon–Fri reads as weekdays, with the cron only in raw", () => {
    expect(describeTaskSchedule(cronTask("0 9 * * 1-5"), "en-US")).toEqual({
      text: "Weekdays at 09:00 (Asia/Shanghai)",
      raw: "0 9 * * 1-5",
    });
    expect(describeTaskSchedule(cronTask("0 18 * * 1,3-5"), "en-US").text).toBe(
      "Every Mon, Wed, Thu, Fri at 18:00 (Asia/Shanghai)",
    );
    expect(
      describeTaskSchedule(cronTask("0 9 * * 1,2,3,4,5"), "en-US"),
    ).toEqual({
      text: "Weekdays at 09:00 (Asia/Shanghai)",
      raw: "0 9 * * 1,2,3,4,5",
    });
    expect(
      describeTaskSchedule(cronTask("30 8 * * 1,2,3,4,5"), "zh-CN").text,
    ).toBe("工作日 08:30 (Asia/Shanghai)");
  });

  test("max valid weekdays still read as weekdays", () => {
    expect(describeTaskSchedule(cronTask("59 23 * * 1-5"), "en-US")).toEqual({
      text: "Weekdays at 23:59 (Asia/Shanghai)",
      raw: "59 23 * * 1-5",
    });
  });

  test("daily reuses the preset wording", () => {
    expect(describeTaskSchedule(cronTask("0 9 * * *"), "en-US").text).toBe(
      "Every day at 09:00 (Asia/Shanghai)",
    );
    expect(describeTaskSchedule(cronTask("0 9 * * *"), "zh-CN").text).toBe(
      "每天 09:00 (Asia/Shanghai)",
    );
  });

  test.each([
    "60 9 * * 1-5",
    "0 24 * * 1-5",
    "0 9 * * 1-1",
    "0 9 * * 0-0",
    "0 9 * * 7-7",
    "0 9 * * 1-1,3",
    "0 9 * * 1,3-3",
    "0 9 * * 1-5,6-6",
  ])("keeps %j custom instead of showing a misleading preset", (cron) => {
    expect(describeTaskSchedule(cronTask(cron), "en-US")).toEqual({
      text: "Custom schedule (Asia/Shanghai)",
      raw: cron,
    });
  });

  test("a custom cron never shows the expression in text", () => {
    const { text, raw } = describeTaskSchedule(
      cronTask("*/15 9-17 * * 1-5"),
      "zh-CN",
    );
    expect(text).toBe("自定义时间 (Asia/Shanghai)");
    expect(text).not.toContain("*/15");
    expect(raw).toBe("*/15 9-17 * * 1-5");
    expect(
      describeTaskSchedule(cronTask("*/15 9-17 * * 1-5"), "en-US").text,
    ).toBe("Custom schedule (Asia/Shanghai)");
  });

  test("interval tasks read in minutes and never print the stored zone", () => {
    const interval = {
      schedule_type: "interval" as const,
      schedule_spec: { every_seconds: 1800 },
      timezone: "UTC",
    };
    expect(describeTaskSchedule(interval, "en-US")).toEqual({
      text: "Every 30 minutes",
      raw: null,
    });
    expect(describeTaskSchedule(interval, "zh-CN").text).toBe("每 30 分钟");
    expect(describeTaskSchedule(interval, "en-US").text).not.toContain("UTC");
  });

  test("marks stored intervals without a duration as invalid", () => {
    for (const spec of [42, [42], { cron: "0 9 * * *" }]) {
      const task = {
        schedule_type: "interval" as const,
        schedule_spec: spec,
        timezone: "UTC",
      };
      expect(describeTaskSchedule(task, "zh-CN")).toEqual({
        text: "无效的执行计划",
        raw: null,
      });
    }
  });

  test("one-time tasks read their local time, relative when labels are given", () => {
    const once = {
      schedule_type: "once" as const,
      schedule_spec: { run_at: "2026-10-07T01:00:00+00:00" },
      timezone: "Asia/Shanghai",
    };
    expect(
      describeTaskSchedule(once, "en-US", {
        time: {
          today: "Today {time}",
          tomorrow: "Tomorrow {time}",
          yesterday: "Yesterday {time}",
          yourTime: "{time} your time",
        },
        now: new Date("2026-10-06T04:00:00Z"),
      }).text,
    ).toBe("Once, Tomorrow 09:00 (Asia/Shanghai)");
    // Without labels: a plain local date, never an ISO-like value.
    const plain = describeTaskSchedule(once, "zh-CN", {
      now: new Date("2026-10-06T04:00:00Z"),
    }).text;
    expect(plain).toBe("单次，10月7日 09:00 (Asia/Shanghai)");
    expect(plain).not.toMatch(/\d{4}-\d{2}-\d{2}/);
    expect(
      describeTaskSchedule(once, "en-US", {
        now: new Date("2026-10-06T04:00:00Z"),
      }).text,
    ).toBe("Once, Oct 7 09:00 (Asia/Shanghai)");
  });
});

describe("describeTaskSchedule for a chat-created one-time task", () => {
  test("a stored skipped midnight displays when the scheduler will run it", () => {
    const task = {
      schedule_type: "once" as const,
      schedule_spec: { run_at: "2026-09-06" },
      timezone: "America/Santiago",
    };
    expect(
      describeTaskSchedule(task, "en-US", {
        now: new Date("2026-08-01T00:00:00Z"),
      }).text,
    ).toBe("Once, Sep 6 01:00 (America/Santiago)");
  });

  test("reads the agent's local run_at in the task's zone, whatever the viewer's zone", () => {
    const task = {
      schedule_type: "once" as const,
      schedule_spec: { run_at: "2026-10-07T09:00:00" },
      timezone: "America/New_York",
    };
    expect(
      describeTaskSchedule(task, "en-US", {
        now: new Date("2026-10-01T00:00:00Z"),
      }).text,
    ).toBe("Once, Oct 7 09:00 (America/New_York)");
  });

  test("reads a date-only run_at as midnight on that day in the task's zone", () => {
    for (const [timezone, expected] of [
      ["Asia/Shanghai", "Once, Dec 7 00:00 (Asia/Shanghai)"],
      ["America/New_York", "Once, Dec 7 00:00 (America/New_York)"],
    ] as const) {
      const task = {
        schedule_type: "once" as const,
        schedule_spec: { run_at: "2026-12-07" },
        timezone,
      };
      expect(
        describeTaskSchedule(task, "en-US", {
          now: new Date("2026-10-01T00:00:00Z"),
        }).text,
      ).toBe(expected);
    }
  });
});
