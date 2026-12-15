import { notFound } from "next/navigation";
import { importPage } from "nextra/pages";
import { LastUpdated } from "nextra-theme-docs";
import { cache, type ComponentProps } from "react";

import { PostByline } from "@/components/landing/post-byline";
import { PostList, PostMeta } from "@/components/landing/post-list";
import {
  BLOG_LANGS,
  type BlogLang,
  formatTagName,
  getAllPosts,
  getBlogAuthors,
  getBlogIndexData,
  getPreferredBlogLang,
} from "@/core/blog";
import { getI18n } from "@/core/i18n/server";

import { useMDXComponents as getMDXComponents } from "../../../mdx-components";

// eslint-disable-next-line @typescript-eslint/unbound-method
const { wrapper: Wrapper, h1: H1, h2: H2 } = getMDXComponents();

function getTitleHeading(sourceCode: string) {
  let body = sourceCode
    .replace(/^---[ \t]*\r?\n[\s\S]*?\n---[ \t]*\r?\n/, "")
    .trimStart();

  // MDX module blocks end at a blank line. Skip them and leading comments,
  // but stop at visible content so a later section never becomes the title.
  const moduleBlock = /^(?:import|export) .*?\r?\n[ \t]*\r?\n/s;
  const comment = /^\{\/\*.*?\*\/\}/s;
  while (true) {
    const hidden = moduleBlock.exec(body) ?? comment.exec(body);
    if (!hidden) break;
    body = body.slice(hidden[0].length).trimStart();
  }

  if (body.startsWith("# ")) return "h1";
  if (body.startsWith("## ")) return "h2";
}

async function resolveBlogLang(queryLang: unknown) {
  const requested = BLOG_LANGS.find((lang) => lang === queryLang);
  if (requested) return requested;
  const { locale } = await getI18n();
  return getPreferredBlogLang(locale);
}

const loadBlogPage = cache(async function loadBlogPage(
  mdxPath: string[] | undefined,
  preferredLang?: BlogLang,
) {
  const slug = mdxPath ?? [];
  const matches = await Promise.all(
    BLOG_LANGS.map(async (lang) => {
      try {
        // Try every localized source for the same public /blog slug,
        // then pick the best match for the current locale.
        const page = await importPage([...slug], lang);
        return { lang, page };
      } catch {
        return null;
      }
    }),
  );

  const availableMatches = matches.filter(
    (match): match is NonNullable<(typeof matches)[number]> => match !== null,
  );

  if (availableMatches.length === 0) {
    return null;
  }

  const selected =
    (preferredLang
      ? availableMatches.find(({ lang }) => lang === preferredLang)
      : undefined) ?? availableMatches[0];

  if (!selected) {
    return null;
  }

  const authors = getBlogAuthors(selected.page.metadata);
  return {
    ...selected.page,
    authors,
    lang: selected.lang,
    metadata: {
      ...selected.page.metadata,
      // Next.js also reads `authors` for document metadata.
      authors: authors.map(({ name, url }) => ({ name, url })),
      languages: availableMatches.map(({ lang }) => lang),
    },
    slug,
  };
});

export async function generateMetadata(props) {
  const params = await props.params;
  const mdxPath = params.mdxPath ?? [];

  if (mdxPath.length === 0) {
    return {
      title: "Blog",
    };
  }

  if (mdxPath[0] === "tags" && mdxPath[1]) {
    return {
      title: formatTagName(mdxPath[1]),
    };
  }

  const preferredLang = await resolveBlogLang((await props.searchParams)?.lang);
  const page = await loadBlogPage(mdxPath, preferredLang);

  if (!page) {
    return {};
  }

  return page.metadata;
}

export default async function Page(props) {
  const params = await props.params;
  const mdxPath = params.mdxPath ?? [];
  const preferredLang = await resolveBlogLang((await props.searchParams)?.lang);

  if (mdxPath.length === 0) {
    const posts = await getAllPosts(preferredLang);
    return (
      <Wrapper
        toc={[]}
        metadata={{ title: "All Posts", filePath: "blog/index.mdx" }}
        sourceCode=""
      >
        <PostList title="All Posts" posts={posts} />
      </Wrapper>
    );
  }

  if (mdxPath[0] === "tags" && mdxPath[1]) {
    let tag: string;
    try {
      tag = decodeURIComponent(mdxPath[1]);
    } catch {
      notFound();
    }
    const title = formatTagName(tag);
    const { posts } = await getBlogIndexData(preferredLang, { tag });

    if (posts.length === 0) {
      notFound();
    }

    return (
      <Wrapper
        toc={[]}
        metadata={{ title, filePath: "blog/index.mdx" }}
        sourceCode=""
      >
        <PostList
          title={title}
          description={`${posts.length} posts with the tag “${title}”`}
          posts={posts}
        />
      </Wrapper>
    );
  }

  const page = await loadBlogPage(mdxPath, preferredLang);

  if (!page) {
    notFound();
  }

  const {
    default: MDXContent,
    toc,
    metadata: { timestamp, ...metadata },
    sourceCode,
    lang,
    slug,
    authors,
  } = page;
  const byline = authors.length > 0 && <PostByline authors={authors} />;
  const titleHeading = byline && getTitleHeading(sourceCode);
  const Heading = titleHeading === "h1" ? H1 : H2;
  // Nextra includes h2 in the TOC but omits h1. Keep its original anchors.
  const components = titleHeading && {
    [titleHeading]: (props: ComponentProps<"h1" | "h2">) => (
      <>
        <Heading {...props} />
        {(titleHeading === "h1" || props.id === toc[0]?.id) && byline}
      </>
    ),
  };
  const postMetaData = metadata as {
    date?: string;
    languages?: string[];
    tags?: unknown;
  };

  return (
    <Wrapper toc={toc} metadata={metadata} sourceCode={sourceCode}>
      <PostMeta
        currentLang={lang}
        date={
          typeof postMetaData.date === "string" ? postMetaData.date : undefined
        }
        languages={postMetaData.languages}
        pathname={slug.length === 0 ? "/blog" : `/blog/${slug.join("/")}`}
      />
      {byline && !titleHeading && (
        <>
          <H2>{metadata.title}</H2>
          {byline}
        </>
      )}
      <MDXContent
        {...props}
        components={components}
        params={{ ...params, lang, mdxPath: slug }}
      />
      {/* Render directly because Nextra's wrapper can clone an unresolved
          LastUpdated component during server rendering. */}
      {timestamp && (
        <div className="text-muted-foreground mt-12 text-end text-xs">
          <LastUpdated date={new Date(timestamp)} />
        </div>
      )}
    </Wrapper>
  );
}
