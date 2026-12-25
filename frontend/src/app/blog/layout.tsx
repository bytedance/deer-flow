import "katex/dist/katex.min.css";

import { BlogLayoutClient } from "@/components/landing/blog-layout-client";
import { Footer } from "@/components/landing/footer";
import { Header } from "@/components/landing/header";
import { getBlogIndexData, getPreferredBlogLang } from "@/core/blog";
import { detectLocaleServer } from "@/core/i18n/server";
import "nextra-theme-docs/style.css";

export default async function BlogLayout({ children }) {
  const [locale, en, zh] = await Promise.all([
    detectLocaleServer(),
    getBlogIndexData("en"),
    getBlogIndexData("zh"),
  ]);

  return (
    <BlogLayoutClient
      navbar={
        <Header className="relative max-w-full" homeURL="/" locale={locale} />
      }
      pageMaps={{ en: en.pageMap, zh: zh.pageMap }}
      fallbackLang={getPreferredBlogLang(locale) ?? "en"}
      footer={<Footer locale={locale} />}
    >
      {children}
    </BlogLayoutClient>
  );
}
