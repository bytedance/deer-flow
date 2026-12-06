/** Scoped documents/tags workbench. Paging, filters and polling never outlive the selected view. */
import { openProcessingTrace } from "./processing-trace.mjs";
import { mountDocumentDetails } from "./document-details.mjs";
import { mountManualEditor } from "./manual-editor.mjs";
import { openTagPicker } from "./tag-picker.mjs";
import { mountUploadDialog } from "./upload-dialog.mjs";
import { copy } from "../../copy.mjs";
import { mountTagColor, tagColorDot, tagColorHex } from "./tag-color.mjs";
import { enc } from "../shared/transport.mjs";
import { items } from "../shared/ui.mjs";

const LIB = "/libraries/";
const scoped = id => "/spaces/tenant/resources/" + enc(id);
const defaults = () => ({ keyword: "", file_type: "", parse_status: "", source: "", tag_ids: "", sort_by: "updated_at", sort_order: "desc" });
const category = value => typeof value === "string" ? value.trim().toLowerCase() : "";
const formatAliases = {
  "application/pdf": "pdf", "application/msword": "doc", "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
  "text/plain": "txt", "text/markdown": "md", "text/csv": "csv", "application/vnd.ms-excel": "xls",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx", "application/epub+zip": "epub",
  "image/png": "png", "image/jpeg": "jpeg", "image/webp": "webp",
};
const formats = new Set("pdf doc docx txt md markdown mdx ppt pptx csv xls xlsx tsv epub odt rtf html htm json xml yaml yml png jpg jpeg gif svg webp bmp tif tiff mp3 wav ogg m4a mp4 mov".split(" "));
const fileFormat = doc => {
  const raw = category(doc?.file_type);
  const value = Object.hasOwn(formatAliases, raw) ? formatAliases[raw] : raw;
  return formats.has(value) ? value : "";
};
const isWebSource = value => /^https?:\/\//.test(value);
const sourceAliases = { manual: "manual", web: "upload", upload: "upload", file: "file", api: "api", url: "url" };

// These are document/processing labels, not request-error messages such as copy.failed.
const states = new Map([
  ["pending", "queued"], ["queued", "queued"], ["unprocessed", "unprocessed"],
  ["processing", "processing"], ["running", "processing"], ["parsing", "parsing"],
  ["finalizing", "finalizing"], ["completed", "completed"], ["success", "completed"],
  ["succeeded", "completed"], ["done", "completed"], ["failed", "failed"], ["error", "failed"],
  ["cancelled", "cancelled"], ["canceled", "cancelled"], ["draft", "draft"], ["deleting", "deleting"],
]);
const inFlight = new Set(["queued", "processing", "parsing", "finalizing", "unprocessed"]);
const reprocessable = new Set(["completed", "failed", "cancelled"]);
const normalize = value => typeof value === "string" ? states.get(value.trim().toLowerCase()) : undefined;
const docState = doc => normalize(doc?.parse_status) ?? normalize(doc?.status);
const tagFields = ["tag_id", "tag_ids", "tags"];
const validTagId = value => {
  const text = Number.isSafeInteger(value) && value > 0 ? String(value) : value;
  return typeof text === "string" && /^[A-Za-z0-9_-]{1,256}$/.test(text) ? text : undefined;
};
function tagIds(doc) {
  return new Set([
    doc?.tag_id,
    ...(Array.isArray(doc?.tag_ids) ? doc.tag_ids : []),
    ...(Array.isArray(doc?.tags) ? doc.tags.map(tag => tag && typeof tag === "object" ? tag.id : tag) : []),
  ].map(validTagId).filter(Boolean));
}
function tagCatalog(data) {
  const unique = new Map();
  for (const tag of items(data)) {
    const id = validTagId(tag?.id);
    if (id && typeof tag.name === "string" && tag.name.trim()) unique.set(id, { ...tag, id });
  }
  return [...unique.values()];
}

