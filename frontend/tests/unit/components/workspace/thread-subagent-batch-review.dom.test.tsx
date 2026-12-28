import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";

const mocks = rs.hoisted(() => ({ fetch: rs.fn(), workerRunning: false }));
rs.mock("@/core/api/fetcher", () => ({ fetch: mocks.fetch }));
rs.mock("@/core/config", () => ({ getBackendBaseURL: () => "" }));
rs.mock("@/core/features", () => ({
  useSubagentBatchesCapability: () => ({
    repositoryAvailable: true,
    workerRunning: mocks.workerRunning,
    maxRunning: 3,
    isLoading: false,
  }),
}));

import { ThreadSubagentBatches } from "@/components/workspace/thread-subagent-batches";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import { zhCN } from "@/core/i18n/locales/zh-CN";
import type {
  SubagentBatch,
  SubagentBatchItem,
  SubagentBatchItemDetail,
} from "@/core/subagent-batches";
import { subagentBatchItemsKey } from "@/core/subagent-batches/hooks";

const translations = { "en-US": enUS, "zh-CN": zhCN };
const BATCH_URL = "/api/threads/thread-1/subagent-batches";
const ITEMS_URL = `${BATCH_URL}/batch-1/items`;
const DETAIL_URL = `${ITEMS_URL}/0`;
const itemsKey = subagentBatchItemsKey("thread-1", "batch-1");
const fetchItemPage =
  rs.fn<
    (
      offset: string | null,
      limit: string | null,
    ) => Response | Promise<Response>
  >();
const SOURCE_ID = "0123456789abcdef0123456789abcdef-1";
const SECOND_SOURCE_ID = "0123456789abcdef0123456789abcdef-2";
const clients: QueryClient[] = [];
const noLocaleChange = () => undefined;
let detail: SubagentBatchItemDetail;
let compactItem: SubagentBatchItem;
let currentBatch: SubagentBatch;

const batch: SubagentBatch = {
  id: "batch-1",
  title: "Stored batch",
  subagent_type: "general-purpose",
  status: "running",
  total_items: 1,
  max_live_items: 1,
  max_running_items: 1,
  max_attempts: 3,
  counts: {
    pending: 0,
    queued: 0,
    leased: 0,
    running: 1,
    succeeded: 0,
    failed: 0,
    cancelled: 0,
  },
  created_at: "2026-10-17T00:00:00Z",
  updated_at: "2026-10-17T00:00:00Z",
  completed_at: null,
};
const item: SubagentBatchItem = {
  id: "item-1",
  batch_id: batch.id,
  item_key: "record-1",
  position: 0,
  status: "running",
  attempt: 1,
  model_name: "model-a",
  result_preview: null,
  result_truncated: false,
  error: null,
  stop_reason: null,
  token_usage: null,
  started_at: null,
  completed_at: null,
  created_at: batch.created_at,
  updated_at: batch.updated_at,
};

beforeEach(() => {
  mocks.workerRunning = false;
  compactItem = { ...item };
  currentBatch = { ...batch, counts: { ...batch.counts } };
  detail = {
    ...item,
    status: "succeeded",
    report: "Stored report",
    report_truncated: false,
    acceptance_criteria: null,
    acceptance_verdict: null,
    evidence: {
      version: 1,
      omitted_count: 0,
      sources: [
        {
          id: SOURCE_ID,
          provider: "ragflow",
          dataset_id: "dataset-1",
          document_id: "document-1",
          chunk_id: "chunk-1",
          dataset_name: "Private KB",
          document_name: "shared.pdf",
          text: "First captured excerpt",
          pages: [2],
          truncated: false,
        },
      ],
    },
  };
  fetchItemPage.mockReset();
  fetchItemPage.mockImplementation(() => Response.json([compactItem]));
  mocks.fetch.mockImplementation(async (input: string, init?: RequestInit) => {
    const { pathname: path, searchParams } = new URL(input, "http://test");
    if (path === ITEMS_URL)
      return fetchItemPage(
        searchParams.get("offset"),
        searchParams.get("limit"),
      );
    if (path === `${BATCH_URL}/${batch.id}/pause` && init?.method === "POST") {
      currentBatch = { ...currentBatch, status: "paused" };
      return Response.json(currentBatch);
    }
    if (path === BATCH_URL) return Response.json([currentBatch]);
    if (path === DETAIL_URL) return Response.json(detail);
    throw new Error(`Unexpected HTTP request: ${input}`);
  });
});
afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
  mocks.fetch.mockReset();
});

