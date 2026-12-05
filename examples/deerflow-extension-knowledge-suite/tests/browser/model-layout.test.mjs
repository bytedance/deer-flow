import assert from "node:assert/strict";
import test from "node:test";
import { mountRetrievalSettings } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/retrieval/retrieval.mjs";
import { mountModels } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/models/models.mjs";

class Node {
  constructor(tag, text = "", attrs = {}) {
    this.tag = tag;
    this.text = text;
    this.attrs = { ...attrs };
    this.children = [];
    this.events = new Map();
  }
  get textContent() {
    return [this.text, ...this.children.map(child => child.textContent)].join(" ");
  }
  set textContent(value) {
    this.text = String(value);
    this.children = [];
  }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.text = ""; this.children = children; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  find(predicate) {
    if (predicate(this)) return this;
    for (const child of this.children) {
      const result = child.find(predicate);
      if (result) return result;
    }
  }
  event(name, extra = {}) {
    return this.events.get(name)?.({ preventDefault() {}, ...extra });
  }
  focus() { this.focused = true; }
}

const models = [
  { id: "c", type: "KnowledgeQA", name: "remote-chat-id", display_name: "Desk Chat", is_builtin: false, source: "remote",
    status: "active", parameters: { provider: "openai", base_url: "https://provider.test/v1", context_window: 8192 } },
  { id: "e", type: "Embedding", name: "Embed Docs", is_builtin: true, source: "remote",
    status: "download_failed", parameters: { provider: "internal", embedding_parameters: { dimension: 768, api_key: "fixture-not-visible" } } },
  { id: "r", type: "Rerank", name: "Ranker", is_builtin: true, source: "remote", status: "unrecognized" },
];
const providers = [
  { value: "openai", label: "OpenAI", modelTypes: ["chat"] },
  { value: "internal", label: "In-house AI", modelTypes: ["embedding", "rerank"] },
];

async function section({ respond, rows = models, mount = mountModels, zh = false, registry = providers } = {}) {
  const root = new Node("root");
  const listener = new AbortController();
  let task;
  const calls = [], requests = [];
  const dialogs = [];
  let settled;
  const listen = (node, event, callback) => node.events.set(event, callback);
  const u = {
    zh, t: (en, cn) => zh ? cn : en, el: (...args) => new Node(...args), listen,
    button(label, click, attrs) {
      const node = new Node("button", label, attrs);
      listen(node, "click", click);
      return node;
    },
    field(parent, name, label, options) {
      const field = new Node("input", "", { name, ...options });
      field.value = options?.value ?? "";
      for (const [value, caption] of options?.choices ?? []) field.append(new Node("option", caption, { value }));
      parent.append(new Node("label", label), field);
      return field;
    },
    async api(path, options) {
      calls.push(path);
      requests.push({ path, ...options });
      if (respond && path !== "/models/providers") return await respond(path, options) ??
        { items: rows };
      return { items: path === "/models/providers" ? registry : rows };
    },
    errorText: () => "request rejected",
    dialog(title) {
      const panel = new Node("dialog", title);
      const error = new Node("p");
      const dialog = {
        panel, error, node: panel, signal: listener.signal,
        close() {}, report() {},
        run(fn) { settled = Promise.resolve().then(fn).catch(() => { error.textContent = "request rejected"; }); return settled; },
        form(label, cb) {
          const form = new Node("form");
          const submit = new Node("button", label);
          listen(form, "submit", () => { settled = Promise.resolve().then(() => cb(submit)).catch(() => { error.textContent = "request rejected"; }); return settled; });
          return { form, submit, finish({ actions, feedback } = {}) {
            if (actions?.length || feedback) {
              const footer = new Node("footer");
              if (feedback) footer.append(feedback);
              footer.append(...(actions ?? []), submit);
              form.append(footer);
            } else form.append(submit);
            panel.append(form);
          } };
        },
      };
      dialogs.push(dialog);
      root.append(panel);
      return dialog;
    },
  };
  mount(root, u, listener.signal, fn => task = fn());
  await task; await tick();
  return { root, calls, requests, dialogs, latest: () => settled, done: () => listener.abort() };
}

const tick = () => new Promise(resolve => setImmediate(resolve));
const withTagText = (root, tag, label) => root.find(node => node.tag === tag && node.textContent.trim() === label);
const withAttr = (root, attr, value) => root.find(node => node.attrs[attr] === value);
const toastFor = drawer => withAttr(drawer, "class", "kb-settings-toast");
const testStatus = drawer => {
  const toast = toastFor(drawer);
  if (toast) return toast.children.find(child => child.attrs["aria-hidden"] !== "true")?.textContent.trim() ?? "";
  return withAttr(drawer.find(node => node.tag === "footer"), "role", "status")?.textContent.trim() ?? "";
};

test("model categories default to all and stay keyboard-accessible while filtering", async () => {
  const { root, calls, done } = await section();
  try {
    const all = withAttr(root, "data-model-type", "all");
    const embed = withAttr(root, "data-model-type", "Embedding");
    const rank = withAttr(root, "data-model-type", "Rerank");
    const panel = withAttr(root, "role", "tabpanel");
    assert.ok(all && embed && rank && panel);
    assert.equal(all.attrs["aria-selected"], "true");
    assert.match(all.textContent, /3/);
    assert.match(embed.textContent, /1/);
    assert.match(panel.textContent, /Desk Chat/);
    assert.match(panel.textContent, /Embed Docs/);
    assert.match(panel.textContent, /Ranker/);
    embed.event("click");
    assert.equal(embed.attrs["aria-selected"], "true");
    assert.equal(all.attrs.tabindex, "-1");
    assert.match(panel.textContent, /Embed Docs/);
    assert.doesNotMatch(panel.textContent, /Desk Chat|Ranker/);
    embed.event("keydown", { key: "ArrowRight" });
    assert.equal(rank.focused, true);
    assert.equal(rank.attrs["aria-selected"], "true");
    assert.match(panel.textContent, /Ranker/);
    rank.event("keydown", { key: "Home" });
    assert.equal(all.attrs["aria-selected"], "true");
    assert.deepEqual(calls, ["/models", "/models/providers", "/retrieval/settings"]);
  } finally { done(); }
});

