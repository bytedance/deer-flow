import { setFlagsFromString } from "node:v8";
import { runInNewContext } from "node:vm";

import type { Message } from "@langchain/langgraph-sdk";
import { afterEach, describe, expect, it, rs } from "@rstest/core";
import { act, cleanup, render } from "@testing-library/react";

import { VirtualMessageList } from "@/components/workspace/messages/virtual-message-list";
import type { MessageGroup } from "@/core/messages/utils";

const scrollContext = rs.hoisted(() => ({
  contentRef: { current: null as HTMLDivElement | null },
  scrollRef: { current: null as HTMLDivElement | null },
  scrollToBottom: rs.fn(() => Promise.resolve(false)),
  stopScroll: rs.fn(),
}));

rs.mock("use-stick-to-bottom", () => ({
  useStickToBottomContext: () => ({
    contentRef: scrollContext.contentRef,
    isAtBottom: true,
    scrollRef: scrollContext.scrollRef,
    scrollToBottom: scrollContext.scrollToBottom,
    stopScroll: scrollContext.stopScroll,
  }),
}));

afterEach(() => {
  cleanup();
  scrollContext.contentRef.current = null;
  scrollContext.scrollRef.current = null;
  rs.restoreAllMocks();
});

const GROUPS: MessageGroup[] = [
  {
    id: "human-1",
    type: "human",
    messages: [{ id: "human-1", type: "human", content: "First" } as Message],
  },
  {
    id: "local-human-2",
    type: "human",
    messages: [
      { id: "local-human-2", type: "human", content: "Second" } as Message,
    ],
  },
];

function setupViewportGeometry(container: HTMLElement) {
  const viewport = document.createElement("div");
  Object.defineProperty(viewport, "clientHeight", {
    configurable: true,
    value: 600,
  });
  Object.defineProperty(viewport, "scrollHeight", {
    configurable: true,
    value: 1500,
  });
  Object.defineProperty(viewport, "scrollTop", {
    configurable: true,
    value: 900,
    writable: true,
  });
  const scrollTo = rs.fn();
  viewport.scrollTo = scrollTo;
  viewport.getBoundingClientRect = () =>
    ({
      top: 40,
      bottom: 640,
      left: 0,
      right: 800,
      width: 800,
      height: 600,
      x: 0,
      y: 40,
      toJSON: () => ({}),
    }) as DOMRect;
  scrollContext.scrollRef.current = viewport;

  const row = container.querySelector<HTMLElement>(
    '[data-message-group-index="1"]',
  )!;
  // Content Y is scrollTop (900) + (rowTop (440) - viewportTop (40)) = 1300;
  // bottom is 1400, leaving 100px of trailing content (1500 - 1400).
  // Exact headroom to bring the row to GROUP_START_OFFSET (16) is
  // 600 - 100 - 16 - 100 = 384 (not 424 from ignoring viewportTop).
  row.getBoundingClientRect = () =>
    ({
      top: 440,
      bottom: 540,
      left: 0,
      right: 800,
      width: 800,
      height: 100,
      x: 0,
      y: 440,
      toJSON: () => ({}),
    }) as DOMRect;
  return { scrollTo };
}

function mockAnimationFrames() {
  let nextId = 1;
  const pending = new Map<number, FrameRequestCallback>();
  rs.spyOn(window, "requestAnimationFrame").mockImplementation((cb) => {
    const id = nextId++;
    pending.set(id, cb);
    return id;
  });
  rs.spyOn(window, "cancelAnimationFrame").mockImplementation((id) => {
    pending.delete(id);
  });
  return {
    runNext() {
      const next = pending.entries().next().value;
      if (!next) return;
      pending.delete(next[0]);
      next[1](0);
    },
  };
}

