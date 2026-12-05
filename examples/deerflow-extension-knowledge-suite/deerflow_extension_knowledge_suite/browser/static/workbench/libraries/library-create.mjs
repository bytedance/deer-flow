/** Native-style create flow. Keep the draft mounted across sections and send only the platform's create schema. */
import { modelChoice } from "../models/models.mjs";
import { items } from "../shared/ui.mjs";

const DEFAULT_SEPARATORS = ["\n\n", "\n", "。", "！", "？", ";", "；"];
const DIGITS = /^\d+$/;

export function openLibraryCreate(u, trigger, save) {
  const { el, t, button, field, listen, api } = u;
  const title = t("New library", "新建知识库");
  const dialog = u.dialog(title, trigger, "kb-modal kb-library-create");
  dialog.closeButton.textContent = "×";
  dialog.closeButton.setAttribute("class", "kb-create-close");
  dialog.closeButton.setAttribute("aria-label", t("Close", "关闭"));
  let clientFeedback = "";
  function clearClientFeedback() {
    if (clientFeedback && dialog.error.textContent === clientFeedback) dialog.error.textContent = "";
    clientFeedback = "";
  }
  const form = dialog.form(t("Create library", "创建知识库"), () => {
    if (!decision.hidden) { form.submit.disabled = false; return; }
    clearClientFeedback();
    const useRag = rag.checked === true, useWiki = wiki.checked === true;
    function reject(section, message, control) {
      form.submit.disabled = false;
      choose(section);
      dialog.error.textContent = clientFeedback = message;
      control?.focus();
    }
    if (!useRag && !useWiki)
      return reject("basic", t("Select at least one indexing strategy.", "请至少选择一种索引策略。"), rag);
    if (!name.value.trim())
      return reject("basic", t("Enter a knowledge base name.", "请输入知识库名称。"), name);
    if (!summary?.value || (useRag && !embedding?.value))
      return reject("models", t("Choose the models required by the selected indexing strategy.", "请选择所选索引策略需要的模型。"), !summary?.value ? summary : embedding);
    const size = Number(chunkSize.input.value), overlap = Number(chunkOverlap.input.value);
    if (!DIGITS.test(chunkSize.input.value) || size < 100 || size > 10000)
      return reject("chunking", t("Chunk size must be 100–10,000 characters.", "分块长度须为 100–10000 字符。"), chunkSize.input);
    if (!DIGITS.test(chunkOverlap.input.value) || overlap < 0 || overlap >= size)
      return reject("chunking", t("Chunk overlap must be non-negative and smaller than the chunk size.", "分块重叠必须非负且小于分块长度。"), chunkOverlap.input);
    if (!separators.values.length)
      return reject("chunking", t("Select at least one separator.", "请至少选择一个分隔符。"), separators.trigger);
    return save(dialog, {
      name: name.value.trim(), description: description.value.trim(), type: "document",
      summary_model_id: summary.value, embedding_model_id: useRag ? embedding.value : "",
      indexing_strategy: { vector_enabled: useRag, keyword_enabled: useRag, wiki_enabled: useWiki },
      chunking_config: { chunk_size: size, chunk_overlap: overlap, separators: separators.values },
    });
  });
  // Hidden fields would otherwise block native submit without revealing their pane.
  form.form.setAttribute("novalidate", "");
  form.form.setAttribute("class", "kb-create-form");

  const labels = {
    basic: t("Basic information", "基本信息"),
    models: t("Model configuration", "模型配置"),
    chunking: t("Chunking settings", "分块设置"),
  };
  const glyph = kind => el("span", "", { class: "kb-glyph", "data-glyph": kind, "aria-hidden": "true" });
  const rail = el("div", "", { class: "kb-create-rail" });
  const nav = el("nav", "", { class: "kb-create-nav", "aria-label": t("Creation sections", "创建分区") });
  const workspace = el("div", "", { class: "kb-create-workspace" });
  const buttons = new Map(), sections = new Map();
  const pickerWrap = el("div", "", { class: "kb-create-picker" });
  const picker = field(pickerWrap, "create_section", t("Creation section", "创建分区"), {
    kind: "select", value: "basic", choices: Object.entries(labels),
  });

  function choose(section, focusHeading = false) {
    if (!sections.has(section)) return;
    picker.value = section;
    for (const [key, { pane }] of sections) {
      pane.hidden = key !== section;
      buttons.get(key).setAttribute("aria-current", key === section ? "page" : "false");
    }
    workspace.scrollTop = 0;
    if (section !== "chunking") separators.triggerPanel.open = false;
    if (focusHeading) sections.get(section).heading.focus();
  }
  for (const [groupLabel, group] of [
    [t("Basics", "基础"), [["basic", "help"], ["models", "library"]]],
    [t("Indexing and parsing", "索引与解析"), [["chunking", "document"]]],
  ]) {
    const groupNode = el("div", "", { class: "kb-create-nav-group" });
    groupNode.append(el("p", groupLabel, { class: "kb-create-nav-label" }));
    for (const [key, icon] of group) {
      const choice = button("", () => choose(key, true), {
        class: "kb-create-nav-item", "aria-label": labels[key], "aria-controls": "df-create-" + key,
      });
      choice.append(glyph(icon), el("span", labels[key]));
      buttons.set(key, choice);
      groupNode.append(choice);
    }
    nav.append(groupNode);
  }
  rail.append(el("p", title, { class: "kb-create-rail-heading", "aria-hidden": "true" }), nav, pickerWrap);
  form.form.append(rail, workspace);
  listen(picker, "change", () => choose(picker.value), dialog.signal);

  function section(key, description) {
    const id = "df-create-" + key;
    const pane = el("section", "", { id, class: "kb-create-section", "data-create-section": key, "aria-labelledby": id + "-heading" });
    const heading = el("h3", labels[key], { id: id + "-heading", tabindex: "-1" });
    const header = el("header", "", { class: "kb-create-section-header" });
    const body = el("div", "", { class: "kb-create-fields" });
    header.append(heading, el("p", description));
    pane.append(header, body);
    sections.set(key, { pane, heading });
    workspace.append(pane);
    return body;
  }

  const basic = section("basic", t("Set the knowledge base name, description and indexing strategy.", "设置知识库的名称、描述和索引策略。"));
  const kind = el("div", "", { class: "kb-create-library-kind" });
  kind.append(el("p", t("Knowledge base type", "知识库类型"), { class: "kb-create-field-caption" }),
    el("span", t("Documents", "文档"), { class: "kb-create-kind-tag" }),
    el("p", t("Document libraries process uploaded files or manually entered text.", "文档型知识库可解析上传文件或手工录入的内容。"), { class: "kb-muted" }));
  const strategy = el("fieldset", "", { class: "kb-create-index" });
  strategy.append(el("legend", t("Indexing strategy", "索引策略")),
    el("p", t("Choose at least one index for processing documents. Both can be enabled.", "配置文档处理方式；至少选择一种索引，两种可以同时启用。"), { class: "kb-muted" }));
  const choices = el("div", "", { class: "kb-create-index-choices" });
  function indexOption(id, label, description, badge) {
    const card = el("label", "", { class: "kb-create-index-choice" });
    const caption = el("span", "", { class: "kb-create-index-copy" });
    const hintId = "df-create-index-help-" + id;
    const control = el("input", "", { name: id, type: "checkbox", "aria-label": label, "aria-describedby": hintId });
    caption.append(control, el("strong", label));
    if (badge) caption.append(el("span", badge, { class: "kb-create-index-new", "aria-hidden": "true" }));
    card.append(caption, el("span", description, { id: hintId, class: "kb-create-index-description" }));
    choices.append(card);
    return control;
  }
  const rag = indexOption("rag_enabled", t("RAG search", "RAG 检索"), t("Split documents and build vector and keyword indexes.", "对文档分块、向量化并建立关键词索引，支持混合检索。"));
  const wiki = indexOption("wiki_enabled", t("Wiki knowledge base", "Wiki 知识库"), t("Generate connected Wiki pages as a structured knowledge base.", "自动生成相互关联的 Wiki 知识页面，构建结构化知识体系。"), "NEW");
  rag.checked = true;
  wiki.checked = false;
  const strategyFeedback = el("p", "", { role: "status", class: "kb-create-index-feedback" });
  strategy.append(choices, strategyFeedback);
  basic.append(kind, strategy);
  const name = field(basic, "name", t("Library name", "知识库名称"), {
    required: "", maxlength: "200", placeholder: t("Enter a library name", "请输入知识库名称"),
  });
  const description = field(basic, "description", t("Description", "知识库描述"), {
    kind: "textarea", maxlength: "2000", placeholder: t("Enter a description (optional)", "请输入知识库描述（可选）"),
  });
  const descriptionCount = el("p", "0/2000", { class: "kb-create-description-count", "aria-hidden": "true" });
  basic.append(descriptionCount);
  listen(name, "input", clearClientFeedback, dialog.signal);
  listen(description, "input", () => { descriptionCount.textContent = description.value.length + "/2000"; }, dialog.signal);

  const models = section("models", t("Choose saved models for document summaries and vector indexing.", "选择用于文档摘要和向量索引的已保存模型。"));
  const summarySlot = el("div", "", { class: "kb-create-model-slot" });
  const embeddingSlot = el("div", "", { class: "kb-create-model-slot" });
  const modelStatus = el("p", "", { role: "status", class: "kb-muted" });
  let summary, embedding, modelBaseline = ["", ""];
  const retry = button(t("Reload models", "重新读取模型"), () => void loadModels());
  retry.hidden = true;
  models.append(summarySlot, embeddingSlot, modelStatus, retry);

  const chunking = section("chunking", t("Configure how documents are split before indexing.", "配置文档在索引前如何切分。"));
  let chunkingDirty = false;
  const changed = () => { chunkingDirty = true; clearClientFeedback(); };
  const chunkSize = sliderRow(u, dialog.signal, chunking, "chunk_size", t("Chunk size", "分块长度"),
    t("The maximum length of each text chunk. Larger chunks keep more context.", "每个文本块的最大长度。较长的分块保留更多上下文。"), 100, 10000, 4000, 512, changed);
  const chunkOverlap = sliderRow(u, dialog.signal, chunking, "chunk_overlap", t("Chunk overlap", "分块重叠"),
    t("Characters shared between adjacent chunks. WeKnora uses its default for 0 and caps actual overlap at half the chunk size.", "相邻分块保留的共同字符数。0 使用 WeKnora 默认值；实际重叠最多为分块长度的一半。"), 0, 9999, 500, 80, changed);
  const separators = separatorRow(u, dialog.signal, chunking, changed);
  function syncStrategy() {
    embeddingSlot.hidden = !rag.checked;
    if (embedding) {
      embedding.required = rag.checked;
      embedding.disabled = !rag.checked;
      modelStatus.textContent = summary.children.length <= 1
        ? t("No active summary model. Add a text model in Model management first.", "暂无可用摘要模型，请先到模型管理添加文本模型。")
        : rag.checked && embedding.children.length <= 1
          ? t("No active embedding model. Add an embedding model or switch to Wiki-only indexing.", "暂无可用向量模型，请添加向量模型或切换为仅 Wiki 索引。")
          : "";
    }
    strategyFeedback.textContent = rag.checked || wiki.checked ? "" : t("Select at least one indexing strategy.", "请至少选择一种索引策略。");
    if (!chunkingDirty) {
      // v0.8.3's Wiki-only size; persist the effective default overlap explicitly (upstream maps 0 to 80).
      chunkSize.set(!rag.checked && wiki.checked ? 2048 : 512);
      chunkOverlap.set(80);
    }
  }
  for (const control of [rag, wiki]) listen(control, "change", () => {
    clearClientFeedback();
    syncStrategy();
  }, dialog.signal);
  const feedback = el("div", "", { class: "kb-create-feedback" });
  feedback.append(dialog.error, dialog.status);
  form.finish({ feedback, actions: [button(t("Cancel", "取消"), () => dialog.requestClose())] });
  choose("basic");
  syncStrategy();

  // Keep the real draft mounted beneath the confirmation. Calling u.dialog
  // here would replace the active dialog and erase every unsaved field.
  const decision = el("section", "", { class:"kb-create-discard", role:"alertdialog", "aria-modal":"true",
    "aria-labelledby":"df-create-discard-title", "aria-describedby":"df-create-discard-message" });
  decision.hidden = true;
  let resumeFocus, allowDiscard = false;
  const keep = button(t("Continue editing", "继续编辑"), () => {
    decision.hidden = true;
    form.form.inert = dialog.closeButton.inert = false;
    (resumeFocus ?? name).focus?.();
    resumeFocus = undefined;
  });
  const discard = button(t("Discard changes", "放弃更改"), () => {
    allowDiscard = true;
    try { dialog.requestClose(); }
    finally { allowDiscard = false; }
  }, { class:"kb-danger" });
  const prompt = el("div", "", { class:"kb-create-discard-card" });
  const decisionActions = el("div", "", { class:"kb-actions kb-create-discard-actions" });
  prompt.append(el("h3", t("Unsaved changes", "有未保存的更改"), { id:"df-create-discard-title" }),
    el("p", t("Continuing will keep your draft. Discarding it closes this form without creating a knowledge base.",
      "继续编辑会保留当前内容；放弃更改将关闭表单，不会创建知识库。"), { id:"df-create-discard-message" }),
    decisionActions);
  decisionActions.append(keep, discard);
  decision.append(prompt);
  dialog.panel.append(decision);

  const draft = () => [name.value, description.value, rag.checked, wiki.checked,
    chunkSize.input.value, chunkOverlap.input.value, separators.draftValue, ...separators.values];
  const baseline = draft();
  function mayClose() {
    if (allowDiscard) return true;
    const current = draft();
    const modelsChanged = (summary?.value ?? modelBaseline[0]) !== modelBaseline[0]
      || (embedding?.value ?? modelBaseline[1]) !== modelBaseline[1];
    if (!modelsChanged && current.length === baseline.length && current.every((value,index) => value === baseline[index])) return true;
    if (decision.hidden) {
      const focused = dialog.node.getRootNode?.()?.activeElement;
      resumeFocus = focused && form.form.contains?.(focused) ? focused : sections.get(picker.value)?.heading;
      decision.hidden = false;
      form.form.inert = dialog.closeButton.inert = true;
    }
    keep.focus();
    return false;
  }
  dialog.setBeforeClose(mayClose);
  name.focus();
  void loadModels();

  async function loadModels() {
    form.submit.disabled = true;
    retry.hidden = true;
    dialog.error.textContent = "";
    dialog.status.textContent = t("Loading available models…", "正在读取可用模型…");
    try {
      const rows = items(await api("/models", { signal: dialog.signal }));
      if (dialog.signal.aborted) return;
      summary = modelChoice(u, summarySlot, "summary_model_id", t("Summary model", "摘要模型"), rows, "KnowledgeQA", "", true);
      embedding = modelChoice(u, embeddingSlot, "embedding_model_id", t("Embedding model", "向量模型"), rows, "Embedding", "", true);
      modelBaseline = [summary.value, embedding.value];
      for (const control of [summary, embedding]) listen(control, "change", clearClientFeedback, dialog.signal);
      form.submit.disabled = false;
      syncStrategy();
    } catch (cause) {
      if (dialog.signal.aborted) return;
      modelStatus.textContent = t("Models could not be loaded. Reload to continue.", "暂时无法读取模型，请重新读取后继续。");
      dialog.report(cause);
      retry.hidden = false;
    } finally {
      if (!dialog.signal.aborted) dialog.status.textContent = "";
    }
  }
}

