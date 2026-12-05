/** Library overview, tabs, lifecycle and model bindings; delegates the document pane. */
import { mountWiki } from "../wiki/wiki.mjs";
import { wikiSlug } from "../wiki/wiki-markup.mjs";
import { mountWikiGraph } from "../wiki/wiki-graph.mjs";
import { mountLibrarySettings } from "./library-settings.mjs";
import { openLibraryCreate } from "./library-create.mjs";
import { enc } from "../shared/transport.mjs";
import { safeDate } from "../shared/ui.mjs";

const LIB = "/libraries/";
const libraryId = row => row?.resource_id ?? "";

export function createLibraries({ u, panel, context, state, name, start, task, active, viewSignal, refreshLibraries,
  showModels, showRetrieval, changeWikiArticle, markOverview, beginLibrary, mountDocuments, showDocument, write, confirm }) {
  const { el, t, button, field, api } = u;
  const icon = kind => el("span", "", { class: "kb-glyph", "data-glyph": kind, "aria-hidden": "true" });
  let query = "", sort = "recent", libraryFrame;

  function showOverview(history = true, replaceUrl = false) {
    const signal = start(history ? {} : null, false, replaceUrl);
    markOverview();
    libraryFrame = undefined;
    state.selected = "";
    const top = el("header", "", { class: "kb-header kb-library-header" });
    const intro = el("div", "", { class: "kb-library-intro" });
    const heading = el("h2", "");
    heading.append(icon("library"), el("span", t("Knowledge bases", "知识库")));
    intro.append(heading, el("p", t("Find and organize shared knowledge bases.", "查找与管理共享知识库。")));
    top.append(intro);

    const actions = el("div", "", { class: "kb-actions kb-library-actions" });
    const sortBox = el("div", "", { class: "kb-library-sort" });
    sortBox.append(icon("sort"));
    const sortLabel = t("Sort", "排序");
    const by = label => sortLabel + " · " + label;
    const order = field(sortBox, "library_sort", sortLabel, { kind: "select", value: sort, choices: [
      ["recent", by(t("Recently updated", "最近更新"))], ["asc", by(t("Name A → Z", "名称升序"))], ["desc", by(t("Name Z → A", "名称降序"))],
    ] });
    actions.append(sortBox);
    if (state.manager) {
      const add = button("", () => void editLibrary(null, add), { class: "kb-labeled-icon", "aria-label": t("New library", "新建知识库") });
      add.append(icon("add"), el("span", t("New library", "新建知识库")));
      const shortcut = (key, label, glyph, open) => {
        const link = button("", open, { class: "kb-labeled-icon", "data-kb-management-return": key, "aria-label": label });
        link.append(icon(glyph), el("span", label));
        return link;
      };
      actions.append(add,
        shortcut("models", t("Model management", "模型管理"), "library", showModels),
        shortcut("retrieval", t("Retrieval settings", "检索设置"), "sort", showRetrieval));
    }
    top.append(actions);

    const tools = el("div", "", { class: "kb-library-tools" });
    const resultCount = el("p", "", { class: "kb-library-result-count", role: "status" });
    const searchBox = el("div", "", { class: "kb-library-search" });
    searchBox.append(icon("search"));
    const search = field(searchBox, "library_search", t("Search knowledge bases", "搜索知识库"), {
      type: "search", value: query, placeholder: t("Search", "搜索"),
    });
    const refresh = button("", () => void task(async () => {
      const previousRole = state.manager;
      await refreshLibraries(signal);
      if (!active(signal)) return;
      if (previousRole !== state.manager) showOverview(false);
      else draw();
    }, signal), { class: "kb-icon-button", title: t("Refresh", "刷新"), "aria-label": t("Refresh", "刷新") });
    refresh.append(icon("refresh"));
    const toolActions = el("div", "", { class: "kb-library-tools-actions" });
    toolActions.append(searchBox, refresh);
    tools.append(resultCount, toolActions);

    const grid = el("ul", "", { class: "kb-library-grid", "aria-label": t("Knowledge bases", "知识库") });
    const section = el("section", "", { class: "kb-library-catalog", "aria-label": t("Shared knowledge bases", "共享知识库") });
    const empty = el("div", "", { class: "kb-library-empty" });
    const emptyText = el("strong", "");
    const emptyIcon = icon("folder");
    const clearSearch = button(t("Clear search", "清除搜索"), () => {
      query = search.value = "";
      draw();
      search.focus?.();
    }, { class: "kb-library-clear-search" });
    empty.append(emptyIcon, emptyText, clearSearch);
    section.append(empty, grid);
    panel.append(top, tools, section);

    function draw() {
      // WeKnora's catalog matches each word against only the visible card metadata.
      const terms = query ? query.toLocaleLowerCase().split(/\s+/) : [];
      const rows = state.listing.filter(row => {
        if (!terms.length) return true;
        const description = typeof row.description === "string" ? row.description : "";
        const text = (name(row) + " " + description).toLocaleLowerCase();
        return terms.every(term => text.includes(term));
      });
      rows.sort((a, b) => {
        if (sort === "recent") {
          const first = Date.parse(a.updated_at ?? "") || 0;
          const second = Date.parse(b.updated_at ?? "") || 0;
          if (first !== second) return second - first;
        }
        return name(a).localeCompare(name(b), context.locale) * (sort === "desc" ? -1 : 1);
      });
      const count = new Intl.NumberFormat(context.locale).format(rows.length);
      resultCount.textContent = query ? t(count + " matching libraries", count + " 个匹配知识库") : t("All ", "全部 ") + count;
      empty.hidden = rows.length > 0;
      clearSearch.hidden = empty.hidden || !query;
      emptyIcon.setAttribute("data-glyph", query ? "search" : "folder");
      emptyText.textContent = query ? t("No matching knowledge bases.", "没有匹配的知识库。") :
        t("No knowledge bases are available.", "暂无可用知识库。");
      grid.replaceChildren();
      for (const [index, row] of rows.entries()) {
        const card = el("li", "");
        const title = name(row);
        const count = Number.isInteger(row.document_count) && row.document_count >= 0
          ? t("Documents: ", "文档：") + row.document_count : "";
        const updated = safeDate(row.updated_at, context.locale);
        const metaId = "df-kb-card-meta-" + index;
        const enter = button("", () => showLibrary(libraryId(row)), {
          class: "kb-card-entry", "aria-label": title, "aria-describedby": metaId, title,
        });
        const header = el("span", "", { class: "kb-card-head" });
        const mark = el("span", "", { class: "kb-card-icon" });
        mark.append(icon("folder"));
        header.append(mark, el("span", title, { class: "kb-card-title" }));
        const meta = el("span", "", { class: "kb-card-meta", id: metaId });
        meta.append(el("span", row.description || t("No description", "暂无描述"), { class: "kb-card-description" }));
        const footer = el("span", "", { class: "kb-card-footer" });
        if (count) {
          const countChip = el("span", "", { class: "kb-card-count" });
          countChip.setAttribute("title", count);
          countChip.append(icon("document"), el("span", count, { class: "kb-library-sr-only" }),
            el("span", new Intl.NumberFormat(context.locale).format(row.document_count), { "aria-hidden": "true" }));
          footer.append(countChip);
        }
        if (updated) footer.append(el("small", t("Updated: ", "更新于：") + updated, { class: "kb-library-sr-only" }));
        footer.hidden = !count && !updated;
        meta.append(footer);
        enter.append(header, meta);
        card.append(enter);
        if (state.manager) {
          card.setAttribute("class", "kb-card-managed");
          const menu = el("details", "", { class: "kb-library-menu kb-library-card-menu" });
          const more = el("summary", "⋯", {
            "aria-label": t("Knowledge base actions: ", "知识库操作：") + title,
            title: t("Knowledge base actions", "知识库操作"),
          });
          const options = el("div", "", { class: "kb-library-menu-items" });
          options.append(button(t("Library settings", "库设置"), () => showLibrary(libraryId(row), "settings"), {
            "aria-label": t("Library settings: ", "库设置：") + title,
          }));
          menu.append(more, options);
          card.append(menu);
        }
        grid.append(card);
      }
    }
    u.listen(search, "input", () => { query = search.value.trim(); draw(); }, signal);
    u.listen(order, "change", () => { sort = order.value; draw(); }, signal);
    draw();
  }

  function createLibraryFrame(id, row) {
    const heading = el("h2", name(row), { "aria-current": "page", title: name(row) });
    const nav = el("nav", "", { "aria-label": t("Knowledge base sections", "知识库分区"), class: "kb-library-section-switch" });
    const workspace = el("section", "", { "aria-label": t("Knowledge base content", "知识库内容") });
    const breadcrumb = el("nav", "", { class: "kb-library-breadcrumb", "aria-label": t("Breadcrumb", "面包屑") });
    const back = button("", () => showOverview(), { class: "kb-breadcrumb-button", "aria-label": t("Back to knowledge bases", "返回知识库") });
    back.append(el("span", t("Knowledge bases", "知识库")));
    breadcrumb.append(back, icon("arrow"), heading);
    const infoLabel = t("About this knowledge base", "知识库说明");
    const info = el("details", "", { class: "kb-library-about" });
    const caption = el("summary", "", { "aria-label": infoLabel, title: infoLabel });
    caption.append(icon("help"));
    const desc = el("p", "", { class: "kb-library-about-text" });
    info.append(caption, desc);
    const actions = el("div", "", { class: "kb-library-context-actions" });
    actions.append(info);
    const frame = { id, workspace, detail: null, previousContent: { tab: "documents", target: "" } };
    for (const [key, label, glyph] of [
      ["documents", t("Documents", "文档"), "document"],
      ["wiki", t("Wiki", "Wiki"), "book"],
      ["graph", t("Wiki graph", "Wiki 图谱"), "graph"],
    ]) {
      const labelText = key === "graph" ? t("Graph", "图谱") : label;
      const control = button("", () => { if (frame.tab !== key) showLibrary(id, key); }, {
        "aria-label": label, "aria-current": "false",
      });
      control.append(icon(glyph), el("span", labelText));
      (frame.tabs ??= new Map()).set(key, control);
    }
    let settingsButton;
    if (state.manager) {
      const settingsLabel = t("Library settings", "库设置");
      settingsButton = button("", () => showLibrary(id, "settings"), {
        class: "kb-library-context-icon", title: settingsLabel, "aria-label": settingsLabel, "aria-current": "false",
      });
      settingsButton.append(icon("settings"));
      actions.append(settingsButton);
    }
    const rowbar = el("div", "", { class: "kb-library-pathbar" });
    const divider = icon("arrow");
    divider.setAttribute("class", "kb-glyph kb-library-section-chevron");
    rowbar.append(breadcrumb, divider, nav, actions);
    const header = el("header", "", { class: "kb-library-detail-shell" });
    header.append(rowbar);
    function showIdentity(model) {
      heading.textContent = name(model);
      heading.setAttribute("title", name(model));
      desc.textContent = model?.description ?? "";
      info.hidden = !desc.textContent.trim();
    }
    function showTabs(tab) {
      const hasWiki = frame.detail?.indexing_strategy?.wiki_enabled === true;
      const visible = hasWiki ? [...frame.tabs.values()] : [frame.tabs.get("documents")];
      if (nav.children.length !== visible.length) nav.replaceChildren(...visible);
      for (const [key, control] of frame.tabs) control.setAttribute("aria-current", tab === key ? "page" : "false");
      settingsButton?.setAttribute("aria-current", tab === "settings" ? "page" : "false");
    }
    showIdentity(row);
    return Object.assign(frame, { header, showIdentity, showTabs, settingsButton });
  }

  function showLibrary(id, tab = "documents", history = true, wikiTarget = "", settingsView = {}) {
    const same = libraryFrame?.id === id && [...panel.children].includes(libraryFrame.header);
    beginLibrary(id);
    const signal = start(history ? { kb: id, tab, wikiPage: tab === "wiki" && wikiSlug(wikiTarget) ? wikiTarget : "" } : null, same, settingsView.replaceUrl === true);
    const row = state.listing.find(item => libraryId(item) === id);
    const liPath = LIB + enc(id);
    const frame = same ? libraryFrame : createLibraryFrame(id, row);
    libraryFrame = frame;
    if (!same) panel.append(frame.header, frame.workspace);
    const { workspace } = frame;
    workspace.replaceChildren();
    frame.tab = tab;
    if (tab !== "settings") frame.previousContent = { tab, target: wikiTarget };
    frame.showTabs(tab);

    function drawView() {
      if (!active(signal)) return;
      if (tab === "settings" && state.manager) {
        const returnTo = () => {
          const previous = frame.previousContent;
          showLibrary(id, previous.tab, true, previous.target, { replaceUrl: true });
          frame.settingsButton?.focus?.();
        };
        return settings(workspace, { ...row, ...frame.detail }, id, signal, settingsView, updated => {
          frame.detail = { ...frame.detail, ...updated };
          frame.showIdentity(frame.detail);
        }, returnTo);
      }
      if (tab !== "wiki" && tab !== "graph") return;
      if (frame.detail?.indexing_strategy?.wiki_enabled !== true) {
        // An old deep link may outlive a disabled Wiki strategy. Keep it in
        // this library, select Documents, and do not request Wiki routes.
        showLibrary(id, "documents", true, "", { replaceUrl: true });
        return;
      }
      const path = liPath + "/wiki";
      if (tab === "wiki")
        mountWiki(workspace, u, { path, signal, manager: state.manager, write, confirm, initialSlug: wikiTarget,
          onNavigate: slug => {
            if (!active(signal)) return;
            frame.previousContent.target = slug;
            changeWikiArticle(id, slug, signal);
          },
          showDocument: (doc, trigger) => showDocument(id, doc, trigger),
          showGraph: slug => showLibrary(id, "graph", true, slug),
        });
      else mountWikiGraph(workspace, u, path, signal, slug => showLibrary(id, "wiki", true, slug), wikiTarget, { manager: state.manager });
    }

    if (tab === "documents") mountDocuments(workspace, id, row, signal);
    // Do not briefly remove known tabs or refetch their flags on Wiki ↔ Graph.
    // The settings route refreshes current bindings/counts before editing.
    if (frame.detail && tab !== "settings") {
      drawView();
      return;
    }
    if (tab !== "documents") workspace.append(el("p", t("Loading knowledge base…", "正在读取知识库…"), { role: "status" }));
    void task(async () => {
      const detail = await api(liPath, { signal });
      if (!active(signal) || libraryFrame !== frame) return;
      frame.detail = detail;
      frame.showIdentity(detail);
      frame.showTabs(tab);
      if (tab !== "documents") workspace.replaceChildren();
      await drawView();
    }, signal);
  }

  function editLibrary(row, trigger, onSaved) {
    if (!row) return openLibraryCreate(u, trigger, (dialog, data) =>
      write(dialog, "/libraries", { method: "POST", data }, result => {
        const signal = viewSignal();
        void task(async () => {
          await refreshLibraries(signal);
          if (!active(signal)) return;
          const id = libraryId(result);
          if (id && state.listing.some(item => libraryId(item) === id)) showLibrary(id);
          else showOverview();
        }, signal);
      }));
    const dialog = u.dialog(t("Edit library", "编辑知识库"), trigger, "kb-modal");
    const form = dialog.form(t("Save", "保存"), () =>
      write(dialog, LIB + enc(libraryId(row)), {
        method: "PUT", data: { name: title.value.trim(), description: desc.value.trim() },
      }, onSaved));
    const title = field(form.form, "name", t("Library name", "知识库名称"), {
      required: "", maxlength: "200", value: name(row), placeholder: t("Enter a library name", "请输入知识库名称"),
    });
    const desc = field(form.form, "description", t("Description", "知识库描述"), {
      kind: "textarea", maxlength: "2000", value: row.description ?? "", placeholder: t("Optional", "选填"),
    });
    form.finish();
  }
  function settings(workspace, row, id, signal, { initialSection, focusInitial }, updateHeading, onClose) {
    const path = LIB + enc(id);
    const validReadback = value => libraryId(value) === id
      && typeof value?.name === "string" && !!value.name.trim() && typeof value.description === "string";
    let observed = row;
    return mountLibrarySettings(workspace, u, {
      row, path, signal, active, write, confirm, initialSection, focusInitial, onClose,
      onReload: section => showLibrary(id, "settings", false, "", { initialSection: section, focusInitial: true }),
      onEdit: (trigger, refreshFacts) => void editLibrary(observed, trigger, result => {
        void task(async () => {
          const reading = validReadback(result) ? result : await api(path, { signal });
          if (!active(signal)) return;
          if (!validReadback(reading)) throw new Error("Missing library metadata readback");
          const change = { title: reading.name, name: reading.name, description: reading.description };
          observed = { ...observed, ...change };
          state.listing = state.listing.map(item => libraryId(item) === id ? { ...item, ...change } : item);
          updateHeading(observed);
          refreshFacts?.(observed);
        }, signal);
      }),
      onDelete: trigger => confirm(t("Delete library", "删除知识库"),
        t("This removes the library and its documents.", "此操作将删除知识库及其文档。"),
        trigger, dialog => write(dialog, path + "?confirm_name=" + enc(name(observed)), { method: "DELETE" }, () => {
          state.listing = state.listing.filter(item => libraryId(item) !== id);
          showOverview();
        }), name(observed)),
    });
  }

  return { showOverview, showLibrary };
}
