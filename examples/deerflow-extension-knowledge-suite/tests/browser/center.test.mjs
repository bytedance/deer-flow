import assert from "node:assert/strict";
import test from "node:test";
import { readFile, readdir } from "node:fs/promises";
import * as center from "../../deerflow_extension_knowledge_suite/browser/static/center.mjs";
import { copy } from "../../deerflow_extension_knowledge_suite/browser/static/copy.mjs";

test("the selector uses the real title, never an upstream UUID", () => {
  assert.equal(typeof center.libraryLabel, "function");
  assert.equal(center.libraryLabel({ native_base_id: "kb-uuid", title: "Operations" }, copy.en), "Operations");
  assert.equal(center.libraryLabel({ native_base_id: "kb-uuid" }, copy.zh), "名称未同步");
});

test("document pages keep a bounded next and previous", () => {
  assert.equal(typeof center.documentPaging, "function");
  assert.deepEqual(center.documentPaging({ page: 2, page_size: 20, total: 50 }), { previous: 1, next: 3 });
  assert.deepEqual(center.documentPaging({ page: 3, page_size: 20, total: 50 }), { previous: 2, next: null });
});


class Element {
  constructor(tag) {
    this.tag = tag;
    this.own = "";
    this.children = [];
    this.value = "";
    this.listeners = {};
    this.hidden = false;
  }
  set textContent(value) { this.own = value; this.children = []; }
  get textContent() { return this.own + this.children.map((node) => node.textContent).join(" "); }
  get visibleText() { return this.hidden ? "" : this.own + this.children.map((node) => node.visibleText).join(" "); }
  setAttribute(key, value) { if (key === "value") this.value = value; }
  append(...children) {
    this.children.push(...children);
    if (this.tag === "select" && this.children.length && !this.value) this.value = this.children[0].value;
  }
  replaceChildren(...children) { this.children = []; this.own = ""; this.value = ""; this.append(...children); }
  addEventListener(event, handler) { this.listeners[event] = handler; }
}

test("mounted center shows existing documents even when management capabilities are denied", async () => {
  const document = globalThis.document;
  globalThis.document = { createElement: (tag) => new Element(tag) };
  try {
    const root = new Element("root");
    const lifetime = new AbortController();
    const calls = [];
    const deps = {
      locale: "en", signal: lifetime.signal, async requestBackend(path) {
        calls.push(path);
        if (path.endsWith("/spaces")) return Response.json({ items: [{ space_id: "ops", title: "Workspace" }] });
        if (path.endsWith("/spaces/ops"))
          return Response.json({ resources: [{ title: "Operations", resource_id: "rk-id", native_base_id: "a-private-uuid", operations: ["browse"] }] });
        if (path.includes("/documents?"))
          return Response.json({ items: [{ id: "doc-a", title: "handbook.pdf", status: "completed" }], page: 1, page_size: 20, total: 1 });
        return new Response(null, { status: 403 });
      },
    };
    const instance = center.mountCenter(root, deps);
    for (let i = 0; i < 10 && !root.textContent.includes("handbook.pdf"); i++)
      await new Promise((resolve) => setImmediate(resolve));
    assert.match(root.textContent, /Operations/);
    assert.match(root.textContent, /handbook\.pdf/);
    assert.doesNotMatch(root.textContent, /Submit document/);
    assert.ok(calls.some((path) => path.includes("/documents?page=1")));
    instance.dispose();
    assert.equal(root.textContent, "");
  } finally {
    globalThis.document = document;
  }
});


async function renderLibraryCenter({ mode, role, canManage, exposeLibrary = true, locale = "en" }) {
  const document = globalThis.document;
  globalThis.document = { createElement: (tag) => new Element(tag) };
  const root = new Element("root");
  const lifetime = new AbortController();
  const calls = [];
  const scope = mode === "tenant_roles" ? "tenant" : "team";
  const title = mode === "tenant_roles" ? "Internal tenant scope" : "Team workspace";
  const instance = center.mountCenter(root, {
    locale, signal: lifetime.signal,
    async requestBackend(path) {
      calls.push(path);
      if (path.endsWith("/spaces"))
        return Response.json({ mode, items: [{ space_id: scope, title, role }] });
      if (path.endsWith("/spaces/" + scope))
        return Response.json({ resources: exposeLibrary ? [
          { title: "DeerFlow runbooks", resource_id: "kb-resource", operations: ["browse"] },
        ] : [] });
      if (path.includes("/documents?"))
        return Response.json({ items: [{ id: "doc-a", title: "operations.pdf", status: "completed" }], page: 1, page_size: 20, total: 1 });
      if (path.endsWith("/capabilities") && canManage)
        return Response.json({ operations: ["upload"], processing_options: [] });
      if (path.endsWith("/admin/access")) return Response.json({});
      return new Response(null, { status: 403 });
    },
  });
  try {
    await new Promise((resolve) => setImmediate(resolve));
    return { visible: root.visibleText, calls };
  } finally {
    instance.dispose();
    globalThis.document = document;
  }
}

