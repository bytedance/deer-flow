import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { type ComponentProps, type ElementType, type ReactNode } from "react";

const mocks = rs.hoisted(() => ({
  frontMatter: {} as Record<string, unknown>,
  preamble: "",
  articleStart: "",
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

rs.mock("nextra/page-map", () => ({
  getPageMap: async (route: string) =>
    route === "/en/posts"
      ? [
          {
            name: "notes",
            route: "/en/posts/notes",
            frontMatter: mocks.frontMatter,
          },
        ]
      : [],
}));

rs.mock("@/mdx-components", () => ({
  useMDXComponents: () => ({
    wrapper: ({ children }: { children: ReactNode }) => <main>{children}</main>,
    h1: "h1",
    h2: "h2",
  }),
}));

rs.mock("nextra/pages", () => ({
  importPage: async () => ({
    metadata: mocks.frontMatter,
    sourceCode: `---\ntitle: Notes\n---\n\n${mocks.preamble}${mocks.articleStart}\n\n## Section`,
    toc: mocks.articleStart.startsWith("##")
      ? [{ id: "notes" }, { id: "section" }]
      : [{ id: "section" }],
    default: ({ components }: { components?: Record<string, ElementType> }) => {
      const H1 = components?.h1 ?? "h1";
      const H2 = components?.h2 ?? "h2";
      return (
        <>
          {mocks.articleStart === "# Notes" && <H1>Notes</H1>}
          {mocks.articleStart === "## Notes" && <H2 id="notes">Notes</H2>}
          <p>Introduction</p>
          <H2 id="section">Section</H2>
        </>
      );
    },
  }),
}));

rs.mock("nextra-theme-docs", () => ({
  LastUpdated: ({ date }: { date: Date }) => (
    <time dateTime={date.toISOString()} />
  ),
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

import BlogPage, { generateMetadata } from "@/app/blog/[[...mdxPath]]/page";
import BlogLayout from "@/app/blog/layout";
import { PostList } from "@/components/landing/post-list";
import { getAllPosts } from "@/core/blog";

beforeEach(() => {
  mocks.frontMatter = {};
  mocks.preamble = "";
  mocks.articleStart = "## Notes";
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

describe("Blog post bylines", () => {
  const article = { params: { mdxPath: ["notes"] } };
  const coauthors = {
    author: "Fallback",
    authors: [
      {
        name: " Zoe ",
        url: "https://github.com/zoe",
        email: "zoe@example.org",
      },
      { name: " ", email: "skip@example.org" },
      null,
      { name: "Alex", url: "javascript:alert(1)", email: "alex@example.org" },
      { name: "Sam", url: "https://example.org/sam", email: "bad address" },
    ],
  };

  async function renderPost(fields: Record<string, unknown>) {
    mocks.frontMatter = { title: "Notes", ...fields };
    return render(<PostList title="Posts" posts={await getAllPosts("en")} />);
  }

  const calloutImport = 'import { Callout } from "nextra/components"\n\n';
  it.each([
    ["## Notes", ""],
    ["# Notes", ""],
    ["Introduction", ""],
    ["# Notes", calloutImport],
    [
      "## Notes",
      'import {\r\n  Callout,\r\n} from "nextra/components";\r\n\r\n',
    ],
    [
      "## Notes",
      `${calloutImport}export const draft = false;\n\n{/* Title */}\n\n`,
    ],
    ["Introduction", calloutImport],
  ])(
    "places one byline under the title when the first visible block is %s after %j",
    async (start, preamble) => {
      mocks.preamble = preamble;
      mocks.articleStart = start;
      mocks.frontMatter = {
        title: "Notes",
        author: "Alex Chen",
        authorUrl: "https://github.com/example",
      };
      render(await BlogPage(article));
      const title = screen.getByRole("heading", { name: "Notes" });
      const author = screen.getByRole("link", { name: "Alex Chen" });
      expect(title.nextElementSibling?.contains(author)).toBe(true);
      expect(author.getAttribute("href")).toBe("https://github.com/example");
      expect(screen.getByRole("heading", { name: "Section" }).id).toBe(
        "section",
      );
    },
  );

  it.each(["list", "article"])(
    "keeps coauthors in order with their own valid contacts in the %s",
    async (view) => {
      if (view === "list") {
        await renderPost(coauthors);
      } else {
        mocks.frontMatter = { title: "Notes", ...coauthors };
        render(await BlogPage(article));
      }

      const byline = screen.getByText("Zoe").closest("address");
      expect(byline?.textContent).toMatch(/Zoe.*Alex.*Sam/);
      expect(screen.queryByText("Fallback")).toBeNull();
      expect(screen.getByText("Alex").closest("a")).toBeNull();
      for (const email of ["zoe@example.org", "alex@example.org"]) {
        const link = screen.getByRole("link", { name: new RegExp(email) });
        expect(link.getAttribute("href")).toBe(`mailto:${email}`);
      }
      expect(
        Array.from(byline?.querySelectorAll("a") ?? [], (a) => a.href),
      ).toEqual([
        "https://github.com/zoe",
        "mailto:zoe@example.org",
        "mailto:alex@example.org",
        "https://example.org/sam",
      ]);
    },
  );

  it("publishes only sanitized names and profile URLs in Next metadata", async () => {
    mocks.frontMatter = { title: "Notes", ...coauthors };
    expect(await generateMetadata(article)).toHaveProperty("authors", [
      { name: "Zoe", url: "https://github.com/zoe" },
      { name: "Alex" },
      { name: "Sam", url: "https://example.org/sam" },
    ]);
    mocks.frontMatter = { title: "Notes", authors: [null, { name: 123 }] };
    const metadata = await generateMetadata(article);
    expect("authors" in metadata ? (metadata.authors ?? []) : []).toEqual([]);
  });

  it("keeps the update date and shows a single listed author's full email", async () => {
    const updated = "2026-05-22T00:00:00.000Z";
    mocks.frontMatter = {
      title: "Notes",
      timestamp: Date.parse(updated),
      authors: [{ name: "Alex", email: "alex@example.org" }],
    };
    const { container } = render(await BlogPage(article));
    expect(screen.getByText("alex@example.org").closest("a")?.href).toBe(
      "mailto:alex@example.org",
    );
    expect(container.querySelector("time")?.dateTime).toBe(updated);
  });

  it("falls back to the single author's name and visible email if no coauthor is valid", async () => {
    await renderPost({
      authors: [null, { name: " " }],
      author: " Alex Chen ",
      authorUrl: "https://example.org/alex",
      authorEmail: "alex+blog@example.org",
    });

    const title = screen.getByRole("link", { name: "Notes" });
    const profile = screen.getByRole("link", { name: "Alex Chen" });
    const email = screen.getByRole("link", { name: "alex+blog@example.org" });
    expect(title.nextElementSibling?.contains(profile)).toBe(true);
    expect(title.nextElementSibling?.contains(email)).toBe(true);
    expect(profile.getAttribute("href")).toBe("https://example.org/alex");
    expect(profile.getAttribute("target")).toBe("_blank");
    expect(profile.getAttribute("rel")?.split(" ")).toEqual(
      expect.arrayContaining(["author", "noopener", "noreferrer"]),
    );
    expect(email.getAttribute("href")).toBe("mailto:alex+blog@example.org");
    expect(email.textContent).toContain("alex+blog@example.org");
  });

  it.each([
    {},
    {
      authorUrl: "javascript:alert(1)",
      authorEmail: "alex@example.org?bcc=other@example.org",
    },
  ])(
    "keeps a plain byline for absent or invalid contacts (%j)",
    async (fields) => {
      await renderPost({ author: "Alex Chen", ...fields });
      const byline = screen.getByText("Alex Chen").closest("address");
      expect(byline?.querySelector("a")).toBeNull();
    },
  );

  it.each([{}, { author: " ", authorEmail: "alex@example.org" }])(
    "omits the entire byline without a name (%j)",
    async (fields) => {
      const { container } = await renderPost(fields);
      expect(container.querySelector("address")).toBeNull();
    },
  );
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
