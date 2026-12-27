import { beforeEach, describe, expect, rs, test } from "@rstest/core";

rs.mock("@/core/api/fetcher", () => ({
  fetch: rs.fn(),
}));

rs.mock("@/core/config", () => ({
  getBackendBaseURL: () => "/backend",
}));

import { fetch as fetcher } from "@/core/api/fetcher";
import { fetchSubtaskSteps } from "@/core/tasks/api";

const mockedFetch = rs.mocked(fetcher);

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    statusText: status >= 400 ? "Error" : "OK",
    headers: { "Content-Type": "application/json" },
  });
}

function stepEvent(
  seq: number,
  messageIndex: number,
  toolName: string,
  dispatchId?: string,
) {
  return {
    event_type: "subagent.step",
    seq,
    content: {
      task_id: "A",
      message_index: messageIndex,
      kind: "tool",
      text: "",
      tool_name: toolName,
    },
    metadata: {
      task_id: "A",
      message_index: messageIndex,
      dispatch_message_id: dispatchId,
    },
  };
}

beforeEach(() => {
  mockedFetch.mockReset();
});

describe("fetchSubtaskSteps", () => {
  test("scopes the request to the task and only fetches subagent.step", async () => {
    mockedFetch.mockResolvedValueOnce(jsonResponse(200, []));

    await fetchSubtaskSteps("thread 1", "run/1", "task-A");

    const url = mockedFetch.mock.calls[0]![0] as string;
    expect(url).toContain(
      "/backend/api/threads/thread%201/runs/run%2F1/events",
    );
    expect(url).toContain("task_id=task-A");
    expect(url).toContain("event_types=subagent.step");
    expect(url).toContain("limit=");
    expect(url).not.toContain("after_seq");
  });

  test("pages forward with after_seq until a short page, accumulating in order", async () => {
    const dispatchMessageId = "turn 'A' & ?#1";
    const event = (seq: number, tool: string) =>
      stepEvent(seq, seq - 10, tool, dispatchMessageId);
    mockedFetch
      .mockResolvedValueOnce(
        jsonResponse(200, [event(10, "web_search"), event(11, "read_file")]),
      )
      .mockResolvedValueOnce(jsonResponse(200, [event(12, "bash")]));

    const steps = await fetchSubtaskSteps("t", "r", "A", {
      pageSize: 2,
      dispatchMessageId,
    });

    expect(steps.map((s) => s.message_index)).toEqual([0, 1, 2]);
    expect(steps.map((s) => s.tool_name)).toEqual([
      "web_search",
      "read_file",
      "bash",
    ]);
    expect(mockedFetch).toHaveBeenCalledTimes(2);
    for (const [url] of mockedFetch.mock.calls) {
      const params = new URL(url as string, "http://test").searchParams;
      expect(params.get("dispatch_message_id")).toBe(dispatchMessageId);
    }
    expect(mockedFetch.mock.calls[0]![0] as string).not.toContain("after_seq");
    expect(mockedFetch.mock.calls[1]![0] as string).toContain("after_seq=11");
  });

  test.each([200, 501])(
    "only retries an empty or unsupported scoped read for a proven unique call (%s)",
    async (status) => {
      mockedFetch
        .mockResolvedValueOnce(jsonResponse(status, []))
        .mockResolvedValueOnce(jsonResponse(status, []))
        .mockResolvedValueOnce(
          jsonResponse(200, [stepEvent(1, 1, "read_file")]),
        );
      const scope = { dispatchMessageId: "second" };
      expect(await fetchSubtaskSteps("t", "r", "A", scope)).toEqual([]);
      expect(mockedFetch).toHaveBeenCalledTimes(1);
      const legacy = await fetchSubtaskSteps("t", "r", "A", {
        ...scope,
        allowLegacy: true,
      });
      expect(legacy.map((step) => step.tool_name)).toEqual(["read_file"]);
      expect(mockedFetch.mock.calls[2]![0]).not.toContain(
        "dispatch_message_id",
      );
    },
  );

  test("ignores conflicting and untagged steps when an older server returns mixed dispatches", async () => {
    const conflict = stepEvent(4, 4, "conflict", "first");
    mockedFetch.mockResolvedValueOnce(
      jsonResponse(200, [
        stepEvent(1, 2, "earlier", "first"),
        stepEvent(2, 1, "current", "second"),
        stepEvent(3, 3, "legacy"),
        {
          ...conflict,
          content: { ...conflict.content, dispatch_message_id: "second" },
        },
      ]),
    );
    const steps = await fetchSubtaskSteps("t", "r", "A", {
      dispatchMessageId: "second",
      allowLegacy: true,
    });
    expect(steps.map((step) => step.tool_name)).toEqual(["current"]);
  });

  test("stops after a single page when it is shorter than the page size", async () => {
    mockedFetch.mockResolvedValueOnce(
      jsonResponse(200, [stepEvent(10, 0, "web_search")]),
    );

    const steps = await fetchSubtaskSteps("t", "r", "A", 500);

    expect(steps).toHaveLength(1);
    expect(mockedFetch).toHaveBeenCalledTimes(1);
  });

  test("stops and keeps the accumulated prefix when a full page does not advance the cursor", async () => {
    mockedFetch.mockImplementation(() =>
      Promise.resolve(
        jsonResponse(200, [
          stepEvent(10, 0, "web_search"),
          stepEvent(11, 1, "read_file"),
        ]),
      ),
    );

    const steps = await fetchSubtaskSteps("t", "r", "A", 2);

    // The repeated page is dropped instead of being re-requested up to the
    // 100-page bound, and the valid first page still reaches the caller.
    expect(steps.map((s) => s.message_index)).toEqual([0, 1]);
    expect(mockedFetch).toHaveBeenCalledTimes(2);
  });

  test.each([12, 13])(
    "keeps all prior pages when a later full page ends at non-advancing seq %s",
    async (lastSeq) => {
      mockedFetch
        .mockResolvedValueOnce(
          jsonResponse(200, [
            stepEvent(10, 0, "web_search"),
            stepEvent(11, 1, "read_file"),
          ]),
        )
        .mockResolvedValueOnce(
          jsonResponse(200, [
            stepEvent(12, 2, "bash"),
            stepEvent(13, 3, "write_file"),
          ]),
        )
        .mockImplementation(() =>
          Promise.resolve(
            jsonResponse(200, [
              stepEvent(lastSeq - 1, 4, "web_search"),
              stepEvent(lastSeq, 5, "read_file"),
            ]),
          ),
        );

      const steps = await fetchSubtaskSteps("t", "r", "A", 2);

      expect(steps.map((s) => s.message_index)).toEqual([0, 1, 2, 3]);
      expect(mockedFetch).toHaveBeenCalledTimes(3);
      expect(mockedFetch.mock.calls[1]![0] as string).toContain("after_seq=11");
      expect(mockedFetch.mock.calls[2]![0] as string).toContain("after_seq=13");
    },
  );

  test("throws when a page request fails", async () => {
    mockedFetch.mockResolvedValueOnce(jsonResponse(500, { detail: "boom" }));

    await expect(fetchSubtaskSteps("t", "r", "A")).rejects.toThrow();
  });
});
