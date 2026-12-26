"use client";

import { useSearchParams } from "next/navigation";
import type { PageMapItem } from "nextra";
import { Layout } from "nextra-theme-docs";
import type { ReactNode } from "react";

import type { BlogLang } from "@/core/blog";

export function BlogLayoutClient({
  children,
  fallbackLang,
  footer,
  navbar,
  pageMaps,
}: {
  children: ReactNode;
  fallbackLang: BlogLang;
  footer: ReactNode;
  navbar: ReactNode;
  pageMaps: Record<BlogLang, PageMapItem[]>;
}) {
  const requestedLang = useSearchParams().get("lang");
  const lang =
    requestedLang === "en" || requestedLang === "zh"
      ? requestedLang
      : fallbackLang;
  return (
    <Layout
      navbar={navbar}
      pageMap={pageMaps[lang]}
      sidebar={{ defaultOpen: true }}
      docsRepositoryBase="https://github.com/bytedance/deer-flow/tree/main/frontend"
      footer={footer}
    >
      {children}
    </Layout>
  );
}