test("model search matches provider labels and cards show only actual metadata", async () => {
  const { root, calls, done } = await section();
  try {
    const panel = withAttr(root, "role", "tabpanel");
    assert.match(panel.textContent, /Context window 8,192/);
    assert.match(panel.textContent, /Embedding dimension 768/);
    assert.match(panel.textContent, /Download failed/);
    assert.match(panel.textContent, /Unknown status/);
    assert.doesNotMatch(panel.textContent, /unrecognized|fixture-not-visible/);
    const search = withAttr(root, "name", "model_search");
    search.value = "IN-HOUSE";
    search.event("input");
    assert.match(panel.textContent, /Embed Docs/);
    assert.doesNotMatch(panel.textContent, /Desk Chat|Ranker/);
    search.value = "no match";
    search.event("input");
    assert.match(panel.textContent, /No matching models/);
    search.value = "";
    search.event("input");
    assert.match(panel.textContent, /Desk Chat/);
    assert.deepEqual(calls, ["/models", "/models/providers", "/retrieval/settings"]);
  } finally { done(); }
});

test("model management keeps tenant-default badges but has no standalone sample tests", async () => {
  const rank = { ...models[0], type: "Rerank" };
  const { root, requests, done } = await section({ rows: [rank], respond: path =>
    path === "/retrieval/settings" ? { revision: "a".repeat(64), config: { rerank_model_id: rank.id } } : undefined });
  try {
    assert.match(root.textContent, /Tenant default/);
    assert.equal(withTagText(root, "button", "Model testing"), undefined);
    assert.equal(withTagText(root, "button", "Debug model"), undefined);
    assert.equal(requests.some(row => row.method === "POST"), false);
  } finally { done(); }
});

test("draft connection check never treats missing availability as success or persists a new model", async () => {
  const { root, requests, dialogs, latest, done } = await section({ respond: path => path.endsWith("/tests/text") ? {} : undefined });
  try {
    withTagText(root, "button", "New model").event("click");
    const drawer = dialogs.at(-1).panel;
    withAttr(drawer, "name", "name").value = "test-model";
    withAttr(drawer, "name", "base_url").value = "https://provider.test/v1";
    withAttr(drawer, "name", "api_key").value = "synthetic-test-only";
    withTagText(drawer, "button", "Test connection").event("click");
    await latest();
    assert.equal(testStatus(drawer), "Connection failed");
    assert.equal(withAttr(drawer, "name", "api_key").value, "synthetic-test-only");
    assert.equal(requests.filter(row => row.method === "POST").length, 1);
    assert.equal(requests.find(row => row.method === "POST").path, "/models/tests/text");
    assert.equal(requests.find(row => row.method === "POST").data.apiKey, "synthetic-test-only");
  } finally { done(); }
});

test("draft API key survives probe success and rejection, is used for creation, and is cleared on closing", async () => {
  let probes = 0;
  const { root, requests, dialogs, latest, done } = await section({ respond(path) {
    if (path.endsWith("/tests/text") && ++probes === 2) throw new Error("synthetic provider interruption");
    if (path.endsWith("/tests/text")) return { available: true };
  } });
  try {
    withTagText(root, "button", "New model").event("click");
    const drawer = dialogs.at(-1).panel;
    const key = withAttr(drawer, "name", "api_key");
    const url = withAttr(drawer, "name", "base_url");
    url.value = "https://provider.test/v1"; url.event("input");
    withAttr(drawer, "name", "name").value = "fixture-model";
    key.value = "synthetic-uncommitted-key";
    const check = withTagText(drawer, "button", "Test connection");
    for (let i = 0; i < 2; i++) {
      check.event("click");
      await latest();
      assert.equal(testStatus(drawer), i === 0 ? "Connection succeeded" : "Connection failed");
      assert.equal(dialogs.at(-1).error.textContent.trim(), "");
      assert.equal(key.value, "synthetic-uncommitted-key");
    }
    assert.equal(probes, 2);
    assert.equal(requests.some(row => row.path === "/models" && row.method === "POST"), false);
    drawer.find(node => node.tag === "form").event("submit");
    await latest();
    assert.equal(requests.find(row => row.path === "/models" && row.method === "POST").data.parameters.api_key,
      "synthetic-uncommitted-key");
    assert.equal(key.value, "");
    key.value = "unsaved-fixture";
    done();
    assert.equal(key.value, "");
  } finally { done(); }
});

