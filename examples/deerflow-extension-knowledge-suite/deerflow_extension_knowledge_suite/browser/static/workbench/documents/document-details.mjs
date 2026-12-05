/** Read-only document sections and explicit D21 access; no original-file endpoint. */
import { parsedDocument } from "./parsed-document.mjs";

const DETAIL_CLASS = "kb-document-details-drawer";
const sensitiveKey = /(?:secret|password|token|api[_ -]?key|private[_ -]?key|credential|authorization|signature)/i;
const uri = /\b(?:https?|provider|file|s3):\/\//i;

function safeFields(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return [];
  const prototype = Object.getPrototypeOf(value);
  if (prototype !== Object.prototype && prototype !== null) return [];
  return Object.entries(value).slice(0, 20).filter(([name, value]) =>
    !!name.trim() && name.length <= 64 && !sensitiveKey.test(name) &&
    (value === null || typeof value === "boolean" || Number.isFinite(value) ||
      (typeof value === "string" && value.length <= 1000 && !uri.test(value))));
}

function documentType(record, t) {
  if (record.type === "manual") return { label:t("Markdown", "Markdown"), kind:"manual", isFile:false };
  if (record.type === "url") return { label:t("URL", "网页"), kind:"url", isFile:false };
  const fromName = typeof record.file_name === "string" ? /\.([A-Za-z0-9]{1,12})$/.exec(record.file_name)?.[1] : "";
  const value = typeof record.file_type === "string" && /^[a-z0-9]{1,12}$/i.test(record.file_type) ? record.file_type : fromName;
  if (value) return { label:value.toUpperCase(), kind:value.toLowerCase(), isFile:true };
  if (record.type === "file") return { label:t("File", "文件"), kind:"file", isFile:true };
  return null;
}

