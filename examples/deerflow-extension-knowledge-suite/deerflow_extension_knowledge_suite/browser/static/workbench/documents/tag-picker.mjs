/** One document's explicit tag replacement. The caller owns authorization and HTTP. */
import { tagColorDot, tagColorHex } from "./tag-color.mjs";
import { definiteWriteRejection } from "../shared/transport.mjs";

const MAX_TAGS = 32;
const TAG_ID = /^[A-Za-z0-9_-]{1,256}$/;
const sameSelection = (a, b) => a.size === b.size && [...a].every(id => b.has(id));
const clamp = (value, min, max) => Math.min(Math.max(value, min), Math.max(min, max));

function place(node, anchor) {
  const view = node.ownerDocument?.defaultView;
  const bounds = anchor?.getBoundingClientRect?.();
  const measured = node.getBoundingClientRect?.();
  const width = view?.innerWidth;
  const height = view?.visualViewport?.height || view?.innerHeight;
  if (!bounds || !measured || !Number.isFinite(width) || !Number.isFinite(height)) return;
  const edge = 12, gap = 8, limit = Math.max(0, Math.min(452, height - 2 * edge));
  if (width <= 560) {
    node.style.setProperty("--kb-tag-picker-max", limit + "px");
    return; // The narrow-screen sheet positioning is handled by CSS.
  }
  const left = clamp(bounds.left, edge, width - measured.width - edge);
  const below = Math.max(0, height - edge - bounds.bottom - gap);
  const above = Math.max(0, bounds.top - edge - gap);
  const target = Math.min(measured.height, limit);
  const useBelow = target <= below || below >= above;
  const space = useBelow ? below : above;
  const room = space >= 216 ? Math.min(space, limit) : limit;
  const top = clamp(useBelow ? bounds.bottom + gap : bounds.top - gap - Math.min(target, room),
    edge, height - edge - Math.min(target, room));
  node.style.setProperty("--kb-tag-picker-x", left + "px");
  node.style.setProperty("--kb-tag-picker-y", top + "px");
  node.style.setProperty("--kb-tag-picker-max", room + "px");
}

