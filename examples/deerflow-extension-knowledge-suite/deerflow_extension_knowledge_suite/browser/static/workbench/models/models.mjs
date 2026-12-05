import { definiteWriteRejection, enc } from "../shared/transport.mjs";
import { items, mountStatusToast } from "../shared/ui.mjs";

const TYPES = ["KnowledgeQA", "Embedding", "Rerank"];
const testKinds = { KnowledgeQA: "text", Embedding: "embedding", Rerank: "rerank" };
const canEdit = model => TYPES.includes(model?.type) && typeof model.id === "string" && !!model.id &&
  model.is_builtin === false && model.source === "remote" && model.configuration_editable !== false &&
  typeof model.parameters?.base_url === "string" && !!model.parameters.base_url;
const keyPath = id => "/models/" + enc(id);
const modelLabel = model => model.display_name || model.name || "";
const providerId = row => row?.id ?? row?.provider ?? row?.value ?? row?.name;
// Provider catalogs use native frontend slugs; model writes use the platform enum.
const catalogType = new Map([
  ["chat", "KnowledgeQA"], ["knowledgeqa", "KnowledgeQA"],
  ["embedding", "Embedding"], ["rerank", "Rerank"],
]);
function supportsProviderType(provider, type) {
  const advertised = provider.modelTypes;
  return !Array.isArray(advertised) || !advertised.length || advertised.some(value =>
    typeof value === "string" && catalogType.get(value.trim().toLowerCase()) === type);
}
function providerChoices(rows, type, locale) {
  return rows
    .filter(row => row && providerId(row) !== "weknoracloud" && supportsProviderType(row, type))
    .map(row => [providerId(row), row.labels?.[locale] ?? row.label ?? row.display_name ?? row.name ?? row.id ?? providerId(row)])
    .filter(([id, label]) => typeof id === "string" && id && typeof label === "string" && label);
}

export function modelChoice(u, form, name, label, models, type, current = "", required = false) {
  const choices = models.filter(row => row.type === type && row.id && (row.status === "active" || !row.status)).map(row => [row.id, modelLabel(row)]);
  if (current && !choices.some(([id]) => id === current)) choices.unshift([current, u.t("Current model (unavailable)", "当前模型（不可用）")]);
  choices.unshift(["", u.t("Select a model", "选择模型")]);
  return u.field(form, name, label, { kind: "select", choices, value: current ?? "", ...(required ? { required: "" } : {}) });
}