function settingRow(u, parent, label, description, id) {
  const { el } = u;
  const row = el("div", "", { class: "kb-create-setting-row" });
  const info = el("div", "", { class: "kb-create-setting-info" });
  const control = el("div", "", { class: "kb-create-setting-control" });
  info.append(el("span", label, { id: id + "-label" }), el("p", description, { id: id + "-help" }));
  row.append(info, control);
  parent.append(row);
  return control;
}

function sliderRow(u, signal, parent, key, label, description, min, max, typicalMax, initial, changed) {
  const { el, t, listen } = u;
  const id = "df-create-" + key;
  const control = settingRow(u, parent, label, description, id);
  const value = el("span", "", { class: "kb-create-setting-value" });
  const range = el("input", "", { type: "range", min: String(min), max: String(typicalMax), step: "1",
    "aria-label": label + t(" slider", "滑块"), "aria-describedby": id + "-help" });
  const input = el("input", "", { name: key, type: "number", min: String(min), max: String(max), step: "1", required: "",
    "aria-labelledby": id + "-label", "aria-describedby": id + "-help" });
  function displayOnRange(value) {
    const n = Number(value);
    if (!DIGITS.test(value) || n < min || n > max) return;
    // Use the native editor's ordinary slider span; preserve the allowed exact input beyond it.
    range.setAttribute("max", String(Math.max(n, typicalMax)));
    range.value = value;
  }
  function set(n) {
    input.value = String(n);
    displayOnRange(input.value);
  }
  function fromNumber() {
    displayOnRange(input.value);
    changed();
  }
  function fromRange() { input.value = range.value; changed(); }
  listen(input, "input", fromNumber, signal);
  listen(range, "input", fromRange, signal);
  set(initial);
  value.append(input, el("span", t("chars", "字符")));
  control.append(range, value);
  return { input, set };
}

