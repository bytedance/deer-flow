import assert from "node:assert/strict";
import test from "node:test";
import { mountTagColor, tagColorDot, tagColorHex } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/documents/tag-color.mjs";

class Node {
  constructor(tag, text = "", attrs = {}) {
    this.tag = tag;
    this.text = text;
    this.attrs = { ...attrs };
    this.value = "";
    this.children = [];
    this.events = {};
    this.css = {};
    this.style = { setProperty: (key, value) => { this.css[key] = value; } };
  }
  set textContent(value) { this.text = value; this.children = []; }
  get textContent() { return this.text + this.children.map(node => node.textContent).join(" "); }
  setAttribute(key, value) { this.attrs[key] = value; }
  append(...children) { this.children.push(...children); }
  fire(name) { this.events[name]?.(); }
  all(predicate) {
    return [...(predicate(this) ? [this] : []), ...this.children.flatMap(child => child.all(predicate))];
  }
}

function fixture(initial, zh = false) {
  const form = new Node("form");
  const signal = new AbortController().signal;
  const ui = {
    el: (...args) => new Node(...args),
    t: (en, cn) => zh ? cn : en,
    listen(node, name, cb, actual) {
      assert.equal(actual, signal, "picker handlers must close with their drawer");
      node.events[name] = cb;
    },
    field(parent, name, title, { value = "", ...attrs }) {
      const label = new Node("label", title);
      const input = new Node("input", "", { name, ...attrs });
      input.value = value;
      label.append(input);
      parent.append(label);
      return input;
    },
  };
  const picker = mountTagColor(ui, form, initial, signal);
  const pick = predicate => form.all(predicate)[0];
  return {
    picker, ui, form,
    buttons: form.all(node => node.tag === "button"),
    native: pick(node => node.tag === "input" && node.attrs.type === "color"),
    manual: pick(node => node.tag === "input" && node.attrs.name === "tag_color"),
    preview: pick(node => node.attrs.role === "status"),
  };
}

test("canonical color accepts only hex and dots never style with upstream arbitrary strings", () => {
  assert.equal(tagColorHex("#AbC0Ff"), "#abc0ff");
  for (const unsafe of [undefined, null, "", "#abc", "#00000000", "red", "url(//x)", "#15a6cd\n", { toString: () => "#000000" }])
    assert.equal(tagColorHex(unsafe), "");
  const { ui } = fixture();
  const good = tagColorDot(ui, "#ABCDEF");
  assert.equal(good.attrs["aria-hidden"], "true");
  assert.equal(good.attrs.class, "kb-tag-color-dot");
  assert.equal(good.css["--kb-tag-color"], "#abcdef");
  assert.deepEqual(tagColorDot(ui, "url(//x)").css, {});
});

test("picker names 8-10 presets and follows valid swatch, native picker and manual hex", () => {
  const { picker, buttons, native, manual, preview } = fixture();
  assert.ok(buttons.length >= 8 && buttons.length <= 10);
  assert.equal(new Set(buttons.map(button => button.attrs["aria-label"])).size, buttons.length);
  assert.ok(buttons.every(button => button.attrs.type === "button" && button.attrs["aria-pressed"] === "false"));
  assert.equal(picker.value, "");
  assert.equal(manual.value, "");
  buttons[1].fire("click");
  const shade = buttons[1].css["--kb-tag-color"];
  assert.equal(picker.value, shade);
  assert.equal(native.value, shade);
  assert.equal(manual.value, shade);
  assert.equal(buttons[1].attrs["aria-pressed"], "true");
  assert.match(preview.textContent, new RegExp(shade));
  native.value = "#0abcde";
  native.fire("input");
  assert.equal(manual.value, "#0abcde");
  assert.equal(picker.value, "#0abcde");
  assert.ok(buttons.every(button => button.attrs["aria-pressed"] === "false"));
  manual.value = "#A12F0E";
  manual.fire("input");
  assert.equal(picker.value, "#a12f0e");
  assert.equal(native.value, "#a12f0e");
  assert.match(preview.textContent, /#a12f0e/);
  manual.value = "wrong";
  manual.fire("input");
  assert.equal(picker.value, "");
  assert.equal(manual.attrs["aria-invalid"], "true");
  assert.doesNotMatch(preview.textContent, /wrong/);
});

test("untouched, blank and existing/legacy colors omit the color update without promising a reset", () => {
  const { picker, buttons, native, manual, preview, form } = fixture("#ABCDEF", true);
  assert.match(form.textContent, /标签颜色/);
  assert.match(form.textContent, /留空保留/);
  assert.equal(picker.value, "");
  assert.equal(native.value, "#abcdef");
  assert.equal(manual.value, "#abcdef");
  buttons[0].fire("click");
  assert.notEqual(picker.value, "");
  manual.value = "";
  manual.fire("input");
  assert.equal(picker.value, "");
  assert.equal(native.value, "#abcdef");
  assert.match(preview.textContent, /#abcdef/);
  assert.equal(manual.attrs["aria-invalid"], "false");
  manual.value = "#ABCDEF";
  manual.fire("change");
  assert.equal(picker.value, "");
  const legacy = fixture("legacy-style");
  assert.equal(legacy.manual.value, "");
  assert.equal(legacy.picker.value, "");
});
