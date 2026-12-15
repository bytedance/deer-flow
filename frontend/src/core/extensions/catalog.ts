import { z } from "zod";

import type { Translations } from "@/core/i18n/locales/types";

import {
  documentationSchema,
  bundledMetadata,
  localizeDocumentation,
  type ExtensionCategory,
} from "./documentation";
import type { LoadedContribution } from "./registry";

// Discovery metadata only: catalog entries never enter the runtime module loader.
export const extensionCatalog = [
  {
    key: "bookmarks",
    package: "deerflow-extension-bookmarks",
    namespace: "community.bookmarks",
  },
  { key: "example", package: "deerflow-extension-example", namespace: null },
] as const;

export interface ExtensionCatalogEntry {
  id: string;
  title: string;
  description: string;
  category: ExtensionCategory;
  package?: string;
  guide?: string;
  icon?: string;
  loaded?: LoadedContribution;
  gettingStarted?: { title: string; description: string }[];
  requirements?: string[];
}

// Preserve existing deep links and icons until Registry v1 exposes manifest IDs.
const legacy: Record<string, [string, string]> = {
  "deerflow-extension-agent-teams": ["community.agent-teams", "users"],
  "deerflow-extension-jev-classify": ["community.jev-classify", "tags"],
  "deerflow-extension-jev-context": ["community.jev-context", "scissors"],
  "deerflow-extension-jev-screening": ["catalog/screening", "shield-alert"],
  "deerflow-extension-knowledge": ["catalog/knowledge", "sparkles"],
  "deerflow-extension-knowledge-suite": ["knowledge-suite", "book-open"],
  "deerflow-extension-knowledge-center": ["knowledge-center", "book-open"],
  "deerflow-extension-knowledge-management": [
    "knowledge-management",
    "file-up",
  ],
  "deerflow-extension-knowledge-platform": [
    "knowledge-platform",
    "folder-tree",
  ],
  "deerflow-extension-lightrag": ["catalog/lightrag", "waypoints"],
  "deerflow-extension-office-preview": ["office-preview", "file-text"],
  "deerflow-extension-report-sections": [
    "community.report-sections",
    "pen-line",
  ],
  "deerflow-extension-retrieval": ["example.retrieval", "file-search"],
  "deerflow-extension-run-postmortem": ["community.run-postmortem", "activity"],
  "deerflow-extension-skill-evolution": [
    "catalog/skillEvolution",
    "flask-conical",
  ],
  "deerflow-extension-weknora": ["catalog/weknora", "database"],
  "deerflow-extension-workflows": ["community.workflows", "git-branch"],
  "deerflow-extension-workspace-search": ["catalog/workspaceSearch", "search"],
};

const registryItem = documentationSchema.omit({ schema_version: true }).extend({
  kind: z.literal("extension"),
  id: z.string().regex(/^[\w.-]+\/[\w.-]+$/),
  repository_url: documentationSchema.shape.docs_url.unwrap(),
  distribution: z.object({
    type: z.literal("pypi"),
    package: z.string().regex(/^[a-zA-Z0-9][a-zA-Z0-9._-]*$/),
  }),
});

export function parseRegistry(data: unknown) {
  const catalog = z
    .object({ schema_version: z.literal(1), entries: z.array(z.unknown()) })
    .parse(data);
  return catalog.entries.flatMap((raw) => {
    const result = registryItem.safeParse(raw);
    return result.success ? [result.data] : [];
  });
}

export function extensionDirectory(
  loaded: LoadedContribution[],
  copy: Translations["extensions"]["catalog"],
  locale = "en-US",
  registry: ReturnType<typeof parseRegistry> = [],
): ExtensionCatalogEntry[] {
  const entries: ExtensionCatalogEntry[] = extensionCatalog.map((item) => {
    const meta = bundledMetadata(item.package);
    return {
      id: item.namespace ?? `catalog/${item.key}`,
      ...copy[item.key],
      category: meta.category,
      package: item.package,
      guide: `https://github.com/bytedance/deer-flow/tree/main/examples/${item.package}#readme`,
      icon: meta.icon,
      loaded: loaded.find((entry) => entry.namespace === item.namespace),
    };
  });
  for (const item of registry) {
    const pkg = item.distribution.package;
    const alias =
      item.id === "deer-flow/" + pkg && Object.hasOwn(legacy, pkg)
        ? legacy[pkg]
        : undefined;
    const id = alias?.[0] ?? "registry/" + item.id;
    if (entries.some((entry) => entry.id === id || entry.package === pkg))
      continue;
    entries.push({
      id,
      package: pkg,
      ...localizeDocumentation(item, locale),
      category: item.category ?? "other",
      icon: alias?.[1],
      guide: item.docs_url ?? item.repository_url,
    });
  }
  for (const entry of loaded) {
    const page =
      entry.documentation?.id === entry.namespace
        ? entry.documentation
        : undefined;
    const existing = entries.find((item) => item.id === entry.namespace);
    if (existing) {
      existing.loaded = entry;
      if (page)
        Object.assign(existing, localizeDocumentation(page, locale), {
          category: page.category ?? existing.category,
          icon: page.icon ?? existing.icon,
          guide: page.docs_url ?? existing.guide,
        });
      continue;
    }
    entries.push({
      id: entry.namespace,
      title: entry.title,
      description: entry.description,
      category: page?.category ?? "other",
      icon: page?.icon,
      ...(page ? localizeDocumentation(page, locale) : {}),
      guide: page?.docs_url,
      loaded: entry,
    });
  }
  return entries;
}