async function openItems(locale: keyof typeof translations = "en-US") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  clients.push(client);
  render(
    <QueryClientProvider client={client}>
      <I18nContext.Provider
        value={{ locale, setLocale: noLocaleChange, t: translations[locale] }}
      >
        <ThreadSubagentBatches threadId="thread-1" />
      </I18nContext.Provider>
    </QueryClientProvider>,
  );
  const t = translations[locale].subagentBatches;
  fireEvent.click(await screen.findByRole("button", { name: t.label }));
  fireEvent.click(await screen.findByRole("button", { name: t.viewItems }));
  return t;
}
async function openReview(locale: keyof typeof translations = "en-US") {
  const t = await openItems(locale);
  expect(detailRequests()).toBe(0);
  fireEvent.click(await screen.findByRole("button", { name: t.viewResult }));
  await waitFor(() => expect(detailRequests()).toBe(1));
  return t;
}
function refreshItems() {
  return act(() =>
    clients[0]!.refetchQueries({ queryKey: itemsKey, exact: true }),
  );
}
function detailRequests() {
  return mocks.fetch.mock.calls.filter(
    ([input]) => String(input) === DETAIL_URL,
  ).length;
}

// Keep the component, query hooks, report renderer and citation dialogs real.
// Only the HTTP boundary and unrelated worker capability are replaced.
describe("stored batch result review", () => {
  it.each([
    [
      "en-US",
      "Outcome unknown",
      "1 outcome unknown",
      "The operation may have taken effect before its result was saved. It will not be retried automatically; dependent items remain blocked.",
      "Follow-up is waiting for unknown outcomes to be resolved.",
    ],
    [
      "zh-CN",
      "结果未知",
      "1 项结果未知",
      "操作可能已生效，但结果尚未保存。系统不会自动重试，依赖该条目的任务将继续等待。",
      "存在结果未知的条目，后续工作将继续等待。",
    ],
  ] as const)(
    "shows an unknown outcome without retry or completed progress in %s",
    async (locale, label, count, explanation, followUp) => {
      mocks.workerRunning = true;
      currentBatch = {
        ...currentBatch,
        total_items: 2,
        recovery_policy: "conservative",
        continuation_status: "pending",
        counts: {
          ...currentBatch.counts,
          running: 0,
          pending: 1,
          outcome_unknown: 1,
        },
      };
      compactItem = {
        ...item,
        status: "outcome_unknown",
        error: "Execution outcome is unknown",
      };
      const diagnostic =
        'Lease expired after dispatch: <img src=x onerror="alert(1)">';
      const attemptId = "attempt-for-operator-lookup";
      detail = {
        ...detail,
        ...compactItem,
        error: diagnostic,
        attempt_id: attemptId,
        report: null,
        evidence: null,
      };
      const t = await openReview(locale);
      const dialog = screen.getByRole("dialog", { name: t.resultTitle });
      expect(screen.getByText(count)).toBeDefined();
      expect(screen.getByText(t.progress(0, 2))).toBeDefined();
      expect(screen.getByText(followUp)).toBeDefined();
      expect(screen.queryByText(t.followUpPending)).toBeNull();
      expect(await within(dialog).findByText(label)).toBeDefined();
      expect(within(dialog).getByText(explanation)).toBeDefined();
      expect(
        within(dialog).getByText(
          locale === "en-US" ? "Error details" : "错误详情",
        ),
      ).toBeDefined();
      expect(within(dialog).getByText(diagnostic)).toBeDefined();
      expect(within(dialog).queryByRole("img")).toBeNull();
      expect(
        within(dialog).getByText(
          locale === "en-US" ? "Attempt ID" : "执行尝试 ID",
        ),
      ).toBeDefined();
      expect(within(dialog).getByText(attemptId)).toBeDefined();
      expect(screen.queryByText("outcome_unknown")).toBeNull();
      expect(screen.queryByText("Execution outcome is unknown")).toBeNull();
      expect(
        screen.queryByRole("button", { name: t.retryItem, hidden: true }),
      ).toBeNull();
    },
  );

  it("keeps the unknown outcome explanation when diagnostic fields are absent", async () => {
    compactItem = { ...item, status: "outcome_unknown" };
    detail = { ...detail, ...compactItem, attempt_id: null, error: null };
    const t = await openReview();
    const dialog = screen.getByRole("dialog", { name: t.resultTitle });
    expect(await within(dialog).findByText(t.outcomeUnknownHint)).toBeDefined();
    expect(within(dialog).queryByText("Error details")).toBeNull();
    expect(within(dialog).queryByText("Attempt ID")).toBeNull();
  });

  it("refreshes an open terminal detail after an external retry and completion", async () => {
    compactItem = { ...item, status: "failed", error: "Previous failure" };
    detail = {
      ...detail,
      status: "failed",
      report: "Previous attempt",
      error: "Previous failure",
    };
    const t = await openReview();
    expect(await screen.findByText("Previous attempt")).toBeDefined();

    compactItem = {
      ...compactItem,
      status: "running",
      attempt: 2,
      updated_at: "2026-10-17T00:02:00Z",
      error: null,
    };
    detail = { ...detail, ...compactItem, report: null, evidence: null };
    await refreshItems();
    expect(await screen.findByText(t.noReport)).toBeDefined();
    expect(screen.queryByText("Previous attempt")).toBeNull();

    compactItem = {
      ...compactItem,
      status: "succeeded",
      updated_at: "2026-10-17T00:03:00Z",
      result_preview: "Retried report",
    };
    detail = { ...detail, ...compactItem, report: "**Retried report**" };
    await refreshItems();
    expect(
      await within(
        screen.getByRole("dialog", { name: t.resultTitle }),
      ).findByText("Retried report"),
    ).toBeDefined();
    const completedRequests = detailRequests();
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 2200));
    });
    expect(detailRequests()).toBe(completedRequests);
  }, 10000);

  it("refreshes an open running detail, then stops polling on its own terminal response", async () => {
    mocks.workerRunning = true;
    detail = { ...detail, status: "running", report: null, evidence: null };
    const t = await openReview();
    expect(await screen.findByText(t.noReport)).toBeDefined();
    detail = { ...detail, status: "succeeded", report: "**Completed report**" };
    await screen.findByText("Completed report", {}, { timeout: 5000 });
    // The compact list deliberately remains running; only the detail is terminal.
    const completedRequests = detailRequests();
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 2200));
    });
    expect(detailRequests()).toBe(completedRequests);
  }, 10000);

  it("stops polling a nonterminal detail when its dialog closes", async () => {
    detail = { ...detail, status: "running", report: null, evidence: null };
    const t = await openReview();
    expect(await screen.findByText(t.noReport)).toBeDefined();
    fireEvent.keyDown(screen.getByRole("dialog", { name: t.resultTitle }), {
      key: "Escape",
    });
    await waitFor(() =>
      expect(screen.queryByRole("dialog", { name: t.resultTitle })).toBeNull(),
    );
    const closedRequests = detailRequests();
    compactItem = {
      ...compactItem,
      attempt: 2,
      updated_at: "2026-10-17T00:02:00Z",
    };
    await refreshItems();
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 2200));
    });
    expect(detailRequests()).toBe(closedRequests);
  });

  it("opens the matching stored excerpt for a report citation without fetching a provider", async () => {
    const first = detail.evidence!.sources[0]!;
    detail = {
      ...detail,
      report: `A cited claim [citation:2](#knowledge-${SECOND_SOURCE_ID}).`,
      evidence: {
        version: 1,
        omitted_count: 0,
        sources: [
          first,
          {
            ...first,
            id: SECOND_SOURCE_ID,
            chunk_id: "chunk-2",
            text: "Second captured excerpt <script>untrusted()</script>",
            pages: [7],
          },
        ],
      },
    };
    await openReview();
    fireEvent.click(
      await screen.findByRole("button", { name: "View source: shared.pdf" }),
    );
    const source = await screen.findByRole("dialog", { name: "shared.pdf" });
    expect(source.textContent).toContain(
      "Second captured excerpt <script>untrusted()</script>",
    );
    expect(source.textContent).not.toContain("First captured excerpt");
    expect(source.textContent).toContain("Pages 7");
    expect(source.querySelector("script")).toBeNull();
    expect(detailRequests()).toBe(1);
  });

  for (const locale of ["en-US", "zh-CN"] as const) {
    it(`shows omitted evidence even with no retained sources in ${locale}`, async () => {
      detail.evidence = { version: 1, sources: [], omitted_count: 3 };
      const t = await openReview(locale);
      expect(await screen.findByText(t.noEvidence)).toBeDefined();
      expect(screen.getByText(t.omittedEvidence(3))).toBeDefined();
    });
    it(`localizes the captured page label in ${locale}`, async () => {
      const t = await openReview(locale);
      expect(await screen.findByText(`${t.pagesLabel}: 2`)).toBeDefined();
    });
  }
});

