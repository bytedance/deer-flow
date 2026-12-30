import { afterEach, describe, expect, it, rs } from "@rstest/core";
import { NextRequest } from "next/server";

import { POST as postMemoryPath } from "@/app/api/memory/[...path]/route";
import { DELETE as deleteMemory } from "@/app/api/memory/route";

describe("memory API proxy", () => {
  afterEach(() => {
    rs.restoreAllMocks();
    rs.unstubAllEnvs();
    rs.resetModules();
  });

  it("preserves the selected agent on root destructive requests", async () => {
    const fetchMock = rs
      .spyOn(globalThis, "fetch")
      .mockResolvedValue(new Response("{}", { status: 200 }));
    const request = new NextRequest(
      "http://deer-flow.test/api/memory?agent_name=Research-Agent",
      { method: "DELETE" },
    );

    await deleteMemory(request);

    const [target] = fetchMock.mock.calls[0]!;
    expect(target).toBeInstanceOf(URL);
    if (!(target instanceof URL)) {
      throw new Error("Memory proxy target must be a URL");
    }
    expect(target.href).toBe(
      "http://127.0.0.1:8001/api/memory?agent_name=Research-Agent",
    );
  });

  it("preserves the full query string on nested memory requests", async () => {
    const fetchMock = rs
      .spyOn(globalThis, "fetch")
      .mockResolvedValue(new Response("{}", { status: 200 }));
    const request = new NextRequest(
      "http://deer-flow.test/api/memory/import?agent_name=Research-Agent&mode=facts%2Bmetadata",
      {
        method: "POST",
        body: JSON.stringify({ facts: [] }),
      },
    );

    await postMemoryPath(request, {
      params: Promise.resolve({ path: ["import"] }),
    });

    const [target] = fetchMock.mock.calls[0]!;
    expect(target).toBeInstanceOf(URL);
    if (!(target instanceof URL)) {
      throw new Error("Memory proxy target must be a URL");
    }
    expect(target.href).toBe(
      "http://127.0.0.1:8001/api/memory/import?agent_name=Research-Agent&mode=facts%2Bmetadata",
    );
  });

  /**
   * Target the memory proxy requests for one call. The route resolves its base
   * URL at module load, so the env is stubbed before a fresh import.
   */
  async function memoryTarget(internal: string, path?: string[]): Promise<URL> {
    rs.stubEnv("DEER_FLOW_INTERNAL_GATEWAY_BASE_URL", internal);
    rs.stubEnv("NEXT_PUBLIC_BACKEND_BASE_URL", "http://public:9999");
    rs.resetModules();
    const fetchMock = rs
      .spyOn(globalThis, "fetch")
      .mockResolvedValue(new Response("{}", { status: 200 }));

    if (path) {
      const { POST } = await import("@/app/api/memory/[...path]/route");
      await POST(
        new NextRequest(`http://deer-flow.test/api/memory/${path.join("/")}`, {
          method: "POST",
        }),
        { params: Promise.resolve({ path }) },
      );
    } else {
      const { DELETE } = await import("@/app/api/memory/route");
      await DELETE(
        new NextRequest("http://deer-flow.test/api/memory", {
          method: "DELETE",
        }),
      );
    }

    const [target] = fetchMock.mock.calls[0]!;
    if (!(target instanceof URL)) {
      throw new Error("Memory proxy target must be a URL");
    }
    return target;
  }

  it.each([
    ["http://internal:8001", undefined, "http://internal:8001/api/memory"],
    ["   ", undefined, "http://public:9999/api/memory"],
    [
      "http://internal:8001/deerflow",
      ["import"],
      "http://internal:8001/deerflow/api/memory/import",
    ],
  ])(
    "resolves %p under the gateway base directory",
    async (internal, path, expected) => {
      expect((await memoryTarget(internal, path)).href).toBe(expected);
    },
  );
});