test("retrieval is grouped, does not let a failed model read clear the default, and saves only touched fields", async () => {
  const revision = "a".repeat(64);
  const before = { rerank_model_id: "saved", embedding_top_k: 20, rerank_threshold: 0 };
  const { root, requests, done } = await section({
    mount: mountRetrievalSettings,
    respond(path, options) {
      if (path === "/models") throw new Error("registry unavailable");
      if (options.method === "PUT") return { revision: "b".repeat(64), config: { ...before, ...options.data.config } };
      return { revision, config: before };
    },
  });
  try {
    const footer = withAttr(root, "class", "kb-retrieval-footer");
    assert.ok(withTagText(footer, "button", "Save"));
    assert.doesNotMatch(footer.textContent, /only changed fields/i);
    assert.ok(withTagText(root, "legend", "Recall"));
    assert.ok(withTagText(root, "legend", "Reranking"));
    assert.ok(withTagText(root, "summary", "Advanced fusion"));
    assert.doesNotMatch(root.textContent, /does not turn reranking off|scoped hybrid search uses|uses this score threshold|Fusion weights apply|native default:/i);
    assert.equal(root.find(node => node.tag === "small"), undefined);
    const selected = withAttr(root, "name", "rerank_model_id");
    assert.equal(selected.value, "saved");
    assert.equal(selected.disabled, true);
    selected.value = "";
    withAttr(root, "name", "embedding_top_k").value = "31";
    root.find(node => node.tag === "form").event("submit");
    await tick();
    const put = requests.find(row => row.method === "PUT");
    assert.deepEqual(put?.data, { revision, config: { embedding_top_k: 31 } });
    assert.match(withAttr(root, "class", "kb-settings-toast").textContent,/Saved/);
  } finally { done(); }
});

test("retrieval sliders show native effective defaults without auto-writing or masking explicit zero rerank threshold", async () => {
  const revision = "a".repeat(64);
  const raw = { embedding_top_k: 0, vector_threshold: 0, keyword_threshold: 0, rerank_top_k: 0,
    rerank_threshold: 0, rrf_k: 0, rrf_vector_weight: 0, rrf_keyword_weight: 0 };
  const { root, requests, done } = await section({ mount: mountRetrievalSettings,
    respond(path, options) {
      if (path === "/retrieval/settings") return { revision, config: { ...raw, ...options.data?.config } };
      return { items: [] };
    },
  });
  try {
    for (const [key, shown] of Object.entries({embedding_top_k: "50", vector_threshold: "0.15",
        keyword_threshold: "0.3", rerank_top_k: "10", rerank_threshold: "0", rrf_k: "60",
        rrf_vector_weight: "0.7", rrf_keyword_weight: "0.3"})) {
      assert.equal(withAttr(root, "name", key).value, shown, key);
    }
    const slider = withAttr(root, "data-retrieval-slider", "embedding_top_k");
    assert.equal(slider.value, "50");
    withAttr(root, "name", "vector_threshold").value = "0.150";
    root.find(node => node.tag === "form").event("submit");
    await tick();
    assert.equal(requests.some(row => row.method === "PUT"), false);
    assert.equal(testStatus(root), "Saved");
    assert.equal(toastFor(root).attrs["data-tone"], "success");
    slider.value = "32";
    slider.event("input");
    assert.equal(withAttr(root, "name", "embedding_top_k").value, "32");
    root.find(node => node.tag === "form").event("submit");
    await tick();
    assert.deepEqual(requests.find(row => row.method === "PUT")?.data, {revision, config: {embedding_top_k: 32}});
  } finally { done(); }
  const missing = await section({ mount: mountRetrievalSettings, respond: () => ({ revision, config: {} }) });
  try { assert.equal(withAttr(missing.root, "name", "rerank_threshold").value, "0.2"); }
  finally { missing.done(); }
});

test("retrieval save shows localized toasts for unchanged, invalid and rejected writes", async () => {
  const revision = "a".repeat(64);
  const { root, requests, done } = await section({ zh: true, mount: mountRetrievalSettings,
    respond(path, options) {
      if (path !== "/retrieval/settings") return { items: [] };
      if (options.method === "PUT") throw Object.assign(new Error("fixture conflict"), { status: 409 });
      return { revision, config: { embedding_top_k: 50 } };
    },
  });
  try {
    const form = root.find(node => node.tag === "form");
    assert.ok(withTagText(form, "button", "保存"));
    assert.doesNotMatch(form.textContent, /不指定默认模型不等于关闭重排|不继承此处召回阈值|数量上限仍由部署设置决定|合并向量与关键词结果时使用|原生默认值：/);
    assert.equal(form.attrs.novalidate, "");
    form.event("submit");
    await tick();
    assert.equal(testStatus(root), "已保存");
    assert.equal(requests.some(row => row.method === "PUT"), false);

    const topK = withAttr(form, "name", "embedding_top_k");
    topK.value = "-1";
    form.event("submit");
    await tick();
    assert.equal(testStatus(root), "保存失败");
    assert.equal(toastFor(root).attrs["data-tone"], "error");
    assert.equal(requests.some(row => row.method === "PUT"), false);

    topK.value = "75";
    form.event("submit");
    await tick();
    assert.equal(testStatus(root), "保存失败");
    assert.equal(toastFor(root).attrs["data-tone"], "error");
    assert.equal(requests.filter(row => row.method === "PUT").length, 1);
    assert.equal(topK.value, "75");
    assert.match(root.textContent, /租户设置已变更/);
  } finally { done(); }
});

test("editing connection fields invalidates an older successful draft probe", async () => {
  let reply;
  const waiting = new Promise(resolve => { reply = resolve; });
  const { root, dialogs, latest, done } = await section({ respond: path => path.endsWith("/tests/text") ? waiting : undefined });
  try {
    withTagText(root, "button", "New model").event("click");
    const drawer = dialogs.at(-1).panel;
    const name = withAttr(drawer, "name", "name");
    name.value = "probe-before-edit";
    withAttr(drawer, "name", "base_url").value = "https://provider.test/v1";
    withTagText(drawer, "button", "Test connection").event("click");
    await tick();
    name.value = "probe-needs-new-test";
    root.find(node => node.tag === "form").event("input");
    reply({ available: true });
    await latest();
    assert.equal(testStatus(drawer), "");
  } finally { done(); }
});

