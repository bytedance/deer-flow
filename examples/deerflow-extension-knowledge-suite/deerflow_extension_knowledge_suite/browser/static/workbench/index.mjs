/** Surface lifecycle, explicit scope transitions and mutations for the tenant workbench. */
import { libraryLabel, mountCenter } from "../center.mjs";
import { copy } from "../copy.mjs";
import { createLibraries } from "./libraries/libraries.mjs";
import { createDocuments } from "./documents/documents.mjs";
import { mountRetrievalSettings } from "./retrieval/retrieval.mjs";
import { wikiSlug } from "./wiki/wiki-markup.mjs";
import { mountModels } from "./models/models.mjs";
import { beginDialogExit, items, ui } from "./shared/ui.mjs";

const libraryId = row => row?.resource_id ?? "";
export function mountWorkbench(root, context) {
  if (!context.requestBackend) return mountCenter(root, context);
  const u = ui(root, context);
  const { el, t, button, field, api } = u;
  const labels = copy[u.zh ? "zh" : "en"];
  const panel = el("div", "", { class: "kb-view" });
  const management = el("div", "", { class: "kb-management-host" });
  const status = el("p", t("Loading knowledge bases…", "正在加载知识库…"), { role: "status" });
  const errors = el("p", "", { role: "alert", class: "kb-error" });
  const shell = el("div", "", { class: "kb-workbench" });
  shell.append(status, errors, u.dialogs, management, panel);
  root.append(el("link", "", { rel: "stylesheet", crossorigin: "use-credentials", href: new URL("./styles.css", import.meta.url).href }), shell);
  let legacy, closed = false, viewAbort = new AbortController();
  let managementFrame, managementReturn, managementCanLeave, hasOverview = false;
  const state = { manager: false, listing: [], selected: "" };
  const win = globalThis.window;
  let renderedUrl;
  const active = signal => !closed && !context.signal.aborted && !signal.aborted;
  const error = (cause, signal) => {
    if (active(signal) && cause.name !== "AbortError") {
      status.textContent = "";
      errors.textContent = u.errorText(cause);
    }
  };
  const name = row => libraryLabel({ ...row, title: row?.title || row?.name }, labels);
  function closeManagementFrame() {
    const frame = managementFrame;
    managementFrame = managementCanLeave = undefined;
    if (frame?.open) frame.close();
    if (frame) management.replaceChildren();
  }
  function start(update, keepPanel = false, replaceUrl = false) {
    u.closeDialog();
    closeManagementFrame();
    viewAbort.abort(); docs.abort();
    viewAbort = new AbortController();
    status.textContent = errors.textContent = "";
    if (!keepPanel) {
      panel.replaceChildren();
      hasOverview = false;
    }
    if (update && win?.location && win.history) {
      const url = new URL(win.location.href);
      for (const key of ["kb", "tab", "wikiPage"]) update[key] ? url.searchParams.set(key, update[key]) : url.searchParams.delete(key);
      if (url.href !== win.location.href) win.history[replaceUrl ? "replaceState" : "pushState"](win.history.state, "", url);
    }
    renderedUrl = win?.location?.href;
    return viewAbort.signal;
  }
  function task(work, signal = viewAbort.signal) {
    return Promise.resolve().then(work).catch(cause => error(cause, signal));
  }
  function goto() {
    if (legacy || closed) return;
    const p = new URLSearchParams(win?.location?.search);
    if (p.get("tab") === "models" && state.manager) showModels(false);
    else if (p.get("tab") === "retrieval" && state.manager) showRetrieval(false);
    else if (p.get("kb") && state.listing.some(row => libraryId(row) === p.get("kb"))) {
      const tab = allowedLibraryTab(p.get("tab"));
      const article = tab === "wiki" && p.getAll("wikiPage").length === 1 ? p.get("wikiPage") : "";
      showLibrary(p.get("kb"), tab, false, wikiSlug(article) ? article : "");
    } else showOverview(false);
  }
  const allowedLibraryTab = tab => ["wiki", "graph"].includes(tab) || (tab === "settings" && state.manager) ? tab : "documents";
  function changeWikiArticle(id, slug, signal) {
    if (!active(signal) || !win?.location || !win.history || (slug && !wikiSlug(slug))) return;
    const url = new URL(win.location.href);
    // A late article click may never change a different library or a different tab.
    if (url.searchParams.get("kb") !== id || url.searchParams.get("tab") !== "wiki") return;
    if (slug) url.searchParams.set("wikiPage", slug);
    else url.searchParams.delete("wikiPage");
    if (url.href !== win.location.href) win.history.pushState(win.history.state, "", url);
    renderedUrl = win.location.href;
  }
  const refreshLibraries = async signal => {
    const data = await api("/libraries", { signal });
    if (!active(signal)) return;
    state.listing = items(data);
    state.manager = data.role === "manager";
  };

  // A settings route overlays the live library overview, not a second navigation tier.
  // Keep this modal separate from mutation dialogs so their existing focus/close safety still applies.
  function showManagement(selected, history) {
    if (!state.manager || managementCanLeave?.() === false) return;
    if (!hasOverview) showOverview(false);
    const alreadyOpen = Boolean(managementFrame);
    const returnKey = alreadyOpen ? managementReturn : selected;
    const signal = start(history ? { tab: selected } : null, true, alreadyOpen);
    managementReturn = returnKey;
    const frame = el("dialog", "", {
      class: "kb-management-frame", "data-kb-dialog-motion": "modal", "aria-labelledby": "df-kb-management-title",
    });
    let closing = false;
    const close = () => {
      if (closing || managementFrame !== frame || !active(signal) || managementCanLeave?.() === false) return;
      closing = true;
      const finish = () => {
        if (managementFrame !== frame || !active(signal)) return;
        showOverview(true, true);
        panel.querySelector?.(`[data-kb-management-return="${returnKey}"]`)?.focus?.();
      };
      const exit = beginDialogExit(frame);
      if (exit) void exit.then(finish);
      else finish();
    };
    const rail = el("aside", "", { class: "kb-management-rail" });
    const nav = el("nav", "", { class: "kb-management-nav", "aria-label": t("Knowledge management", "知识管理") });
    const glyph = kind => el("span", "", { class: "kb-glyph", "data-glyph": kind, "aria-hidden": "true" });
    const back = button("", close, {
      class: "kb-management-back", "aria-label": t("Back to knowledge bases", "返回知识库"),
    });
    back.append(el("span", "‹", { "aria-hidden": "true" }), el("span", t("Back to knowledge bases", "返回知识库")));
    rail.append(el("h2", t("Settings", "设置"), { id: "df-kb-management-title" }), nav, back);
    let current;
    for (const [key, label, concise, icon, navigate] of [
      ["models", t("Model management", "模型管理"), t("Model management", "模型管理"), "library", showModels],
      ["retrieval", t("Retrieval settings", "检索设置"), t("Retrieval settings", "检索设置"), "sort", showRetrieval],
    ]) {
      const attrs = selected === key ? { "aria-current": "page" } : {};
      const entry = button("", () => { if (selected !== key) navigate(); }, { ...attrs, "aria-label": label });
      entry.append(glyph(icon), el("span", concise));
      nav.append(entry);
      if (selected === key) current = entry;
    }
    const content = el("section", "", { class: "kb-management-content" });
    const body = el("div", "", { class: "kb-management-body" });
    const dismiss = button("×", close, { class: "kb-management-dismiss", "aria-label": t("Close settings", "关闭设置") });
    content.append(body);
    frame.append(rail, content, dismiss);
    managementFrame = frame;
    management.replaceChildren(frame);
    u.listen(frame, "cancel", event => { event.preventDefault(); close(); }, signal);
    frame.showModal?.();
    current?.focus?.();
    if (selected === "models") mountModels(body, u, signal, action => task(action, signal));
    else managementCanLeave = mountRetrievalSettings(body, u, signal);
  }

  function showModels(history = true) { showManagement("models", history); }
  function showRetrieval(history = true) { showManagement("retrieval", history); }

  let busy = false;
  async function write(dialog, path, options, onSuccess = docs.refresh, validate) {
    validate?.();
    if (busy) return;
    busy = true;
    docs.invalidate();
    try {
      const result = await api(path, { ...options, signal: dialog.signal });
      if (!active(dialog.signal)) return;
      const view = viewAbort.signal;
      await dialog.close();
      if (active(view)) onSuccess?.(result);
    } finally { busy = false; }
  }
  async function writeBatch(dialog, submit) {
    if (busy) throw new Error("Another knowledge write is pending");
    busy = true;
    docs.invalidate();
    try { return await submit(); }
    finally {
      busy = false;
      if (active(dialog.signal)) docs.refresh();
    }
  }
  function confirm(title, question, trigger, action, expected) {
    const dialog = u.dialog(title, trigger, "kb-modal");
    dialog.panel.append(el("p", question));
    const form = dialog.form(t("Confirm", "确认"), () => {
      if (typed && typed.value !== expected) {
        form.submit.disabled = false;
        dialog.error.textContent = t("Type the exact library name to continue.", "请输入完整知识库名称。");
        return;
      }
      return action(dialog);
    });
    const typed = expected === undefined ? null : field(form.form, "confirm_name", t("Library name", "知识库名称"), { required: "" });
    form.finish();
  }
  const docs = createDocuments({ u, root, context, state, active, error, write, writeBatch, confirm, isWriting: () => busy });
  const { showOverview, showLibrary } = createLibraries({
    u, panel, context, state, name, start, task, active, viewSignal: () => viewAbort.signal,
    refreshLibraries, showModels, showRetrieval, changeWikiArticle, markOverview: () => { hasOverview = true; }, beginLibrary: id => { state.selected = id; docs.begin(id); },
    mountDocuments: docs.mount, showDocument: docs.showSource, write, confirm,
  });
  win?.addEventListener("popstate", () => {
    if (renderedUrl && win.location?.href !== renderedUrl && (!u.allowsNavigation() || managementCanLeave?.() === false)) {
      // Restore the workbench route without re-mounting or losing the dirty editor.
      win.history.pushState(win.history.state, "", renderedUrl);
      return;
    }
    goto();
  }, { signal: context.signal });
  void task(async () => {
    const signal = viewAbort.signal;
    try {
      await refreshLibraries(signal);
    } catch (cause) {
      if (!active(signal)) return;
      if (cause.status === 403) {
        const mode = await api("/spaces", { signal });
        if (mode?.mode !== "explicit") throw cause;
      } else if (cause.status !== 404) throw cause;
      if (!active(signal)) return;
      root.replaceChildren();
      legacy = mountCenter(root, context);
      return;
    }
    if (active(signal)) goto();
  });
  return { dispose() { closed = true; viewAbort.abort(); docs.abort(); u.closeDialog(); closeManagementFrame(); legacy?.dispose(); root.replaceChildren(); } };
}
