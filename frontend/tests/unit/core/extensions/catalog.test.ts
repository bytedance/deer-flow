import { readdirSync, readFileSync } from "node:fs";
import { resolve } from "node:path";

import { expect, rs, test } from "@rstest/core";

import {
  fetchExtensionCatalog,
  parseRegistry,
  extensionCatalog,
  extensionDirectory,
} from "@/core/extensions/catalog";
import { extensionDocumentCategories } from "@/core/extensions/documentation";
import { pluginPages } from "@/core/extensions/pages";
import {
  EXTENSION_ICONS,
  type LoadedContribution,
} from "@/core/extensions/registry";
import { enUS } from "@/core/i18n/locales/en-US";

const contribution: LoadedContribution = {
  namespace: "community.bookmarks",
  module: null,
  entry: null,
  title: "Deployment bookmarks",
  description: "Configured bookmarks",
  settings: { enabled: false },
};

test("catalog covers every bundled extension package even without runtime registrations", () => {
  const packages = readdirSync(resolve(process.cwd(), "../examples")).filter(
    (name) => name.startsWith("deerflow-extension-"),
  );
  expect(extensionCatalog.map((entry) => entry.package).sort()).toEqual(
    packages.sort(),
  );
  const entries = extensionDirectory([], enUS.extensions.catalog);
  expect(entries).toHaveLength(packages.length);
  expect(entries.every((entry) => entry.loaded === undefined)).toBe(true);
});

test("catalog merge namespaces match the corresponding bundled plugin declarations", () => {
  for (const entry of extensionCatalog) {
    const directory = resolve(process.cwd(), "../examples", entry.package);
    const namespaces = readdirSync(directory, { recursive: true })
      .filter((path) => typeof path === "string" && path.endsWith(".py"))
      .flatMap((path) =>
        [
          ...readFileSync(resolve(directory, String(path)), "utf8").matchAll(
            /\b(?:namespace|NAMESPACE)\s*=\s*["']([^"']+)["']/g,
          ),
        ].map((match) => match[1]),
      );
    expect(namespaces, entry.package).toEqual(
      entry.namespace === null ? [] : [entry.namespace],
    );
  }
});

test("merges by namespace without duplicating catalog entries or guessing backend-only status", () => {
  const entries = extensionDirectory([contribution], enUS.extensions.catalog);
  expect(entries).toHaveLength(extensionCatalog.length);
  expect(
    entries.find((entry) => entry.id === contribution.namespace)?.loaded
      ?.settings.enabled,
  ).toBe(false);
  expect(
    entries.find((entry) => entry.package === "deerflow-extension-example")
      ?.loaded,
  ).toBeUndefined();
});

test("preserves custom deployment extensions and module failures", () => {
  const failed = {
    ...contribution,
    namespace: "company.custom",
    error: "module failed",
  };
  const entries = extensionDirectory([failed], enUS.extensions.catalog);
  expect(entries).toHaveLength(extensionCatalog.length + 1);
  expect(entries.find((entry) => entry.id === failed.namespace)?.loaded).toBe(
    failed,
  );
  expect(entries.find((entry) => entry.id === failed.namespace)?.title).toBe(
    failed.title,
  );
});

test("installed documentation clears bundled requirements while retaining the README fallback", () => {
  for (const requirements of [undefined, []]) {
    const loaded = {
      ...contribution,
      documentation: {
        schema_version: 1 as const,
        id: contribution.namespace,
        locales: {
          en: {
            title: "Installed",
            description: "Current package",
            usage: [{ title: "Start", description: "Use the package" }],
            ...(requirements ? { requirements } : {}),
          },
        },
      },
    };
    const entry = extensionDirectory([loaded], enUS.extensions.catalog).find(
      (item) => item.id === loaded.namespace,
    )!;
    expect(entry.title).toBe("Installed");
    expect(entry.requirements ?? []).toEqual([]);
    expect(entry.guide).toContain("deerflow-extension-bookmarks#readme");
  }
});

