import { beforeEach, describe, expect, test, rs } from "@rstest/core";

rs.mock("@/core/api/fetcher", () => ({
  fetch: rs.fn(),
}));

rs.mock("@/core/config", () => ({
  getBackendBaseURL: () => "/backend",
}));

import { fetch as fetcher } from "@/core/api/fetcher";
import { confirmMemoryFact } from "@/core/memory/api";
import type { UserMemory } from "@/core/memory/types";

const mockedFetch = rs.mocked(fetcher);

function emptySection() {
  return { summary: "", updatedAt: "" };
}

function memory(facts: UserMemory["facts"]): UserMemory {
  return {
    version: "1.0",
    revision: 1,
    lastUpdated: "2026-10-15T10:00:00Z",
    user: {
      workContext: emptySection(),
      personalContext: emptySection(),
      topOfMind: emptySection(),
      cognitiveStyle: emptySection(),
    },
    history: {
      recentMonths: emptySection(),
      earlierContext: emptySection(),
      longTermBackground: emptySection(),
    },
    facts,
  };
}

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    statusText: status >= 400 ? "Conflict" : "OK",
    headers: { "Content-Type": "application/json" },
  });
}

beforeEach(() => {
  mockedFetch.mockReset();
});

describe("confirmMemoryFact", () => {
  test("posts the displayed revision and content with the fact id", async () => {
    const confirmed = memory([
      {
        id: "fact_edit",
        content: "Use tabs",
        category: "preference",
        confidence: 0.8,
        createdAt: "2026-03-18T00:00:00Z",
        source: "manual",
        revision: 1,
        lastConfirmedAt: "2026-08-13T12:00:00Z",
        confirmationCount: 1,
      },
    ]);
    mockedFetch.mockResolvedValueOnce(jsonResponse(200, confirmed));

    const result = await confirmMemoryFact("fact_edit", {
      expectedRevision: 1,
      expectedContent: "Use tabs",
    });

    expect(result.facts[0]?.confirmationCount).toBe(1);
    expect(mockedFetch).toHaveBeenCalledTimes(1);
    const [url, init] = mockedFetch.mock.calls[0]!;
    expect(url).toBe("/backend/api/memory/facts/fact_edit/confirm");
    expect(init?.method).toBe("POST");
    expect(JSON.parse(init?.body as string)).toEqual({
      expected_revision: 1,
      expected_content: "Use tabs",
    });
  });

  test("surfaces a 409 without retrying the unseen version", async () => {
    mockedFetch.mockResolvedValue(
      jsonResponse(409, {
        detail: "Memory changed concurrently; reload and retry.",
      }),
    );

    await expect(
      confirmMemoryFact("fact_edit", {
        expectedRevision: 1,
        expectedContent: "Use tabs",
      }),
    ).rejects.toMatchObject({ status: 409 });
    expect(mockedFetch).toHaveBeenCalledTimes(1);
  });
});