export function openTagPicker(u, { anchor, trigger, read, save }) {
  const { el, t, button, field, listen } = u;
  const dialog = u.dialog(t("Assign tag", "设置标签"), trigger, "kb-tag-picker");
  const { node, signal } = dialog;
  const view = node.ownerDocument?.defaultView;
  node.setAttribute("id", "df-kb-tag-picker");
  trigger?.setAttribute?.("aria-haspopup", "dialog");
  trigger?.setAttribute?.("aria-expanded", "true");
  trigger?.setAttribute?.("aria-controls", "df-kb-tag-picker");
  signal.addEventListener("abort", () => {
    trigger?.setAttribute?.("aria-expanded", "false");
    trigger?.removeAttribute?.("aria-controls");
  }, { once: true });

  const requestClose = () => dialog.requestClose();
  listen(node, "click", event => {
    if (event.target !== node) return;
    const box = node.getBoundingClientRect?.();
    if (box && (event.clientX < box.left || event.clientX >= box.right || event.clientY < box.top || event.clientY >= box.bottom)) {
      requestClose();
    }
  }, signal);
  if (view) listen(view, "resize", () => place(node, anchor), signal);
  if (view?.visualViewport) listen(view.visualViewport, "resize", () => place(node, anchor), signal);

  const catalog = new Map();
  let baseline = new Set(), selected = new Set(), missing = false;
  let ready = false, reading = false, pending = false, uncertain = false;
  const canSave = () => ready && !missing && !pending && !uncertain && !signal.aborted &&
    selected.size <= MAX_TAGS && !sameSelection(baseline, selected);
  const notice = el("p", "", { class: "kb-tag-picker-notice", role: "status" });
  const selectedList = el("ul", "", { class: "kb-tag-picker-options" });
  const remainingList = el("ul", "", { class: "kb-tag-picker-options" });
  const selectedGroup = el("section", "", { class: "kb-tag-picker-group" });
  selectedGroup.append(el("h3", t("Selected tags", "已选标签")), selectedList);
  const remainingGroup = el("section", "", { class: "kb-tag-picker-group" });
  const empty = el("p", "", { class: "kb-tag-picker-empty" });
  remainingGroup.append(el("h3", t("Available tags", "可选标签")), remainingList, empty);
  const body = el("div", "", { class: "kb-tag-picker-groups" });
  body.append(selectedGroup, remainingGroup);

  const form = dialog.form(t("Confirm", "确定"), async () => {
    if (!canSave()) return;
    pending = true;
    updateControls();
    const sent = [...selected];
    try {
      await save(dialog, sent);
      if (!signal.aborted) baseline = new Set(sent);
    } catch (cause) {
      // Unknown outcomes require a fresh read, not an automatic retry or
      // another submission enabled accidentally by editing the draft.
      if (!definiteWriteRejection(cause)) uncertain = true;
      throw cause;
    } finally {
      pending = false;
      if (!signal.aborted) updateControls();
    }
  });
  const search = field(form.form, "tag_assignment_search", t("Search tags", "搜索标签"), {
    type: "search", maxlength: "100", placeholder: t("Search tags", "搜索标签"),
  });
  listen(search, "keydown", event => {
    if (event.key === "Enter") event.preventDefault(); // Searching is never an implicit write.
  }, signal);
  listen(search, "input", () => draw(), signal);

  const retry = button(t("Reload tags", "重新加载标签"), () => void load());
  retry.hidden = true;
  form.form.append(notice, retry, body);
  const count = el("output", "", { class: "kb-tag-picker-count", "aria-live": "polite", "aria-label": t("Selected tag count", "已选标签数量") });
  const cancel = button(t("Cancel", "取消"), requestClose);
  form.finish({ actions: [cancel], feedback: count });

  function updateControls() {
    search.disabled = !ready || pending;
    form.submit.disabled = !canSave();
    for (const [id, { control }] of catalog) {
      control.disabled = pending || uncertain || (selected.size >= MAX_TAGS && !selected.has(id));
    }
    count.textContent = ready ? selected.size + " / " + MAX_TAGS : "";
    notice.textContent = ready && missing ?
      t("Some assigned tags cannot be verified. Refresh the document before editing its tags.", "无法核实部分已分配标签。请刷新文档后再编辑。") :
      ready && selected.size > MAX_TAGS ?
        t("A document can have at most 32 tags. Deselect tags before saving.", "一份文档最多可设置 32 个标签。请取消部分选择后再保存。") : "";
  }

  const currentQuery = () => search.value.trim().toLocaleLowerCase();
  function draw() {
    const query = currentQuery();
    const pinned = [], remaining = [];
    for (const [id, row] of catalog) {
      row.control.checked = selected.has(id);
      if (row.control.checked) pinned.push(row.item);
      else if (!query || row.searchName.includes(query)) remaining.push(row.item);
    }
    selectedList.replaceChildren(...pinned);
    remainingList.replaceChildren(...remaining);
    selectedGroup.hidden = pinned.length === 0;
    remainingGroup.hidden = !ready;
    empty.hidden = remaining.length > 0 || !ready;
    empty.textContent = query ? t("No matching tags.", "没有匹配的标签。") : t("No unselected tags.", "没有其他可选标签。");
    updateControls();
  }

  function addRow(tag) {
    const item = el("li", "", { class: "kb-tag-picker-option" });
    item.append(tagColorDot(u, tagColorHex(tag.color)));
    const control = field(item, "tag_option", tag.name, { value: tag.id, type: "checkbox" });
    const searchName = tag.name.toLocaleLowerCase();
    listen(control, "change", () => {
      if (!ready || pending || uncertain || signal.aborted) return;
      if (control.checked && selected.size < MAX_TAGS) selected.add(tag.id);
      else if (!control.checked) selected.delete(tag.id);
      const wasFocused = node.getRootNode?.()?.activeElement === control || node.ownerDocument?.activeElement === control;
      draw();
      if (wasFocused) {
        const focus = selected.has(tag.id) || searchName.includes(currentQuery()) ? control : search;
        focus.focus?.({ preventScroll: true });
      }
    }, signal);
    catalog.set(tag.id, { item, control, searchName });
  }

  async function load() {
    if (reading || ready || signal.aborted) return;
    reading = true;
    retry.hidden = true;
    dialog.error.textContent = "";
    dialog.status.textContent = t("Loading tags…", "正在加载标签…");
    try {
      const result = await read(signal);
      if (signal.aborted) return;
      if (!Array.isArray(result?.tags) || !(result.selected instanceof Set)) {
        throw new Error("Missing admitted tag state");
      }
      baseline = new Set(result.selected);
      selected = new Set(baseline);
      for (const tag of result.tags) {
        if (typeof tag?.id === "string" && TAG_ID.test(tag.id) && typeof tag.name === "string" && tag.name.trim() && !catalog.has(tag.id)) addRow(tag);
      }
      missing = [...selected].some(id => !catalog.has(id));
      ready = true;
      draw();
      search.focus?.({ preventScroll: true });
    } catch (cause) {
      if (!signal.aborted) {
        dialog.report(cause);
        retry.hidden = false;
      }
    } finally {
      reading = false;
      if (!signal.aborted) {
        dialog.status.textContent = "";
        place(node, anchor);
      }
    }
  }

  selectedGroup.hidden = remainingGroup.hidden = true;
  updateControls();
  place(node, anchor);
  void load();
  return dialog;
}