test("all models share one grid and one create tile while a category preselects its type", async () => {
  const { root, dialogs, done } = await section();
  try {
    const panel = withAttr(root, "role", "tabpanel");
    const grids = () => panel.children.filter(node => node.attrs.class === "kb-model-group");
    const addTiles = () => grids().flatMap(grid => grid.children.filter(
      node => node.tag === "button" && node.attrs.class === "kb-model-add-card"
    ));
    assert.equal(grids().length, 1);
    assert.equal(grids()[0].children.filter(node => node.tag === "article").length, 3);
    assert.equal(addTiles().length, 1);
    withAttr(root, "data-model-type", "Rerank").event("click");
    assert.equal(grids()[0].children.filter(node => node.tag === "article").length, 1);
    addTiles()[0].event("click");
    assert.equal(withAttr(dialogs.at(-1).panel, "name", "type").value, "Rerank");
  } finally { done(); }
});

test("connection changes cannot forward credentials entered for a previous endpoint, provider, or model category", async () => {
  const { root, requests, dialogs, latest, done } = await section({
    respond: path => path.includes("/tests/") ? { available: true } : undefined,
  });
  try {
    withTagText(root, "button", "New model").event("click");
    const drawer = dialogs.at(-1).panel;
    const base = withAttr(drawer, "name", "base_url");
    const key = withAttr(drawer, "name", "api_key");
    assert.equal(withAttr(drawer, "name", "app_secret"), undefined);
    const provider = withAttr(drawer, "name", "provider");
    const type = withAttr(drawer, "name", "type");
    withAttr(drawer, "name", "name").value = "draft-model";
    base.value = "https://first.example/v1"; base.event("input");
    key.value = "synthetic-draft-a";
    base.value = " https://first.example/v1 "; base.event("input");
    assert.equal(key.value, "synthetic-draft-a");
    base.value = "https://second.example/v1"; base.event("input");
    assert.equal(key.value, "");
    assert.match(drawer.textContent, /Draft credentials were cleared/);
    withTagText(drawer, "button", "Test connection").event("click");
    await latest();
    const probe = requests.find(row => row.path.endsWith("/tests/text"));
    assert.equal(probe?.data.baseUrl, "https://second.example/v1");
    assert.equal("apiKey" in probe.data || "appSecret" in probe.data, false);
    key.value = "synthetic-draft-b";
    provider.value = "different-provider"; provider.event("change");
    assert.equal(key.value, "");
    key.value = "synthetic-draft-c";
    type.value = "Rerank"; type.event("change");
    assert.equal(key.value, "");
  } finally { done(); }
});

test("a pending draft probe disables save and an obsolete network error is not shown on the edited draft", async () => {
  let reject;
  const waiting = new Promise((_resolve, fail) => { reject = fail; });
  const { root, dialogs, latest, done } = await section({ respond: path => path.endsWith("/tests/text") ? waiting : undefined });
  try {
    withTagText(root, "button", "New model").event("click");
    const drawer = dialogs.at(-1).panel, save = withTagText(drawer, "button", "Save");
    withAttr(drawer, "name", "name").value = "old-model";
    const base = withAttr(drawer, "name", "base_url");
    base.value = "https://first.example/v1"; base.event("input");
    withTagText(drawer, "button", "Test connection").event("click");
    await tick();
    assert.equal(save.disabled, true);
    base.value = "https://second.example/v1"; base.event("input");
    root.find(node => node.tag === "form").event("input");
    reject(new Error("obsolete failure"));
    await latest();
    assert.equal(save.disabled, false);
    assert.equal(dialogs.at(-1).error.textContent.trim(), "");
    assert.equal(testStatus(drawer), "");
  } finally { done(); }
});

test("model catalogue uses one compact toolbar, icon tabs and a two-line card with complete accessible metadata", async () => {
  const { root, done } = await section();
  try {
    const toolbar = withAttr(root, "class", "kb-model-toolbar");
    assert.ok(toolbar.children.some(node => node.attrs.role === "tablist"));
    const searchSlot = toolbar.children.find(node => node.attrs.class === "kb-model-search");
    const search = searchSlot && withAttr(searchSlot, "name", "model_search");
    assert.equal(search?.attrs.placeholder, "Search models");
    assert.equal(search?.attrs["aria-label"], "Search by model or provider");
    const tab = withAttr(toolbar, "data-model-type", "KnowledgeQA");
    const glyph = withAttr(tab, "class", "kb-model-tab-icon");
    assert.equal(glyph?.attrs["aria-hidden"], "true");
    const card = root.find(node => node.tag === "article" && withTagText(node, "strong", "Desk Chat"));
    const details = withAttr(card, "class", "kb-model-card-details");
    assert.deepEqual(details.children.map(node => node.attrs.class), ["kb-model-heading", "kb-model-meta"]);
    assert.equal(withTagText(details, "dl", details.children[1].textContent.trim())?.tag, "dl");
    assert.equal(details.find(node => node.tag === "dt" && node.textContent.trim() === "Provider")?.attrs.class, "kb-model-sr-only");
    assert.equal(details.find(node => node.tag === "dt" && node.textContent.trim() === "Context window")?.attrs.class, "kb-model-sr-only");
    assert.equal(withAttr(details, "data-status", "active")?.attrs.title, "Active");
    assert.match(details.textContent, /Context window 8,192/);
  } finally { done(); }
});