test("installed guides of migrated examples open the package's own repository", () => {
  const examples = "https://github.com/bytedance/deer-flow/tree/main/examples/";
  const office =
    "https://github.com/deer-flow/deerflow-extension-office-preview";
  const usage = [{ title: "Start", description: "Open a file" }];
  const registry = parseRegistry({
    schema_version: 1,
    entries: [
      {
        kind: "extension",
        id: "deer-flow/deerflow-extension-office-preview",
        namespace: "office-preview",
        repository_url: office,
        docs_url: `${office}#readme`,
        distribution: {
          type: "pypi",
          package: "deerflow-extension-office-preview",
        },
        locales: { en: { title: "Office", description: "Preview", usage } },
      },
    ],
  });
  const guide = (
    docs_url: string | undefined,
    { namespace = "office-preview", locale = "en-US", catalog = registry } = {},
  ) =>
    extensionDirectory(
      docs_url
        ? [
            {
              ...contribution,
              namespace,
              documentation: {
                schema_version: 1 as const,
                id: namespace,
                docs_url,
                locales: {
                  en: { title: "Office", description: "Preview", usage },
                  zh: { title: "Office 文件预览", description: "预览", usage },
                },
              },
            },
          ]
        : [],
      enUS.extensions.catalog,
      locale,
      catalog,
    ).find((item) => item.id === namespace)?.guide;

  const legacy = `${examples}deerflow-extension-office-preview`;
  for (const locale of ["en-US", "zh-CN"]) {
    for (const url of [legacy, `${legacy}#readme`, `${legacy}/README.md`]) {
      expect(guide(url, { locale })).toBe(`${office}#readme`);
    }
    // The registry alone, and the old manifest without a registry.
    expect(guide(undefined, { locale })).toBe(`${office}#readme`);
    expect(guide(legacy, { locale, catalog: [] })).toBe(`${office}#readme`);
  }

  // Sharing the namespace does not make a custom package the migrated one.
  for (const url of [
    "https://docs.example.com/office",
    "https://github.com/acme/deer-flow/tree/main/examples/deerflow-extension-office-preview",
    `${examples}deerflow-extension-office-preview-pro#readme`,
    `${examples}deerflow-extension-example#readme`,
  ]) {
    expect(guide(url)).toBe(url);
  }
  // Examples that still live in the host repository.
  for (const item of extensionCatalog) {
    const url = `${examples}${item.package}#readme`;
    expect(guide(url, { namespace: item.namespace ?? "company.example" })).toBe(
      url,
    );
  }
});

test("documentation matches language tags by case-insensitive exact match then language", () => {
  const page = {
    ...contribution,
    documentation: {
      schema_version: 1 as const,
      id: contribution.namespace,
      locales: {
        "en-us": {
          title: "English",
          description: "English",
          usage: [{ title: "Start", description: "Start" }],
        },
        zh: {
          title: "中文",
          description: "中文",
          usage: [{ title: "开始", description: "开始" }],
        },
        "zh-cn": {
          title: "简体",
          description: "简体",
          usage: [{ title: "开始", description: "开始" }],
        },
      },
    },
  };
  for (const [locale, title] of [
    ["en-US", "English"],
    ["zh-CN", "简体"],
    ["zh-TW", "中文"],
    ["fr-FR", "English"],
  ]) {
    expect(
      extensionDirectory([page], enUS.extensions.catalog, locale).find(
        (item) => item.id === page.namespace,
      )?.title,
    ).toBe(title);
  }
});