describe("cached batch items", () => {
  function unavailable(detail: string) {
    return Response.json({ detail }, { status: 503 });
  }

  function clickTwiceBeforeRender(button: HTMLElement) {
    act(() => {
      button.click();
      button.click();
    });
  }

  const rows = Object.freeze(
    Array.from({ length: 101 }, (_, position) =>
      Object.freeze({
        ...item,
        id: "item-" + position,
        item_key: "record-" + position,
        position,
        status: "succeeded",
        completed_at: batch.updated_at,
      }),
    ),
  );

  function pendingPage() {
    let resolve!: (response: Response) => void;
    const promise = new Promise<Response>((done) => {
      resolve = done;
    });
    return { promise, resolve };
  }

  it("coalesces rapid clicks and retries a failed page without losing rows", async () => {
    currentBatch = {
      ...batch,
      status: "completed",
      total_items: rows.length,
      completed_at: batch.updated_at,
      counts: { ...batch.counts, running: 0, succeeded: rows.length },
    };
    const failed = pendingPage();
    const retried = pendingPage();
    fetchItemPage
      .mockReturnValueOnce(Response.json(rows.slice(0, 100)))
      .mockReturnValueOnce(failed.promise)
      .mockReturnValueOnce(retried.promise);
    await openItems();
    const more = await screen.findByRole("button", {
      name: enUS.common.loadMore,
    });
    clickTwiceBeforeRender(more);
    await waitFor(() => expect(more).toHaveProperty("disabled", true));
    fireEvent.click(more);
    expect(fetchItemPage).toHaveBeenCalledTimes(2);

    failed.resolve(unavailable("Page unavailable"));
    expect((await screen.findByRole("alert")).textContent).toContain(
      enUS.subagentBatches.moreItemsFailed + ": Page unavailable",
    );
    expect(screen.getByText("record-0")).toBeDefined();
    const retry = screen.getByRole("button", { name: enUS.common.loadMore });
    clickTwiceBeforeRender(retry);
    await waitFor(() => expect(retry).toHaveProperty("disabled", true));
    fireEvent.click(retry);
    retried.resolve(Response.json(rows.slice(100)));
    await screen.findByText("record-100");
    expect(fetchItemPage.mock.calls).toEqual([
      ["0", "100"],
      ["100", "100"],
      ["100", "100"],
    ]);
    expect(screen.getAllByTitle(/^record-\d+$/).map((el) => el.title)).toEqual(
      rows.map((row) => row.item_key),
    );
    expect(screen.queryByRole("alert")).toBeNull();
    expect(
      screen.queryByRole("button", { name: enUS.common.loadMore }),
    ).toBeNull();
  });

  it("does not relabel a previous failure while switching request direction", async () => {
    const refresh = pendingPage();
    const next = pendingPage();
    fetchItemPage
      .mockReturnValueOnce(Response.json(rows.slice(0, 100)))
      .mockReturnValueOnce(unavailable("Page unavailable"))
      .mockReturnValueOnce(refresh.promise)
      .mockReturnValueOnce(next.promise);
    const t = await openItems();
    const more = await screen.findByRole("button", {
      name: enUS.common.loadMore,
    });
    fireEvent.click(more);
    await screen.findByText(t.moreItemsFailed + ": Page unavailable");

    act(() => {
      void clients[0]!.refetchQueries({ queryKey: itemsKey, exact: true });
    });
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    refresh.resolve(unavailable("Refresh unavailable"));
    await screen.findByText(t.refreshFailed + ": Refresh unavailable");

    fireEvent.click(more);
    await waitFor(() => expect(more).toHaveProperty("disabled", true));
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    next.resolve(Response.json(rows.slice(100)));
    await screen.findByText("record-100");
    expect(screen.getByText("record-0")).toBeDefined();
  });

  it("keeps Load more disabled during a pause refresh that interrupts pagination", async () => {
    mocks.workerRunning = true;
    const firstPage = rows.slice(0, 100);
    const lastPage = [{ ...rows[100]!, status: "running", completed_at: null }];
    currentBatch = {
      ...batch,
      total_items: rows.length,
      counts: { ...batch.counts, succeeded: firstPage.length },
    };
    const pending = pendingPage();
    const refresh = pendingPage();
    fetchItemPage
      .mockReturnValueOnce(Response.json(firstPage))
      .mockReturnValueOnce(pending.promise)
      .mockReturnValueOnce(refresh.promise)
      .mockReturnValueOnce(Response.json(lastPage));
    const t = await openItems();
    const more = await screen.findByRole("button", {
      name: enUS.common.loadMore,
    });

    fireEvent.click(more);
    await waitFor(() => expect(more).toHaveProperty("disabled", true));
    fireEvent.click(screen.getByRole("button", { name: t.pause }));
    await screen.findByRole("button", { name: t.resume });
    await waitFor(() => expect(fetchItemPage).toHaveBeenCalledTimes(3));
    expect(more).toHaveProperty("disabled", true);

    pending.resolve(Response.json(lastPage));
    refresh.resolve(Response.json(firstPage));
    await waitFor(() => expect(more).toHaveProperty("disabled", false));
    expect(screen.queryByText("record-100")).toBeNull();
    fireEvent.click(more);
    await screen.findByText("record-100");
    expect(fetchItemPage.mock.calls.map(([offset]) => offset)).toEqual([
      "0",
      "100",
      "0",
      "100",
    ]);
  });

  it("retains the open terminal-page report and its evidence after a refresh error", async () => {
    const t = await openReview();
    const dialog = screen.getByRole("dialog", { name: t.resultTitle });
    await within(dialog).findByText("Stored report");
    fetchItemPage.mockReturnValueOnce(unavailable("Refresh failed"));
    await refreshItems();
    await screen.findByText(/Refresh failed/);
    expect(screen.getByRole("dialog", { name: t.resultTitle })).toBe(dialog);
    expect(within(dialog).getByText("Stored report")).toBeDefined();
    expect(within(dialog).getByText("First captured excerpt")).toBeDefined();
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    expect((await screen.findByRole("alert")).textContent).toContain(
      t.refreshFailed + ": Refresh failed",
    );
    expect(screen.getByText(compactItem.item_key)).toBeDefined();
    expect(
      screen.queryByRole("button", { name: enUS.common.loadMore }),
    ).toBeNull();
  });

  it("shows a refresh error alongside an empty cached page", async () => {
    fetchItemPage.mockReturnValueOnce(Response.json([]));
    await openItems();
    await waitFor(() =>
      expect(clients[0]!.getQueryState(itemsKey)?.status).toBe("success"),
    );
    fetchItemPage.mockReturnValueOnce(unavailable("Empty page refresh failed"));
    await refreshItems();
    expect((await screen.findByRole("alert")).textContent).toContain(
      enUS.subagentBatches.refreshFailed + ": Empty page refresh failed",
    );
    expect(
      screen.queryByRole("button", { name: enUS.common.loadMore }),
    ).toBeNull();
  });

  it("shows the full error when the first page fails", async () => {
    fetchItemPage.mockReturnValueOnce(unavailable("First page unavailable"));
    const t = await openItems();
    expect((await screen.findByRole("alert")).textContent).toContain(
      t.itemsFailed + ": First page unavailable",
    );
    expect(screen.queryByRole("button", { name: t.viewResult })).toBeNull();
    expect(
      screen.queryByRole("button", { name: enUS.common.loadMore }),
    ).toBeNull();
  });
});