test("the title help and compact action glyphs stay inline and provider code is decoration", async () => {
  const { root, requests, done } = await section();
  try {
    const head = root.find(node => node.tag === "header" && node.attrs.class?.includes("kb-model-header"));
    const title = withTagText(head, "h2", "Model management");
    const titleLine = withAttr(head, "class", "kb-model-title-line");
    assert.equal(titleLine?.children[0], title);
    const help = titleLine.children[1];
    assert.equal(help.tag, "details");
    assert.equal(help.children[0].attrs["aria-label"], "About model management");
    assert.match(help.children[1].textContent, /test.*charges/i);
    const newAction = withAttr(head, "aria-label", "New model");
    assert.equal(withAttr(newAction, "data-icon", "add")?.attrs["aria-hidden"], "true");
    const card = root.find(node => node.tag === "article" && withTagText(node, "strong", "Desk Chat"));
    const provider = withAttr(card, "data-meta", "provider");
    const code = withAttr(provider, "class", "kb-model-provider-code");
    assert.equal(code?.textContent.trim(), "</>");
    assert.equal(code?.attrs["aria-hidden"], "true");
    assert.equal(requests.some(row => row.method === "POST"), false);
  } finally { done(); }
});

test("model tabs and tiles share decorative type keys and only the visual generic provider label is shortened", async () => {
  const nativeProvider = "自定义（兼容 OpenAI 接口）";
  const generic = { ...models[0], parameters: { ...models[0].parameters, provider: "generic" } };
  const registry = [{ value: "generic", labels: { "zh-CN": nativeProvider }, modelTypes: ["chat"] }, ...providers];
  const { root, done } = await section({ rows: [generic], zh: true, registry });
  try {
    const tab = withAttr(root, "data-model-type", "KnowledgeQA");
    const tabIcon = withAttr(tab, "class", "kb-model-tab-icon");
    const card = root.find(node => node.tag === "article");
    const tile = withAttr(card, "class", "kb-model-icon");
    assert.equal(tabIcon.attrs["data-kind"], tile.attrs["data-kind"]);
    assert.equal(tabIcon.textContent.trim(), "");
    assert.equal(tile.textContent.trim(), "");
    const count = withAttr(tab, "class", "kb-model-count");
    assert.equal(count.textContent.trim(), "1");
    const provider = withAttr(card, "data-meta", "provider");
    const alias = withAttr(provider, "data-short-provider", "自定义");
    assert.equal(alias?.attrs["aria-hidden"], "true");
    const full = provider.find(node => node.textContent.trim() === nativeProvider && node.attrs.class?.includes("kb-model-sr-only"));
    assert.ok(full);
    assert.notEqual(full.attrs["aria-hidden"], "true");
    assert.match(provider.textContent, /兼容 OpenAI 接口/);
    const search = withAttr(root, "name", "model_search");
    search.value = "兼容";
    search.event("input");
    assert.ok(root.find(node => node.tag === "article"), "the full provider label remains searchable");
  } finally { done(); }
});

test("an editable embedding card opens the editor while independent actions do not", async () => {
  const embedding = { ...models[1], is_builtin: false, parameters: {
    provider: "internal", base_url: "https://provider.test/v1", embedding_parameters: { dimension: 768 },
  }, credentials: { api_key: { configured: true } } };
  const { root, requests, dialogs, latest, done } = await section({
    rows: [embedding], respond: path => path === "/models/e" ? embedding : undefined,
  });
  try {
    const card = root.find(node => node.tag === "article");
    const body = withAttr(card, "aria-label", "Edit model: Embed Docs");
    assert.equal(body?.tag, "button");
    const menu = withAttr(card, "aria-label", "Model actions: Embed Docs");
    assert.equal(menu, undefined);
    assert.equal(card.find(node => node.attrs.class === "kb-model-menu"), undefined);
    const remove = withAttr(card, "aria-label", "Delete model: Embed Docs");
    assert.equal(remove?.tag, "button");
    assert.equal(dialogs.length, 0);
    assert.equal(requests.filter(row => row.path === "/models/e").length, 0);
    body.event("click");
    await latest();
    const drawer = dialogs.at(-1).panel;
    assert.ok(withTagText(drawer, "button", "Save"));
    assert.equal(withAttr(drawer, "name", "dimension").disabled, true);
    assert.equal(withAttr(drawer, "name", "supports_dimension_override").disabled, true);
    assert.equal(withAttr(drawer, "data-key-state", "configured").textContent.trim(), "Configured");
    withTagText(drawer, "button", "Test connection").event("click");
    await latest();
    const probe = requests.find(row => row.method === "POST");
    assert.equal(probe?.path, "/models/e/test");
    assert.equal(probe.data, undefined);
    withAttr(drawer, "name", "display_name").value = "Updated embedding";
    drawer.find(node => node.tag === "form").event("submit");
    await latest();
    const saved = requests.find(row => row.method === "PUT")?.data;
    assert.equal(saved.display_name, "Updated embedding");
    assert.equal(saved.parameters?.embedding_parameters?.dimension, undefined);
  } finally { done(); }
});

test("a native auto-detected text model stays editable and shows a single success result", async () => {
  const model = { ...models[0], parameters: { ...models[0].parameters, provider: "" } };
  const { root, dialogs, latest, done } = await section({
    rows: [model], respond: path => path === "/models/c" ? model : path === "/models/c/test" ? { available: true } : undefined,
  });
  try {
    const card = withAttr(root, "aria-label", "Edit model: Desk Chat");
    assert.ok(card);
    card.event("click");
    await latest();
    const drawer = dialogs.at(-1).panel;
    assert.equal(withAttr(drawer, "name", "provider"), undefined);
    assert.doesNotMatch(drawer.textContent, /Auto-detected by WeKnora/);
    assert.equal(withTagText(drawer, "button", "Test this draft"), undefined);
    withTagText(drawer, "button", "Test connection").event("click");
    await latest();
    assert.equal(testStatus(drawer), "Connection succeeded");
    assert.equal(toastFor(drawer).attrs["data-tone"], "success");
  } finally { done(); }
});