/** Admin model forms hold only freshly entered secrets, confined to the current dialog. */
export function mountModels(panel, u, signal, task) {
  const { el, t, button, field, api } = u;
  const editorKind = "drawer kb-model-dialog kb-model-editor";
  const editorOptions = { dismissOnBackdrop: true };
  const title = type => ({
    all: t("All models", "全部模型"),
    KnowledgeQA: t("Text models", "文本模型"), Embedding: t("Embedding models", "向量模型"), Rerank: t("Rerank models", "重排模型"),
  })[type];
  const locale = u.zh ? "zh-CN" : "en-US";
  const numbers = new Intl.NumberFormat(locale);
  const categories = ["all", ...TYPES];
  let selectedType = "all", query = "";
  const header = el("header", "", { class: "kb-header kb-model-header" });
  const heading = el("div", "", { class: "kb-model-title-block" });
  const titleLine = el("div", "", { class: "kb-model-title-line" });
  const help = el("details", "", { class: "kb-model-title-help" });
  help.append(el("summary", "?", { "aria-label": t("About model management", "关于模型管理") }),
    el("p", t("These are the WeKnora models used by knowledge bases. Testing calls the provider and may incur charges.",
      "这里管理知识库使用的 WeKnora 模型。测试会调用厂商并可能产生费用。"), { class: "kb-model-help-card" }));
  titleLine.append(el("h2", t("Model management", "模型管理")), help);
  heading.append(titleLine, el("p", t("Manage the text, embedding and reranking models used by your knowledge bases.",
    "管理知识库使用的文本、向量和重排模型。"), { class: "kb-muted" }));
  header.append(heading);
  function modelAction(label, kind, onClick, attrs = {}) {
    const action = button("", onClick, { "aria-label": label, ...attrs });
    action.append(el("span", "", { class: "kb-model-action-icon", "data-icon": kind, "aria-hidden": "true" }), el("span", label));
    return action;
  }
  const add = modelAction(t("New model", "新建模型"), "add", () => {
    if (!add.disabled && !signal.aborted) edit(null, add);
  }, { class: "kb-primary", "aria-describedby": "df-kb-model-load-status" });
  const note = el("p", "", { class: "kb-model-load-note", role: "status", id: "df-kb-model-load-status" });
  const retry = button(t("Retry model loading", "重新加载模型"), reload);
  const actions = el("div", "", { class: "kb-actions kb-model-header-actions" });
  actions.append(add, retry);
  header.append(actions);
  const panelId = "df-kb-model-panel";
  const toolbar = el("div", "", { class: "kb-model-toolbar" });
  const tabList = el("div", "", { class: "kb-model-tabs", role: "tablist", "aria-label": t("Model categories", "模型分类") });
  const list = el("div", "", { class: "kb-model-list", id: panelId, role: "tabpanel", tabindex: "0" });
  const tabs = new Map(categories.map((category, index) => {
    const tab = button("", () => selectType(category), {
      role: "tab", id: panelId + "-tab-" + category, "aria-controls": panelId, "data-model-type": category,
    });
    const count = el("span", "—", { class: "kb-model-count" });
    tab.append(el("span", "", { class: "kb-model-tab-icon", "data-kind": category, "aria-hidden": "true" }),
      el("span", title(category), { class: "kb-model-tab-label" }), count);
    u.listen(tab, "keydown", event => {
      const key = event.key;
      const target = key === "Home" ? 0 : key === "End" ? categories.length - 1 :
        key === "ArrowLeft" ? (index + categories.length - 1) % categories.length :
        key === "ArrowRight" ? (index + 1) % categories.length : null;
      if (target === null) return;
      event.preventDefault();
      selectType(categories[target]);
      tabs.get(categories[target]).tab.focus?.();
    }, signal);
    tabList.append(tab);
    return [category, { tab, count }];
  }));
  const searchSlot = el("div", "", { class: "kb-model-search" });
  const searchTitle = t("Search by model or provider", "按模型或厂商搜索");
  const search = field(searchSlot, "model_search", searchTitle, {
    type: "search", maxlength: "150", placeholder: t("Search models", "搜索模型"), "aria-label": searchTitle,
  });
  toolbar.append(tabList, searchSlot);
  u.listen(search, "input", () => {
    query = search.value.trim().toLocaleLowerCase(locale);
    draw();
  }, signal);
  const deleteStatus = el("p", "", { role: "status" });
  const deleteError = el("p", "", { role: "alert", class: "kb-error" });
  const reconcile = button(t("Refresh model list", "刷新模型列表"), reload);
  reconcile.hidden = true;
  panel.append(header, note, deleteStatus, deleteError, reconcile, toolbar, list);

  let deleting = false;
  const needsReadback = new Set();
  const deleteButtons = new Map();
  let providers = [], collection = [], availableTypes = [], loading = false, readModels = false, tenantDefault = "";
  updateTabs();
  async function load() {
    if (loading || deleting || signal.aborted) return;
    const retryHadFocus = retry.getRootNode?.()?.activeElement === retry;
    loading = true;
    for (const button of deleteButtons.values()) button.disabled = true;
    add.disabled = true;
    retry.disabled = true;
    note.textContent = t("Loading models and providers…", "正在加载模型和厂商…");
    // Model list and provider catalog are independent reads; one failure must not erase the other's successful result.
    // Tenant defaults label cards only; an unavailable settings route must not hide the registry.
    const [models, supported, retrieval] = await Promise.allSettled([
      api("/models", { signal }), api("/models/providers", { signal }), api("/retrieval/settings", { signal }),
    ]);
    loading = false;
    if (signal.aborted) return;
    if (models.status === "fulfilled") {
      collection = items(models.value).filter(row => row && TYPES.includes(row.type));
      readModels = true;
      if (needsReadback.size) {
        needsReadback.clear();
        deleteError.textContent = "";
        reconcile.hidden = true;
      }
    }
    providers = supported.status === "fulfilled" ? items(supported.value) : [];
    availableTypes = TYPES.filter(type => providerChoices(providers, type, locale).length);
    tenantDefault = retrieval.status === "fulfilled" ? savedRerankDefault(retrieval.value) ?? "" : "";
    retry.disabled = false;
    retry.hidden = false;
    if (supported.status === "rejected" && models.status === "rejected") {
      note.textContent = t("Could not load model providers or models. Retry after checking the management connection.", "无法加载模型和厂商。请检查管理连接后重试。");
    } else if (supported.status === "rejected") {
      note.textContent = t("Could not load model providers. Retry before creating a model.", "无法加载厂商。请重新加载后再新建模型。");
    } else if (models.status === "rejected") {
      note.textContent = t("Could not load models. Retry before creating a model.", "无法加载模型。请重新加载后再新建模型。");
    } else if (!availableTypes.length) {
      note.textContent = t("No supported model providers are available. Check the provider configuration and retry.", "没有可用的模型厂商。请检查厂商配置后重试。");
    } else {
      note.textContent = "";
      add.disabled = false;
      retry.hidden = true;
      if (retryHadFocus) add.focus?.();
    }
    if (readModels) draw();
  }
  function reload() { void task(load); }
  function savedRerankDefault(value) {
    if (!/^[a-f0-9]{64}$/.test(value?.revision ?? "") || !value?.config ||
        typeof value.config !== "object" || Array.isArray(value.config)) return null;
    const id = value.config.rerank_model_id;
    return id === undefined ? "" : typeof id === "string" ? id : null;
  }

  add.disabled = true;
  function selectType(category) {
    if (signal.aborted) return;
    selectedType = category;
    draw();
  }
  function updateTabs() {
    for (const [category, { tab, count }] of tabs) {
      const selected = selectedType === category;
      tab.setAttribute("aria-selected", selected ? "true" : "false");
      tab.setAttribute("tabindex", selected ? "0" : "-1");
      const total = category === "all" ? collection.length : collection.filter(row => row.type === category).length;
      count.textContent = readModels ? numbers.format(total) : "—";
    }
    list.setAttribute("aria-labelledby", panelId + "-tab-" + selectedType);
  }
  function providerLabel(model) {
    const id = model.parameters?.provider;
    if (typeof id !== "string" || !id) return "";
    const provider = providers.find(row => providerId(row) === id);
    return [provider?.labels?.[locale], provider?.label, provider?.display_name, provider?.name].find(value => typeof value === "string" && value.trim()) ?? id;
  }
  function matches(model) {
    return !query || [modelLabel(model), model.name, model.parameters?.provider, providerLabel(model)]
      .filter(value => typeof value === "string")
      .some(value => value.toLocaleLowerCase(locale).includes(query));
  }
  function visibleModelNumber(...values) {
    const known = values.find(value => Number.isSafeInteger(value) && value > 0);
    return known === undefined ? "" : numbers.format(known);
  }
  function cardContent(model) {
    const content = el("div", "", { class: "kb-model-card-content" });
    const icon = el("span", "", { class: "kb-model-icon", "data-kind": model.type, "aria-hidden": "true" });
    content.append(icon);
    const details = el("div", "", { class: "kb-model-card-details" });
    const modelHeading = el("div", "", { class: "kb-model-heading" });
    const status = {
      active: t("Active", "可用"),
      inactive: t("Inactive", "未启用"),
      downloading: t("Downloading", "下载中"),
      download_failed: t("Download failed", "下载失败"),
      failed: t("Failed", "失败"),
    };
    const state = typeof model.status === "string" && Object.hasOwn(status, model.status) ? model.status : "unknown";
    const display = modelLabel(model) || t("Unnamed model", "未命名模型");
    const nativeName = typeof model.name === "string" && model.name && model.name !== display ? model.name : "";
    const statusText = status[state] ?? t("Unknown status", "状态未知");
    const statusMark = el("span", "", { class: "kb-model-status", "data-status": state, title: statusText });
    statusMark.append(el("span", statusText, { class: "kb-model-sr-only" }));
    modelHeading.append(el("strong", display, { title: nativeName ? display + " · " + nativeName : display }), statusMark);
    if (nativeName) modelHeading.append(el("span", nativeName, { class: "kb-model-sr-only" }));
    if (model.type === "Rerank" && model.id === tenantDefault) {
      modelHeading.append(el("span", t("Tenant default", "租户默认"), { class: "kb-model-default",
        title: t("The model saved as the WeKnora tenant default, not a chat execution result.", "WeKnora 租户当前指定的默认模型，不代表聊天执行结果。") }));
    }
    details.append(modelHeading);
    const meta = el("dl", "", { class: "kb-model-meta" });
    const entries = [
      ["provider", t("Provider", "厂商"), providerLabel(model), ""],
      ["dimension", t("Embedding dimension", "向量维度"), model.type === "Embedding" ?
        visibleModelNumber(model.parameters?.embedding_parameters?.dimension) : "", t("dim", "维")],
      ["context", t("Context window", "上下文长度"), model.type === "KnowledgeQA" ?
        visibleModelNumber(model.parameters?.context_window, model.capabilities?.context_window) : "", t("ctx", "上下文")],
    ].filter(([, , value]) => value);
    for (const [kind, label, value, unit] of entries) {
      const entry = el("div", "", { class: "kb-model-meta-part", "data-meta": kind });
      const detailValue = el("dd", kind === "provider" ? "" : value, { title: label + ": " + value });
      if (kind === "provider") {
        const short = u.zh && ["generic", "custom"].includes(model.parameters?.provider);
        detailValue.append(el("span", "</>", { class: "kb-model-provider-code", "aria-hidden": "true" }),
          el("span", value, { class: short ? "kb-model-provider-name kb-model-sr-only" : "kb-model-provider-name" }));
        // Only the card's visual alias changes; search, field labels and the
        // card's accessible name keep the full provider name.
        if (short) detailValue.append(el("span", "", { class: "kb-model-provider-alias", "data-short-provider": "自定义", "aria-hidden": "true" }));
      }
      if (unit) detailValue.append(el("span", unit, { class: "kb-model-unit", "aria-hidden": "true" }));
      entry.append(el("dt", label, { class: "kb-model-sr-only" }), detailValue);
      meta.append(entry);
    }
    if (entries.length) details.append(meta);
    content.append(details);
    return content;
  }
  function draw() {
    updateTabs();
    list.replaceChildren();
    deleteButtons.clear();
    if (!readModels) return;
    const types = selectedType === "all" ? TYPES : [selectedType];
    const visible = collection.filter(model => types.includes(model.type) && matches(model));
    if (query && !visible.length) {
      list.append(el("p", t("No matching models.", "没有匹配的模型。"), { class: "kb-model-empty", role: "status" }));
      return;
    }
    // One catalogue grid, like the native All view. A type tab filters this
    // same grid; it also supplies the create drawer's initial type.
    const section = el("section", "", { class: "kb-model-group", "aria-label": title(selectedType) });
    for (const model of visible) {
      const row = el("article", "", { class: "kb-model" });
      row.append(cardContent(model));
      const label = modelLabel(model) || title(model.type);
      if (canEdit(model)) {
        const editCard = button("", () => openEditor(model, editCard), {
          class: "kb-model-card-edit", "aria-label": t("Edit model: ", "编辑模型：") + label,
        });
        row.append(editCard);
      }
      if (model.is_builtin === true) {
        const builtIn = t("Built-in model", "内置模型");
        const lock = el("span", "", { class: "kb-model-lock", title: builtIn });
        lock.append(el("span", "", { class: "kb-model-lock-icon", "aria-hidden": "true" }), el("span", builtIn, { class: "kb-model-sr-only" }));
        row.append(lock);
      } else if (model.is_builtin === false && model.id) {
        const tools = el("div", "", { class: "kb-model-card-actions" });
        const deleteLabel = t("Delete model: ", "删除模型：") + label;
        const remove = button("", () => void deleteModel(model, remove), {
          class: "kb-model-card-delete", "aria-label": deleteLabel, title: deleteLabel,
        });
        remove.disabled = loading || deleting || needsReadback.has(model.id);
        deleteButtons.set(model.id, remove);
        tools.append(remove);
        row.append(tools);
      }
      section.append(row);
    }
    const canAddHere = !query && !add.disabled && (selectedType === "all" || availableTypes.includes(selectedType));
    if (canAddHere) {
      const addCard = button(t("Add model", "添加模型"), () => {
        if (!add.disabled) edit(null, addCard, selectedType);
      }, { class: "kb-model-add-card" });
      addCard.append(el("span", "", { class: "kb-model-add-marker", "aria-hidden": "true" }));
      section.append(addCard);
    } else if (!visible.length) {
      section.append(el("p", selectedType === "all" ? t("No saved models.", "暂无已保存模型。") :
        t("No models in this category.", "此分类下暂无模型。"), { class: "kb-model-empty" }));
    }
    list.append(section);
  }
  function modelDialog(title, trigger) {
    const focusTarget = { focus: () => (trigger?.isConnected === false ? list : trigger)?.focus?.() };
    const dialog = u.dialog(title, focusTarget, editorKind, editorOptions);
    if (dialog.closeButton) {
      dialog.closeButton.textContent = "×";
      dialog.closeButton.setAttribute("aria-label", t("Close", "关闭"));
      dialog.closeButton.setAttribute("class", "kb-model-editor-close");
    }
    return dialog;
  }
  function openEditor(model, trigger) {
    if (!canEdit(model) || signal.aborted) return;
    const dialog = modelDialog(t("Edit model", "编辑模型"), trigger);
    const loading = el("p", t("Loading model…", "正在读取模型…"), { class: "kb-muted", role: "status" });
    dialog.panel.append(loading);
    void dialog.run(async () => {
      const current = await api(keyPath(model.id), { signal: dialog.signal });
      if (dialog.signal.aborted) return;
      dialog.panel.replaceChildren();
      if (current?.id !== model.id || !canEdit(current)) {
        dialog.error.textContent = t("This model’s configuration cannot be edited here. Reload the model list.", "此模型的配置不能在这里编辑，请重新加载模型列表。");
        return;
      }
      edit(current, trigger, selectedType, dialog);
    }).finally(() => loading.remove?.());
  }
  function edit(model, trigger, initialType = selectedType, opened, justSaved = false) {
    const isNew = !model;
    if (isNew && !availableTypes.length) return;
    const dialog = opened ?? modelDialog(isNew ? t("New model", "新建模型") : t("Edit model", "编辑模型"), trigger);
    let describeType = () => {};
    if (dialog.header && dialog.heading) {
      const identity = el("div", "", { class: "kb-model-editor-identity" });
      const icon = el("span", "", { class: "kb-model-icon", "data-kind": model?.type ?? "KnowledgeQA", "aria-hidden": "true" });
      const summary = el("p", "", { class: "kb-model-editor-summary" });
      const copy = el("div");
      copy.append(dialog.heading, summary);
      identity.append(icon, copy);
      dialog.header.replaceChildren(identity, ...(dialog.closeButton ? [dialog.closeButton] : []));
      describeType = kind => {
        icon.setAttribute("data-kind", kind);
        summary.textContent = ({
          KnowledgeQA: t("Configure a text model for knowledge bases.", "配置知识库使用的文本模型。"),
          Embedding: t("Configure an embedding model for vector retrieval.", "配置用于向量检索的模型。"),
          Rerank: t("Configure a model to rerank search results.", "配置用于结果重排序的模型。"),
        })[kind];
      };
    }
    const toast = mountStatusToast(el, dialog.node, dialog.signal);
    const savedNotice = () => toast.show(t("Saved", "已保存"));
    const saveFailed = () => toast.show(t("Save failed", "保存失败"), "error");
    const p = model?.parameters ?? {};
    let savedModel = model, keyCleared = false, probingKey = false, uncertainWrite = false;
    const clearBlocksActions = () => keyCleared && !secret.value.trim();
    const form = dialog.form(t("Save", "保存"), async () => {
      if (clearBlocksActions()) return;
      if (isNew && !endpoint.value.trim()) {
        form.submit.disabled = false;
        dialog.error.textContent = t("Enter the service URL before creating a model.", "请先填写服务地址，再新建模型。");
        endpoint.focus?.();
        return;
      }
      if (isNew && type.value === "Embedding" && (!Number.isInteger(num(dim)) || num(dim) < 128 || num(dim) > 4096)) {
        form.submit.disabled = false;
        dialog.error.textContent = t("Enter an embedding dimension from 128 to 4096.", "请输入 128 至 4096 的整数维度。");
        dim.focus?.();
        return;
      }
      if (!checkCompat()) {
        form.submit.disabled = false;
        return;
      }
      const draft = payload(isNew);
      const data = isNew ? draft : changedSettings(draft);
      const writesSettings = isNew || Object.keys(data).length > 0;
      const newKey = isNew ? "" : secret.value.trim();
      if (!isNew) {
        const before = savedModel?.parameters ?? p;
        const cleared = [
          [maxContext, before.context_window], [maxOutput, before.max_output_tokens],
          [concurrency, before.max_concurrency], [truncate, before.embedding_parameters?.truncate_prompt_tokens],
        ].find(([input, previous]) => !input.disabled && input.value === "" && typeof previous === "number");
        if (cleared) {
          form.submit.disabled = false;
          dialog.error.textContent = t("An existing numeric setting cannot be saved blank. Enter a value.", "已配置的数值不能留空，请填写后再保存。");
          cleared[0].focus?.();
          return;
        }
        if (!writesSettings && !newKey) {
          form.submit.disabled = false;
          savedNotice();
          return;
        }
      }
      if (writesSettings && type.value === "KnowledgeQA" && num(maxContext) && num(maxOutput) > num(maxContext)) {
        form.submit.disabled = false;
        dialog.error.textContent = t("Output tokens cannot exceed the context window.", "最大输出 Token 不能超过上下文长度。");
        return;
      }
      // Do not lock the form before validation: invalid inputs must be
      // focusable, especially when the Advanced panel has to open.
      form.form.inert = true;
      let settingsAccepted = false, writingKey = false;
      try {
        let saved = savedModel;
        if (writesSettings) {
          saved = await api(isNew ? "/models" : keyPath(model.id), { method: isNew ? "POST" : "PUT", data, signal: dialog.signal });
          if (!isNew) {
            settingsAccepted = true;
            savedModel = saved;
            // If the second write rejects, a manual retry must send only the
            // key, not repeat the confirmed settings write.
            originalCompat = stableCompat(readCompat() ?? {});
            const { spec, ...settings } = draft.parameters ?? {};
            originalSettings = { ...draft, parameters: settings };
          }
        }
        if (dialog.signal.aborted || signal.aborted) return;
        if (newKey) {
          writingKey = true;
          await api(keyPath(model.id) + "/credentials", {
            method: "PUT", data: { api_key: newKey }, signal: dialog.signal,
          });
          saved = { ...saved, credentials: { ...saved?.credentials, api_key: { configured: true } } };
        }
        clearSecrets();
        if (dialog.signal.aborted || signal.aborted) return;
        // Replace the form with a fresh saved snapshot. In particular, a
        // successful create must no longer have a working POST submit button.
        if (canEdit(saved) && (isNew || saved.id === model.id)) {
          edit(saved, trigger, saved.type, undefined, true);
        } else {
          savedNotice();
        }
        reload();
      } catch (cause) {
        saveFailed();
        if (writingKey && definiteWriteRejection(cause)) {
          if (settingsAccepted) {
            dialog.error.textContent = t("The model settings were saved, but the API Key was not. Retry saving the key.",
              "模型设置已保存，但 API Key 保存失败。可以重试保存密钥。");
            reload();
          }
          form.submit.disabled = false;
          return;
        }
        if (writingKey && settingsAccepted && dialog.status && !dialog.signal.aborted) {
          dialog.status.textContent = t("The model settings were saved. The API Key change could not be confirmed.",
            "模型设置已保存，暂时无法确认 API Key 是否保存。");
        }
        if (cause?.status === 422) {
          // A definitive validation rejection is already announced by the
          // toast. Keep the draft and allow a deliberate retry.
          form.submit.disabled = false;
          return;
        }
        if (!definiteWriteRejection(cause)) uncertainWrite = true;
        throw cause; // Keep the shared warning for uncertain writes.
      } finally {
        form.form.inert = false;
      }
    });
    form.form.setAttribute("class", "kb-model-form");
    const fields = el("div", "", { class: "kb-model-form-content" });
    form.form.append(fields);
    function group(key, title) {
      const part = el("fieldset", "", { class: "kb-model-field-section", "data-model-section": key });
      part.append(el("legend", title));
      fields.append(part);
      return part;
    }
    const initial = model?.type ?? (availableTypes.includes(initialType) ? initialType : availableTypes[0]);
    const type = el("select", "", { name: "type", hidden: "" });
    const editorTypes = isNew ? availableTypes : [initial];
    type.append(...editorTypes.map(kind => el("option", "", { value: kind })));
    type.value = initial;
    describeType(initial);
    const kindButtons = new Map();
    if (isNew) {
      const identity = group("type", t("Model type", "模型类型"));
      const types = el("div", "", { class: "kb-model-editor-types", role: "radiogroup", "aria-label": t("Model type", "模型类型") });
      for (const [index, kind] of editorTypes.entries()) {
        const label = ({
          KnowledgeQA: t("Text", "文本模型"), Embedding: t("Embedding", "向量模型"), Rerank: t("Rerank", "重排模型"),
        })[kind];
        const option = button("", () => chooseKind(kind), {
          class: "kb-model-editor-type", role: "radio", "aria-label": label,
        });
        option.append(el("span", "", { class: "kb-model-tab-icon", "data-kind": kind, "aria-hidden": "true" }), el("span", label));
        kindButtons.set(kind, option);
        types.append(option);
        u.listen(option, "keydown", event => {
          const n = editorTypes.length;
          const target = event.key === "Home" ? 0 : event.key === "End" ? n - 1 :
            ["ArrowLeft", "ArrowUp"].includes(event.key) ? (index + n - 1) % n :
              ["ArrowRight", "ArrowDown"].includes(event.key) ? (index + 1) % n : null;
          if (target === null) return;
          event.preventDefault();
          chooseKind(editorTypes[target]);
          kindButtons.get(editorTypes[target]).focus?.();
        }, dialog.signal);
      }
      identity.append(type, types);
    }
    function refreshKinds() {
      for (const [kind, option] of kindButtons) {
        const selected = kind === type.value;
        option.setAttribute("aria-checked", String(selected));
        option.setAttribute("tabindex", selected ? "0" : "-1");
      }
    }
    function chooseKind(kind) {
      if (kind === type.value || !kindButtons.has(kind)) return;
      type.value = kind;
      syncType();
      invalidateTest();
    }
    const source = group("source", t("Model source", "模型来源"));
    source.append(el("span", "☁ API", { class: "kb-model-api-source" }));
    const access = group("connection", t("Connection settings", "接入配置"));
    const vendor = isNew ? field(access, "provider", t("Provider", "服务商"), { kind: "select", value: "", required: "" }) : null;
    function showProviders() {
      if (!vendor) return;
      const choices = providerChoices(providers, type.value, locale);
      const prior = vendor.value;
      vendor.replaceChildren(...choices.map(([id,label]) => el("option", label, { value: id })));
      vendor.value = choices.some(([id]) => id === prior) ? prior : choices[0]?.[0] ?? "";
    }
    const name = field(access, "name", t("Model name", "模型名称"), {
      required: "", value: model?.name ?? "", maxlength: "100", autocomplete: "off", spellcheck: "false",
    });
    const suggestions = isNew ? el("datalist", "", { id: "df-kb-model-presets" }) : null;
    if (suggestions) access.append(suggestions);
    function showModelSuggestions() {
      if (!suggestions || !vendor) return;
      const rows = providers.find(row => providerId(row) === vendor.value)?.models;
      const models = Array.isArray(rows) ? rows.filter(row => row && typeof row.id === "string" && row.id &&
        (!row.type || catalogType.get(String(row.type).toLowerCase()) === type.value)).slice(0, 100) : [];
      suggestions.replaceChildren(...models.map(row => el("option", row.name || row.id, { value: row.id })));
      if (models.length) name.setAttribute("list", "df-kb-model-presets");
      else name.removeAttribute?.("list");
    }
    const display = field(access, "display_name", t("Display name (optional)", "显示名称（选填）"), { value: model?.display_name ?? "", maxlength: "200",
      placeholder: t("e.g. Customer support model", "例如：客服问答模型") });
    const endpoint = field(access, "base_url", "Base URL", {
      type: "url", value: isNew ? "" : p.base_url ?? "", maxlength: "2048", ...(isNew ? { required: "" } : {}),
    });
    endpoint.disabled = !isNew;
    // A required input must not live inside the default-collapsed advanced section.
    const dimensionSection = el("div", "", { class: "kb-model-dimension" });
    const dim = field(dimensionSection, "dimension", t("Embedding dimension", "向量维度"), {
      type: "number", min: "128", max: "4096", step: "1", value: p.embedding_parameters?.dimension ?? "",
    });
    access.append(dimensionSection);
    const keyConfigured = model?.credentials?.api_key?.configured === true;
    const keyInputOptions = { type: "password", autocomplete: "new-password", spellcheck: "false", maxlength: "4096" };
    const keyId = "df-kb-model-edit-api-key";
    const secret = isNew ? field(access, "api_key", t("API Key (optional)", "API Key（选填）"), keyInputOptions) :
      el("input", "", { ...keyInputOptions, id: keyId, name: "api_key", placeholder: t("Enter a new API Key", "输入新的 API Key") });
    secret.value = "";
    let keyState, clearButton;
    function updateKeyState() {
      if (!keyState) return;
      const configured = keyConfigured && !keyCleared;
      keyState.setAttribute("data-key-state", configured ? "configured" : "unconfigured");
      keyState.textContent = configured ? t("Configured", "已配置") : t("Not configured", "未配置");
    }
    function updateClearedActions() {
      if (!keyCleared || probingKey || form.form.inert || uncertainWrite) return;
      const disabled = clearBlocksActions();
      check.disabled = form.submit.disabled = clearButton.disabled = disabled;
    }
    if (!isNew) {
      keyState = el("span", "", { class: "kb-model-key-state", role: "status" });
      clearButton = button(t("Clear", "清空"), () => {
        if (form.submit.disabled) return;
        keyCleared = true;
        clearSecrets();
        updateKeyState();
        updateClearedActions();
        invalidateTest();
        dialog.error.textContent = "";
        secret.focus?.();
      }, { class: "kb-model-key-clear", title: t("Clear the input without changing the saved key", "清空输入，不修改已保存的 API Key") });
      clearButton.hidden = !keyConfigured;
      const caption = el("div", "", { class: "kb-model-key-caption" });
      caption.append(el("label", "API Key", { for: keyId }), keyState);
      const control = el("div", "", { class: "kb-model-key-control" });
      control.append(secret, clearButton);
      const keyRow = el("div", "", { class: "kb-model-key-row" });
      keyRow.append(caption, control);
      access.append(keyRow);
      updateKeyState();
    }
    const credentialStatus = el("p", "", { role: "status", class: "kb-muted" });
    if (isNew) access.append(credentialStatus);
    const advanced = el("details", "", { class: "kb-model-advanced" });
    const advancedContent = el("div", "", { class: "kb-model-advanced-content" });
    advanced.append(el("summary", t("Advanced", "高级")), advancedContent);
    fields.append(advanced);
    const text = el("div", "", { class: "kb-model-option-group" });
    const embed = el("div", "", { class: "kb-model-option-group" });
    const common = el("div", "", { class: "kb-model-option-group" });
    const maxContext = field(text, "context_window", t("Context window", "上下文长度"), { type: "number", min: "1024", max: "5000000", value: p.context_window ?? "" });
    const maxOutput = field(text, "max_output_tokens", t("Maximum output tokens", "最大输出 Token"), { type: "number", min: "1", max: "1000000", value: p.max_output_tokens ?? "" });
    const adjustable = field(embed, "supports_dimension_override", t("Custom output dimension", "自定义输出维度"), {
      type: "checkbox", role: "switch",
    });
    adjustable.checked = p.embedding_parameters?.supports_dimension_override === true;
    const truncation = el("div");
    const truncate = field(truncation, "truncate_prompt_tokens", t("Input truncation tokens", "输入截断 Token"), { type: "number", min: "0", max: "100000", value: p.embedding_parameters?.truncate_prompt_tokens ?? "" });
    embed.append(truncation);
    const concurrency = field(common, "max_concurrency", t("Background concurrency limit", "后台并发上限"), {
      type: "number", min: "0", max: "1024", value: p.max_concurrency ?? "",
      placeholder: t("0 uses the global default", "0 表示使用全局默认"),
    });
    advancedContent.append(text, embed, common);
    const storedCompat = p.spec?.compat ?? {};
    const compat = field(advancedContent, "compat_json", t("Protocol compatibility override (JSON)", "协议兼容覆盖（JSON）"), {
      kind: "textarea", maxlength: "2048", rows: "4", spellcheck: "false",
      value: Object.keys(storedCompat).length ? JSON.stringify(storedCompat, null, 2) : "",
      "aria-describedby": "df-kb-model-compat-error",
    });
    const compatError = el("p", "", { role: "alert", class: "kb-error", id: "df-kb-model-compat-error" });
    advancedContent.append(compatError);
    const compatExamples = {
      KnowledgeQA: '{"max_tokens_field":"max_completion_tokens"}',
      Embedding: '{"send_encoding_format":false}',
      Rerank: '{"accepts_truncate_prompt_tokens":false}',
    };
    function readCompat() {
      const input = compat.value.trim();
      if (!input) return {};
      try {
        if (input.length > 2048) return null;
        const parsed = JSON.parse(input);
        return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
      } catch { return null; }
    }
    function checkCompat() {
      if (readCompat() !== null) return true;
      advanced.open = true;
      compatError.textContent = t("Enter a valid JSON object, no more than 2,048 characters.", "请输入不超过 2048 字符的有效 JSON 对象。");
      compat.setAttribute("aria-invalid", "true");
      compat.focus?.();
      return false;
    }
    const stableCompat = value => JSON.stringify(Object.entries(value).sort(([left], [right]) => left.localeCompare(right)));
    let originalCompat = stableCompat(storedCompat);
    function draftSpec() {
      // The projected stored spec can pin a protocol different from the
      // catalog default. Replace only compat, including clearing it in drafts.
      const spec = { ...p.spec };
      delete spec.compat;
      const override = readCompat();
      if (override && Object.keys(override).length) spec.compat = override;
      return Object.keys(spec).length ? spec : undefined;
    }
    // The backend separately validates the allowlist for the model type.
    function clearSecrets() { if (secret) secret.value = ""; }
    function showFields() {
      const embedding = type.value === "Embedding";
      const textModel = type.value === "KnowledgeQA";
      text.hidden = !textModel;
      embed.hidden = dimensionSection.hidden = !embedding;
      maxContext.disabled = maxOutput.disabled = !textModel;
      const protocol = p.spec?.api || model?.capabilities?.api;
      compat.setAttribute("placeholder", textModel && protocol && protocol !== "openai-completions" ? "" : compatExamples[type.value]);
      const permitsTruncation = embedding && (readCompat() ?? storedCompat).accepts_truncate_prompt_tokens !== false;
      truncation.hidden = truncate.disabled = !permitsTruncation;
      adjustable.disabled = !embedding || !isNew;
      common.hidden = concurrency.disabled = type.value === "Rerank";
      dim.required = isNew && embedding;
      dim.disabled = !isNew || !embedding;
    }
    showFields(); showProviders(); refreshKinds(); showModelSuggestions();
    u.listen(compat, "input", () => {
      compatError.textContent = "";
      compat.setAttribute("aria-invalid", "false");
      showFields();
    }, dialog.signal);
    // Draft secrets are bound to the chosen endpoint, provider and type.
    // Trimming follows the payload; a changed path on the same origin still
    // requires deliberate re-entry. No saved credential is touched.
    const bindingKey = () => JSON.stringify([endpoint.value.trim(), vendor?.value ?? p.provider, type.value]);
    let binding = bindingKey();
    function bindingChanged() {
      const next = bindingKey();
      if (next === binding) return;
      binding = next;
      if (secret?.value) {
        clearSecrets();
        credentialStatus.textContent = t("Draft credentials were cleared. Re-enter credentials for the changed connection if needed.",
          "已清空当前填写的凭据。如有需要，请为更改后的连接重新输入。");
      }
    }
    u.listen(endpoint, "input", bindingChanged, dialog.signal);
    u.listen(endpoint, "change", bindingChanged, dialog.signal);
    function syncType() {
      refreshKinds(); describeType(type.value); showFields(); showProviders(); showModelSuggestions(); bindingChanged();
    }
    u.listen(type, "change", syncType, dialog.signal);
    if (vendor) u.listen(vendor, "change", () => { showModelSuggestions(); bindingChanged(); }, dialog.signal);
    u.listen(secret, "input", () => {
      credentialStatus.textContent = "";
      updateClearedActions();
    }, dialog.signal);
    const num = input => input.value === "" ? undefined : Number(input.value);
    function payload(withCredentials) {
      const parameters = {};
      const override = readCompat();
      if (override && stableCompat(override) !== originalCompat) parameters.spec = { compat: override };
      if (isNew && vendor.value) parameters.provider = vendor.value;
      if (isNew && endpoint.value.trim()) parameters.base_url = endpoint.value.trim();
      if (type.value !== "Rerank" && num(concurrency) !== undefined) parameters.max_concurrency = num(concurrency);
      if (type.value === "KnowledgeQA") {
        if (num(maxContext) !== undefined) parameters.context_window = num(maxContext);
        if (num(maxOutput) !== undefined) parameters.max_output_tokens = num(maxOutput);
      }
      if (type.value === "Embedding") {
        const settings = {};
        if (isNew && num(dim) !== undefined) settings.dimension = num(dim);
        if (!truncate.disabled && num(truncate) !== undefined) settings.truncate_prompt_tokens = num(truncate);
        if (isNew && adjustable.checked) settings.supports_dimension_override = true;
        if (Object.keys(settings).length) parameters.embedding_parameters = settings;
      }
      if (withCredentials && secret?.value.trim()) parameters.api_key = secret.value.trim();
      return { name: name.value.trim(), display_name: display.value.trim(), ...(isNew ? { type: type.value, source: "remote" } : {}), ...(isNew || Object.keys(parameters).length ? { parameters } : {}) };
    }
    let originalSettings = isNew ? {} : payload(false);
    function changedSettings(draft) {
      const patch = {};
      for (const key of ["name", "display_name"]) {
        if (draft[key] !== originalSettings[key]) patch[key] = draft[key];
      }
      const parameters = {};
      const before = originalSettings.parameters ?? {};
      for (const [key, value] of Object.entries(draft.parameters ?? {})) {
        if (key === "embedding_parameters") {
          const old = before.embedding_parameters ?? {};
          const changed = Object.fromEntries(Object.entries(value).filter(([field, next]) => next !== old[field]));
          if (Object.keys(changed).length) parameters[key] = changed;
        } else if (JSON.stringify(value) !== JSON.stringify(before[key])) {
          parameters[key] = value;
        }
      }
      if (Object.keys(parameters).length) patch.parameters = parameters;
      return patch;
    }
    let draftRevision = 0;
    function invalidateTest() {
      draftRevision++;
      toast.clear();
    }
    u.listen(form.form, "input", invalidateTest, dialog.signal);
    u.listen(form.form, "change", invalidateTest, dialog.signal);
    function runProbe() { return dialog.run(async () => {
      const saved = !isNew;
      if (form.submit.disabled || dialog.signal.aborted || clearBlocksActions()) return;
      const draftKey = saved ? secret.value.trim() : "";
      if (!saved && !checkCompat()) return;
      const f = saved ? null : payload(true);
      const spec = saved ? undefined : draftSpec();
      if (!saved && (!f.name || !endpoint.value.trim() || !vendor.value || endpoint.validity?.typeMismatch)) {
        dialog.error.textContent = t("Enter the provider, model ID and service URL before testing.", "测试前请填写厂商、模型 ID 和服务地址。");
        return;
      }
      probingKey = true;
      check.disabled = form.submit.disabled = true;
      toast.clear();
      check.textContent = t("Testing…", "测试中…");
      const version = draftRevision, testedBinding = bindingKey();
      const stillCurrent = () => !dialog.signal.aborted && draftRevision === version && bindingKey() === testedBinding;
      const failed = t("Connection failed", "连接失败");
      try {
        const probe = saved ? api(keyPath(model.id) + (draftKey ? "/test-key" : "/test"), {
          method: "POST", signal: dialog.signal, ...(draftKey ? { data: { api_key: draftKey } } : {}),
        }) :
          api("/models/tests/" + testKinds[type.value], { method: "POST", signal: dialog.signal, data: {
            modelName: f.name, baseUrl: endpoint.value.trim(), provider: vendor.value,
            ...(f.parameters?.api_key ? { apiKey: f.parameters.api_key } : {}),
            ...(spec ? { spec } : {}),
            ...(type.value === "Embedding" && num(dim) ? { dimension: num(dim) } : {}),
            ...(type.value === "Embedding" && adjustable.checked ? { supportsDimensionOverride: true } : {}),
          } });
        // The draft key remains in this password input so that testing and
        // saving the same connection do not require re-entry. Leaving the
        // drawer or switching the credential binding still clears it.
        const res = await probe;
        if (!stillCurrent()) return;
        const available = res?.available;
        const dimension = res?.dimension;
        const expected = saved ? p.embedding_parameters?.dimension : num(dim);
        const wrongDimension = type.value === "Embedding" && Number.isInteger(dimension) && dimension > 0 &&
          Number.isInteger(expected) && expected > 0 && dimension !== expected;
        if (available === true && !wrongDimension) toast.show(t("Connection succeeded", "连接成功"));
        else toast.show(failed, "error");
      } catch {
        if (stillCurrent()) toast.show(failed, "error");
      } finally {
        probingKey = false;
        if (!dialog.signal.aborted) {
          check.disabled = form.submit.disabled = clearBlocksActions();
          updateClearedActions();
          check.textContent = testLabel;
        }
      }
    }); }
    const testLabel = t("Test connection", "测试连接");
    const check = button(testLabel, () => void runProbe());
    const summary = isNew
      ? el("p", t("This test does not save the model and may incur provider charges.", "测试不会保存模型，厂商可能收取测试费用。"),
        { class: "kb-model-editor-summary" })
      : undefined;
    dialog.signal.addEventListener("abort", clearSecrets, { once: true });
    form.finish({ actions: [check], feedback: summary });
    if (justSaved) savedNotice();
    dialog.heading?.setAttribute("tabindex", "-1");
    dialog.heading?.focus?.({ preventScroll: true });
  }
  function showUsage(item, trigger, usage) {
    const dialog = u.dialog(t("Model is still in use", "模型仍被引用"), trigger, "kb-modal kb-model-usage");
    dialog.panel.append(el("p",
      t("Remove the references to this model before deleting it: ", "请先解除对此模型的引用，再删除：") + (modelLabel(item) || title(item.type))));
    function group(label, names = [], count = 0) {
      if (!names.length && !count) return;
      dialog.panel.append(el("h3", count ? label + " (" + numbers.format(count) + ")" : label));
      if (names.length) {
        const references = el("ul");
        references.append(...names.map(name => el("li", name)));
        dialog.panel.append(references);
      }
    }
    group(t("Knowledge bases", "知识库"), usage?.libraries, usage?.libraryTotal);
    group(t("Agents", "智能体"), usage?.agents, usage?.agentTotal);
    if (usage?.memory) dialog.panel.append(el("h3", t("Long-term memory", "长期记忆")));
    if (usage?.tenantDefault) dialog.panel.append(el("h3", t("Tenant retrieval settings", "租户检索设置")),
      el("p", t("This model is the tenant’s saved default reranker.", "此模型是租户已保存的默认重排模型。")));
    if (!usage?.libraries?.length && !usage?.libraryTotal && !usage?.agents?.length && !usage?.agentTotal &&
        !usage?.memory && !usage?.tenantDefault) {
      dialog.panel.append(el("p", t("WeKnora did not provide the reference details.", "WeKnora 未返回具体引用信息。"), { class: "kb-muted" }));
    }
  }

  async function deleteModel(item, trigger) {
    if (deleting || loading || signal.aborted || needsReadback.has(item.id) ||
        !collection.some(model => model.id === item.id && model.is_builtin === false)) return;
    // Native DELETE handles knowledge-base, agent and memory references. The
    // tenant rerank default is a separate configuration not checked by v0.8.3.
    deleting = trigger.disabled = true;
    header.inert = toolbar.inert = list.inert = true;
    deleteError.textContent = "";
    deleteStatus.textContent = t("Deleting model…", "正在删除模型…");
    let failure = null, submitted = false;
    try {
      if (item.type === "Rerank") {
        const savedId = savedRerankDefault(await api("/retrieval/settings", { signal }));
        if (savedId === null) throw new Error("Tenant rerank default is unavailable");
        if (savedId === item.id) {
          throw Object.assign(new Error("Tenant default in use"), {
            code: "model_in_use", status: 409, modelUsage: { tenantDefault: true },
          });
        }
      }
      if (signal.aborted) return;
      submitted = true;
      const response = await api(keyPath(item.id), { method: "DELETE", signal });
      if (response !== null && response?.deleted !== true) throw new Error("Deletion was not confirmed");
    } catch (cause) {
      failure = cause;
    } finally {
      deleting = trigger.disabled = false;
      header.inert = toolbar.inert = list.inert = false;
      deleteStatus.textContent = "";
    }
    if (signal.aborted) return;
    if (!failure) {
      collection = collection.filter(model => model.id !== item.id);
      deleteStatus.textContent = t("Model deleted.", "模型已删除。");
      draw();
      list.focus?.();
      reload();
    } else if (failure.code === "model_in_use" && failure.status === 409) {
      showUsage(item, trigger, failure.modelUsage);
    } else if (!submitted) {
      deleteError.textContent = t("Could not verify the tenant’s default reranker. No deletion request was sent.",
        "无法核对租户默认重排模型，未发送删除请求。");
      trigger.focus?.();
    } else {
      const uncertain = !definiteWriteRejection(failure);
      if (uncertain || failure.status === 404) {
        needsReadback.add(item.id);
        trigger.disabled = true;
        reconcile.hidden = false;
      }
      deleteError.textContent = uncertain
        ? t("The deletion outcome is unknown. Refresh the model list to verify before trying again.", "无法确认删除结果。请先刷新模型列表核对，再决定是否重试。")
        : u.errorText(failure);
      if (trigger.disabled) reconcile.focus?.();
      else trigger.focus?.();
    }
  }
  reload();
}
