import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import type { PropsWithChildren } from "react";

rs.mock("@/core/artifacts/loader", () => ({
  loadArtifactContent: rs.fn(),
  loadArtifactContentFromToolCall: rs.fn(),
}));

import { ArtifactViewer } from "@/components/workspace/artifacts/artifact-viewer";
import { loadArtifactContent } from "@/core/artifacts/loader";
import { urlOfArtifact } from "@/core/artifacts/utils";
import { I18nProvider } from "@/core/i18n/context";

const mockedLoadArtifactContent = rs.mocked(loadArtifactContent);
const filepath = "/mnt/user-data/outputs/report.md";
const threadId = "7cfa5f8f-a2f8-47ad-acbd-da7137baf990";

function Wrapper({ children }: PropsWithChildren) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return (
    <QueryClientProvider client={queryClient}>
      <I18nProvider initialLocale="en-US">{children}</I18nProvider>
    </QueryClientProvider>
  );
}

function renderViewer(props?: { filepath?: string; isMock?: boolean }) {
  return render(
    <Wrapper>
      <ArtifactViewer filepath={filepath} threadId={threadId} {...props} />
    </Wrapper>,
  );
}

describe("ArtifactViewer", () => {
  beforeEach(() => {
    mockedLoadArtifactContent.mockResolvedValue({
      content: "# Quarterly report\n\nRevenue is up.",
      url: urlOfArtifact({ filepath, threadId }),
      sha256: undefined,
      truncated: false,
      previewBytes: 36,
      totalBytes: 36,
    });
  });

  afterEach(() => {
    cleanup();
    mockedLoadArtifactContent.mockReset();
  });

  it("renders the markdown artifact with the app's markdown renderer", async () => {
    const { container } = renderViewer();

    await waitFor(() => {
      expect(container.querySelector("h1")?.textContent).toContain(
        "Quarterly report",
      );
    });
    expect(container.textContent).not.toContain("# Quarterly report");
    expect(mockedLoadArtifactContent).toHaveBeenCalledWith({
      filepath,
      threadId,
      isMock: false,
      full: false,
      signal: expect.any(AbortSignal),
    });
  });

  it("loads the mock artifact source when opened from a mock thread", async () => {
    renderViewer({ isMock: true });

    await waitFor(() => {
      expect(mockedLoadArtifactContent).toHaveBeenCalledWith({
        filepath,
        threadId,
        isMock: true,
        full: false,
        signal: expect.any(AbortSignal),
      });
    });
  });

  it("resolves local report images without changing external images or links", async () => {
    mockedLoadArtifactContent.mockResolvedValue({
      content: [
        "![Absolute](/mnt/user-data/outputs/chart.png)",
        "![Relative](./chart.png)",
        "![External](https://example.com/chart.png)",
        "[External link](https://example.com/report)",
      ].join("\n\n"),
      url: urlOfArtifact({ filepath, threadId }),
      truncated: false,
      previewBytes: 200,
      sha256: undefined,
      totalBytes: 200,
    });
    renderViewer();
    for (const alt of ["Absolute", "Relative"]) {
      const image = await screen.findByAltText(alt);
      expect(image.getAttribute("src")).toBe(
        urlOfArtifact({
          filepath: "/mnt/user-data/outputs/chart.png",
          threadId,
        }),
      );
    }
    expect((await screen.findByAltText("External")).getAttribute("src")).toBe(
      "https://example.com/chart.png",
    );
    expect(
      screen.getByRole("link", { name: "External link" }).getAttribute("href"),
    ).toBe("https://example.com/report");
  });

  it("fetches the whole file when a truncated preview is expanded", async () => {
    mockedLoadArtifactContent.mockImplementation(async ({ full }) => ({
      content: full ? "# Full report\n\nEverything." : "# Full rep",
      url: urlOfArtifact({ filepath, threadId }),
      sha256: undefined,
      truncated: !full,
      previewBytes: full ? 27 : 10,
      totalBytes: 27,
    }));
    const { container } = renderViewer();

    const loadFull = await screen.findByRole("button", {
      name: "Load full file",
    });
    loadFull.click();

    await waitFor(() => {
      expect(container.textContent).toContain("Everything.");
    });
    expect(mockedLoadArtifactContent).toHaveBeenLastCalledWith({
      filepath,
      threadId,
      isMock: false,
      full: true,
      signal: expect.any(AbortSignal),
    });
    expect(screen.queryByRole("button", { name: "Load full file" })).toBe(null);
  });

  it.each([
    ["html", "<h1>Report", "<h1>Report</h1>", "iframe"],
    ["svg", '<svg xmlns="', '<svg xmlns="http://www.w3.org/2000/svg"/>', "img"],
  ])(
    "shows truncated .%s as text until the full file is loaded",
    async (ext, prefix, fullContent, tag) => {
      const path = `/mnt/user-data/outputs/report.${ext}`;
      mockedLoadArtifactContent.mockImplementation(async ({ full }) => ({
        content: full ? fullContent : prefix,
        svgImageUrl:
          ext === "svg" && full
            ? `data:image/svg+xml;base64,${btoa(fullContent)}`
            : undefined,
        url: urlOfArtifact({ filepath: path, threadId }),
        sha256: undefined,
        truncated: !full,
        previewBytes: full ? fullContent.length : prefix.length,
        totalBytes: fullContent.length,
      }));
      const { container } = renderViewer({ filepath: path });
      const loadFull = await screen.findByRole("button", {
        name: "Load full file",
      });
      expect(container.querySelector("pre")?.textContent).toBe(prefix);
      expect(container.querySelector(tag)).toBeNull();
      expect(screen.queryByRole("link", { name: "View source" })).toBeNull();
      expect(
        screen.getByRole("button", { name: `Download report.${ext}` }),
      ).toBeDefined();

      loadFull.click();
      await waitFor(() => expect(container.querySelector(tag)).not.toBeNull());
      expect(container.querySelector("pre")).toBeNull();
    },
  );

  it("offers a download when the artifact cannot be loaded", async () => {
    mockedLoadArtifactContent.mockRejectedValue(new Error("boom"));

    renderViewer();

    const downloads = await screen.findAllByRole("button", {
      name: /download/i,
    });
    expect(downloads.length).toBeGreaterThan(0);
  });
});
rs.mock("@/core/auth/AuthProvider", () => ({
  useAuth: () => ({ user: null }),
}));