test("the connection result in Chinese has only success or failure, including a wrong embedding dimension", async () => {
  let result = { available: false };
  const { root, dialogs, latest, done } = await section({
    zh: true, respond: path => path.endsWith("/tests/embedding") ? result : undefined,
  });
  try {
    withAttr(root, "data-model-type", "Embedding").event("click");
    withTagText(root, "button", "新建模型").event("click");
    const drawer = dialogs.at(-1).panel;
    withAttr(drawer, "name", "name").value = "fixture-embedding";
    withAttr(drawer, "name", "base_url").value = "https://provider.test/v1";
    withAttr(drawer, "name", "dimension").value = "1024";
    const check = withTagText(drawer, "button", "测试连接");
    for (const [response, expected, tone] of [
      [{ available: false }, "连接失败", "error"],
      [{ available: true, dimension: 768 }, "连接失败", "error"],
      [{ available: true, dimension: 1024 }, "连接成功", "success"],
    ]) {
      result = response;
      check.event("click");
      await latest();
      assert.equal(testStatus(drawer), expected);
      const toast = toastFor(drawer);
      assert.equal(toast.attrs.role, "status");
      assert.equal(toast.attrs["data-tone"], tone);
      assert.equal(toast.children[0].attrs["aria-hidden"], "true");
      assert.equal(drawer.find(node => node.tag === "footer").find(node => node === toast), undefined);
    }
  } finally { done(); }
});

test("model forms keep section headings and summary but omit field help, with no provider selector on edit", async () => {
  const { root, dialogs, latest, done } = await section({ respond: path => path === "/models/c" ? models[0] : undefined });
  try {
    withTagText(root, "button", "New model").event("click");
    const draft = dialogs.at(-1).panel;
    assert.ok(withAttr(draft, "name", "provider"));
    assert.equal(draft.find(node => node.tag === "small"), undefined);
    assert.ok(withTagText(draft, "legend", "Model source"));
    assert.ok(withTagText(draft, "legend", "Connection settings"));
    assert.match(draft.textContent, /This test does not save the model/);
    assert.equal(withTagText(draft, "button", "Cancel"), undefined);
    withAttr(root, "aria-label", "Edit model: Desk Chat").event("click");
    await latest();
    const editor = dialogs.at(-1).panel;
    assert.ok(withAttr(editor, "name", "base_url").disabled);
    assert.equal(withAttr(editor, "name", "provider"), undefined);
    assert.equal(editor.find(node => node.tag === "small"), undefined);
    assert.ok(withTagText(editor, "legend", "Connection settings"));
    assert.doesNotMatch(editor.textContent, /Tests use the saved settings/);
    assert.doesNotMatch(editor.textContent, /OpenAI|Manage saved credentials/);
    assert.equal(withTagText(editor, "button", "Cancel"), undefined);
    assert.equal(withAttr(editor, "aria-label", "Manage saved API Key"), undefined);
    assert.equal(withAttr(editor, "name", "api_key").attrs.type, "password");
    assert.equal(withAttr(editor, "name", "api_key").value, "");
    assert.equal(withAttr(editor, "name", "app_secret"), undefined);
  } finally { done(); }
});

test("save shows a red toast on rejection and transitions a successful create to edit without a second create", async () => {
  let attempts = 0;
  const model = { ...models[0], name: "fixture-model" };
  const { root, requests, dialogs, latest, done } = await section({ respond(path, options) {
    if (path === "/models" && options.method === "POST") {
      if (++attempts === 1) throw Object.assign(new Error("rejected"), { status: 422 });
      return model;
    }
    if (path === "/models/c" && options.method === "PUT") return { ...model, display_name: options.data.display_name };
  } });
  try {
    withTagText(root, "button", "New model").event("click");
    const draft = dialogs.at(-1).panel;
    assert.ok(withTagText(draft, "button", "Save"));
    withAttr(draft, "name", "name").value = model.name;
    withAttr(draft, "name", "base_url").value = model.parameters.base_url;
    const key = withAttr(draft, "name", "api_key");
    key.value = "fixture-key";
    const submit = view => view.find(node => node.tag === "form").event("submit");
    submit(draft);
    await latest();
    assert.equal(testStatus(draft), "Save failed");
    assert.equal(toastFor(draft).attrs["data-tone"], "error");
    assert.equal(key.value, "fixture-key");

    submit(draft);
    await latest();
    const editing = dialogs.at(-1).panel;
    assert.notEqual(editing, draft);
    assert.equal(key.value, "");
    assert.equal(withAttr(editing, "name", "provider"), undefined);
    assert.equal(testStatus(editing), "Saved");
    assert.equal(toastFor(editing).attrs["data-tone"], "success");

    withAttr(editing, "name", "display_name").value = "Edit after create";
    submit(editing);
    await latest();
    assert.equal(attempts, 2);
    assert.equal(requests.filter(row => row.path === "/models/c" && row.method === "PUT").length, 1);
    assert.equal(testStatus(dialogs.at(-1).panel), "Saved");
  } finally { done(); }
});