test("carries documentation category and icon metadata with safe fallbacks", () => {
  // Installed bundled package without category/icon retains catalog metadata.
  const legacyBookmarks: LoadedContribution = {
    ...contribution,
    documentation: {
      schema_version: 1,
      id: contribution.namespace,
      locales: {
        "en-US": {
          title: "Legacy Bookmarks",
          description: "Old package",
          usage: [{ title: "Start", description: "Use it" }],
        },
      },
    },
  };
  expect(
    extensionDirectory([legacyBookmarks], enUS.extensions.catalog).find(
      (item) => item.id === contribution.namespace,
    ),
  ).toMatchObject({ category: "workspace", icon: "bookmark" });

  // Custom extension with documented metadata uses it; undocumented falls back to "other".
  const documentedCustom: LoadedContribution = {
    ...contribution,
    namespace: "company.audit",
    documentation: {
      schema_version: 1,
      id: "company.audit",
      category: "governance",
      icon: "shield-alert",
      locales: {
        "en-US": {
          title: "Audit helper",
          description: "Checks runs.",
          usage: [{ title: "Run", description: "Works automatically." }],
        },
      },
    },
  };
  const undocumentedCustom: LoadedContribution = {
    ...contribution,
    namespace: "company.legacy",
  };
  const merged = extensionDirectory(
    [documentedCustom, undocumentedCustom],
    enUS.extensions.catalog,
  );
  expect(merged.find((item) => item.id === "company.audit")).toMatchObject({
    category: "governance",
    icon: "shield-alert",
  });
  expect(merged.find((item) => item.id === "company.legacy")).toMatchObject({
    category: "other",
  });
});

test("frontend categories and icons stay in lockstep with backend documentation contract", () => {
  const source = readFileSync(
    resolve(
      process.cwd(),
      "../backend/packages/harness/deerflow/extensions/documentation.py",
    ),
    "utf8",
  );
  const parseTuple = (name: string) => {
    const match = new RegExp(`${name}\\s*=\\s*\\(([\\s\\S]*?)\\)`).exec(source);
    expect(match, `${name} tuple not found`).toBeTruthy();
    return [...match![1]!.matchAll(/"([^"]+)"/g)].map((item) => item[1]);
  };
  expect([...extensionDocumentCategories]).toEqual(parseTuple("CATEGORIES"));
  expect(Object.keys(EXTENSION_ICONS).sort()).toEqual(
    parseTuple("ICONS").sort(),
  );
});

test("pluginPages falls back to documentation icon when frontend module omits one", () => {
  const loaded: LoadedContribution = {
    ...contribution,
    namespace: "community.agent-teams",
    settings: { enabled: true },
    documentation: {
      schema_version: 1,
      id: "community.agent-teams",
      icon: "users",
      locales: {
        "en-US": {
          title: "Agent teams",
          description: "Collaborate",
          usage: [{ title: "Start", description: "Use it" }],
        },
      },
    },
    extension: {
      apiVersion: 1,
      module: "teams.v1",
      surfaces: [
        {
          id: "teams",
          slot: "page",
          title: "Teams",
          mount: () => ({ dispose: () => undefined }),
        },
      ],
    },
  };
  expect(pluginPages([loaded])[0]?.icon).toBe("users");
});