export function createDocuments({ u, root, context, state, active, error, write, writeBatch, confirm, isWriting }) {
  const { el, t, button, field, api } = u;
  const labels = copy[u.zh ? "zh" : "en"];
  let docsAbort = new AbortController(), page = 1, filters = defaults(), requestId = 0, refresh;
  let rememberedLibrary = "";
  let lookup = new Map();
  function statusName(value) {
    return ({
      queued: labels.queued, processing: t("Processing", "处理中"), parsing: t("Parsing", "解析中"),
      unprocessed: t("Not processed", "未处理"), finalizing: t("Finalizing", "即将完成"),
      completed: labels.completed, failed: labels.failedState, cancelled: labels.cancelled,
      draft: t("Draft", "草稿"), deleting: t("Deleting", "删除中"),
    })[normalize(value)] ?? labels.unknown;
  }
  function begin(id) {
    if (rememberedLibrary === id) return;
    rememberedLibrary = id;
    lookup = new Map();
    page = 1;
    filters = defaults();
  }
  function invalidate() { docsAbort.abort(); requestId++; }
  function abort() { invalidate(); refresh = undefined; }
  function tagsField(doc, holder, cap = 3, addTag, editTag) {
    const projected = new Map(tagCatalog(doc?.tags).map(tag => [tag.id, tag]));
    const tags = [...tagIds(doc)].map(id => lookup.get(id) ?? projected.get(id)).filter(Boolean);
    if (!tags.length) {
      if (addTag && holder.children[0] !== addTag) holder.replaceChildren(addTag);
      if (!addTag) holder.replaceChildren(el("span", "—", { class: "kb-tag-empty", "aria-label": t("No tags", "无标签") }));
      return;
    }
    holder.replaceChildren();
    const chips = el("ul", "", { class: "kb-tag-chips", "aria-label": t("Tags", "标签") });
    for (const tag of tags.slice(0, cap)) {
      const chip = el("li", "", { class: "kb-tag-chip" });
      chip.append(tagColorDot(u, tagColorHex(tag.color)), el("span", tag.name));
      chips.append(chip);
    }
    if (tags.length > cap) {
      const names = tags.slice(cap).map(tag => tag.name).join(" · ");
      chips.append(el("li", "+" + (tags.length - cap), { class: "kb-tag-extra", title: names, "aria-label": names }));
    }
    if (editTag) {
      const interactive = el("div", "", { class: "kb-document-label-target" });
      interactive.append(chips, editTag);
      holder.append(interactive);
    } else holder.append(chips);
  }

  function showStatus(badge, doc) {
    const status = docState(doc) ?? "unknown";
    badge.textContent = statusName(status);
    badge.setAttribute("data-state", status);
  }

  function statusBadge(doc) {
    const badge = el("span", "", { class: "kb-status-badge" });
    showStatus(badge, doc);
    return badge;
  }

  function sourceType(doc) {
    const raw = category(doc?.source), kind = category(doc?.type);
    const label = key => Object.hasOwn(sourceAliases, key) ? sourceAliases[key] : "";
    // A provider may use source for a private or signed URI. Extract only the
    // category and never pass the original value (even truncated) to the DOM.
    return isWebSource(raw) ? "url" : label(raw) || label(kind);
  }

  function sourceLabel(kind) {
    return {
      manual: t("Manual", "手动"), upload: t("Upload", "上传"), file: t("File", "文件"),
      api: "API", url: t("URL", "网址"),
    }[kind] ?? "";
  }

  function docSource(doc) {
    return [sourceLabel(sourceType(doc)), fileFormat(doc)].filter(Boolean).join(" · ");
  }

  function docSize(doc) {
    const bytes = doc?.file_size;
    if (!Number.isSafeInteger(bytes) || bytes <= 0) return "";
    const unit = bytes >= 1024 * 1024 ? [1024 * 1024, "MB"] : bytes >= 1024 ? [1024, "KB"] : [1, "B"];
    return new Intl.NumberFormat(context.locale, { maximumFractionDigits: 1 }).format(bytes / unit[0]) + " " + unit[1];
  }

  const localDateTime = new Intl.DateTimeFormat(context.locale, {
    year: "2-digit", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });
  function timestamp(doc, keys = ["updated_at", "created_at"]) {
    for (const key of keys) {
      const raw = doc?.[key];
      if (typeof raw !== "string" || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?(?:Z|[+-]\d\d:\d\d)$/i.test(raw)) continue;
      const date = new Date(raw);
      if (!Number.isFinite(+date)) continue;
      const d = Object.fromEntries(localDateTime.formatToParts(date).map(part => [part.type, part.value]));
      return { key, date, text: d.year + "-" + d.month + "-" + d.day + " " + d.hour + ":" + d.minute };
    }
  }

  function timeElement(value) {
    return el("time", value.text, { datetime: value.date.toISOString(), title: value.date.toLocaleString(context.locale) });
  }

  function sourceMetadata(doc) {
    const meta = el("small", "", { class: "kb-document-source" });
    const kind = sourceType(doc);
    if (kind) {
      const origin = el("span", "", { class: "kb-document-origin" });
      origin.append(el("span", "", { class: "kb-document-source-icon", "data-source": kind, "aria-hidden": "true" }),
        el("span", sourceLabel(kind)));
      meta.append(origin);
    }
    const size = docSize(doc), date = timestamp(doc);
    for (const part of [size ? el("span", size) : null, date ? timeElement(date) : null].filter(Boolean)) {
      if (meta.children.length) meta.append(el("span", "·", { "aria-hidden": "true" }));
      meta.append(part);
    }
    return meta;
  }

  function fileIcon(doc) {
    const kind = category(doc?.type), source = category(doc?.source), format = fileFormat(doc);
    const family = kind === "manual" || source === "manual" || category(doc?.file_type) === "manual" ? "manual" :
      format === "pdf" ? "pdf" :
        ["doc", "docx", "odt", "rtf", "txt", "md", "markdown", "mdx", "epub"].includes(format) ? "document" :
          ["csv", "tsv", "xls", "xlsx"].includes(format) ? "spreadsheet" :
            ["png", "jpg", "jpeg", "gif", "svg", "webp", "bmp", "tif", "tiff"].includes(format) ? "image" :
              ["ppt", "pptx"].includes(format) ? "slides" : kind === "url" || source === "url" || isWebSource(source) ? "link" : "generic";
    return el("span", "", { class: "kb-document-file-icon", "data-file": family, "aria-hidden": "true" });
  }

  function trace(id, doc, trigger, returnTo) {
    openProcessingTrace(u, { path: documentPath(id, doc), title: doc.title || doc.file_name, trigger, returnTo });
  }

  function mount(workspace, id, row, signal) {
    const liPath = LIB + enc(id);
    const toolbar = el("form", "", { class: "kb-document-toolbar", "aria-label": t("Document search and filters", "文档搜索与筛选") });
    const primary = el("div", "", { class: "kb-document-primary" });
    const searchArea = el("div", "", { class: "kb-document-search" });
    const search = field(searchArea, "keyword", t("Search documents", "搜索文档"), {
      type: "search", maxlength: "200", value: filters.keyword, placeholder: t("Search documents", "搜索文档"),
    });
    const searchSubmit = el("button", "", { type: "submit", class: "kb-document-search-submit kb-document-tool-icon",
      "data-tool": "search", title: t("Search", "搜索"), "aria-label": t("Search", "搜索") });
    searchArea.append(searchSubmit);
    primary.append(searchArea);

    const disclosure = el("details", "", { class: "kb-filter-disclosure" });
    const filterCount = el("span", "", { class: "kb-filter-count" });
    const toggler = el("summary", "", { class: "kb-filter-toggle", "aria-expanded": "false", "aria-controls": "df-kb-toolbar-filters" });
    toggler.append(el("span", "", { class: "kb-document-tool-icon", "data-tool": "filter", "aria-hidden": "true" }),
      el("span", t("Filters", "筛选")), filterCount);
    const panel = el("div", "", { class: "kb-filter-panel", id: "df-kb-toolbar-filters" });
    const fields = el("div", "", { class: "kb-filter-fields" });
    const inputs = {
      file_type: field(fields, "file_type", t("File type", "文件类型"), { maxlength: "20", pattern: "[A-Za-z0-9]{1,20}", value: filters.file_type }),
      parse_status: field(fields, "parse_status", t("Status", "状态"), { kind: "select", choices: [["", t("All statuses", "全部状态")], ...["pending", "processing", "completed", "failed", "cancelled", "unprocessed", "parsing", "finalizing"].map(k => [k, statusName(k)])], value: filters.parse_status }),
      source: field(fields, "source", t("Source", "来源"), { kind: "select", choices: [["", t("All sources", "全部来源")], ["manual", t("Manual", "手工")], ["web", t("Web upload", "网页上传")], ["api", "API"], ["url", t("URL (existing)", "网址（已有）")]], value: filters.source }),
      tag_ids: field(fields, "tag_ids", t("Tag", "标签"), { kind: "select", choices: [["", t("All tags", "全部标签")]], value: filters.tag_ids }),
    };
    const sort = el("details", "", { class: "kb-sort-disclosure" });
    const sortToggle = el("summary", "", { class: "kb-sort-toggle", "aria-expanded": "false", "aria-controls": "df-kb-toolbar-sort" });
    sortToggle.append(el("span", "", { class: "kb-document-tool-icon", "data-tool": "sort", "aria-hidden": "true" }), el("span", t("Sort", "排序")));
    const sortPanel = el("div", "", { class: "kb-sort-panel", id: "df-kb-toolbar-sort" });
    const sortFields = el("div", "", { class: "kb-sort-fields" });
    const criteria = [["updated_at", t("Updated", "更新时间")], ["created_at", t("Created", "创建时间")], ["file_name", t("File name", "文件名")]];
    const directions = [["desc", t("Descending", "降序")], ["asc", t("Ascending", "升序")]];
    const sortInputs = {
      sort_by: field(sortFields, "sort_by", t("Sort by", "排序字段"), { kind: "select", choices: criteria, value: filters.sort_by }),
      sort_order: field(sortFields, "sort_order", t("Order", "顺序"), { kind: "select", choices: directions, value: filters.sort_order }),
    };
    const sortApply = el("button", t("Apply sort", "应用排序"), { type: "submit" });
    const sortActions = el("div", "", { class: "kb-filter-actions" });
    sortActions.append(sortApply);
    sortPanel.append(sortFields, sortActions);
    sort.append(sortToggle, sortPanel);
    const filterActions = el("div", "", { class: "kb-filter-actions" });
    const clear = button(t("Clear filters", "清除筛选"), () => {
      const reset = defaults();
      // Clearing secondary filters must neither clear search nor submit an uncommitted search draft.
      for (const [key, control] of Object.entries(inputs)) {
        filters[key] = control.value = reset[key];
      }
      setFilterCount();
      void loadDocuments(1);
    });
    const filterApply = el("button", t("Apply filters", "应用筛选"), { type: "submit" });
    filterActions.append(clear, filterApply);
    panel.append(fields, filterActions);
    disclosure.append(toggler, panel);

    const actions = el("div", "", { class: "kb-document-primary-actions" });
    const can = new Set(row?.operations ?? []);
    if (state.manager && can.has("upload")) {
      const menu = el("div", "", { class: "kb-document-upload-menu" });
      const options = el("div", "", { id: "df-kb-upload-options", class: "kb-document-upload-options", role: "group",
        "aria-label": t("Upload options", "上传选项") });
      const setOpen = open => {
        options.hidden = !open;
        add.setAttribute("aria-expanded", String(open));
      };
      const add = button(t("Add document", "添加文档"), () => setOpen(options.hidden), {
        class: "kb-primary", "aria-controls": "df-kb-upload-options", "aria-expanded": "false",
      });
      options.hidden = true;
      for (const [kind,label] of [["files",t("Upload document","上传文档")], ["folder",t("Upload folder","上传文件夹")]]) {
        options.append(button(label, () => {
          if (signal.aborted || options.hidden) return;
          setOpen(false);
          openUploadDialog(id, kind, add, notifySubmitted);
        }, { class: "kb-document-upload-option", "aria-label": label, "data-upload-kind": kind }));
      }
      u.listen(menu, "keydown", event => {
        if (event.key !== "Escape" || options.hidden) return;
        event.preventDefault();
        event.stopPropagation?.();
        setOpen(false);
        add.focus?.();
      }, signal);
      u.listen(menu, "focusout", event => {
        if (event.relatedTarget && !menu.contains?.(event.relatedTarget)) setOpen(false);
      }, signal);
      u.listen(workspace, "pointerdown", event => {
        if (!options.hidden && !menu.contains?.(event.target)) setOpen(false);
      }, signal);
      menu.append(add, options);
      actions.append(menu);
    }
    const utility = el("div", "", { class: "kb-document-utility" });
    if (state.manager) {
      const tag = button(t("Manage tags", "管理标签"), () => tagsDialog(id, tag), { class: "kb-utility" });
      utility.append(tag);
    }
    const refreshButton = button("", () => refresh?.(), { class: "kb-document-refresh kb-document-tool-icon",
      "data-tool": "refresh", title: t("Refresh", "刷新"), "aria-label": t("Refresh", "刷新") });
    utility.append(refreshButton);
    actions.append(utility);
    const progress = el("p", "", { role: "status", class: "kb-document-summary" });
    primary.append(disclosure, sort, progress, actions);
    toolbar.append(primary);
    const documents = el("div", "", { class: "kb-documents" });
    const uploadNotice = el("div", "", { class: "kb-upload-submitted-notice", role: "status", "aria-atomic": "true" });
    let noticeTimer;
    function clearNotice() { clearTimeout(noticeTimer); uploadNotice.replaceChildren(); }
    function notifySubmitted(count) {
      if (!active(signal)) return;
      clearNotice();
      uploadNotice.append(el("span", "✓", { class: "kb-upload-submitted-icon", "aria-hidden": "true" }),
        el("span", t(count === 1 ? "Parsing job submitted · 1 file" : "Parsing jobs submitted · " + count + " files",
          "解析任务已提交 · " + count + " 个文件")));
      noticeTimer = setTimeout(clearNotice, 4200);
    }
    signal.addEventListener("abort", clearNotice, { once: true });
    workspace.append(toolbar, documents, uploadNotice);
    function setFilterCount() {
      const reset = defaults();
      const count = Object.keys(inputs).filter(key => !!filters[key]).length;
      sortToggle.setAttribute("data-sort-active", filters.sort_by !== reset.sort_by || filters.sort_order !== reset.sort_order ? "true" : "false");
      const field = criteria.find(([value]) => value === filters.sort_by)?.[1];
      const order = directions.find(([value]) => value === filters.sort_order)?.[1];
      if (field && order) sortToggle.setAttribute("title", t("Sort: ", "排序：") + field + " · " + order);
      filterCount.textContent = count ? String(count) : "";
      filterCount.hidden = !count;
      if (count) filterCount.setAttribute("aria-label", t("Active filters: ", "已用筛选：") + count);
      else filterCount.setAttribute("aria-label", "");
    }
    setFilterCount();
    const read = controls => Object.fromEntries(Object.entries(controls).map(([key, control]) => [key, control.value.trim()]));
    const menus = [
      { details: sort, toggle: sortToggle, pane: sortPanel, controls: sortInputs },
      { details: disclosure, toggle: toggler, pane: panel, controls: inputs },
    ];
    const closing = new Map();
    function dismiss(menu, { focus = false, discard = false } = {}) {
      const { details, toggle, pane, controls } = menu;
      if (!details.open || closing.has(details)) return;
      if (discard) {
        for (const [key, control] of Object.entries(controls)) control.value = filters[key];
      }
      const current = Symbol();
      closing.set(details, current);
      toggle.setAttribute("aria-expanded", "false");
      pane.inert = true;
      details.setAttribute("data-toolbar-closing", "");
      if (focus) toggle.focus?.();
      const finish = () => {
        if (closing.get(details) !== current) return;
        closing.delete(details);
        details.open = false;
        details.removeAttribute("data-toolbar-closing");
        pane.inert = false;
      };
      const exit = pane.getAnimations?.().find(anim => anim.animationName === "kb-toolbar-panel-out");
      if (exit) void exit.finished.then(finish, finish);
      else finish();
    }
    function inside(event, details) {
      // The workbench lives in a shadow root. Outside the root event.target
      // is retargeted to its host, while the composed path still has the menu.
      return event.composedPath?.().includes(details) || details.contains?.(event.target);
    }
    const doc = workspace.ownerDocument ?? globalThis.document;
    const startedOutside = new Set();
    doc?.addEventListener?.("pointerdown", event => {
      startedOutside.clear();
      if (event.button !== 0) return;
      for (const { details } of menus)
        if (details.open && !inside(event, details)) startedOutside.add(details);
    }, { capture: true, signal });
    doc?.addEventListener?.("pointercancel", () => startedOutside.clear(), { capture: true, signal });
    doc?.addEventListener?.("click", event => {
      for (const menu of menus)
        if ((event.detail === 0 || startedOutside.has(menu.details)) && !inside(event, menu.details)) dismiss(menu, { discard: true });
      startedOutside.clear();
    }, { capture: true, signal });

    u.listen(toolbar, "submit", event => {
      event.preventDefault();
      // Each explicit tool submits just its own configuration. The document
      // search never turns an unsubmitted filter or sort draft into a query.
      if (event.submitter === sortApply) filters = { ...filters, ...read(sortInputs) };
      else if (event.submitter === filterApply) filters = { ...filters, ...read(inputs) };
      else if (event.submitter === searchSubmit) filters = { ...filters, keyword: search.value.trim() };
      else filters = { keyword: search.value.trim(), ...read(inputs), ...read(sortInputs) };
      setFilterCount();
      dismiss(menus[0], { focus: event.submitter === sortApply });
      dismiss(menus[1], { focus: event.submitter === filterApply });
      void loadDocuments(1);
    }, signal);
    for (const menu of menus) {
      const { details, toggle, pane } = menu;
      u.listen(toggle, "click", event => {
        // Summary still supplies native Enter/Space behavior. Manage its open
        // state here so switching does not bypass the other menu's exit.
        event.preventDefault();
        if (details.open && !closing.has(details)) { dismiss(menu); return; }
        for (const other of menus) if (other !== menu) dismiss(other, { discard: true });
        closing.delete(details);
        details.removeAttribute("data-toolbar-closing");
        pane.inert = false;
        details.open = true;
        toggle.setAttribute("aria-expanded", "true");
      }, signal);
    }
    let tagsRequest = 0, hasTagOptions = false;
    let renderedTags = [];
    const renderedStatus = new Map(), renderedDocumentLinks = new Map();
    async function loadTags() {
      const request = ++tagsRequest;
      const list = tagCatalog(await api(liPath + "/tags", { signal }));
      if (!active(signal) || request !== tagsRequest) return;
      lookup = new Map(list.map(tag => [tag.id, tag]));
      const control = inputs.tag_ids;
      // Read at response time, not request time. The user may still be editing the draft filters.
      const draft = hasTagOptions || control.value ? control.value : filters.tag_ids;
      control.replaceChildren(el("option", t("All tags", "全部标签"), { value: "" }));
      for (const tag of list) control.append(el("option", tag.name, { value: tag.id }));
      control.value = lookup.has(draft) ? draft : "";
      hasTagOptions = true;
      // Hydrate chips without refetching documents or replacing a focused row button.
      for (const [item, cell, addTag, editTag] of renderedTags) tagsField(item, cell, 3, addTag, editTag);
    }
    async function loadDocuments(number, { quiet = false } = {}) {
      docsAbort.abort();
      docsAbort = new AbortController();
      const request = ++requestId;
      const both = AbortSignal.any([docsAbort.signal, signal]);
      if (!quiet) progress.textContent = t("Loading documents…", "正在加载文档…");
      const q = new URLSearchParams({ page: number });
      for (const [key, value] of Object.entries(filters)) if (value) q.set(key, value);
      try {
        const result = await api(scoped(id) + "/documents?" + q, { signal: both });
        if (!active(both) || request !== requestId) return;
        page = result.page ?? number;
        const rows = items(result);
        const filtered = filters.keyword || filters.file_type || filters.parse_status || filters.source || filters.tag_ids;
        progress.textContent = Number.isInteger(result.total) && (filtered || result.total > 0)
          ? t(filtered ? "Matches: " : "Documents: ", filtered ? "匹配文档：" : "文档：") + result.total : "";
        const preserveFocus = quiet && (u.dialogs.children.length ||
          documents.contains?.(root.getRootNode?.()?.activeElement));
        if (preserveFocus) {
          // A terminal response stops polling. Apply its safe status immediately
          // without replacing the original row or its drawer focus anchor.
          for (const doc of rows) {
            const badge = renderedStatus.get(doc.id);
            if (badge) showStatus(badge, doc);
          }
        } else {
          renderedTags = [];
          renderedStatus.clear(); renderedDocumentLinks.clear();
          if (!rows.length) {
            documents.replaceChildren();
            if (filtered) documents.append(el("p", t("No matching documents.", "没有匹配的文档。"), { class: "kb-document-empty" }));
          } else {
            const table = el("table", "", { class: "kb-document-table", "aria-label": t("Documents in this library", "当前知识库的文档") });
            const head = el("thead", "");
            const headRow = el("tr", "", { role: "row" });
            for (const label of [t("Document", "文档"), t("Tags", "标签"), t("Status", "状态")])
              headRow.append(el("th", label, { scope: "col" }));
            if (state.manager) headRow.append(el("th", "", { scope: "col", "aria-label": t("Processing trace", "处理轨迹") }));
            head.append(headRow);
            const body = el("tbody", "", { role: "rowgroup" });
            for (const [index, doc] of rows.entries()) {
              const row = el("tr", "", { class: "kb-document-row", role: "row" });
              const title = doc.title || doc.file_name || t("Untitled document", "无标题文档");
              const titleCell = el("th", "", { scope: "row", role: "rowheader", class: "kb-document-identity" });
              const details = button(title, () => documentDetail(id, doc, can, details), { class: "kb-row-link", title });
              renderedDocumentLinks.set(doc.id, details);
              const identity = el("span", "", { class: "kb-document-identity-text" });
              const label = el("span", "", { class: "kb-document-title-line" });
              const format = fileFormat(doc);
              const metadata = sourceMetadata(doc);
              label.append(details);
              if (format) label.append(el("span", format.toUpperCase(), { class: "kb-document-format" }));
              identity.append(label);
              if (metadata.children.length) identity.append(metadata);
              const titleLine = el("div", "", { class: "kb-document-id-line" });
              titleLine.append(fileIcon(doc), identity);
              titleCell.append(titleLine);
              const tags = el("td", "", { role: "cell", class: "kb-document-tags" });
              const addTag = state.manager ? button(t("Add tag", "添加标签"), () => assignTag(id, doc, addTag, tags), {
                class: "kb-inline-add-tag", "aria-label": t("Add tag: ", "添加标签：") + title,
              }) : undefined;
              const editTag = state.manager ? button("", () => assignTag(id, doc, editTag, tags), {
                class: "kb-inline-edit-tag", "aria-label": t("Edit tags: ", "编辑标签：") + title,
                title: t("Edit tags", "编辑标签"),
              }) : undefined;
              tagsField(doc, tags, 3, addTag, editTag);
              renderedTags.push([doc, tags, addTag, editTag]);
              const record = el("td", "", { role: "cell", class: "kb-document-status" });
              const badge = statusBadge(doc);
              renderedStatus.set(doc.id, badge);
              const statusActions = el("div", "", {class:"kb-document-status-actions"});
              statusActions.append(badge);
              if (state.manager) {
                const deleteLabel = t("Delete document: ", "删除文档：") + title;
                const remove = button("", () => {
                  if (!active(signal) || !state.manager) return;
                  confirm(t("Delete document", "删除文档"), t("Permanently delete “" + title + "”? This cannot be undone.",
                    "永久删除「" + title + "」？此操作无法撤销。"), remove,
                  d => write(d, documentPath(id, doc), { method:"DELETE" }, () => {
                    const nearby = rows[index + 1]?.id ?? rows[index - 1]?.id;
                    void refresh?.().then(() => {
                      if (!active(signal)) return;
                      (renderedDocumentLinks.get(nearby) ?? renderedDocumentLinks.values().next().value ?? refreshButton).focus?.();
                    });
                  }));
                }, {class:"kb-document-delete", title:deleteLabel, "aria-label":deleteLabel});
                remove.append(el("span", "", {class:"kb-document-delete-icon", "aria-hidden":"true"}));
                statusActions.append(remove);
              }
              record.append(statusActions);
              row.append(titleCell, tags, record);
              if (state.manager) {
                const actionCell = el("td", "", { role: "cell", class: "kb-document-row-actions" });
                const traceLabel = t("Processing trace", "处理轨迹");
                const traceButton = button("", () => {
                  if (!active(signal) || !state.manager) return;
                  trace(id, doc, traceButton, () => documentDetail(id, doc, can, traceButton));
                }, {
                  class: "kb-document-row-trace", title: traceLabel, "aria-haspopup": "dialog",
                  "aria-label": traceLabel + t(": ", "：") + title,
                });
                traceButton.append(el("span", "", { class: "kb-glyph", "data-glyph": "trace-chart", "aria-hidden": "true" }));
                actionCell.append(traceButton);
                row.append(actionCell);
              }
              body.append(row);
            }
            table.append(head, body);
            documents.replaceChildren(table);
          }
          const hasNext = page * (result.page_size || 20) < (result.total || 0);
          if (rows.length || page > 1 || hasNext) {
            const pages = el("nav", "", { class: "kb-actions kb-document-pages", "aria-label": t("Document pages", "文档分页") });
            if (page > 1) pages.append(button(t("Previous", "上一页"), () => void loadDocuments(page - 1)));
            const pageText = t("Page ", "第 ") + page + (u.zh ? " 页" : "");
            pages.append(el("span", pageText, { class: "kb-document-page-current", "aria-current": "page" }));
            if (hasNext) pages.append(button(t("Next", "下一页"), () => void loadDocuments(page + 1)));
            documents.append(pages);
          }
        }
        if (rows.some(doc => inFlight.has(docState(doc)))) {
          const timer = setTimeout(() => {
            if (active(both) && !globalThis.document.hidden && !isWriting()) void loadDocuments(page, { quiet: true });
          }, 7000);
          both.addEventListener("abort", () => clearTimeout(timer), { once: true });
        }
      } catch (cause) { if (!quiet) { progress.textContent = ""; error(cause, both); } }
    }
    refresh = (focusTagDoc) => {
      const work = Promise.all([loadDocuments(page), loadTags().catch(() => {})]);
      if (typeof focusTagDoc === "string") void work.then(() => {
        if (!active(signal)) return;
        const tags = renderedTags.find(([record]) => record.id === focusTagDoc)?.[1];
        tags?.querySelector?.(".kb-inline-edit-tag, .kb-inline-add-tag")?.focus?.();
      });
      return work;
    };
    void loadTags().catch(() => {});
    void loadDocuments(page);
  }

  function documentPath(id, doc) {
    return LIB + enc(id) + "/documents/" + enc(doc.id);
  }
  function openUploadDialog(id, kind, trigger, onSubmitted) {
    const library = LIB + enc(id);
    const scope = scoped(id);
    mountUploadDialog(u, {
      kind, trigger, uploadPath:scope + "/files", writeBatch, onSubmitted,
      tagPath: doc => library + "/documents/" + enc(doc) + "/tags",
      readCapabilities: signal => api(scope + "/capabilities", {signal}),
      readTags: async signal => tagCatalog(await api(library + "/tags", {signal})),
    });
  }

  function documentDetail(id, doc, capabilities, trigger, readOnly = false) {
    const href = documentPath(id, doc);
    const dialog = u.dialog(t("Document details", "文档详情"), trigger, "drawer kb-document-drawer");
    dialog.closeButton.textContent = "×";
    dialog.closeButton.setAttribute("aria-label", t("Close", "关闭"));
    dialog.closeButton.setAttribute("title", t("Close", "关闭"));
    const label = value => value.title || value.file_name || t("Untitled document", "无标题文档");
    const details = mountDocumentDetails(u, dialog, { href, title: label(doc) });
    const { addAction, headerActions } = details;
    const show = value => {
      const date = key => {
        const result = timestamp(value, [key]);
        return result ? timeElement(result) : undefined;
      };
      const tags = el("div", "", { class: "kb-document-detail-tags" });
      tagsField(value, tags, 20);
      details.render(value, { title: label(value), icon: fileIcon(value), status: statusBadge(value),
        source: docSource(value), size: docSize(value), created: date("created_at"), updated: date("updated_at"), tags });
    };
    show(doc);
    void dialog.run(async () => {
      const value = await api(href, { signal: dialog.signal });
      if (dialog.signal.aborted) return;
      // Do not let inherited list status or stale tags override a fresh detail projection.
      const providesStatus = value && (Object.hasOwn(value, "parse_status") || Object.hasOwn(value, "status"));
      const observed = docState(providesStatus ? value : doc);
      const projectedTags = value && tagFields.some(key => Object.hasOwn(value, key)) ? value : doc;
      const record = { ...doc, ...value, parse_status: observed, status: observed,
        ...Object.fromEntries(tagFields.map(key => [key, projectedTags[key]])),
      };
      show(record);
      details.enableParsed();
      if (!state.manager || readOnly) return;
      const tagsAnchor = trigger?.closest?.(".kb-document-row")?.querySelector(".kb-document-tags") ?? trigger;
      addAction("edit", t("Edit document", "编辑文档"), () => editDocument(id, record, trigger));
      addAction("tags", t("Assign tag", "编辑标签"), () => assignTag(id, record, trigger, tagsAnchor));
      if (category(record.type) === "manual")
        addAction("metadata", t("Edit metadata", "编辑文档信息"), () => editDocument(id, record, trigger, true));
      const traceButton = button("", () => trace(id, record, trigger, () => documentDetail(id, record, capabilities, trigger)), {
        class: "kb-detail-trace-button", title: t("Processing trace", "处理轨迹"), "aria-label": t("Processing trace", "处理轨迹"),
      });
      traceButton.append(el("span", "", { class: "kb-glyph", "data-glyph": "trace-chart", "aria-hidden": "true" }));
      headerActions.append(traceButton);
      const current = docState(record);
      for (const action of ["reprocess", "cancel"]) {
        if (!capabilities.has(action) || !(action === "cancel" ? inFlight : reprocessable).has(current)) continue;
        const text = action === "cancel" ? t("Cancel processing", "取消解析") : t("Reprocess", "重新解析");
        addAction(action, text, () => confirm(text, t("Apply this action to the selected document?", "对当前文档执行此操作？"), trigger, async d => {
          try {
            await write(d, scoped(id) + "/documents/" + enc(doc.id) + "/" + action, { method: "POST", data: {} });
          } catch (cause) {
            if (action !== "cancel" || cause.code !== "parse_already_finished") throw cause;
            d.report(cause);
            if (!d.signal.aborted) d.panel.append(button(t("Refresh document status", "刷新文档状态"), () => {
              refresh?.();
              documentDetail(id, doc, capabilities, trigger);
            }));
          }
        }));
      }
    });
  }
  function editDocument(id, doc, trigger, metadataOnly = false) {
    const path = documentPath(id, doc);
    const dialog = u.dialog(t("Edit document", "编辑文档"), trigger);
    dialog.status.textContent = t("Loading editable fields…", "正在读取可编辑字段…");
    void dialog.run(async () => {
      const data = await api(path + "/edit", { signal: dialog.signal });
      if (dialog.signal.aborted) return;
      dialog.status.textContent = "";
      const fallback = doc.title || doc.file_name || "";
      if (!metadataOnly && category(data.type ?? doc.type) === "manual") {
        const metadata = data.metadata;
        const readOnly = metadata?.content_editable === false;
        const storedContent = typeof metadata?.content === "string" ? metadata.content : data.content;
        const content = readOnly ? undefined : storedContent;
        const contentPreview = readOnly ? metadata.content_preview : undefined;
        if (typeof content !== "string" && typeof contentPreview !== "string") {
          dialog.error.textContent = t("The stored Markdown body is unavailable. No changes have been made.", "无法读取已保存的 Markdown 正文，未对文档做出修改。");
          dialog.panel.append(button(t("Edit metadata", "编辑文档信息"), () => editDocument(id, doc, trigger, true)));
          return;
        }
        dialog.node.setAttribute("class", "drawer kb-manual-editor-drawer");
        dialog.heading.textContent = t("Edit Markdown document", "编辑 Markdown 知识");
        const library = state.listing?.find(row => row?.resource_id === id);
        const updatedAt = timestamp(data, ["updated_at"]) ?? timestamp(doc, ["updated_at"]);
        mountManualEditor(u, dialog, {
          title: data.title || fallback,
          content,
          contentPreview,
          libraryName: library?.title || library?.name || "",
          updatedAt: updatedAt?.date.toISOString(),
          onSave: body => write(dialog, "content" in body ? path + "/manual" : path, { method: "PUT", data: body }),
        });
        return;
      }

      // Metadata remains a separate action for hand-entered documents. No Markdown save may write it.
      dialog.heading.textContent = t("Edit document metadata", "编辑文档信息");
      const form = dialog.form(t("Save metadata", "保存信息"), () => {
        const body = { title: title.value.trim(), description: description.value };
        const raw = metadata.value.trim();
        if (raw !== initialMetadata) {
          try {
            const parsed = JSON.parse(raw || "{}");
            if (!parsed || Array.isArray(parsed) || typeof parsed !== "object" || Object.keys(parsed).length > 20 || Object.entries(parsed).some(([key,value]) => !key || key.length > 64 || (value !== null && !["string","number","boolean"].includes(typeof value)))) throw new Error();
            body.custom_metadata = parsed;
          } catch {
            form.submit.disabled = false;
            dialog.error.textContent = t("Enter a JSON object with at most 20 scalar fields.", "请输入最多 20 项标量字段的 JSON 对象。");
            return;
          }
        }
        return write(dialog, path, { method: "PUT", data: body });
      });
      const title = field(form.form, "title", t("Title", "标题"), { required: "", maxlength: "255", value: data.title || fallback });
      const description = field(form.form, "description", t("Description", "说明"), { kind: "textarea", maxlength: "2000", value: data.description ?? "" });
      const initialMetadata = JSON.stringify(data.custom_metadata ?? {}, null, 2);
      const metadata = field(form.form, "custom_metadata", t("Custom metadata (JSON object)", "自定义元信息（JSON 对象）"), { kind: "textarea", rows: "4", value: initialMetadata });
      form.finish();
    });
  }

  function tagsDialog(id, trigger) {
    const prefix = LIB + enc(id) + "/tags";
    const dialog = u.dialog(t("Manage tags", "管理标签"), trigger, "drawer kb-tag-manager", {
      dismissOnBackdrop: true, dismissOnEscape: false,
    });
    const heading = el("p", t("Create and organize tags used by this knowledge base.", "在当前知识库内创建和整理文档标签。"), { class: "kb-tag-intro" });
    const toolbar = el("div", "", { class: "kb-tag-toolbar" });
    const searchBox = el("div", "", { class: "kb-tag-search" });
    const search = field(searchBox, "tag_search", t("Search tags", "搜索标签"), {
      type: "search", placeholder: t("Search tags", "搜索标签"), maxlength: "100",
    });
    const add = button(t("New tag", "新增标签"), () => editTag(null), { class: "kb-primary" });
    toolbar.append(searchBox, add);
    const rows = el("ul", "", { class: "kb-tag-grid", "aria-label": t("Knowledge base tags", "知识库标签") });
    const message = el("p", "", { class: "kb-tag-feedback", role: "status" });
    dialog.panel.append(heading, toolbar, message, rows);
    let catalog = [];
    dialog.status.textContent = t("Loading tags…", "正在加载标签…");
    function draw() {
      const query = search.value.trim().toLocaleLowerCase(context.locale);
      const visible = catalog.filter(tag => tag.name.toLocaleLowerCase(context.locale).includes(query));
      rows.replaceChildren();
      message.textContent = visible.length ? "" : query ? t("No matching tags.", "没有匹配的标签。") : t("No tags are available.", "暂无可用标签。");
      for (const [i, tag] of visible.entries()) {
        const row = el("li", "", { class: "kb-tag-tile" });
        const identity = el("div", "", { class: "kb-tag-tile-identity" });
        const text = el("div", "", { class: "kb-tag-tile-text" });
        const labelId = "df-kb-managed-tag-" + i;
        text.append(el("strong", tag.name, { class: "kb-tag-tile-name", id: labelId }));
        const count = tag.document_count ?? tag.knowledge_count;
        if (Number.isInteger(count) && count >= 0) text.append(el("small", t("Documents: ", "文档：") + count, { class: "kb-tag-tile-count" }));
        identity.append(tagColorDot(u, tagColorHex(tag.color)), text);
        const actions = el("div", "", { class: "kb-actions kb-tag-tile-actions" });
        actions.append(button(t("Edit", "编辑"), () => editTag(tag), { "aria-describedby": labelId }));
        actions.append(button(t("Delete", "删除"), () => confirm(
          t("Delete tag", "删除标签"),
          t("Only unassigned tags can be deleted. No documents will be deleted.", "仅可删除未分配的标签，不会删除文档。"),
          trigger,
          d => write(d, prefix + "/" + enc(tag.id), { method: "DELETE" }, () => { refresh?.(); tagsDialog(id, trigger); }),
        ), { "aria-describedby": labelId }));
        row.append(identity, actions);
        rows.append(row);
      }
    }
    u.listen(search, "input", draw, dialog.signal);
    void dialog.run(async () => {
      try {
        const result = await api(prefix, { signal: dialog.signal });
        if (dialog.signal.aborted) return;
        catalog = tagCatalog(result);
        draw();
      } finally {
        if (!dialog.signal.aborted) dialog.status.textContent = "";
      }
    });
    function editTag(tag) {
      const editor = u.dialog(tag ? t("Edit tag", "编辑标签") : t("New tag", "新增标签"), trigger);
      const form = editor.form(t("Save", "保存"), () => {
        const edited = tagColorHex(picker.value);
        const data = { name: label.value.trim(), ...(edited ? { color: edited } : {}) };
        return write(editor, tag ? prefix + "/" + enc(tag.id) : prefix, { method: tag ? "PUT" : "POST", data },
          () => { refresh?.(); tagsDialog(id, trigger); });
      });
      const label = field(form.form, "tag_name", t("Tag name", "标签名称"), { required: "", maxlength: "100", value: tag?.name ?? "" });
      const picker = mountTagColor(u, form.form, tag?.color, editor.signal);
      form.finish();
    }
  }

  function assignTag(id, doc, trigger, anchor = trigger) {
    if (!state.manager) return;
    const path = documentPath(id, doc);
    let baseline;
    const conflict = () => Object.assign(new Error("Document tags cannot be reconciled"), { status: 409 });
    function fromDetail(record, known) {
      if (!record || typeof record !== "object" || record.id !== doc.id) throw conflict();
      // Native v0.8.3 omits the projection on untagged rows. If any earlier
      // observation did have tags, omission is ambiguous: never replace it.
      const projected = tagFields.some(key => Object.hasOwn(record, key) && record[key] !== undefined);
      if (!projected && known.size) throw conflict();
      return tagIds(record);
    }
    openTagPicker(u, {
      anchor, trigger,
      async read(signal) {
        const [record, catalog] = await Promise.all([
          api(path, { signal }),
          api(LIB + enc(id) + "/tags", { signal }),
        ]);
        baseline = fromDetail(record, tagIds(doc));
        return { tags: tagCatalog(catalog), selected: baseline };
      },
      async save(dialog, selected) {
        // Compare the actual latest selection immediately before replacing the
        // whole set; the existing provider API has no conditional tag update.
        if (!baseline) throw conflict();
        let current;
        try { current = fromDetail(await api(path, { signal: dialog.signal }), baseline); }
        catch (cause) {
          if (dialog.signal.aborted) return;
          throw conflict();
        }
        if (dialog.signal.aborted) return;
        if (current.size !== baseline.size || [...baseline].some(key => !current.has(key))) throw conflict();
        return write(dialog, path + "/tags", { method: "PUT", data: { tag_ids: selected } }, () => refresh?.(doc.id));
      },
    });
  }

  return { begin, abort, invalidate, mount, refresh: () => refresh?.(),
    showSource: (id, doc, trigger) => documentDetail(id, doc, new Set(), trigger, true) };
}