test("new model supplies the same compatibility overrides to creation and its draft test", async () => {
  const { root, dialogs, requests, latest, done } = await section();
  try {
    withTagText(root, "button", "New model").event("click");
    const drawer = dialogs.at(-1).panel;
    const advanced = withAttr(drawer, "class", "kb-model-advanced");
    assert.match(advanced.textContent, /Protocol compatibility override \(JSON\)/);
    assert.equal(advanced.tag, "details");
    assert.equal(advanced.children[0].tag, "summary");
    assert.equal(advanced.children[0].textContent.trim(), "Advanced");
    assert.equal(withAttr(drawer, "data-model-section", "settings"), undefined);
    assert.ok(withAttr(advanced, "name", "context_window"));
    assert.ok(withAttr(advanced, "name", "max_output_tokens"));
    assert.ok(withAttr(advanced, "name", "max_concurrency"));
    assert.ok(!advanced.open && !Object.hasOwn(advanced.attrs, "open"));
    const compat = withAttr(advanced, "name", "compat_json");
    assert.equal(withAttr(advanced, "name", "description"), undefined);
    assert.equal(withTagText(drawer, "button", "Load provider options"), undefined);
    assert.ok(withAttr(drawer, "name", "provider"));
    assert.ok(compat);
    assert.equal(withAttr(drawer, "name", "app_secret"), undefined);
    withAttr(drawer, "name", "name").value = "fixture-model";
    withAttr(drawer, "name", "base_url").value = "https://provider.test/v1";
    compat.value = "[]";
    const form = drawer.find(node => node.tag === "form");
    form.event("submit");
    await latest();
    assert.ok(!requests.some(row => row.method === "POST"));
    assert.equal(advanced.open, true);
    assert.equal(compat.focused, true);
    compat.value = '{"max_tokens_field":"max_completion_tokens","supports_temperature":false}';
    withTagText(drawer, "button", "Test connection").event("click");
    await latest();
    withAttr(drawer, "name", "api_key").value = "synthetic-api-key";
    form.event("submit");
    await latest();
    const spec = { compat: { max_tokens_field: "max_completion_tokens", supports_temperature: false } };
    assert.deepEqual(requests.find(row => row.path.endsWith("/tests/text"))?.data.spec, spec);
    const created = requests.find(row => row.path === "/models" && row.method === "POST")?.data;
    assert.ok(created && !Object.hasOwn(created, "description"));
    assert.deepEqual(created.parameters,
      { provider: "openai", base_url: "https://provider.test/v1", api_key: "synthetic-api-key", spec });
    assert.ok(!requests.some(req => req.path.endsWith("/catalog/resolve")));
  } finally { done(); }
});

test("a draft API key is tested without writes, then saved separately from model settings", async () => {
  const row = { ...models[0], credentials: { api_key: { configured: true }, app_secret: { configured: true } } };
  const { root, requests, dialogs, latest, done } = await section({ rows: [row], respond: path =>
    path === "/models/c" ? row : path === "/models/c/test-key" ? {available:true} : path === "/models/c/credentials" ? {fields:{api_key:{configured:true}}} : undefined });
  try {
    withAttr(root, "aria-label", "Edit model: Desk Chat").event("click");
    await latest();
    const dlg = dialogs.at(-1).panel;
    assert.equal(withAttr(dlg, "name", "app_secret"), undefined);
    assert.doesNotMatch(dlg.textContent, /Provider secret|Additional secret|厂商密钥/);
    const key = withAttr(dlg, "name", "api_key");
    const form = dlg.find(node => node.tag === "form");
    assert.equal(key.value, "");
    assert.equal(withAttr(dlg, "data-key-state", "configured").textContent.trim(), "Configured");
    assert.ok(withTagText(dlg, "button", "Clear"));
    form.event("submit"); await latest();
    assert.equal(requests.some(row => row.method === "PUT"), false);
    key.value = "synthetic-replacement";
    withTagText(dlg, "button", "Test connection").event("click");
    await latest();
    assert.equal(requests.some(row => row.path.endsWith("/test")), false, "do not test the stored key");
    assert.deepEqual(requests.filter(row => row.path.endsWith("/test-key")).map(({method,data})=>({method,data})),
      [{method:"POST",data:{api_key:"synthetic-replacement"}}]);
    assert.equal(requests.some(row => row.method === "PUT" || row.method === "DELETE"), false);
    assert.equal(testStatus(dlg), "Connection succeeded");
    assert.equal(key.value, "synthetic-replacement");
    form.event("submit"); await latest();
    assert.deepEqual(requests.filter(row => row.method === "PUT").map(({path,data})=>({path,data})),
      [{path:"/models/c/credentials",data:{api_key:"synthetic-replacement"}}]);
    assert.equal(key.value, "");
    assert.equal(testStatus(dialogs.at(-1).panel), "Saved");
  } finally { done(); }
});

test("clearing only empties the draft, locks test and save, and can never delete the stored key", async () => {
  const row = { ...models[0], credentials: { api_key: { configured: true }, app_secret: { configured: true } } };
  const { root, requests, dialogs, latest, done } = await section({ rows: [row], respond: path =>
    path === "/models/c" ? row : path === "/models/c/test-key" ? {available:true} : undefined });
  try {
    withAttr(root, "aria-label", "Edit model: Desk Chat").event("click");
    await latest();
    const dlg=dialogs.at(-1).panel, form=dlg.find(node => node.tag === "form");
    const key=withAttr(dlg, "name", "api_key");
    const testButton=withTagText(dlg, "button", "Test connection");
    const save=withTagText(dlg, "button", "Save");
    const clear=withTagText(dlg, "button", "Clear");
    const caption=withAttr(dlg, "class", "kb-model-key-caption");
    const control=withAttr(dlg, "class", "kb-model-key-control");
    assert.equal(caption.find(node => node.tag === "label").attrs.for, key.attrs.id);
    assert.equal(withAttr(caption, "data-key-state", "configured").textContent.trim(), "Configured");
    assert.deepEqual(control.children, [key, clear]);
    clear.event("click");
    assert.equal(withAttr(dlg, "data-key-state", "unconfigured").textContent.trim(), "Not configured");
    assert.doesNotMatch(dlg.textContent, /Clear on save|Undo clear/);
    assert.equal(key.value, "");
    assert.equal(testButton.disabled, true);
    assert.equal(save.disabled, true);
    testButton.event("click"); await latest();
    form.event("submit"); await latest();
    assert.equal(requests.some(row => ["DELETE", "POST", "PUT"].includes(row.method)), false);

    key.value="replacement"; key.event("input");
    assert.equal(testButton.disabled, false);
    assert.equal(save.disabled, false);
    key.value="   "; key.event("input");
    assert.equal(testButton.disabled, true);
    assert.equal(save.disabled, true);
    done();
    assert.equal(requests.some(row => ["DELETE", "POST", "PUT"].includes(row.method)), false);
  } finally { done(); }
});