export function mountDocumentDetails(u, dialog, { href, title }) {
  const { el, t, button } = u;
  const classes = new Set((dialog.node.getAttribute?.("class") ?? "drawer kb-document-drawer").split(/\s+/).filter(Boolean));
  classes.add(DETAIL_CLASS);
  dialog.node.setAttribute("class", [...classes].join(" "));
  dialog.header.setAttribute("class", "kb-dialog-header kb-document-detail-header");
  dialog.heading.setAttribute("class", "kb-document-detail-sr");
  dialog.panel.setAttribute("class", "kb-dialog-body kb-document-detail-body");

  const identity = el("div", "", { class: "kb-document-detail-identity" });
  const mark = el("span", "", { class: "kb-document-detail-mark", "aria-hidden": "true" });
  const filename = el("h3", title || t("Untitled document", "无标题文档"));
  const headerBar = el("div", "", { class: "kb-document-detail-header-bar" });
  const headerActions = el("div", "", { class: "kb-actions kb-document-detail-header-actions" });
  identity.append(mark, filename);
  headerBar.append(headerActions, dialog.closeButton);
  dialog.header.replaceChildren(dialog.heading, identity, headerBar);

  const info = el("section", "", { class: "kb-document-detail-section kb-document-info-section kb-document-overview" });
  const facts = el("dl", "", { class: "kb-document-detail-facts" });
  info.append(el("h4", t("Basic information", "基本信息")), facts);

  const metadataSection = el("section", "", { class: "kb-document-detail-section kb-document-metadata-section" });
  const metadataBody = el("div", "", { class:"kb-document-detail-extra" });
  const actions = el("div", "", { class:"kb-document-metadata-actions", role:"group", "aria-label":t("Document actions", "文档操作") });
  metadataSection.append(el("h4", t("Custom metadata", "自定义元数据")), metadataBody, actions);
  function addAction(kind, label, run) {
    const action = button(label, run, {class:"kb-document-metadata-action"});
    action.append(el("span", "", {class:"kb-document-metadata-icon", "data-action":kind, "aria-hidden":"true"}));
    actions.append(action);
  }

  const summary = el("section", "", { class: "kb-document-detail-section kb-document-summary-section" });
  const summaryText = el("div", "", { class: "kb-document-summary-content" });
  summary.hidden = true;
  summary.append(el("h4", t("Summary", "摘要")), summaryText);

  const content = el("section", "", { class: "kb-document-detail-section kb-document-content-section" });
  const contentHeader = el("div", "", { class: "kb-document-detail-section-head" });
  const contentTitle = el("div", "", { class: "kb-document-content-title" });
  const count = el("span", "", { class: "kb-document-chunk-count", "aria-live": "polite",
    title:t("Indexed text chunks only", "仅计入已索引的文本分块") });
  count.hidden = true;
  contentTitle.append(el("h4", t("File content", "文件内容")), count);

  const chunkId = "df-kb-document-parsed-content";
  const parsed = parsedDocument(u, dialog, href, {
    onCount(value) {
      count.hidden = value === null;
      count.textContent = value === null ? "" : t(value + " chunks", "共 " + value + " 个片段");
    },
  });
  parsed.panel.setAttribute("id", chunkId);

  const chunks = button(t("View chunks", "查看分块"), () => {
    if (dialog.signal.aborted || chunks.disabled) return;
    const opening = parsed.panel.hidden;
    chunks.setAttribute("aria-expanded", String(opening));
    if (opening) parsed.open();
    else parsed.stop();
  }, { "aria-expanded":"false", "aria-controls":chunkId, class:"kb-document-content-mode" });
  chunks.disabled = true;
  contentHeader.append(contentTitle, chunks);
  content.append(contentHeader, parsed.panel);
  dialog.panel.append(info, metadataSection, summary, content);

  function appendFact(list, label, value) {
    if (value === null || value === undefined || value === "") return;
    const cell = el("dd", typeof value === "string" ? value : "");
    if (typeof value !== "string") cell.append(value);
    list.append(el("dt", label), cell);
  }

  function render(record = {}, { title, icon, status, source, size, created, updated, tags } = {}) {
    const observedTitle = title || record?.title || record?.file_name;
    if (typeof observedTitle === "string" && observedTitle.trim()) {
      filename.textContent = observedTitle;
      filename.setAttribute("title", observedTitle);
    }
    if (icon) mark.replaceChildren(icon);
    const type = documentType(record, t);
    const typeTag = type ? el("span", type.label, {class:"kb-document-detail-type", "data-kind":type.kind}) : null;
    facts.replaceChildren();
    appendFact(facts, type?.isFile ? t("Uploaded", "上传时间") : t("Created", "创建时间"), created);
    appendFact(facts, t("Type", "类型"), typeTag);
    appendFact(facts, t("Status", "状态"), status);
    appendFact(facts, t("Source", "来源"), source);
    appendFact(facts, t("File size", "文件大小"), size);
    appendFact(facts, t("Updated", "更新时间"), updated);
    appendFact(facts, t("Tags", "标签"), tags);
    facts.hidden = !facts.children.length;

    // No extra /edit read; role-dependent optional scalar metadata comes from the detail projection.
    const fields = safeFields(record.custom_metadata);
    metadataBody.replaceChildren();
    if (fields.length) {
      const metadata = el("dl", "", { class: "kb-document-detail-facts" });
      for (const [label, value] of fields) appendFact(metadata, label, value === "" ? t("(empty)", "（空字符串）") : String(value));
      metadataBody.append(metadata);
    } else {
      const message = Object.hasOwn(record, "custom_metadata")
        ? t("No custom metadata available.", "暂无可显示的元数据。")
        : t("Custom metadata is not exposed in this view.", "当前详情未提供自定义元数据。");
      metadataBody.append(el("p", message, { class:"kb-muted" }));
    }

    const description = typeof record.description === "string" ? record.description.trim() : "";
    summary.hidden = !description;
    summaryText.replaceChildren();
    if (description) {
      const text = el("p", description);
      if (description.length > 480 || description.split(/\r?\n/, 6).length > 5) {
        const disclosure = el("details", "", { class: "kb-document-summary-disclosure" });
        disclosure.append(el("summary", t("Read summary", "展开摘要")), text);
        summaryText.append(disclosure);
      } else summaryText.append(text);
    }
  }

  function enableParsed() {
    if (dialog.signal.aborted || !chunks.disabled) return;
    chunks.disabled = false;
    chunks.setAttribute("aria-expanded", "true");
    parsed.open();
  }

  return { render, enableParsed, actions, addAction, headerActions };
}
