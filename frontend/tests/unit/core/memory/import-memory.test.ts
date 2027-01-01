import { describe, expect, it } from "@rstest/core";

import { normalizeMemoryPayload } from "@/core/memory/import-memory";

import {
  legacyMemoryWithIncompleteFacts,
  legacyMemoryWithoutCognitiveStyle,
} from "./fixtures";

/** Legacy strict guard (pre–normalizeMemoryPayload): required every section to exist. */
function isImportedMemoryStrict(value: unknown): boolean {
  if (typeof value !== "object" || value === null) {
    return false;
  }

  const record = value as Record<string, unknown>;
  if (
    typeof record.version !== "string" ||
    typeof record.lastUpdated !== "string" ||
    typeof record.user !== "object" ||
    record.user === null ||
    typeof record.history !== "object" ||
    record.history === null ||
    !Array.isArray(record.facts)
  ) {
    return false;
  }

  const user = record.user as Record<string, unknown>;
  const history = record.history as Record<string, unknown>;

  function isSection(section: unknown): boolean {
    if (typeof section !== "object" || section === null) {
      return false;
    }
    const s = section as Record<string, unknown>;
    return typeof s.summary === "string" && typeof s.updatedAt === "string";
  }

  return (
    isSection(user.workContext) &&
    isSection(user.personalContext) &&
    isSection(user.topOfMind) &&
    isSection(user.cognitiveStyle) &&
    isSection(history.recentMonths) &&
    isSection(history.earlierContext) &&
    isSection(history.longTermBackground)
  );
}

