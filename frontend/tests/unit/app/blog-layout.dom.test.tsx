import { run } from "@mdx-js/mdx";
import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { compileMdx } from "nextra/compile";
import { cloneElement, type ComponentProps, type ReactNode } from "react";
import * as jsxRuntime from "react/jsx-runtime";

const mocks = rs.hoisted(() => ({
  frontMatter: {} as Record<string, unknown>,
  zhFrontMatter: undefined as Record<string, unknown> | undefined,
  queryLang: undefined as string | undefined,
  body: "",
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
  useSearchParams: () =>
    new URLSearchParams(mocks.queryLang ? { lang: mocks.queryLang } : {}),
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
      : mocks.zhFrontMatter
        ? [
            {
              name: "notes",
              route: "/zh/posts/notes",
              frontMatter: mocks.zhFrontMatter,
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
  importPage: async (_slug: string[], lang: string) => {
    const code = await compileMdx(
      `---\ntitle: Notes\n---\n\n${mocks.body}\n\n## Section`,
      {
        filePath: `src/content/${lang}/posts/notes.mdx`,
        codeHighlight: false,
        mdxOptions: { remarkPlugins: [remarkBlogByline] },
      },
    );
    const page = await run(code, {
      ...jsxRuntime,
      useMDXComponents: () => ({}),
    });
    return { ...page, metadata: mocks.frontMatter };
  },
}));

rs.mock("nextra-theme-docs", () => ({
  LastUpdated: ({ date }: { date: Date }) => (
    <time dateTime={date.toISOString()} />
  ),
  Layout: ({
    navbar,
    footer,
    children,
    pageMap,
  }: {
    navbar?: ReactNode;
    footer?: ReactNode;
    children?: ReactNode;
    pageMap?: Array<{
      children?: Array<{ name?: string; route?: string; href?: string }>;
    }>;
  }) => (
    <>
      {navbar}
      <aside>
        {pageMap
          ?.flatMap((item) => item.children ?? [])
          .map((item) => (
            <a key={item.route} href={item.href ?? item.route}>
              {item.name}
            </a>
          ))}
      </aside>
      {children}
      {footer}
    </>
  ),
}));

import BlogPage, { generateMetadata } from "@/app/blog/[[...mdxPath]]/page";
import BlogLayout from "@/app/blog/layout";
import { PostList } from "@/components/landing/post-list";
import { getAllPosts } from "@/core/blog";
import { remarkBlogByline } from "@/core/blog/remark-byline.cjs";

beforeEach(() => {
  mocks.frontMatter = {};
  mocks.zhFrontMatter = undefined;
  mocks.queryLang = undefined;
  mocks.body = "## Notes";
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
    ["## Notes", 2],
    ["# Notes", 1],
    ["Introduction", 2],
    [`${calloutImport}# Notes`, 1],
    [
      'import {\r\n  Callout,\r\n} from "nextra/components";\r\n\r\n## Notes',
      2,
    ],
    [
      `${calloutImport}export const draft = false;\n\n{/* Title */}\n\n## Notes`,
      2,
    ],
    [`${calloutImport}Introduction`, 2],
    ["<aside>Introduction</aside>", 2],
    ["[example]: https://example.org\n\n# Notes", 1],
    ["Notes\n=====", 1],
    ["Notes\n-----", 2],
    [
      "export function helper() {\n  const n = 1;\n\n  return n;\n}\n\n## Notes",
      2,
    ],
  ] as const)(
    "places one byline under the article title for %j",
    async (body, level) => {
      mocks.body = body;
      mocks.frontMatter = {
        title: "Notes",
        author: "Alex Chen",
        authorUrl: "https://github.com/example",
      };
      const { container } = render(await BlogPage(article));
      const title = screen.getByRole("heading", { name: "Notes" });
      expect(title.tagName).toBe(`H${level}`);
      expect(container.querySelectorAll("address")).toHaveLength(1);
      const author = screen.getByRole("link", { name: "Alex Chen" });
      expect(title.nextElementSibling?.contains(author)).toBe(true);
      expect(author.getAttribute("href")).toBe("https://github.com/example");
      expect(screen.getByRole("heading", { name: "Section" }).id).toBe(
        "section",
      );
    },
  );

  it("keeps later H1 headings without repeating the byline", async () => {
    mocks.frontMatter = { title: "Notes", ...coauthors };
    mocks.body = "# Notes\n\n# Another heading";
    const { container } = render(await BlogPage(article));
    const title = screen.getByRole("heading", { name: "Notes", level: 1 });
    expect(screen.getAllByRole("heading", { level: 1 })).toHaveLength(2);
    expect(container.querySelectorAll("address")).toHaveLength(1);
    expect(title.nextElementSibling).toBe(container.querySelector("address"));
  });

  it("keeps the Markdown title and its anchor without authors", async () => {
    mocks.frontMatter = { title: "Front matter title" };
    mocks.body = "Notes\n-----\n\n# More";
    const { container } = render(await BlogPage(article));
    expect(container.querySelector("address")).toBeNull();
    expect(screen.queryByText("Front matter title")).toBeNull();
    expect(screen.getByRole("heading", { name: "Notes" }).id).toBe("notes");
    expect(
      screen.getByRole("heading", { name: "More", level: 1 }),
    ).toBeTruthy();
  });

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
    { authorUrl: "https:github.com/alex" },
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

describe("Blog recent posts language", () => {
  it("updates the recent title when the article language changes on the same route", async () => {
    mocks.frontMatter = { title: "English Notes" };
    mocks.zhFrontMatter = { title: "中文笔记" };
    mocks.localeCookie = "zh-CN";
    mocks.queryLang = "en";
    const element = await BlogLayout({ children: <main>Article</main> });
    const { rerender } = render(element);
    expect(screen.getByRole("link", { name: "English Notes" })).toBeTruthy();
    expect(screen.queryByRole("link", { name: "中文笔记" })).toBeNull();
    mocks.queryLang = "zh";
    rerender(cloneElement(element));
    expect(screen.getByRole("link", { name: "中文笔记" })).toBeTruthy();
  });

  it("uses the site locale without a valid article language and keeps single-language posts", async () => {
    mocks.frontMatter = { title: "English Notes" };
    mocks.localeCookie = "zh-CN";
    mocks.queryLang = "invalid";
    const element = await BlogLayout({ children: <main>Article</main> });
    render(element);
    const post = screen.getByRole("link", { name: "English Notes" });
    expect(post.getAttribute("href")).toBe("/blog/notes");
  });
});