test("registry discovery validates links, localizes metadata and merges by published namespace", () => {
  const pkg = "acme-team-tools";
  const copy = {
    title: "Teams",
    description: "Demo",
    usage: [{ title: "Start", description: "Go" }],
  };
  const item = {
    kind: "extension",
    id: "acme/" + pkg,
    namespace: "acme.collaboration",
    icon: "users",
    repository_url: "https://github.com/acme/" + pkg,
    distribution: { type: "pypi", package: pkg },
    locales: { en: copy, zh: { ...copy, title: "团队" } },
  };
  const data = parseRegistry({
    schema_version: 1,
    entries: [
      item,
      item,
      { ...item, namespace: "bad id" },
      { ...item, kind: "mcp" },
      { ...item, docs_url: "javascript:alert(1)" },
      null,
    ],
  });
  expect(data).toHaveLength(2);
  const runtime = { ...contribution, namespace: "acme.collaboration" };
  const entries = extensionDirectory(
    [runtime],
    enUS.extensions.catalog,
    "zh-CN",
    data,
  );
  expect(entries).toHaveLength(extensionCatalog.length + 1);
  expect(entries.at(-1)).toMatchObject({
    title: runtime.title,
    description: runtime.description,
    id: item.namespace,
    loaded: runtime,
    registryMatch: { title: "团队", package: pkg, guide: item.repository_url },
  });
  expect(entries.at(-1)?.guide).toBeUndefined();
  expect(entries.at(-1)?.package).toBeUndefined();
  expect(entries.at(-1)?.icon).toBeUndefined();
  for (const namespace of [undefined, "catalog/demoCase"]) {
    const catalog = parseRegistry({
      schema_version: 1,
      entries: [{ ...item, namespace, icon: undefined }],
    });
    const result = extensionDirectory(
      [],
      enUS.extensions.catalog,
      "en",
      catalog,
    );
    expect(result.at(-1)?.id).toBe(namespace ?? `registry/${item.id}`);
    expect(result.at(-1)?.icon).toBeUndefined();
  }
  expect(() => parseRegistry({ schema_version: 2, entries: [] })).toThrow();
});

test("plain registry listings require name, summary and a safe guide", () => {
  const entry = {
    id: "org/demo",
    kind: "extension",
    repository_url: "https://github.com/org/demo",
    distribution: { type: "pypi", package: "demo" },
    name: "Demo",
    summary: "Demo tools",
    docs_url: "https://example.org/docs",
  };
  const data = parseRegistry({
    schema_version: 1,
    entries: [
      entry,
      { ...entry, summary: " " },
      { ...entry, docs_url: "javascript:alert(1)" },
      { ...entry, repository_url: "http://example.org" },
      { ...entry, locales: {}, summary: "" },
      { ...entry, docs_url: undefined },
    ],
  });
  expect(data).toHaveLength(1);
  expect(
    extensionDirectory([], enUS.extensions.catalog, "zh-CN", data).at(-1),
  ).toMatchObject({
    title: entry.name,
    description: entry.summary,
    guide: entry.docs_url,
  });
});

test("invalid translations fall back only to complete, safe plain listings", () => {
  const item = {
    id: "org/demo",
    kind: "extension",
    repository_url: "https://github.com/org/demo",
    distribution: { type: "pypi", package: "demo" },
    name: "Plain title",
    summary: "Plain description",
    docs_url: "https://example.org/guide",
    locales: {
      en: { title: "Localized", description: "Description", usage: [] },
    },
  };
  const data = parseRegistry({
    schema_version: 1,
    entries: [
      item,
      { ...item, docs_url: "javascript:alert(1)" },
      { ...item, summary: undefined },
      { ...item, repository_url: "http://example.org" },
    ],
  });
  expect(data).toHaveLength(1);
  expect(
    extensionDirectory([], enUS.extensions.catalog, "en", data).at(-1),
  ).toMatchObject({
    title: item.name,
    description: item.summary,
    guide: item.docs_url,
  });
});

test("disabled registry skips fetch and mirrors receive no credentials or referrer", async () => {
  const request = rs
    .spyOn(globalThis, "fetch")
    .mockResolvedValue(Response.json({ schema_version: 1, entries: [] }));
  try {
    const { signal } = new AbortController();
    for (const disabled of [undefined, ""]) {
      expect(await fetchExtensionCatalog(disabled, signal)).toEqual([]);
    }
    expect(request).not.toHaveBeenCalled();
    const mirror = "/mirror/catalog.json";
    await fetchExtensionCatalog(mirror, signal);
    expect(request).toHaveBeenCalledWith(
      mirror,
      expect.objectContaining({
        credentials: "omit",
        referrerPolicy: "no-referrer",
      }),
    );
  } finally {
    request.mockRestore();
  }
});