test("a rejected key after a successful settings edit is reported and can retry without a second settings write", async () => {
  const row = { ...models[0], credentials: { api_key: { configured: true } } };
  let settingSaves = 0, keySaves = 0;
  const { root, requests, dialogs, latest, done } = await section({ rows: [row], respond(path, options) {
    if (path === "/models/c") {
      if (options.method !== "PUT") return row;
      settingSaves++;
      return { ...row, display_name: options.data.display_name };
    }
    if (path === "/models/c/credentials" && options.method === "PUT") {
      if (++keySaves === 1) throw Object.assign(new Error("fixture rejection"), {status:422});
      return {fields:{api_key:{configured:true}}};
    }
  } });
  try {
    withAttr(root, "aria-label", "Edit model: Desk Chat").event("click");
    await latest();
    const dlg = dialogs.at(-1).panel, form = dlg.find(node => node.tag === "form");
    withAttr(dlg, "name", "display_name").value = "Changed";
    const key = withAttr(dlg, "name", "api_key");
    key.value = "fixture-api-key";
    form.event("submit"); await latest();
    assert.equal(settingSaves, 1);
    assert.equal(keySaves, 1);
    assert.equal(testStatus(dlg), "Save failed");
    assert.match(dialogs.at(-1).error.textContent, /model settings were saved, but the API Key was not/i);
    assert.equal(key.value, "fixture-api-key");
    assert.deepEqual(requests.find(r=>r.method==="PUT" && r.path==="/models/c").data,{display_name:"Changed"});

    form.event("submit"); await latest();
    assert.equal(settingSaves, 1);
    assert.equal(keySaves, 2);
    assert.equal(key.value, "");
    assert.equal(testStatus(dialogs.at(-1).panel), "Saved");
  } finally { done(); }
});

test("editing hides catalog controls and omits the old description when saving other settings", async () => {
  const model = { ...models[0], description: "Existing native description", parameters: { ...models[0].parameters,
    spec: { api: "openai-completions", reasoning: false, compat: { supports_temperature: false } },
  } };
  const { root, dialogs, requests, latest, done } = await section({
    rows: [model], respond: path => path === "/models/c" ? model : undefined,
  });
  try {
    withAttr(root, "aria-label", "Edit model: Desk Chat").event("click");
    await latest();
    const drawer = dialogs.at(-1).panel;
    assert.equal(withTagText(drawer, "button", "Test this draft"), undefined);
    assert.equal(withAttr(drawer, "name", "api_key").value, "");
    assert.equal(withAttr(drawer, "name", "app_secret"), undefined);
    assert.equal(withTagText(drawer, "button", "Load provider options"), undefined);
    assert.equal(withAttr(drawer, "name", "description"), undefined);
    const input = withAttr(drawer, "name", "compat_json");
    assert.deepEqual(JSON.parse(input.value), { supports_temperature: false });
    input.value = '{"max_tokens_field":"max_tokens"}';
    withTagText(drawer, "button", "Test connection").event("click");
    await latest();
    const saved = requests.find(req => req.path.endsWith("/models/c/test"));
    assert.equal(saved?.method, "POST");
    assert.equal(saved?.data, undefined);
    assert.ok(!requests.some(req => req.path.endsWith("/tests/text")));
    drawer.find(node => node.tag === "form").event("submit");
    await latest();
    const update = requests.find(req => req.path === "/models/c" && req.method === "PUT");
    assert.ok(update);
    assert.equal(Object.hasOwn(update.data, "description"), false);
    assert.deepEqual(update.data.parameters.spec, { compat: { max_tokens_field: "max_tokens" } });
    assert.ok(!requests.some(req => req.path.endsWith("/catalog/resolve")));
  } finally { done(); }
});

test("a rejected save keeps the draft API key for a retry", async () => {
  let saves = 0;
  const { root, dialogs, requests, latest, done } = await section({ respond(path, options) {
    if (path === "/models" && options.method === "POST" && ++saves === 1) throw new Error("synthetic save rejection");
  } });
  try {
    withTagText(root, "button", "New model").event("click");
    const drawer = dialogs.at(-1).panel;
    const key = withAttr(drawer, "name", "api_key");
    withAttr(drawer, "name", "name").value = "fixture-model";
    withAttr(drawer, "name", "base_url").value = "https://provider.test/v1";
    key.value = "synthetic-draft-key";
    const form = drawer.find(node => node.tag === "form");
    form.event("submit");
    await latest();
    assert.equal(key.value, "synthetic-draft-key");
    assert.equal(form.inert, false);
    form.event("submit");
    await latest();
    assert.deepEqual(requests.filter(row => row.path === "/models" && row.method === "POST")
      .map(row => row.data.parameters.api_key), ["synthetic-draft-key", "synthetic-draft-key"]);
    assert.equal(key.value, "");
  } finally { done(); }
});
