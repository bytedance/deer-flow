import { afterEach, describe, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { useState, type PropsWithChildren } from "react";

import { ProjectThreadsSection } from "@/components/workspace/projects/project-threads-section";
import { fetch as fetcher } from "@/core/api/fetcher";
import { I18nProvider } from "@/core/i18n/context";
import type { ProjectThreadsQueryResult } from "@/core/projects";
import type { ProjectThread } from "@/core/projects/types";

let projectId = "alpha";
let viewer = "alice";
rs.mock("next/navigation", () => ({ useParams: () => ({ id: projectId }) }));
rs.mock("@/core/auth/AuthProvider", () => ({
  useAuth: () => ({
    user: {
      id: viewer,
      permissions: ["projects:read", "threads:read", "runs:read"],
    },
  }),
}));
rs.mock("@/core/api/fetcher", () => ({ fetch: rs.fn() }));
rs.mock("@/core/config", () => ({ getBackendBaseURL: () => "" }));
rs.mock("@/core/static-mode", () => ({ isStaticWebsiteOnly: () => false }));
const requests = rs.mocked(fetcher);

// Keep the row links inert under happy-dom; only the href wiring matters.
rs.mock("next/link", () => {
  const MockLink = ({
    href,
    children,
  }: {
    href: string;
    children: React.ReactNode;
  }) => <a href={href}>{children}</a>;
  return { default: MockLink };
});

function makeThread(id: string, title: string): ProjectThread {
  return {
    thread_id: id,
    display_name: title,
    metadata: {},
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-02T00:00:00Z",
  };
}

function makeQuery(threads: ProjectThread[]): ProjectThreadsQueryResult {
  return {
    data: { pages: [threads], pageParams: [0] },
    isError: false,
    isLoading: false,
    hasNextPage: false,
    isFetchingNextPage: false,
    fetchNextPage: rs.fn(),
  } as unknown as ProjectThreadsQueryResult;
}

function Wrapper({ children }: PropsWithChildren) {
  const [client] = useState(() => new QueryClient());
  return (
    <QueryClientProvider client={client}>
      <I18nProvider initialLocale="en-US">{children}</I18nProvider>
    </QueryClientProvider>
  );
}

afterEach(() => {
  cleanup();
  requests.mockReset();
  projectId = "alpha";
  viewer = "alice";
});

const thread = {
  type: "thread",
  thread_id: "t-1",
  title: "Budget",
  project_id: "alpha",
  agent_name: "researcher",
  snippet: [{ text: "Budget", matched: true }],
};
const message = {
  ...thread,
  type: "message",
  role: "user",
  message_id: "msg/1",
  seq: 3,
  snippet: [{ text: "Approved " }, { text: "budget", matched: true }],
};
const documents = {
  results: [
    {
      id: "d-1",
      name: "proposal.txt",
      matched: "content",
      excerpt: "Full budget <script>",
      content_missing: false,
    },
    {
      id: "d-2",
      name: "budget.txt",
      matched: "name",
      excerpt: "budget.txt",
      content_missing: true,
    },
  ],
  stop_reason: "complete",
  content_scanned: true,
  skipped: 0,
  truncated_count: 0,
};

describe("ProjectThreadsSection", () => {
  it("searches only this project, opens matching messages and files, and pages chats independently", async () => {
    requests.mockImplementation(async (url, init) => {
      if (url === "/api/projects/alpha/documents/search")
        return Response.json(documents);
      const cursor = (
        JSON.parse(init?.body as string) as { cursor: string | null }
      ).cursor;
      return Response.json({
        items: cursor ? [message] : [thread],
        cursor: cursor ? null : "next",
        messages_available: true,
      });
    });
    render(
      <ProjectThreadsSection
        query={makeQuery([makeThread("old", "Original")])}
      />,
      { wrapper: Wrapper },
    );
    const input = screen.getByRole("searchbox");
    expect(requests).not.toHaveBeenCalled();
    fireEvent.change(input, { target: { value: " budget " } });
    const document = await screen.findByText("proposal.txt");
    expect(document.closest("a")?.getAttribute("href")).toBe(
      "/api/projects/alpha/documents/d-1/content",
    );
    expect(screen.getByText("Full budget <script>")).toBeDefined();
    expect(screen.getByText("budget.txt").closest("a")).toBeNull();
    expect(screen.getByText("Content missing")).toBeDefined();
    expect(screen.queryByText("Original")).toBeNull();
    fireEvent.click(
      await screen.findByRole("button", { name: "Show more results" }),
    );
    expect(
      (await screen.findByText("budget")).closest("a")?.getAttribute("href"),
    ).toBe(
      "/workspace/agents/researcher/chats/t-1?message=msg%2F1&message_seq=3",
    );
    const calls = requests.mock.calls.map(([url, init]) => ({
      url,
      body: JSON.parse(init?.body as string) as unknown,
    }));
    expect(
      calls
        .filter((call) => call.url === "/api/search")
        .map((call) => call.body),
    ).toEqual(
      [null, "next"].map((cursor) => ({
        query: "budget",
        types: ["thread", "message"],
        archived: null,
        project_id: "alpha",
        cursor,
        limit: 20,
      })),
    );
    expect(calls.filter((call) => call.url !== "/api/search")).toEqual([
      {
        url: "/api/projects/alpha/documents/search",
        body: { query: "budget", limit: 20 },
      },
    ]);
    fireEvent.change(input, { target: { value: "" } });
    expect(screen.getByText("Original")).toBeDefined();
    expect(screen.queryByText("proposal.txt")).toBeNull();
  });

  it("never reuses project or account results across scope changes", async () => {
    requests.mockImplementation(async (url) =>
      Response.json(
        url === "/api/search"
          ? { items: [thread], cursor: null, messages_available: true }
          : documents,
      ),
    );
    const list = () => <ProjectThreadsSection query={makeQuery([])} />;
    const view = render(list(), { wrapper: Wrapper });
    const search = () =>
      fireEvent.change(screen.getByRole("searchbox"), {
        target: { value: "budget" },
      });
    search();
    await screen.findByText("proposal.txt");
    await screen.findByText("Budget");
    requests.mockImplementation(() => new Promise(() => undefined));
    projectId = "beta";
    view.rerender(list());
    search();
    await waitFor(() => expect(requests).toHaveBeenCalledTimes(4));
    expect(screen.queryByText("proposal.txt")).toBeNull();
    expect(screen.queryByText("Budget")).toBeNull();
    viewer = "bob";
    projectId = "alpha";
    view.rerender(list());
    search();
    await waitFor(() => expect(requests).toHaveBeenCalledTimes(6));
    expect(screen.queryByText("proposal.txt")).toBeNull();
    expect(screen.queryByText("Budget")).toBeNull();
  });

  it("keeps title matches when document search fails and reports partial coverage after retry", async () => {
    let fail = true;
    requests.mockImplementation(async (url) => {
      if (url === "/api/search")
        return Response.json({
          items: [thread],
          cursor: null,
          messages_available: false,
        });
      if (fail) return new Response(null, { status: 503 });
      return Response.json({ ...documents, skipped: 1 });
    });
    render(<ProjectThreadsSection query={makeQuery([])} />, {
      wrapper: Wrapper,
    });
    fireEvent.change(screen.getByRole("searchbox"), {
      target: { value: "budget" },
    });
    await screen.findByText(/Message search is unavailable/);
    expect(screen.getByText("Budget")).toBeDefined();
    fail = false;
    fireEvent.click(await screen.findByRole("button", { name: "Try again" }));
    await screen.findByText("proposal.txt");
    expect(screen.getByText(/Some document content/)).toBeDefined();
    expect(screen.getByText("Budget")).toBeDefined();
  });

  it("conceals partial input during composition and shows a single empty state", async () => {
    requests.mockImplementation(async (url) =>
      Response.json(
        url === "/api/search"
          ? { items: [], cursor: null, messages_available: true }
          : { ...documents, results: [] },
      ),
    );
    render(<ProjectThreadsSection query={makeQuery([])} />, {
      wrapper: Wrapper,
    });
    const input = screen.getByRole("searchbox");
    fireEvent.compositionStart(input);
    fireEvent.change(input, { target: { value: "bao" } });
    expect(screen.getByText("No chats in this project yet.")).toBeDefined();
    fireEvent.change(input, { target: { value: "报告" } });
    fireEvent.compositionEnd(input);
    await screen.findByText(/No matches in this project/);
    expect(requests).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("heading")).toBeNull();
  });

  it("renders a divider on every row except the final one", () => {
    const { container } = render(
      <Wrapper>
        <ProjectThreadsSection
          query={makeQuery([
            makeThread("t-1", "First"),
            makeThread("t-2", "Second"),
            makeThread("t-3", "Third"),
          ])}
        />
      </Wrapper>,
    );

    const links = container.querySelectorAll<HTMLAnchorElement>("a");
    expect(links).toHaveLength(3);
    expect(links[0]?.href).toContain("/workspace/chats/t-1");
    const rowDivs = [...links].map((link) => link.firstElementChild);
    expect(rowDivs[0]?.classList.contains("border-b")).toBe(true);
    expect(rowDivs[1]?.classList.contains("border-b")).toBe(true);
    // Only the final data row drops the divider — the check must hold even
    // when virtualization mounts just a window of rows.
    expect(rowDivs[2]?.classList.contains("border-b")).toBe(false);
  });

  it("shows the untitled fallback and the load-more button for a partial page", () => {
    const { container } = render(
      <Wrapper>
        <ProjectThreadsSection
          query={
            {
              data: {
                pages: [[makeThread("t-1", "  ")]],
                pageParams: [0],
              },
              isError: false,
              isLoading: false,
              hasNextPage: true,
              isFetchingNextPage: false,
              fetchNextPage: rs.fn(),
            } as unknown as ProjectThreadsQueryResult
          }
        />
      </Wrapper>,
    );

    expect(container.textContent).toContain("Untitled");
    expect(
      container.querySelector('[data-testid="project-threads-load-more"]'),
    ).not.toBeNull();
  });
});
