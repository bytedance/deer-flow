import assert from "node:assert/strict";
import test from "node:test";
import { openTagPicker } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/documents/tag-picker.mjs";
import { ui } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/shared/ui.mjs";

const tick = () => new Promise(resolve => setImmediate(resolve));
const publicTag = (id, name = id) => ({ id, name, color: "#4e71a8" });
const rows = [publicTag("alpha", "Alpha"), publicTag("beta", "Beta"), publicTag("gamma", "Gamma")];

class Node {
  constructor(tag, doc) {
    this.tag = tag; this.doc = doc; this.children = []; this.attrs = {}; this.listeners = [];
    this.style = { vars: {}, setProperty: (key, val) => { this.style.vars[key] = val; } };
  }
  set textContent(v) { this.text = String(v); this.replaceChildren(); }
  get textContent() { return [this.text, ...this.children.map(x => x.textContent)].filter(Boolean).join(" "); }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  removeAttribute(k) { delete this.attrs[k]; }
  addEventListener(name, cb, options) { this.listeners.push({ name, cb, signal: options?.signal }); }
  emit(name, extra = {}) {
    for (const entry of this.listeners) {
      if (entry.name === name && !entry.signal?.aborted) entry.cb({ target: this, preventDefault() {}, ...extra });
    }
  }
  find(predicate) {
    if (predicate(this)) return this;
    for (const child of this.children) {
      const found = child.find(predicate);
      if (found) return found;
    }
  }
  get ownerDocument() { return this.doc; }
  focus() { this.doc.activeElement = this; }
  showModal() { this.open = true; }
  close() { this.open = false; this.emit("close"); }
  getBoundingClientRect() {
    return this.bounds ?? { top: 300, left: 500, right: 844, bottom: 555, width: 344, height: 255 };
  }
}

async function fixture(work, { tags = rows, selected = new Set(["alpha"]), save, read } = {}) {
  const old = globalThis.document;
  const doc = { createElement: tag => new Node(tag, doc) };
  const viewport = new Node("window", doc);
  Object.assign(viewport, { innerWidth: 1000, innerHeight: 660 });
  doc.defaultView = viewport;
  globalThis.document = doc;
  const controller = new AbortController();
  const u = ui(new Node("scope", doc), {
    locale: "en", signal: controller.signal,
    requestBackend() { throw new Error("Picker must use injected reads or writes"); },
  });
  const realDialog = u.dialog;
  u.dialog = (...args) => {
    const dialog = realDialog(...args);
    // Temporary compatibility only while the root adds the public close guard.
    dialog.requestClose ??= () => dialog.closeButton.emit("click");
    return dialog;
  };
  const calls = [];
  const anchor = new Node("td", doc);
  anchor.bounds = { top: 592, left: 822, right: 967, bottom: 626, width: 145, height: 34 };
  const trigger = new Node("button", doc);
  anchor.append(trigger);
  try {
    openTagPicker(u, {
      anchor, trigger,
      read: read ?? (async signal => {
        calls.push({ read: true, signal });
        return { tags, selected };
      }),
      save: async (dialog, ids) => {
        calls.push({ ids });
        if (save) await save(dialog, ids);
        else dialog.close();
      },
    });
    await tick();
    const popup = u.dialogs.find(node => node.tag === "dialog");
    const input = (name, value) => popup.find(node => node.attrs.name === name && (value === undefined || node.value === value));
    const findBtn = name => popup.find(node => node.tag === "button" && node.textContent === name);
    const click = name => { assert.ok(findBtn(name), name); findBtn(name).emit("click"); };
    const submit = async () => { popup.find(node => node.tag === "form").emit("submit"); await tick(); };
    const filter = term => {
      const search = input("tag_assignment_search");
      search.value = term;
      search.emit("input");
    };
    const set = (id, value) => {
      const control = input("tag_option", id);
      assert.ok(control, id);
      control.checked = value;
      control.emit("change");
    };
    await work({ calls, popup, input, click, findBtn, submit, filter, set, doc, trigger });
  } finally { controller.abort(); u.closeDialog(); globalThis.document = old; }
}

