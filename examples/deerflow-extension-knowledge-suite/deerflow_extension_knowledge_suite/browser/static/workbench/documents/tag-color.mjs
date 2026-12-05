/** Optional tag colors for the knowledge-center drawer; never submit a picker default. */
const PRESETS = [
  ["#dc2626", "Red", "红色"],
  ["#ea580c", "Orange", "橙色"],
  ["#ca8a04", "Gold", "金色"],
  ["#16a34a", "Green", "绿色"],
  ["#0d9488", "Teal", "青色"],
  ["#2563eb", "Blue", "蓝色"],
  ["#7c3aed", "Purple", "紫色"],
  ["#db2777", "Pink", "粉色"],
  ["#64748b", "Slate", "灰蓝色"],
];
const NATIVE_FALLBACK = PRESETS.at(-1)[0];

export function tagColorHex(value) {
  return typeof value === "string" && value.length === 7 && /^#[0-9a-fA-F]{6}$/.test(value) ? value.toLowerCase() : "";
}

function paint(node, value) {
  const color = tagColorHex(value);
  if (color) node.style?.setProperty("--kb-tag-color", color);
  return node;
}

export function tagColorDot(u, color) {
  return paint(u.el("span", "", { class: "kb-tag-color-dot", "aria-hidden": "true" }), color);
}

export function mountTagColor(u, form, initial, signal) {
  const { el, t, field, listen } = u;
  const existing = tagColorHex(initial);
  const picker = el("fieldset", "", { class: "kb-tag-color-picker" });
  const preview = el("div", "", { class: "kb-tag-color-preview", role: "status" });
  const swatches = el("div", "", {
    class: "kb-tag-color-swatches", role: "group", "aria-label": t("Preset colors", "预设颜色"),
  });
  const controls = el("div", "", { class: "kb-tag-color-controls" });
  picker.append(el("legend", t("Tag color (optional)", "标签颜色（可选）")), preview, swatches, controls);
  const native = field(controls, "tag_color_picker", t("Custom color", "自定义颜色"), { type: "color", value: existing || NATIVE_FALLBACK });
  const manual = field(controls, "tag_color", t("Hex color", "十六进制色值"), {
    type: "text", value: existing, placeholder: "#RRGGBB", pattern: "#[0-9a-fA-F]{6}", maxlength: "7", spellcheck: "false", autocomplete: "off",
  });
  picker.append(el("small", t("Leave blank to keep the current color.", "留空保留当前颜色。")));

  function choose(color) {
    manual.value = color;
    update();
  }

  const buttons = PRESETS.map(([hex, en, cn]) => {
    const label = t(en, cn);
    const button = paint(el("button", "", {
      type: "button", class: "kb-tag-color-swatch", "aria-label": label, title: label, "aria-pressed": "false",
    }), hex);
    listen(button, "click", () => choose(hex), signal);
    swatches.append(button);
    return [hex, button];
  });

  function update() {
    const typed = tagColorHex(manual.value);
    const invalid = Boolean(manual.value && !typed);
    const shown = typed || existing;
    manual.setAttribute("aria-invalid", String(invalid));
    if (!invalid) native.value = shown || NATIVE_FALLBACK;
    for (const [hex, button] of buttons) button.setAttribute("aria-pressed", String(hex === shown));
    preview.textContent = "";
    preview.append(tagColorDot(u, shown), el("span", shown || t("No color selected", "未选择颜色")));
  }

  const fromNative = () => {
    const color = tagColorHex(native.value);
    if (color) choose(color);
  };
  listen(native, "input", fromNative, signal);
  listen(native, "change", fromNative, signal);
  listen(manual, "input", update, signal);
  listen(manual, "change", update, signal);
  update();
  form.append(picker);

  return {
    get value() {
      const selected = tagColorHex(manual.value);
      return selected === existing ? "" : selected;
    },
  };
}
