import { afterEach, expect, rs, test } from "@rstest/core";
import {
  focusManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";

import { usePatchProject, useProject } from "@/core/projects/hooks";
import {
  useProjectMemory,
  useProjectMemoryAction,
} from "@/core/projects/memory";

const mocks = rs.hoisted(() => ({ fetch: rs.fn() }));
rs.mock("@/core/api/fetcher", () => ({ fetch: mocks.fetch }));
rs.mock("@/core/config", () => ({ getBackendBaseURL: () => "" }));
rs.mock("@/core/static-mode", () => ({ isStaticWebsiteOnly: () => false }));

afterEach(() => {
  cleanup();
  focusManager.setFocused(undefined);
  rs.useRealTimers();
  mocks.fetch.mockReset();
});

test("project memory pauses interval polling in background and resumes in foreground", async () => {
  rs.useFakeTimers({
    toFake: [
      "setTimeout",
      "clearTimeout",
      "setInterval",
      "clearInterval",
      "Date",
    ],
  });
  focusManager.setFocused(false);
  mocks.fetch.mockResolvedValue({
    ok: true,
    json: async () => ({ enabled: true, facts: [], max_facts: 30 }),
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  try {
    renderHook(() => useProjectMemory("p1"), { wrapper });
    await act(() => rs.advanceTimersByTimeAsync(1));
    expect(mocks.fetch).toHaveBeenCalledTimes(1);
    await act(() => rs.advanceTimersByTimeAsync(30_000));
    expect(mocks.fetch).toHaveBeenCalledTimes(1);
    await act(async () => {
      focusManager.setFocused(true);
      await rs.advanceTimersByTimeAsync(10_001);
    });
    expect(mocks.fetch.mock.calls.length).toBeGreaterThan(1);
  } finally {
    cleanup();
    client.clear();
  }
});

test("retained rules and pending changes paginate together without duplicate cards", async () => {
  const first = {
    enabled: true,
    facts: [],
    max_facts: 30,
    pending_rule_changes: [{ id: "first-proposal" }],
    retained_rules: [{ id: "active-rule" }],
    next_rules_offset: 30,
  };
  mocks.fetch.mockResolvedValueOnce(Response.json(first)).mockResolvedValueOnce(
    Response.json({
      ...first,
      retained_rules: [{ id: "withdrawn-rule" }],
      next_rules_offset: null,
      pending_rule_changes: [
        { id: "first-proposal" },
        { id: "later-proposal" },
      ],
    }),
  );
  const client = new QueryClient();
  const { result } = renderHook(() => useProjectMemory("p1"), {
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
  try {
    await waitFor(() => expect(result.current.hasNextPage).toBe(true));
    await act(async () => {
      await result.current.fetchNextPage();
    });
    const [url] = mocks.fetch.mock.calls[1] as [string];
    expect(url).toBe("/api/projects/p1/memory?rules_offset=30");
    await waitFor(() => {
      expect(result.current.hasNextPage).toBe(false);
      expect(result.current.data?.retained_rules?.map(({ id }) => id)).toEqual([
        "active-rule",
        "withdrawn-rule",
      ]);
      expect(result.current.data?.pending_rule_changes).toEqual([
        { id: "first-proposal" },
        { id: "later-proposal" },
      ]);
    });
  } finally {
    cleanup();
    client.clear();
  }
});

test("loads a pending-only page and removes an ignored card even if its refetch fails", async () => {
  const memory = { enabled: true, facts: [], max_facts: 30 };
  mocks.fetch
    .mockResolvedValueOnce(
      Response.json({ ...memory, next_proposals_offset: 30 }),
    )
    .mockResolvedValueOnce(
      Response.json({
        ...memory,
        pending_rule_changes: [{ id: "pending-31" }, { id: "pending-32" }],
      }),
    )
    .mockResolvedValueOnce(new Response(null, { status: 204 }))
    .mockRejectedValueOnce(new TypeError("Failed to fetch"));
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const { result } = renderHook(
    () => ({
      memory: useProjectMemory("p1"),
      action: useProjectMemoryAction("p1"),
    }),
    {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    },
  );
  try {
    await waitFor(() => expect(result.current.memory.hasNextPage).toBe(true));
    await act(async () => {
      await result.current.memory.fetchNextPage();
    });
    expect(mocks.fetch.mock.calls[1]?.[0]).toBe(
      "/api/projects/p1/memory?rules_offset=30",
    );
    await waitFor(() =>
      expect(result.current.memory.data?.pending_rule_changes).toHaveLength(2),
    );
    await act(async () => {
      await result.current.action.mutateAsync({
        kind: "ignore",
        proposalId: "pending-31",
      });
    });
    await waitFor(() => {
      expect(result.current.memory.isRefetchError).toBe(true);
      expect(result.current.memory.data?.pending_rule_changes).toEqual([
        { id: "pending-32" },
      ]);
    });
  } finally {
    cleanup();
    client.clear();
  }
});

test("withdrawal forwards the exact evidence and refetches before any further decision", async () => {
  const memory = {
    enabled: true,
    max_facts: 30,
    facts: [],
    retained_rules: [],
  };
  const proposal = {
    id: "change-1",
    fact_id: "rule-1",
    old_content: "Use API v1",
    source_quote: "Withdraw the old API rule.",
    source_thread_id: "t1",
    source_message_seq: 7,
    suggested_text: null,
    effective_on: null,
  };
  mocks.fetch
    .mockResolvedValueOnce(
      Response.json({
        ...memory,
        pending_rule_changes: [proposal],
      }),
    )
    .mockResolvedValueOnce(Response.json(memory))
    .mockResolvedValueOnce(
      Response.json({
        ...memory,
        pending_rule_changes: [],
      }),
    );
  const client = new QueryClient();
  const { result } = renderHook(
    () => ({
      memory: useProjectMemory("p1"),
      action: useProjectMemoryAction("p1"),
    }),
    {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    },
  );
  try {
    await waitFor(() =>
      expect(result.current.memory.data?.pending_rule_changes).toEqual([
        proposal,
      ]),
    );
    await act(async () => {
      await result.current.action.mutateAsync({
        kind: "confirm",
        proposal,
        effectiveOn: "2026-11-24",
      });
    });
    const [url, init] = mocks.fetch.mock.calls[1] as [string, RequestInit];
    expect(url).toBe("/api/projects/p1/memory/rule-1/lifecycle");
    expect(init.method).toBe("PUT");
    expect(JSON.parse(init.body as string)).toEqual({
      operation: "retire",
      proposal_id: "change-1",
      effective_on: "2026-11-24",
      source_thread_id: "t1",
      source_message_seq: 7,
      source_quote: "Withdraw the old API rule.",
    });
    await waitFor(() =>
      expect(result.current.memory.data?.pending_rule_changes).toEqual([]),
    );
  } finally {
    cleanup();
    client.clear();
  }
});

test("a stale save refetches the promoted fact and a reviewed merge updates the editor cache", async () => {
  const project = {
    id: "p1",
    name: "Finance",
    instructions: "",
    presentation: {},
    status: "active",
    created_at: "",
    updated_at: "",
  };
  const promoted = "- Reports exclude tax";
  mocks.fetch
    .mockResolvedValueOnce(Response.json(project))
    .mockResolvedValueOnce(
      Response.json(
        { detail: "Project instructions changed." },
        { status: 409 },
      ),
    )
    .mockResolvedValueOnce(
      Response.json({ ...project, instructions: promoted }),
    );
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const { result } = renderHook(
    () => ({ project: useProject("p1"), patch: usePatchProject() }),
    {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    },
  );
  try {
    await waitFor(() =>
      expect(result.current.project.data?.instructions).toBe(""),
    );
    await act(async () => {
      await expect(
        result.current.patch.mutateAsync({
          projectId: "p1",
          input: { instructions: "Use USD", expected_instructions: "" },
        }),
      ).rejects.toThrow("Project instructions changed.");
    });
    const [, request] = mocks.fetch.mock.calls[1] as [string, RequestInit];
    expect(request.method).toBe("PATCH");
    expect(JSON.parse(request.body as string)).toEqual({
      instructions: "Use USD",
      expected_instructions: "",
    });
    await waitFor(() =>
      expect(result.current.project.data?.instructions).toBe(promoted),
    );

    const merged = `Use USD\n${promoted}`;
    mocks.fetch
      .mockResolvedValueOnce(
        Response.json({ ...project, instructions: merged }),
      )
      .mockRejectedValueOnce(new TypeError("Failed to fetch"));
    await act(async () => {
      await result.current.patch.mutateAsync({
        projectId: "p1",
        input: { instructions: merged, expected_instructions: promoted },
      });
    });
    await waitFor(() =>
      expect(result.current.project.isRefetchError).toBe(true),
    );
    expect(result.current.project.data?.instructions).toBe(merged);
  } finally {
    cleanup();
    client.clear();
  }
});