test("tenant visitor sees real libraries and documents without spaces or legacy access requests", async () => {
  const { visible, calls } = await renderLibraryCenter({ mode: "tenant_roles", role: "viewer", canManage: false });
  assert.doesNotMatch(visible, /space|Access management|Internal tenant scope|Submit document/i);
  assert.match(visible, /Reload knowledge bases/);
  assert.match(visible, /DeerFlow runbooks/);
  assert.match(visible, /operations[.]pdf/);
  assert.ok(calls.some((path) => path.endsWith("/spaces/tenant")));
  assert.ok(calls.some((path) => path.endsWith("/spaces/tenant/resources/kb-resource/documents?page=1")));
  assert.ok(calls.every((path) => !path.endsWith("/admin/access")));
});

test("tenant manager keeps backend-authorized document management and never sees per-account grants", async () => {
  const { visible, calls } = await renderLibraryCenter({ mode: "tenant_roles", role: "manager", canManage: true });
  assert.match(visible, /DeerFlow runbooks/);
  assert.match(visible, /operations[.]pdf/);
  assert.match(visible, /Upload file/);
  assert.match(visible, /Submit document/);
  assert.doesNotMatch(visible, /space|Access management|Internal tenant scope/i);
  assert.ok(calls.every((path) => !path.endsWith("/admin/access")));
});

test("tenant empty state is about knowledge bases, not spaces, in Chinese", async () => {
  const { visible, calls } = await renderLibraryCenter({
    mode: "tenant_roles", role: "viewer", canManage: false, exposeLibrary: false, locale: "zh-CN",
  });
  assert.match(visible, /暂无可用知识库/);
  assert.doesNotMatch(visible, /空间|授权管理|Internal tenant scope/);
  assert.ok(calls.every((path) => !path.endsWith("/admin/access")));
});

test("explicit and older servers keep the space selector and administrator access management", async () => {
  for (const mode of ["explicit", undefined]) {
    const { visible, calls } = await renderLibraryCenter({ mode, role: "manager", canManage: true });
    assert.match(visible, /Space/);
    assert.match(visible, /Team workspace/);
    assert.match(visible, /Access management/);
    assert.ok(calls.some((path) => path.endsWith("/admin/access")));
  }
});

test("each packaged extension browser asset and local import is declared", async () => {
  const pkg = new URL("../../deerflow_extension_knowledge_suite/browser/", import.meta.url);
  const manifest = JSON.parse(await readFile(new URL("ui_manifest.json", pkg), "utf8"));
  const declared = new Set(manifest.files);
  const assets = async relative => {
    const entries = await readdir(new URL(relative + "/", pkg), { withFileTypes: true });
    return (await Promise.all(entries.map(async item => {
      const filename = relative + "/" + item.name;
      return item.isDirectory() ? assets(filename) : [filename];
    }))).flat();
  };
  assert.equal(manifest.files.length, declared.size, "no duplicate browser assets");
  assert.ok(declared.has(manifest.entry), "browser entry declared");
  assert.deepEqual([...declared].sort(), (await assets("static")).sort());
  for (const file of declared) {
    if (!/\.(?:mjs|css)$/.test(file)) continue;
    const body = await readFile(new URL(file, pkg), "utf8");
    for (const match of body.matchAll(/(?:\bfrom|\bimport|\bnew URL\(|@import)\s*(?:\(\s*)?["'](\.\.?\/[^"']+)["']/g)) {
      const entry = new URL(match[1], new URL(file, pkg)).href;
      assert.ok(entry.startsWith(pkg.href), file + " imports only package assets");
      assert.ok(declared.has(entry.slice(pkg.href.length)), file + " missing declared import " + match[1]);
    }
  }
});

test("packaged workbench assets follow feature boundaries", async () => {
  const dir = new URL("../../deerflow_extension_knowledge_suite/browser/", import.meta.url);
  const { files: assets } = JSON.parse(await readFile(new URL("ui_manifest.json", dir), "utf8"));
  for (const feature of ["libraries", "documents", "models", "wiki", "retrieval", "shared"]) {
    assert.ok(assets.some((path) => path.startsWith(`static/workbench/${feature}/`)), `missing ${feature} assets`);
  }
  assert.ok(assets.every((path) => !/(^|\/)phase[-_](one|two)(\/|$)/.test(path)));
});
