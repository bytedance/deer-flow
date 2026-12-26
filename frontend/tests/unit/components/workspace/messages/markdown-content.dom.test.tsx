import { afterEach, describe, expect, it, rs } from "@rstest/core";
import { act, cleanup, render, waitFor } from "@testing-library/react";

import { MarkdownContent } from "@/components/workspace/messages/markdown-content";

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
    // Exactly the floor: fake timers also fake performance.now, so the first
    // tick sees 50ms elapsed, 250ms remaining and five commits, i.e. 200 units
    // over five commits is 40 - the 64-unit minimum decides. A reveal that
    // over-adjusts would commit 65 here.
    expect(firstCommitLength).toBe(64);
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

  it("commits a whole code point when the reveal lands inside a surrogate pair", async () => {
    rs.useFakeTimers();
    // The first commit is 64 UTF-16 units; this content puts the high half of
    // an astral character at index 63, so a unit-based cut stops between the
    // two halves and the bubble shows U+FFFD for that frame.
    const prefix = "x".repeat(63);
    const content = `${prefix}😀${"y".repeat(120)}`;
    const { container } = render(
      <MarkdownContent content={content} isLoading={true} />,
    );

    act(() => {
      void rs.advanceTimersByTime(50);
    });
    expect(container.textContent).toBe(`${prefix}😀`);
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
