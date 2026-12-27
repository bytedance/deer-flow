import { beforeEach, describe, expect, it, rs } from "@rstest/core";

rs.mock("@/core/api/fetcher", () => ({
  fetch: rs.fn(),
}));

const config = rs.hoisted(() => ({ base: "" }));

rs.mock("@/core/config", () => ({
  getBackendBaseURL: () => config.base,
}));

import { fetch } from "@/core/api/fetcher";
import {
  closeComputerSession,
  computerStreamURL,
  fetchComputerSession,
  INACTIVE_COMPUTER_SESSION,
  parseComputerSessionStatus,
} from "@/core/computer/api";

const mockedFetch = rs.mocked(fetch);

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

beforeEach(() => {
  mockedFetch.mockReset();
  config.base = "";
});

describe("computer session API", () => {
  it("reads the thread's session status", async () => {
    mockedFetch.mockResolvedValueOnce(
      jsonResponse({
        active: true,
        backend: "remote_cua",
        scope: "full",
        controller: "agent",
        lease_expires_in_seconds: 120,
        stream_available: true,
        takeover_requested: false,
        takeover_reason: null,
      }),
    );
    const controller = new AbortController();

    await expect(
      fetchComputerSession("thread / 1", controller.signal),
    ).resolves.toEqual({
      active: true,
      backend: "remote_cua",
      scope: "full",
      controller: "agent",
      leaseExpiresInSeconds: 120,
      streamAvailable: true,
      takeoverRequested: false,
      takeoverReason: null,
    });
    expect(mockedFetch).toHaveBeenCalledWith(
      "/api/threads/thread%20%2F%201/computer/session",
      { signal: controller.signal },
    );
  });

  it("reports the local driver's session without a live stream", () => {
    expect(
      parseComputerSessionStatus({
        active: true,
        backend: "local_cua_driver",
        controller: "idle",
        stream_available: false,
      }),
    ).toMatchObject({
      active: true,
      backend: "local_cua_driver",
      streamAvailable: false,
    });
  });

  it("reads an inactive or malformed body as no session", () => {
    expect(parseComputerSessionStatus({ active: false })).toBe(
      INACTIVE_COMPUTER_SESSION,
    );
    expect(parseComputerSessionStatus("nope")).toBe(INACTIVE_COMPUTER_SESSION);
    expect(
      parseComputerSessionStatus({
        active: true,
        controller: "root",
        lease_expires_in_seconds: Number.NaN,
      }),
    ).toMatchObject({ controller: null, leaseExpiresInSeconds: null });
  });

  it("surfaces Gateway errors from the status read", async () => {
    mockedFetch.mockResolvedValueOnce(
      jsonResponse({ detail: "Thread t not found" }, 404),
    );
    await expect(fetchComputerSession("t")).rejects.toThrow(
      "Thread t not found",
    );
  });

  it("ends the session with one DELETE", async () => {
    mockedFetch.mockResolvedValueOnce(jsonResponse({ closed: true }));
    await expect(closeComputerSession("thread-1")).resolves.toEqual({
      closed: true,
    });
    expect(mockedFetch).toHaveBeenCalledTimes(1);
    expect(mockedFetch).toHaveBeenCalledWith(
      "/api/threads/thread-1/computer/session",
      { method: "DELETE" },
    );
  });

  it("builds the stream URL from the configured Gateway origin", () => {
    config.base = "https://gateway.example";
    expect(computerStreamURL("thread / 1")).toBe(
      "wss://gateway.example/api/threads/thread%20%2F%201/computer/stream",
    );
  });
});