test("anchored picker searches only other labels, preserves pinned checked rows and submits changed IDs once", async () => {
  await fixture(async ({ calls, popup, input, filter, set, submit, findBtn, doc, trigger }) => {
    assert.equal(popup.attrs.class, "kb-tag-picker");
    assert.equal(trigger.attrs["aria-expanded"], "true");
    assert.equal(doc.activeElement, input("tag_assignment_search"));
    assert.equal(findBtn("Confirm").disabled, true, "unchanged assignments are not written");
    filter("bet");
    assert.equal(input("tag_option", "gamma"), undefined);
    assert.equal(input("tag_option", "alpha").checked, true, "checked tag remains pinned during search");
    set("beta", true);
    filter("gam");
    assert.equal(input("tag_option", "beta").checked, true);
    assert.match(popup.textContent, /2\s*\/\s*32/);
    assert.equal(calls.length, 1, "opening, searching and checking are all read-only");
    await submit();
    assert.deepEqual(calls.filter(call => call.ids).map(call => call.ids), [["alpha", "beta"]]);
    assert.equal(trigger.attrs["aria-expanded"], "false");
    assert.equal(doc.activeElement, trigger);
  });
});

test("an unknown assigned tag blocks a destructive replacement and is never rendered as a tag option", async () => {
  await fixture(async ({ calls, popup, input, findBtn, set, submit }) => {
    set("beta", true);
    assert.equal(findBtn("Confirm").disabled, true);
    assert.match(popup.textContent, /cannot be verified|refresh/i);
    assert.equal(input("tag_option", "not-in-catalog"), undefined);
    assert.doesNotMatch(popup.textContent, /not-in-catalog/);
    await submit();
    assert.ok(!calls.some(call => call.ids));
  }, { selected: new Set(["alpha", "not-in-catalog"]) });
});

test("the 32-tag bound is enforced without preventing removal", async () => {
  const tags = Array.from({ length: 34 }, (_, n) => publicTag("tag" + n));
  await fixture(async ({ calls, input, set, submit }) => {
    assert.equal(input("tag_option", "tag32").disabled, true);
    assert.equal(input("tag_option", "tag0").disabled, false);
    set("tag0", false);
    assert.equal(input("tag_option", "tag32").disabled, false);
    set("tag32", true);
    await submit();
    assert.equal(calls.at(-1).ids.length, 32);
    assert.ok(calls.at(-1).ids.includes("tag32"));
    assert.ok(!calls.at(-1).ids.includes("tag0"));
  }, { tags, selected: new Set(tags.slice(0, 32).map(x => x.id)) });
});

test("outside click and cancel use the one-shot dialog guard instead of dismissing a pending write", async () => {
  let end;
  const pending = new Promise(resolve => { end = resolve; });
  await fixture(async ({ calls, popup, click, findBtn, set, submit }) => {
    set("beta", true);
    await submit();
    assert.equal(popup.open, true);
    assert.equal(findBtn("Confirm").disabled, true);
    popup.emit("click", { target: popup, clientX: 12, clientY: 20 });
    click("Cancel");
    assert.equal(popup.open, true);
    assert.match(popup.textContent, /Wait for the current submission/i);
    end();
    await tick();
    assert.deepEqual(calls.filter(call => call.ids).map(call => call.ids), [["alpha", "beta"]]);
    click("Cancel");
    assert.equal(popup.open, false);
  }, { save: async () => pending });
});

test("an uncertain mutation stays visibly blocked when the draft changes; position is clamped to the viewport", async () => {
  await fixture(async ({ calls, popup, set, submit, findBtn }) => {
    const left = parseFloat(popup.style.vars["--kb-tag-picker-x"]);
    const top = parseFloat(popup.style.vars["--kb-tag-picker-y"]);
    assert.ok(left >= 12 && left + 344 <= 988);
    assert.ok(top >= 12 && top + 255 < 592);
    set("beta", true);
    await submit();
    assert.match(popup.textContent, /outcome is unknown/i);
    set("gamma", true);
    assert.equal(findBtn("Confirm").disabled, true);
    await submit();
    assert.equal(calls.filter(call => call.ids).length, 1);
  }, { save: async () => { throw new Error("connection reset"); } });
});

test("deselecting a pinned option outside the search returns keyboard focus to the search", async () => {
  await fixture(async ({ doc, input, filter, set }) => {
    filter("beta");
    input("tag_option", "alpha").focus();
    set("alpha", false);
    assert.equal(input("tag_option", "alpha"), undefined);
    assert.equal(doc.activeElement, input("tag_assignment_search"));
  });
});
