import { afterEach, describe, expect, it, rs } from "@rstest/core";
import { act, cleanup, render, waitFor } from "@testing-library/react";

import { MarkdownContent } from "@/components/workspace/messages/markdown-content";

const LONE_SURROGATE =
  /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

afterEach(() => {
  cleanup();
  rs.useRealTimers();
});

describe("MarkdownContent bounded streaming cadence", () => {
  it("commits at most once per 50ms and flushes exact completed content", async () => {
    rs.useFakeTimers();
    const content = "x".repeat(200);
    const { container, rerender } = render(
      <MarkdownContent content={content} isLoading={true} />,
    );

    expect(container.textContent).toBe("");
    act(() => {
      void rs.advanceTimersByTime(49);
    });
    expect(container.textContent).toBe("");
    act(() => {
      void rs.advanceTimersByTime(1);
    });
    const firstCommitLength = container.textContent?.length ?? 0;
    expect(firstCommitLength).toBeGreaterThanOrEqual(64);
    expect(firstCommitLength).toBeLessThan(200);

    act(() => {
      void rs.advanceTimersByTime(49);
    });
    expect(container.textContent).toHaveLength(firstCommitLength);

    act(() =>
      rerender(<MarkdownContent content={content} isLoading={false} />),
    );
    expect(container.textContent).toBe(content);
  });
  it("reveals a streaming prefix without splitting a surrogate pair", () => {
    rs.useFakeTimers();
    const content = `${"x".repeat(63)}😀${"y".repeat(100)}`;
    const { container, rerender } = render(
      <MarkdownContent content={content} isLoading={true} />,
    );

    act(() => {
      void rs.advanceTimersByTime(50);
    });
    const revealed = container.textContent ?? "";
    expect(revealed).toBe(`${"x".repeat(63)}😀`);
    expect(LONE_SURROGATE.test(revealed)).toBe(false);

    act(() =>
      rerender(<MarkdownContent content={content} isLoading={false} />),
    );
    expect(container.textContent).toBe(content);
  });
  it("reveals astral content in code-point steps across ticks", () => {
    rs.useFakeTimers();
    const content = `${"😀".repeat(100)}${"x".repeat(100)}`;
    const { container, rerender } = render(
      <MarkdownContent content={content} isLoading={true} />,
    );

    expect(container.textContent).toBe("");
    act(() => {
      void rs.advanceTimersByTime(50);
    });
    const firstReveal = container.textContent ?? "";
    expect(firstReveal).toBe("😀".repeat(64));
    expect(LONE_SURROGATE.test(firstReveal)).toBe(false);

    act(() => {
      void rs.advanceTimersByTime(50);
    });
    const secondReveal = container.textContent ?? "";
    expect(secondReveal).toBe(`${"😀".repeat(100)}${"x".repeat(28)}`);
    expect(LONE_SURROGATE.test(secondReveal)).toBe(false);

    act(() =>
      rerender(<MarkdownContent content={content} isLoading={false} />),
    );
    expect(container.textContent).toBe(content);
  });
  it("completes a surrogate pair that arrives after its lone half was revealed", () => {
    rs.useFakeTimers();
    // A stream chunk boundary can leave a lone high surrogate at the end.
    const partial = `${"x".repeat(80)}\uD83D`;
    const completed = `${"x".repeat(80)}😀`;
    const { container, rerender } = render(
      <MarkdownContent content={partial} isLoading={true} />,
    );

    act(() => {
      void rs.advanceTimersByTime(1000);
    });
    expect(container.textContent).toBe(partial);

    act(() =>
      rerender(<MarkdownContent content={completed} isLoading={true} />),
    );
    act(() => {
      void rs.advanceTimersByTime(50);
    });
    expect(container.textContent).toBe(completed);
    expect(LONE_SURROGATE.test(container.textContent ?? "")).toBe(false);
  });
  it("does not animate content below the code-point threshold", () => {
    const content = "😀".repeat(50);
    const { container } = render(
      <MarkdownContent content={content} isLoading={true} />,
    );

    expect(container.textContent).toBe(content);
  });
});

describe("MarkdownContent streaming list transitions (DOM)", () => {
  it("reveals the same list item with marker animation when content arrives", async () => {
    const { container, rerender } = render(
      <MarkdownContent content={"1. First\n\n2."} isLoading={true} />,
    );
    const initialItems = container.querySelectorAll<HTMLLIElement>(
      '[data-streamdown="list-item"]',
    );
    const firstItem = initialItems[0]!;
    const pendingItem = initialItems[1]!;

    expect(pendingItem.hidden).toBe(true);
    expect(pendingItem.hasAttribute("data-streaming-list-item")).toBe(false);

    rerender(
      <MarkdownContent content={"1. First\n\n2. Second"} isLoading={true} />,
    );

    await waitFor(() => {
      expect(pendingItem.textContent).toContain("Second");
    });
    const revealedItems = container.querySelectorAll<HTMLLIElement>(
      '[data-streamdown="list-item"]',
    );

    expect(revealedItems[0]).toBe(firstItem);
    expect(revealedItems[1]).toBe(pendingItem);
    expect(pendingItem.hidden).toBe(false);
    expect(pendingItem.getAttribute("data-streaming-list-item")).toBe("true");
  });
});
