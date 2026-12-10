import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { type ComponentProps, type ReactNode } from "react";

const mocks = rs.hoisted(() => ({
  localeCookie: undefined as string | undefined,
  pathname: "/blog/releases/2_0_rc",
  push: rs.fn(),
  refresh: rs.fn(),
}));

rs.mock("next/headers", () => ({
  cookies: async () => ({
    get: (name: string) =>
      name === "locale" && mocks.localeCookie !== undefined
        ? { name, value: mocks.localeCookie }
        : undefined,
  }),
}));

rs.mock("next/navigation", () => ({
  usePathname: () => mocks.pathname,
  useRouter: () => ({ push: mocks.push, refresh: mocks.refresh }),
}));

rs.mock("next/link", () => ({
  default: (props: ComponentProps<"a">) => <a {...props} />,
}));

rs.mock("next-themes", () => ({
  useTheme: () => ({
    resolvedTheme: "light",
    setTheme: rs.fn(),
  }),
}));

rs.mock("@/core/blog", () => ({
  getBlogIndexData: async () => ({
    pageMap: [],
    posts: [],
    recentPosts: [],
    tags: [],
  }),
}));

rs.mock("nextra-theme-docs", () => ({
  Layout: ({
    navbar,
    footer,
    children,
  }: {
    navbar?: ReactNode;
    footer?: ReactNode;
    children?: ReactNode;
  }) => (
    <>
      {navbar}
      {children}
      {footer}
    </>
  ),
}));

import BlogLayout from "@/app/blog/layout";

beforeEach(() => {
  mocks.localeCookie = undefined;
  mocks.pathname = "/blog/releases/2_0_rc";
  mocks.push.mockReset();
  mocks.refresh.mockReset();
  document.documentElement.lang = "en-US";
  rs.spyOn(globalThis, "fetch").mockResolvedValue(
    new Response(null, { status: 204 }),
  );
});

afterEach(() => {
  cleanup();
  rs.restoreAllMocks();
});

describe("BlogLayout language attributes", () => {
  it("declares lang='zh-CN' on the blog header and footer from the locale cookie without overriding article content", async () => {
    mocks.localeCookie = "zh-CN";

    const element = await BlogLayout({
      children: (
        <main data-testid="blog-main">
          <article>English release notes opened via ?lang=en</article>
        </main>
      ),
    });
    const { container } = render(element);

    const header = container.querySelector("header");
    const footer = container.querySelector("footer");
    const main = screen.getByTestId("blog-main");

    expect(header?.getAttribute("lang")).toBe("zh-CN");
    expect(footer?.getAttribute("lang")).toBe("zh-CN");
    expect(screen.getByRole("button", { name: "产品" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "开源社区" })).toBeTruthy();

    // Root document stays en-US and <main> does not inherit zh-CN from the shell.
    expect(document.documentElement.lang).toBe("en-US");
    expect(main.closest("[lang]")?.getAttribute("lang")).toBe("en-US");

    // Portaled header menus also carry the resolved shell language.
    const trigger = screen.getByRole("button", { name: "产品" });
    fireEvent.pointerDown(trigger);
    fireEvent.click(trigger);
    const menu = await screen.findByRole("menu");
    expect(menu.getAttribute("lang")).toBe("zh-CN");
  });

  it.each(["en-US", undefined] as const)(
    "declares lang='en-US' on the blog header and footer when locale cookie is %s",
    async (cookieValue) => {
      mocks.localeCookie = cookieValue;

      const element = await BlogLayout({
        children: (
          <main data-testid="blog-main">
            <article>Release notes</article>
          </main>
        ),
      });
      const { container } = render(element);

      expect(container.querySelector("header")?.getAttribute("lang")).toBe(
        "en-US",
      );
      expect(container.querySelector("footer")?.getAttribute("lang")).toBe(
        "en-US",
      );
      expect(screen.getByRole("button", { name: "Product" })).toBeTruthy();
      expect(screen.getByRole("heading", { name: "Community" })).toBeTruthy();
    },
  );
});
