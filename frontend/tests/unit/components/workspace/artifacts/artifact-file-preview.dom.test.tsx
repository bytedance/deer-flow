import { afterEach, expect, rs, test } from "@rstest/core";
import {
  act,
  cleanup,
  fireEvent,
  render,
  waitFor,
} from "@testing-library/react";

import { ArtifactFilePreview } from "@/components/workspace/artifacts/artifact-file-preview";
import { prepareHtmlPreview } from "@/core/artifacts/html-assets";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";

rs.mock("@/core/artifacts/html-assets", () => ({
  prepareHtmlPreview: rs.fn(),
}));
rs.mock("@/core/streamdown/components", () => ({
  SafeStreamdown: () => null,
  toStreamdownComponents: () => ({}),
}));

afterEach(() => {
  cleanup();
  rs.restoreAllMocks();
  rs.mocked(prepareHtmlPreview).mockReset();
});

test("renders only the current HTML in the sandboxed frame", async () => {
  let resolveOld!: (
    result: Awaited<ReturnType<typeof prepareHtmlPreview>>,
  ) => void;
  const prepare = rs.mocked(prepareHtmlPreview);
  prepare.mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        resolveOld = resolve;
      }),
  );
  prepare.mockResolvedValue({
    content: "<h1>Current</h1>",
    failedResources: 0,
  });
  const component = (content: string) => (
    <I18nContext.Provider
      value={{ locale: "en-US", setLocale: () => undefined, t: enUS }}
    >
      <ArtifactFilePreview
        content={content}
        language="html"
        scrollKey={content}
        url={`/api/threads/${content}/artifacts/report.html`}
      />
    </I18nContext.Provider>
  );
  const result = render(component("old"));
  const oldSignal = prepare.mock.calls[0]![2]!;
  result.rerender(component("current"));
  expect(oldSignal.aborted).toBe(true);
  const frame = result.container.querySelector("iframe")!;
  await waitFor(() =>
    expect(frame.src).toMatch(/^data:text\/html;charset=utf-8;base64,/),
  );
  const current = frame.src;
  expect(atob(current.slice(current.indexOf(",") + 1))).toContain(
    "<h1>Current</h1>",
  );
  expect(frame.getAttribute("sandbox")).toBe("allow-scripts allow-forms");
  await act(async () => {
    resolveOld({ content: "<h1>Old</h1>", failedResources: 0 });
  });
  expect(frame.src).toBe(current);
  prepare.mockImplementationOnce(() => new Promise(() => undefined));
  result.rerender(component("pending"));
  expect(frame.hasAttribute("src")).toBe(false);
  const pendingSignal = prepare.mock.calls[2]![2]!;
  result.unmount();
  expect(pendingSignal.aborted).toBe(true);
});

test("renders only complete SVGs as data URL images and reports invalid images", () => {
  const svg =
    '<svg xmlns="http://www.w3.org/2000/svg"><text fill="#333">图 &amp; 1</text></svg>';
  const component = (content: string, truncated = false) => (
    <I18nContext.Provider
      value={{ locale: "en-US", setLocale: () => undefined, t: enUS }}
    >
      <ArtifactFilePreview
        artifact={{
          filepath: "/mnt/user-data/outputs/chart.svg",
          threadId: "thread",
        }}
        content={content}
        svgImageUrl={`data:image/svg+xml;base64,${Buffer.from(content).toString("base64")}`}
        language="svg"
        scrollKey="chart"
        truncated={truncated}
      />
    </I18nContext.Provider>
  );
  const result = render(component(svg.slice(0, 16), true));
  expect(result.queryByRole("img")).toBeNull();

  result.rerender(component("<svg"));
  fireEvent.error(result.getByRole("img", { name: "chart.svg" }));
  expect(result.getByRole("status").textContent).toBe(
    enUS.artifactPreview.previewFailed,
  );

  result.rerender(component(svg));
  const image = result.getByRole("img", { name: "chart.svg" });
  const src = image.getAttribute("src")!;
  expect(src).toBe(
    `data:image/svg+xml;base64,${Buffer.from(svg).toString("base64")}`,
  );
  expect(
    result.container.querySelector("iframe, object, embed, svg"),
  ).toBeNull();
});