describe("legacy memory import compatibility (TDD)", () => {
  const legacy = legacyMemoryWithoutCognitiveStyle();

  it("legacy strict guard would reject exports missing cognitiveStyle", () => {
    expect(isImportedMemoryStrict(legacy)).toBe(false);
  });

  it("normalizeMemoryPayload accepts legacy export without cognitiveStyle", () => {
    const result = normalizeMemoryPayload(legacy);

    expect(result).not.toBeNull();
    expect(result!.user.cognitiveStyle).toEqual({
      summary: "",
      updatedAt: "",
    });
    expect(result!.user.workContext.summary).toBe("Works on DeerFlow");
  });

  it("normalizeMemoryPayload preserves existing cognitiveStyle summary", () => {
    const withStyle = {
      ...legacy,
      user: {
        ...legacy.user,
        cognitiveStyle: {
          summary: "Conclusions first, then details.",
          updatedAt: "2026-02-01T00:00:00Z",
        },
      },
    };

    const result = normalizeMemoryPayload(withStyle);

    expect(result).not.toBeNull();
    expect(result!.user.cognitiveStyle.summary).toBe(
      "Conclusions first, then details.",
    );
  });

  it("normalizeMemoryPayload returns null for non-object payloads", () => {
    expect(normalizeMemoryPayload(null)).toBeNull();
    expect(normalizeMemoryPayload("not-json")).toBeNull();
    expect(normalizeMemoryPayload({})).toBeNull();
  });

  it('rejects the truncated import envelope {"facts": []}', () => {
    expect(normalizeMemoryPayload({ facts: [] })).toBeNull();
  });

  it("rejects imports with missing or malformed metadata", () => {
    const valid = legacyMemoryWithoutCognitiveStyle();

    expect(
      normalizeMemoryPayload({
        user: valid.user,
        history: valid.history,
        facts: valid.facts,
      }),
    ).toBeNull();
    expect(normalizeMemoryPayload({ ...valid, version: 1 })).toBeNull();
    expect(normalizeMemoryPayload({ ...valid, lastUpdated: null })).toBeNull();
  });

  it("rejects imports with missing or non-record user/history envelopes", () => {
    const valid = legacyMemoryWithoutCognitiveStyle();

    expect(normalizeMemoryPayload({ ...valid, user: undefined })).toBeNull();
    expect(normalizeMemoryPayload({ ...valid, history: undefined })).toBeNull();
    expect(
      normalizeMemoryPayload({ ...valid, user: "not-an-object" }),
    ).toBeNull();
    expect(normalizeMemoryPayload({ ...valid, history: 123 })).toBeNull();
    expect(normalizeMemoryPayload({ ...valid, user: [] })).toBeNull();
    expect(normalizeMemoryPayload({ ...valid, history: [] })).toBeNull();
  });

  it("normalizeMemoryPayload fills missing user sections like backend normalize", () => {
    const partial = {
      version: "1.0",
      lastUpdated: "",
      user: {
        workContext: { summary: "only work", updatedAt: "" },
      },
      history: {},
      facts: [],
    };

    const result = normalizeMemoryPayload(partial);

    expect(result).not.toBeNull();
    expect(result!.user.workContext.summary).toBe("only work");
    expect(result!.user.personalContext).toEqual({
      summary: "",
      updatedAt: "",
    });
    expect(result!.user.topOfMind).toEqual({ summary: "", updatedAt: "" });
    expect(result!.user.cognitiveStyle).toEqual({
      summary: "",
      updatedAt: "",
    });
    expect(result!.history.recentMonths).toEqual({
      summary: "",
      updatedAt: "",
    });
  });

  it("normalizes legacy facts that are missing generated metadata", () => {
    const result = normalizeMemoryPayload(legacyMemoryWithIncompleteFacts());

    expect(result).not.toBeNull();
    expect(result!.facts).toHaveLength(1);
    expect(result!.facts[0]!.id).toMatch(/^fact_/);
    expect(result!.facts[0]).toMatchObject({
      content: "User prefers conclusions first.",
      category: "cognitive",
      confidence: 0.5,
      createdAt: "",
      source: "unknown",
    });
  });

  it("rejects imports containing facts without usable content", () => {
    const invalid = {
      ...legacyMemoryWithoutCognitiveStyle(),
      facts: [{ category: "context" }],
    };

    expect(normalizeMemoryPayload(invalid)).toBeNull();
  });

  it("preserves unknown fields on the strict import path", () => {
    const futureExport = {
      version: "1.0",
      revision: 4,
      lastUpdated: "2026-07-01T00:00:00Z",
      display: { title: "Memory export" },
      data: { future: true },
      user: {
        workContext: {
          summary: "Works on DeerFlow",
          updatedAt: "2026-06-01T00:00:00Z",
          confidence: 0.8,
        },
        providerState: { loaded: true },
      },
      history: {
        timeline: { entries: ["2026-06"] },
      },
      facts: [
        {
          content: "User prefers conclusions first.",
          category: "cognitive",
          topics: ["communication"],
          lastConfirmedAt: "2026-08-13T12:00:00Z",
          confirmationCount: 2,
        },
      ],
    };

    const result = normalizeMemoryPayload(futureExport);

    expect(result).not.toBeNull();
    expect(result!.revision).toBe(4);
    expect(result).toMatchObject({
      display: { title: "Memory export" },
      data: { future: true },
    });
    expect(result!.user).toMatchObject({
      providerState: { loaded: true },
      workContext: { confidence: 0.8 },
    });
    expect(result!.history).toMatchObject({
      timeline: { entries: ["2026-06"] },
    });
    expect(result!.facts[0]).toMatchObject({
      topics: ["communication"],
      lastConfirmedAt: "2026-08-13T12:00:00Z",
      confirmationCount: 2,
    });
    expect(result!.user.cognitiveStyle).toEqual({
      summary: "",
      updatedAt: "",
    });
  });
});

describe("legacy fact metadata parity", () => {
  it.each([
    [undefined, 0.5],
    [null, 0.5],
    [true, 0.5],
    ["invalid", 0.5],
    [NaN, 0.5],
    [Infinity, 0.5],
    [0, 0],
    [-1, 0],
    [2, 1],
    ["0.8", 0.8],
  ])("normalizes confidence %s to %s", (confidence, expected) => {
    const result = normalizeMemoryPayload({
      ...legacyMemoryWithoutCognitiveStyle(),
      facts: [
        {
          id: "legacy",
          content: "  Keep conclusions first.  ",
          confidence,
          source: "  ",
        },
      ],
    });
    expect(result!.facts[0]).toMatchObject({
      confidence: expected,
      content: "Keep conclusions first.",
      source: "unknown",
    });
  });
});