function separatorRow(u, signal, parent, changed) {
  const { el, t, button, field, listen } = u;
  const id = "df-create-separators";
  const label = t("Separators", "分隔符");
  const control = settingRow(u, parent, label,
    t("Separators are tried in the order shown, from left to right. Add them in your preferred order.", "按选中标签的顺序依次尝试分割。可移除后按需要的顺序重新添加。"), id);
  const known = new Map([
    ["\n\n", t("Paragraph break", "段落换行")], ["\n", t("Line break", "单换行")], ["。", t("Chinese period", "中文句号")],
    ["！", t("Chinese exclamation", "中文感叹号")], ["？", t("Chinese question mark", "中文问号")],
    [";", t("Semicolon", "英文分号")], ["；", t("Chinese semicolon", "中文分号")], [" ", t("Space", "空格")],
  ]);
  const describe = value => known.get(value) ?? (/^\s+$/.test(value) ? JSON.stringify(value) : value);
  const picker = el("div", "", { class: "kb-create-separators" });
  const chips = el("div", "", { class: "kb-create-chips" });
  const menu = el("details", "", { class: "kb-create-separator-menu" });
  const trigger = el("summary", t("Choose or add separators", "选择或添加分隔符"), { "aria-describedby": id + "-help" });
  const panel = el("div", "", { class: "kb-create-separator-panel" });
  const options = el("fieldset", "", { class: "kb-create-separator-options", "aria-label": label });
  const customBox = el("div", "", { class: "kb-create-custom-separator" });
  const custom = field(customBox, "custom_separator", t("Custom separator", "自定义分隔符"), { placeholder: t("For example ###", "例如 ###") });
  const notice = el("p", "", { role: "status", class: "kb-muted" });
  const checkboxes = new Map();
  let values = [...DEFAULT_SEPARATORS];

  function add(value) {
    if (!value || [...value].length > 32) {
      notice.textContent = t("Use 1–32 characters for each separator.", "每个分隔符须为 1–32 个字符。");
      return false;
    }
    if (values.includes(value)) {
      notice.textContent = t("That separator is already selected.", "该分隔符已选中。");
      return false;
    }
    if (values.length >= 32) {
      notice.textContent = t("Select at most 32 separators.", "最多选择 32 个分隔符。");
      return false;
    }
    values.push(value);
    notice.textContent = "";
    changed();
    render();
    return true;
  }
  function remove(value) {
    values = values.filter(item => item !== value);
    notice.textContent = "";
    changed();
    render();
  }
  function render() {
    for (const [value, checkbox] of checkboxes) checkbox.checked = values.includes(value);
    chips.replaceChildren();
    if (!values.length) chips.append(el("p", t("No separators selected.", "未选分隔符。"), { class: "kb-muted" }));
    for (const value of values) {
      const chip = el("span", "", { class: "kb-create-chip" });
      const removeLabel = t("Remove " + describe(value), "移除" + describe(value));
      const removeButton = button("×", () => { remove(value); trigger.focus(); }, { "aria-label": removeLabel, title: removeLabel });
      chip.append(el("span", describe(value)), removeButton);
      chips.append(chip);
    }
  }

  for (const [value, title] of known) {
    const option = el("label", "", { class: "kb-checkbox" });
    const checkbox = el("input", "", { type: "checkbox", "aria-label": title });
    checkboxes.set(value, checkbox);
    listen(checkbox, "change", () => {
      if (checkbox.checked) { if (!add(value)) checkbox.checked = false; }
      else remove(value);
    }, signal);
    option.append(checkbox, el("span", title));
    options.append(option);
  }
  function addCustom() {
    if (add(custom.value)) custom.value = "";
    custom.focus();
  }
  listen(custom, "keydown", event => { if (event.key === "Enter" && !event.isComposing && event.keyCode !== 229) { event.preventDefault(); addCustom(); } }, signal);
  customBox.append(button(t("Add separator", "添加分隔符"), addCustom));
  panel.append(options, customBox, notice);
  menu.append(trigger, panel);
  picker.append(chips, menu);
  control.append(picker);
  render();
  return { get values() { return [...values]; }, get draftValue() { return custom.value; }, trigger, triggerPanel: menu };
}
