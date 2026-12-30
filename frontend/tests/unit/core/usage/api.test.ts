import { beforeEach, expect, rs, test } from "@rstest/core";

const mocks = rs.hoisted(() => ({ fetch: rs.fn() }));
rs.mock("@/core/api/fetcher", () => ({ fetch: mocks.fetch }));
rs.mock("@/core/config", () => ({
  getBackendBaseURL: () => "https://gateway.example",
}));

import { GatewayApiError } from "@/core/api/errors";
import { fetchUsage, fetchUsageRuns } from "@/core/usage/api";

const timezone = { name: "Asia/Shanghai", offsetMinutes: 480 };

beforeEach(() => mocks.fetch.mockReset());

test("sends the browser time zone and offset and propagates cancellation", async () => {
  const controller = new AbortController();
  mocks.fetch.mockResolvedValue(Response.json({ days: [] }));
  await fetchUsage(30, timezone, controller.signal);
  const [address, options] = mocks.fetch.mock.calls[0]!;
  const url = new URL(address as string);
  expect(url.origin).toBe("https://gateway.example");
  expect(url.pathname).toBe("/api/console/usage");
  expect(url.searchParams.get("days")).toBe("30");
  expect(url.searchParams.get("timezone")).toBe("Asia/Shanghai");
  expect(url.searchParams.get("tz_offset_minutes")).toBe("480");
  expect((options as RequestInit).signal).toBe(controller.signal);
});

test.each([undefined, "", "+05:00", "-03:30"])(
  "sends only the browser offset when Intl resolves to %s",
  async (name) => {
    mocks.fetch.mockResolvedValue(Response.json({ days: [] }));
    await fetchUsage(7, { name, offsetMinutes: -300 });
    const url = new URL(mocks.fetch.mock.calls[0]![0] as string);
    expect(url.searchParams.has("timezone")).toBe(false);
    expect(url.searchParams.get("tz_offset_minutes")).toBe("-300");
  },
);

test("retries an unrecognized time zone with the same offset and signal", async () => {
  const { signal } = new AbortController();
  mocks.fetch
    .mockResolvedValueOnce(
      Response.json({ detail: "Invalid time zone" }, { status: 422 }),
    )
    .mockResolvedValueOnce(Response.json({ days: [] }));
  const zone = { name: "GMT+05:30", offsetMinutes: 330 };
  await expect(fetchUsage(7, zone, signal)).resolves.toEqual({ days: [] });
  expect(mocks.fetch).toHaveBeenCalledTimes(2);
  const first = new URL(mocks.fetch.mock.calls[0]![0] as string);
  expect(first.searchParams.get("timezone")).toBe(zone.name);
  const [address, options] = mocks.fetch.mock.calls[1]!;
  const url = new URL(address as string);
  expect(Object.fromEntries(url.searchParams)).toEqual({
    days: "7",
    tz_offset_minutes: "330",
  });
  expect((options as RequestInit).signal).toBe(signal);
});

test.each([
  { name: "GMT+05:30", calls: 2 },
  { name: undefined, calls: 1 },
])(
  "propagates a persistent 422 after $calls request(s)",
  async ({ name, calls }) => {
    mocks.fetch.mockImplementation(
      async () => new Response(null, { status: 422 }),
    );
    await expect(
      fetchUsage(7, { name, offsetMinutes: 330 }),
    ).rejects.toMatchObject({ status: 422 });
    expect(mocks.fetch).toHaveBeenCalledTimes(calls);
  },
);

test("all-status pages omit the status filter; failures send the real backend status", async () => {
  mocks.fetch.mockImplementation(async () =>
    Response.json({ runs: [], has_more: false }),
  );
  await fetchUsageRuns(20, "all");
  await fetchUsageRuns(0, "timeout");
  const first = new URL(mocks.fetch.mock.calls[0]![0] as string);
  const second = new URL(mocks.fetch.mock.calls[1]![0] as string);
  expect(first.searchParams.get("offset")).toBe("20");
  expect(first.searchParams.get("limit")).toBe("20");
  expect(first.searchParams.has("status")).toBe(false);
  expect(second.searchParams.get("status")).toBe("timeout");
});

test.each([403, 404, 503])(
  "preserves HTTP %s for localized recovery UI",
  async (status) => {
    mocks.fetch.mockResolvedValue(
      Response.json({ detail: "Unavailable" }, { status }),
    );
    await expect(fetchUsage(7, timezone)).rejects.toBeInstanceOf(
      GatewayApiError,
    );
    expect(mocks.fetch).toHaveBeenCalledTimes(1);
    mocks.fetch.mockResolvedValue(
      Response.json({ detail: "Unavailable" }, { status }),
    );
    await expect(fetchUsageRuns(0, "all")).rejects.toMatchObject({ status });
  },
);
