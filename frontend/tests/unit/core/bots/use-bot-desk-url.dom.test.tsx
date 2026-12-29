import { afterEach, beforeEach, expect, rs, test } from "@rstest/core";
import { cleanup, renderHook } from "@testing-library/react";
import { type ReactNode } from "react";
import { renderToString } from "react-dom/server";

const state = rs.hoisted(() => ({
  user: { id: "default" } as { id: string } | null,
  env: {
    NEXT_PUBLIC_BOT_DESK_PORT: "8787",
    NEXT_PUBLIC_STATIC_WEBSITE_ONLY: "false",
  },
}));

rs.mock("@/env", () => ({ env: state.env }));
rs.mock("@/core/auth/AuthProvider", () => ({
  useAuth: () => ({ user: state.user }),
}));

import { BotDeskProvider, useBotDeskUrl } from "@/core/bots/use-bot-desk-url";

const { happyDOM } = window as unknown as {
  happyDOM: { setURL: (url: string) => void };
};
const originalUrl = window.location.href;

function SingleUser({ children }: { children: ReactNode }) {
  return <BotDeskProvider value="local">{children}</BotDeskProvider>;
}

function Owned({ children }: { children: ReactNode }) {
  return <BotDeskProvider value="owner">{children}</BotDeskProvider>;
}

test("owner mode names the signed-in viewer on the same origin, and never the auth-disabled user", () => {
  happyDOM.setURL("https://deerflow.example/workspace/bots");
  const { result, rerender } = renderHook(useBotDeskUrl, { wrapper: Owned });
  expect(result.current).toBeNull();
  for (const id of ["alice", "bob"]) {
    state.user = { id };
    rerender();
    expect(result.current).toBe("https://deerflow.example/bot-desk/" + id);
  }
  state.user = null;
  rerender();
  expect(result.current).toBeNull();
});

beforeEach(() => {
  happyDOM.setURL("http://localhost:2026/workspace/bots");
  state.env.NEXT_PUBLIC_BOT_DESK_PORT = "8787";
  state.env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY = "false";
  state.user = { id: "default" };
});

afterEach(() => {
  cleanup();
  happyDOM.setURL(originalUrl);
});

test("no URL on the server or outside a single-user workspace", () => {
  function Probe() {
    return useBotDeskUrl();
  }
  expect(
    renderToString(
      <SingleUser>
        <Probe />
      </SingleUser>,
    ),
  ).toBe("");
  expect(renderHook(useBotDeskUrl).result.current).toBeNull();
});

test("only a local port and the single-user identity enable the desk", () => {
  const { result, rerender } = renderHook(useBotDeskUrl, {
    wrapper: SingleUser,
  });
  expect(result.current).toBe("http://127.0.0.1:8787");
  state.user = null;
  rerender();
  expect(result.current).toBeNull();
  state.user = { id: "account" };
  rerender();
  expect(result.current).toBeNull();
  state.user = { id: "default" };
  state.env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY = "true";
  rerender();
  expect(result.current).toBeNull();
});

test("invalid ports and non-local workspaces never expose a URL", () => {
  for (const port of ["", "0", "65536", "8787/path", "80@example.org"]) {
    state.env.NEXT_PUBLIC_BOT_DESK_PORT = port;
    expect(
      renderHook(useBotDeskUrl, { wrapper: SingleUser }).result.current,
    ).toBeNull();
  }
  state.env.NEXT_PUBLIC_BOT_DESK_PORT = "8787";
  happyDOM.setURL("https://localhost.example.org/workspace");
  expect(
    renderHook(useBotDeskUrl, { wrapper: SingleUser }).result.current,
  ).toBeNull();
});
