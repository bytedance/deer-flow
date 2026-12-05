/** R03/R04 tenant defaults: changed fields only, baseline revision, explicit reconciliation. */
import { definiteWriteRejection } from "../shared/transport.mjs";
import { items, mountStatusToast } from "../shared/ui.mjs";

export function mountRetrievalSettings(panel, u, signal) {
  const { el, t, button, field, api, listen } = u;
  const path = "/retrieval/settings";
  const header = el("header", "", { class: "kb-header kb-retrieval-header" });
  const intro = el("div");
  intro.append(el("h2", t("Retrieval settings", "检索设置")),
    el("p", t("These defaults apply to the current WeKnora tenant and the flows using its defaults.",
      "这些默认值作用于当前 WeKnora 租户及使用该租户默认值的流程。")));
  const reloadLabel = t("Reload settings", "重新加载设置");
  const reload = button("", () => void read(true), { class: "kb-retrieval-refresh", title: reloadLabel, "aria-label": reloadLabel });
  reload.append(el("span", "", { class: "kb-glyph", "data-glyph": "refresh", "aria-hidden": "true" }));
  header.append(intro, reload);
  const message = el("p", "", { role: "status" });
  const problem = el("p", "", { role: "alert", class: "kb-error" });
  const container = el("div", "", { class: "kb-content-stack kb-retrieval-surface" });
  panel.append(header, message, problem, container);
  // Place it inside the top-layer native dialog, rather than behind its mask.
  const toast = mountStatusToast(el, panel.closest?.("dialog") ?? panel, signal);
  const clearToast = toast.clear;
  const savedToast = () => toast.show(t("Saved", "已保存"));
  const failedToast = () => toast.show(t("Save failed", "保存失败"), "error");
  const schema = [
    {
      title: t("Recall", "召回"),
      fields: [
        ["embedding_top_k", t("Recall Top K", "召回 Top K"), 1, 200, 1, 50, true],
        ["vector_threshold", t("Vector similarity threshold", "向量相似度阈值"), 0, 1, undefined, 0.15, true],
        ["keyword_threshold", t("Keyword match threshold", "关键词匹配阈值"), 0, 1, undefined, 0.3, true],
      ],
    },
    {
      title: t("Reranking", "重排"),
      fields: [
        ["rerank_top_k", t("Rerank Top K", "重排 Top K"), 1, 200, 1, 10, true],
        ["rerank_threshold", t("Rerank threshold", "重排阈值"), -10, 10, undefined, 0.2, false],
      ],
    },
    {
      title: t("Advanced fusion", "高级融合"), collapsible: true,
      fields: [
        ["rrf_k", t("Rank fusion K", "排序融合 K"), 0, 1000, 1, 60, true],
        ["rrf_vector_weight", t("Vector fusion weight", "向量融合权重"), 0, 10, undefined, 0.7, true],
        ["rrf_keyword_weight", t("Keyword fusion weight", "关键词融合权重"), 0, 10, undefined, 0.3, true],
      ],
    },
  ];
  let sending = false, readInFlight = false, controls = [], pendingEdits = false;

  function draw(result, models, modelsAvailable, saved = false) {
    const revision = result?.revision;
    if (typeof revision !== "string" || !/^[a-f0-9]{64}$/.test(revision) || !result?.config || typeof result.config !== "object") {
      problem.textContent = t("The current settings revision is unavailable. Reload before editing.", "无法读取当前配置版本，请重新加载后再编辑。");
      if (saved) {
        message.textContent = "";
        failedToast();
      }
      return;
    }
    const form = el("form", "", { class: "kb-settings kb-retrieval-settings", novalidate: "" });
    const base = result.config;
    const selected = typeof base.rerank_model_id === "string" ? base.rerank_model_id : "";
    const modelSection = el("fieldset", "", { class: "kb-retrieval-section kb-retrieval-model" });
    modelSection.append(el("legend", t("Default rerank model", "默认重排模型")));
    const choices = [["", t("No tenant default model", "不指定租户默认模型")]];
    for (const model of models) {
      if (model?.type === "Rerank" && typeof model.id === "string" && model.id &&
          model.status === "active" && model.is_builtin !== true && !choices.some(([id]) => id === model.id))
        choices.push([model.id, model.display_name || model.name || model.id]);
    }
    const eligible = new Set(choices.map(([id]) => id));
    if (selected && !eligible.has(selected))
      choices.push([selected, t("Current model (unavailable)", "当前模型（不可用）")]);
    const rerank = field(modelSection, "rerank_model_id", t("Saved rerank model", "已保存的重排模型"), { kind: "select", choices, value: selected });
    rerank.disabled = !modelsAvailable;
    if (!modelsAvailable) modelSection.append(el("p", t("Model selection is locked until the model registry can be loaded.", "模型列表恢复前不能更改默认模型。"), { class: "kb-muted" }));
    else if (eligible.size === 1) modelSection.append(el("p", t("No active tenant rerank models are available.", "暂无可用的租户重排模型。"), { class: "kb-muted" }));
    if (modelsAvailable && !selected && eligible.size > 1) modelSection.append(el("p",
      t("No default is selected. To verify a specific model, choose it here and check rerank diagnostics in a search that uses the tenant default.",
        "目前未指定默认重排模型。如要验证某个模型，请选中并保存，再检查采用租户默认重排的检索结果。"),
      { class: "kb-muted kb-retrieval-model-warning" }));
    form.append(modelSection);
    const inputs = schema.flatMap(({ title, collapsible, fields }) => {
      const section = el(collapsible ? "details" : "fieldset", "", { class: "kb-retrieval-section" });
      section.append(el(collapsible ? "summary" : "legend", title));
      const grid = el("div", "", { class: "kb-retrieval-fields" });
      section.append(grid);
      form.append(section);
      return fields.map(([key, name, min, max, step, nativeDefault, zeroIsDefault]) => {
        // v0.8.3 returns raw tenant settings. Both the native settings view and
        // the runtime treat zero as default for some fields, but not rerank_threshold.
        // A reported zero threshold is indistinguishable from an uninitialized tenant.
        const raw = base[key];
        const inherited = !Number.isFinite(raw) || (zeroIsDefault && raw <= 0);
        const initial = String(inherited ? nativeDefault : raw);
        const cell = el("div", "", { class: "kb-retrieval-field" });
        grid.append(cell);
        const bounds = { min, max, step: step ?? "any" };
        const input = field(cell, key, name, { type: "number", ...bounds, value: initial });
        let slider;
        if (!collapsible) {
          slider = el("input", "", { type: "range", ...bounds, "aria-label": name, "data-retrieval-slider": key });
          slider.value = initial;
          cell.append(slider);
          listen(slider, "input", () => { input.value = slider.value; pendingEdits = changed(); }, signal);
          listen(input, "input", () => {
            const value = Number(input.value);
            if (input.value && Number.isFinite(value) && value >= min && value <= max) slider.value = input.value;
          }, signal);
        }
        return { key, input, slider, initial, min, max, step };
      });
    });
    const save = el("button", t("Save", "保存"), { type: "submit", class: "kb-primary kb-retrieval-save" });
    const footer = el("footer", "", { class: "kb-retrieval-footer" });
    footer.append(save);
    form.append(footer);
    container.replaceChildren(form);
    controls = [rerank, ...inputs.flatMap(row => row.slider ? [row.input, row.slider] : [row.input]), save];
    const restoreControls = () => {
      controls.forEach(control => { control.disabled = false; });
      rerank.disabled = !modelsAvailable;
    };
    pendingEdits = false;
    if (saved) {
      message.textContent = "";
      savedToast();
    }
    const numberChanged = (input, initial) => input.value === "" || Number(input.value) !== Number(initial);
    const changed = () => (modelsAvailable && rerank.value !== selected) || inputs.some(row => numberChanged(row.input, row.initial));
    listen(form, "input", () => { pendingEdits = changed(); }, signal);
    listen(form, "change", () => { pendingEdits = changed(); }, signal);
    listen(form, "submit", event => {
      event.preventDefault();
      if (save.disabled || signal.aborted || sending || readInFlight) return;
      problem.textContent = "";
      clearToast();
      pendingEdits = changed();
      const config = {};
      if (modelsAvailable && rerank.value !== selected && eligible.has(rerank.value)) config.rerank_model_id = rerank.value;
      for (const { key, input, initial, min, max, step } of inputs) {
        if (!numberChanged(input, initial)) continue;
        const value = Number(input.value);
        if (!input.value || !Number.isFinite(value) || value < min || value > max || (step === 1 && !Number.isInteger(value))) {
          problem.textContent = t("Enter a valid number within the allowed range.", "请输入在允许范围内的有效数值。");
          failedToast();
          input.focus?.();
          return;
        }
        if (value !== base[key]) config[key] = value;
      }
      if (!Object.keys(config).length) {
        message.textContent = "";
        savedToast();
        return;
      }
      void (async () => {
        sending = reload.disabled = true;
        controls.forEach(control => { control.disabled = true; });
        message.textContent = t("Saving tenant defaults…", "正在保存租户默认值…");
        try {
          const current = await api(path, { method: "PUT", data: { revision, config }, signal });
          if (!signal.aborted) draw(current, models, modelsAvailable, true);
        } catch (cause) {
          if (signal.aborted) return;
          message.textContent = "";
          failedToast();
          if (cause.status === 409 || cause.status === 412)
            problem.textContent = t("The tenant settings have changed. Your entries are preserved; reload the latest settings before saving again.",
              "租户设置已变更。已保留你的输入；请重新加载最新配置后再保存。");
          else problem.textContent = u.errorText(cause, { write: true });
          if (definiteWriteRejection(cause) && ![409, 412].includes(cause.status)) restoreControls();
        } finally { sending = reload.disabled = false; }
      })();
    }, signal);
  }

  async function read(explicit = false) {
    if (readInFlight || sending || signal.aborted) return;
    if (explicit && pendingEdits) {
      const dialog = u.dialog(t("Reload settings", "重新加载设置"), reload, "kb-modal");
      dialog.panel.append(el("p", t("Reloading discards your unsaved settings. Copy any values you want to keep.", "重新加载会丢弃未保存的设置。可先复制需要保留的值。")));
      const confirm = dialog.form(t("Discard and reload", "放弃修改并重新加载"), async () => { await dialog.close(); return read(); }, { write: false });
      confirm.finish();
      return;
    }
    readInFlight = reload.disabled = true;
    clearToast();
    const wasDisabled = controls.map(control => control.disabled);
    controls.forEach(control => { control.disabled = true; });
    problem.textContent = "";
    message.textContent = t("Loading tenant defaults…", "正在加载租户默认值…");
    try {
      const current = await api(path, { signal });
      const catalogue = await api("/models", { signal }).catch(() => null);
      if (signal.aborted) return;
      const modelsAvailable = Array.isArray(catalogue?.items) || Array.isArray(catalogue);
      message.textContent = !modelsAvailable ?
        t("Cannot load the model list. Non-model settings can still be edited.", "无法加载模型列表，仍可编辑非模型设置。") : "";
      draw(current, items(catalogue), modelsAvailable);
    } catch (cause) {
      if (signal.aborted) return;
      message.textContent = "";
      problem.textContent = u.errorText(cause);
      controls.forEach((control, index) => { control.disabled = wasDisabled[index]; });
    } finally { readInFlight = reload.disabled = false; }
  }
  void read();
  return () => {
    if (!sending) return true;
    message.textContent = t("Wait for the current submission to finish.", "请等待当前提交完成。");
    return false;
  };
}