describe("VirtualMessageList pin spacer", () => {
  it("reports spacer height adjusted for viewport top offset and omits inline spacer", () => {
    const frames = mockAnimationFrames();

    const onSpacerChange = rs.fn();
    const { container, rerender, unmount } = render(
      <VirtualMessageList
        groups={GROUPS}
        isLoading={false}
        pinGroupKey={null}
        onPinSpacerHeightChange={onSpacerChange}
        renderGroup={(group) => <div>{group.id}</div>}
      />,
    );
    setupViewportGeometry(container);

    rerender(
      <VirtualMessageList
        groups={GROUPS}
        isLoading={true}
        pinGroupKey="local-human-2"
        onPinSpacerHeightChange={onSpacerChange}
        renderGroup={(group) => <div>{group.id}</div>}
      />,
    );

    act(() => {
      frames.runNext();
    });

    expect(onSpacerChange).toHaveBeenCalledWith(384);
    expect(container.querySelector("[aria-hidden]")).toBeNull();

    // Clearing the pin reports 0 to collapse the caller's bottom spacer.
    rerender(
      <VirtualMessageList
        groups={GROUPS}
        isLoading={false}
        pinGroupKey={null}
        onPinSpacerHeightChange={onSpacerChange}
        renderGroup={(group) => <div>{group.id}</div>}
      />,
    );
    expect(onSpacerChange).toHaveBeenLastCalledWith(0);

    // Re-pin and unmount: unmount cleanup must also reset the caller's spacer.
    rerender(
      <VirtualMessageList
        groups={GROUPS}
        isLoading={true}
        pinGroupKey="local-human-2"
        onPinSpacerHeightChange={onSpacerChange}
        renderGroup={(group) => <div>{group.id}</div>}
      />,
    );
    act(() => {
      frames.runNext();
    });
    expect(onSpacerChange).toHaveBeenLastCalledWith(384);

    unmount();
    expect(onSpacerChange).toHaveBeenLastCalledWith(0);
  });

  it("falls back to an inline spacer when onPinSpacerHeightChange is not supplied", () => {
    const frames = mockAnimationFrames();

    const { container, rerender } = render(
      <VirtualMessageList
        groups={GROUPS}
        isLoading={false}
        pinGroupKey={null}
        renderGroup={(group) => <div>{group.id}</div>}
      />,
    );
    setupViewportGeometry(container);

    rerender(
      <VirtualMessageList
        groups={GROUPS}
        isLoading={true}
        pinGroupKey="local-human-2"
        renderGroup={(group) => <div>{group.id}</div>}
      />,
    );

    act(() => {
      frames.runNext();
    });

    const spacer = container.querySelector<HTMLElement>("[aria-hidden]");
    expect(spacer).not.toBeNull();
    expect(spacer?.style.height).toBe("384px");
  });

  it("keeps the active pin chain and spacer intact when onPinSpacerHeightChange changes identity", () => {
    const frames = mockAnimationFrames();
    const firstCallback = rs.fn();
    const secondCallback = rs.fn();
    const thirdCallback = rs.fn();

    const { container, rerender, unmount } = render(
      <VirtualMessageList
        groups={GROUPS}
        isLoading={false}
        pinGroupKey={null}
        onPinSpacerHeightChange={firstCallback}
        renderGroup={(group) => <div>{group.id}</div>}
      />,
    );
    const { scrollTo } = setupViewportGeometry(container);

    // Start the pin chain with firstCallback, then replace it with an inline
    // callback before frame 1 runs: the pending chain must not be cancelled.
    rerender(
      <VirtualMessageList
        groups={GROUPS}
        isLoading={true}
        pinGroupKey="local-human-2"
        onPinSpacerHeightChange={firstCallback}
        renderGroup={(group) => <div>{group.id}</div>}
      />,
    );
    rerender(
      <VirtualMessageList
        groups={GROUPS}
        isLoading={true}
        pinGroupKey="local-human-2"
        onPinSpacerHeightChange={secondCallback}
        renderGroup={(group) => <div>{group.id}</div>}
      />,
    );

    act(() => {
      frames.runNext();
    });
    expect(firstCallback).not.toHaveBeenCalled();
    expect(secondCallback).toHaveBeenCalledWith(384);

    // Replacing the callback again while the spacer is active must not reset
    // the spacer to 0 or cancel the active alignment frame.
    rerender(
      <VirtualMessageList
        groups={GROUPS}
        isLoading={true}
        pinGroupKey="local-human-2"
        onPinSpacerHeightChange={thirdCallback}
        renderGroup={(group) => <div>{group.id}</div>}
      />,
    );
    expect(secondCallback).toHaveBeenCalledTimes(1);
    expect(thirdCallback).not.toHaveBeenCalled();

    // Frame 2 still runs and aligns the pinned row to the viewport.
    act(() => {
      frames.runNext();
    });
    expect(scrollTo).toHaveBeenCalled();

    // Unmount resets via the latest callback ref.
    unmount();
    expect(thirdCallback).toHaveBeenCalledWith(0);
  });

  it("sizes the spacer from rendered content when a short thread fits in the viewport", () => {
    const frames = mockAnimationFrames();
    const onSpacerChange = rs.fn();

    const { container, rerender } = render(
      <VirtualMessageList
        groups={GROUPS}
        isLoading={false}
        pinGroupKey={null}
        onPinSpacerHeightChange={onSpacerChange}
        renderGroup={(group) => <div>{group.id}</div>}
      />,
    );

    const viewport = document.createElement("div");
    Object.defineProperty(viewport, "clientHeight", {
      configurable: true,
      value: 880,
    });
    // Non-overflowing viewport: scrollHeight equals clientHeight, including
    // empty space below the rendered conversation content.
    Object.defineProperty(viewport, "scrollHeight", {
      configurable: true,
      value: 880,
    });
    Object.defineProperty(viewport, "scrollTop", {
      configurable: true,
      value: 0,
      writable: true,
    });
    viewport.scrollTo = rs.fn();
    viewport.getBoundingClientRect = () =>
      ({
        top: 40,
        bottom: 920,
        left: 0,
        right: 1280,
        width: 1280,
        height: 880,
        x: 0,
        y: 40,
        toJSON: () => ({}),
      }) as DOMRect;
    scrollContext.scrollRef.current = viewport;

    const content = document.createElement("div");
    // Rendered content ends at y=560 (80px of trailing content after row bottom
    // at 480), leaving 360px of empty viewport below it.
    content.getBoundingClientRect = () =>
      ({
        top: 40,
        bottom: 560,
        left: 0,
        right: 1280,
        width: 1280,
        height: 520,
        x: 0,
        y: 40,
        toJSON: () => ({}),
      }) as DOMRect;
    scrollContext.contentRef.current = content;

    const row = container.querySelector<HTMLElement>(
      '[data-message-group-index="1"]',
    )!;
    row.getBoundingClientRect = () =>
      ({
        top: 420,
        bottom: 480,
        left: 0,
        right: 1280,
        width: 1280,
        height: 60,
        x: 0,
        y: 420,
        toJSON: () => ({}),
      }) as DOMRect;

    rerender(
      <VirtualMessageList
        groups={GROUPS}
        isLoading={true}
        pinGroupKey="local-human-2"
        onPinSpacerHeightChange={onSpacerChange}
        renderGroup={(group) => <div>{group.id}</div>}
      />,
    );

    act(() => {
      frames.runNext();
    });

    // Exact headroom is 880 - 60 - 16 - 80 = 724 (not 364 from counting the
    // 360px of empty viewport space via scrollHeight).
    expect(onSpacerChange).toHaveBeenCalledWith(724);
  });

  it("lets go of the lists of earlier replies", async () => {
    setFlagsFromString("--expose_gc");
    const collectGarbage = runInNewContext("gc") as () => void;
    const lists: WeakRef<MessageGroup[]>[] = [];
    const list = (groups: MessageGroup[], pinGroupKey: string | null) => (
      <VirtualMessageList
        groups={groups}
        isLoading={pinGroupKey !== null}
        pinGroupKey={pinGroupKey}
        renderGroup={(group) => <div>{group.id}</div>}
      />
    );
    const { rerender } = render(list(GROUPS, null));
    const reply = () => {
      const sent = [...GROUPS];
      const answered: MessageGroup[] = [
        ...GROUPS,
        { id: "reply", type: "assistant", messages: [] },
      ];
      lists.push(new WeakRef(sent), new WeakRef(answered));
      rerender(list(sent, null));
      // The pin follows a send, and ends with the reply, without a new list.
      rerender(list(sent, "local-human-2"));
      rerender(list(answered, "local-human-2"));
      rerender(list(answered, null));
    };
    for (let index = 0; index < 12; index += 1) reply();

    await new Promise((resolve) => setTimeout(resolve, 0));
    collectGarbage();
    // React itself keeps the last few renders.
    expect(lists.filter((groups) => groups.deref()).length).toBeLessThan(6);
  });
});
