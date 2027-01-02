import { afterEach, expect, test, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { toast } from "sonner";

import { MemorySettingsPage } from "@/components/workspace/settings/memory-settings-page";
import { GatewayApiError } from "@/core/api/errors";
import { enUS } from "@/core/i18n/locales/en-US";
import * as api from "@/core/memory/api";
import type { UserMemory } from "@/core/memory/types";

rs.mock("@/core/i18n/hooks", () => ({ useI18n: () => ({ t: enUS }) }));
rs.mock("sonner", () => ({ toast: { success: rs.fn(), error: rs.fn() } }));
rs.mock("next/link", () => ({
  default: ({ children, href }: { children: ReactNode; href: string }) => (
    <a href={href}>{children}</a>
  ),
}));
rs.mock("@/core/streamdown/components", () => ({
  SafeStreamdown: ({ children }: { children?: ReactNode }) => (
    <div>{children}</div>
  ),
  toStreamdownComponents: () => ({}),
}));
rs.mock("@/core/streamdown/plugins", () => ({ streamdownPlugins: {} }));
rs.mock("@/core/memory/api", () => ({
  loadMemory: rs.fn(),
  clearMemory: rs.fn(),
  confirmMemoryFact: rs.fn(),
  createMemoryFact: rs.fn(),
  deleteMemoryFact: rs.fn(),
  exportMemory: rs.fn(),
  importMemory: rs.fn(),
  updateMemoryFact: rs.fn(),
}));

const clients: QueryClient[] = [];

afterEach(() => {
  cleanup();
  for (const client of clients.splice(0)) client.clear();
  rs.resetAllMocks();
});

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

function mount() {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  clients.push(client);
  render(
    <QueryClientProvider client={client}>
      <MemorySettingsPage />
    </QueryClientProvider>,
  );
  return client;
}

test("renders a Confirm control next to Edit/Delete and shows confirmation metadata", async () => {
  rs.mocked(api.loadMemory).mockResolvedValue(
    memory([
      {
        id: "fact_confirmed",
        content: "User prefers concise reviews",
        category: "preference",
        confidence: 0.8,
        createdAt: "2026-03-20T00:00:00Z",
        source: "manual",
        lastConfirmedAt: "2026-08-13T12:00:00Z",
        confirmationCount: 3,
      },
      {
        id: "fact_unconfirmed",
        content: "User is evaluating a new editor",
        category: "context",
        confidence: 0.6,
        createdAt: "2026-03-21T00:00:00Z",
        source: "manual",
      },
    ]),
  );

  mount();

  await screen.findByText("User prefers concise reviews");

  const confirmButtons = screen.getAllByRole("button", {
    name: enUS.settings.memory.confirmFact,
  });
  expect(confirmButtons).toHaveLength(2);
  expect(
    screen.getAllByRole("button", { name: enUS.common.edit }),
  ).toHaveLength(2);
  expect(
    screen.getAllByRole("button", { name: enUS.common.delete }),
  ).toHaveLength(2);

  const confirmedCard = screen
    .getByText("User prefers concise reviews")
    .closest(".rounded-md");
  expect(confirmedCard).not.toBeNull();
  expect(
    within(confirmedCard as HTMLElement).getByText(/Confirmed/),
  ).toBeTruthy();
  expect(
    within(confirmedCard as HTMLElement).getByText(/Confirmations/),
  ).toBeTruthy();
  expect(within(confirmedCard as HTMLElement).getByText("3")).toBeTruthy();

  const unconfirmedCard = screen
    .getByText("User is evaluating a new editor")
    .closest(".rounded-md");
  expect(unconfirmedCard).not.toBeNull();
  expect(
    within(unconfirmedCard as HTMLElement).queryByText(/Confirmed/),
  ).toBeNull();
  expect(
    within(unconfirmedCard as HTMLElement).queryByText(/Confirmations/),
  ).toBeNull();
});

test("clicking Confirm posts the fact id and refreshes confirmation status", async () => {
  const before = memory([
    {
      id: "fact_edit",
      content: "User prefers tabs",
      category: "preference",
      confidence: 0.8,
      createdAt: "2026-03-18T00:00:00Z",
      source: "manual",
      revision: 1,
    },
  ]);
  const after = memory([
    {
      ...before.facts[0]!,
      lastConfirmedAt: "2026-08-13T12:00:00Z",
      confirmationCount: 1,
    },
  ]);
  rs.mocked(api.loadMemory).mockResolvedValue(before);
  rs.mocked(api.confirmMemoryFact).mockResolvedValue(after);

  mount();
  await screen.findByText("User prefers tabs");
  expect(screen.queryByText(enUS.settings.memory.factConfirmed)).toBeNull();

  fireEvent.click(
    screen.getByRole("button", { name: enUS.settings.memory.confirmFact }),
  );

  await waitFor(() => {
    expect(api.confirmMemoryFact).toHaveBeenCalledWith("fact_edit", {
      expectedRevision: 1,
      expectedContent: "User prefers tabs",
    });
  });
  await screen.findByText(/Confirmed/);
  expect(screen.getByText(/Confirmations/)).toBeTruthy();
  expect(screen.getByText("1")).toBeTruthy();
});

test("a stale confirm refreshes the fact and does not retry the unseen version", async () => {
  const before = memory([
    {
      id: "fact_edit",
      content: "Use tabs",
      category: "preference",
      confidence: 0.8,
      createdAt: "2026-03-18T00:00:00Z",
      source: "manual",
      revision: 1,
      lastConfirmedAt: "2026-03-19T00:00:00Z",
      confirmationCount: 1,
    },
  ]);
  const refreshed = memory([
    {
      id: "fact_edit",
      content: "Use spaces",
      category: "preference",
      confidence: 0.8,
      createdAt: "2026-03-18T00:00:00Z",
      source: "manual",
      revision: 2,
    },
  ]);
  rs.mocked(api.loadMemory)
    .mockResolvedValueOnce(before)
    .mockResolvedValue(refreshed);
  rs.mocked(api.confirmMemoryFact).mockRejectedValue(
    new GatewayApiError({
      message: "Memory changed concurrently; reload and retry.",
      status: 409,
      code: null,
      params: {},
      rawMessage: "Memory changed concurrently; reload and retry.",
    }),
  );

  mount();
  await screen.findByText("Use tabs");
  expect(screen.getByText(/Confirmed/)).toBeTruthy();

  fireEvent.click(
    screen.getByRole("button", { name: enUS.settings.memory.confirmFact }),
  );

  await waitFor(() => {
    expect(api.confirmMemoryFact).toHaveBeenCalledTimes(1);
  });
  expect(api.confirmMemoryFact).toHaveBeenCalledWith("fact_edit", {
    expectedRevision: 1,
    expectedContent: "Use tabs",
  });
  await screen.findByText("Use spaces");
  expect(screen.queryByText(/Confirmed/)).toBeNull();
  await waitFor(() => {
    expect(toast.error).toHaveBeenCalledWith(
      enUS.settings.memory.confirmFactStale,
    );
  });
  expect(api.confirmMemoryFact).toHaveBeenCalledTimes(1);
  expect(
    screen.queryByText(enUS.settings.memory.confirmFactSuccess),
  ).toBeNull();
});
