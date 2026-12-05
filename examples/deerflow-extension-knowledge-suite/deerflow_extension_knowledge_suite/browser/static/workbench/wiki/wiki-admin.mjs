/** W06–W09 administrator controls. All writes need a deliberate submit; destructive
 * and maintenance writes use separate confirmations. No optimistic upstream state. */
import { enc } from "../shared/transport.mjs";
import { wikiMarkdown, wikiSlug } from "./wiki-markup.mjs";

const rows = (data, key) => Array.isArray(data?.[key]) ? data[key] : [];
export const opaqueWikiId = id => typeof id === "string" && /^[A-Za-z0-9_-]{1,160}$/.test(id);
const types = ["concept", "entity", "summary", "index", "synthesis", "comparison"];

/** A bounded line diff. Use text nodes; never render markup in a comparison. */
function textDiff(older, newer) {
  const clip = value => value.slice(0, 24000).split(/\r?\n/);
  const oldLines = clip(older), newLines = clip(newer);
  const a = oldLines.slice(0, 160), b = newLines.slice(0, 160);
  const grid = Array.from({ length:a.length+1 }, () => new Uint16Array(b.length+1));
  for (let i=a.length-1; i>=0; i--) for (let j=b.length-1; j>=0; j--) {
    grid[i][j] = a[i] === b[j] ? grid[i+1][j+1]+1 : Math.max(grid[i+1][j],grid[i][j+1]);
  }
  const lines = [];
  let i=0,j=0;
  while (i<a.length || j<b.length) {
    if (i<a.length && j<b.length && a[i] === b[j]) { lines.push(["same",a[i]]); i++; j++; }
    else if (i<a.length && (j>=b.length || grid[i+1][j] >= grid[i][j+1])) lines.push(["removed",a[i++]]);
    else lines.push(["added",b[j++]]);
  }
  return { lines, truncated:older.length > 24000 || newer.length > 24000 || oldLines.length > 160 || newLines.length > 160 };
}

export function wikiAdministrator({ u, path, write, confirm, showPage, refreshDirectory }) {
  const { el, t, button, field, api } = u;
  const typeLabel = type => ({
    concept: t("Concept", "概念"), entity: t("Entity", "实体"), summary: t("Summary", "摘要"),
    index: t("Index", "索引"), synthesis: t("Synthesis", "综合"), comparison: t("Comparison", "比较"),
  })[type] ?? type;
  function pageForm(page, folder, trigger) {
    const slug = wikiSlug(page?.slug);
    const edit = !!page;
    const dialog = u.dialog(edit ? t("Edit Wiki page", "编辑 Wiki 页面") : t("New Wiki page", "新建 Wiki 页面"), trigger);
    if (edit && (!slug || !Number.isSafeInteger(page.version) || page.version < 1)) {
      dialog.panel.append(el("p", t("The saved version is unavailable. Reload the page before editing.", "无法读取已保存版本，请重新加载后再编辑。")));
      return;
    }
    dialog.panel.append(el("p", t("Publishing makes this page visible to library users.", "发布后，使用该知识库的用户即可查看此页面。"), { class: "kb-muted" }));
    let stale = false;
    const canEditBody = !edit || page.content_editable !== false;
    if (!canEditBody) dialog.panel.append(el("p", t(
      "This body contains protected or unavailable content. To avoid losing it, edit the body in WeKnora; this form can still update the page metadata.",
      "正文含受保护或不可用的内容。为防止丢失，请到 WeKnora 编辑正文；此表单仍可更新页面资料。",
    ), { class: "kb-muted" }));
    const form = dialog.form(t("Publish page", "发布页面"), async submit => {
      const id = edit ? page.slug : slugField.value.trim();
      if (stale) {
        submit.disabled = true;
        dialog.error.textContent = t("Reload the saved version before submitting another edit.", "再次提交前请先重新加载已保存版本。");
        return;
      }
      const text = { title: title.value.trim(), summary: summary.value.trim(), page_type: type.value };
      const bodyChanged = canEditBody && (!edit || content.value !== (page?.content ?? ""));
      if (!text.title || (bodyChanged && !content.value.trim()) || !types.includes(text.page_type) || !wikiSlug(id)) {
        dialog.error.textContent = t("Provide a title, body, and valid page path.", "请填写标题、正文及有效的页面路径。");
        submit.disabled = false;
        return;
      }
      const data = { status: "published" };
      if (bodyChanged) data.content = content.value;
      if (edit) {
        for (const [key, value] of Object.entries(text)) if (value !== (page[key] ?? "")) data[key] = value;
        data.version = page.version;
      } else {
        Object.assign(data, text, { slug: id });
        if (opaqueWikiId(folder?.id)) data.folder_id = folder.id;
      }
      try {
        await write(dialog, path + (edit ? "/pages/" + slug : "/pages"), { method: edit ? "PUT" : "POST", data },
          result => showPage(wikiSlug(result?.slug) ? result.slug : id));
      } catch (cause) {
        if (!edit || ![409, 412].includes(cause.status)) throw cause;
        stale = true;
        dialog.error.textContent = t("The saved Wiki page changed. Your draft is still here. Copy changes you want to keep, then reload the saved page.",
          "已保存页面发生变化，当前草稿仍保留。请先复制需要保留的内容，再重新加载已保存页面。");
        const reconcile = el("div", "", { class: "kb-content-stack" });
        const reload = button(t("Reload saved page", "重新加载已保存页面"), () => {
          reconcile.replaceChildren(el("p", t("Discard this unsaved draft and load the saved page?", "放弃此未保存草稿并重新加载页面？")),
            button(t("Discard draft and reload", "放弃草稿并重新加载"), () => { dialog.close(); showPage(id); }, { class: "kb-danger" }),
            button(t("Keep editing draft", "保留当前草稿"), () => reconcile.replaceChildren(reload)));
        });
        reconcile.append(reload);
        dialog.panel.append(reconcile);
      }
    });
    const slugField = edit ? null : field(form.form, "wiki_slug", t("Page path (for example concept/retrieval)", "页面路径（例如 concept/retrieval）"), { required: "", maxlength: "240" });
    const title = field(form.form, "wiki_title", t("Title", "标题"), { required: "", value: page?.title ?? "", maxlength: "200" });
    const type = field(form.form, "wiki_page_type", t("Page type", "页面类型"), { kind: "select", value: page?.page_type ?? "concept",
      choices: types.map(type => [type, typeLabel(type)]) });
    const summary = field(form.form, "wiki_summary", t("Summary", "摘要"), { value: page?.summary ?? "", maxlength: "2000" });
    const content = field(form.form, "wiki_content", t("Markdown body", "Markdown 正文"), { kind: "textarea", ...(!canEditBody ? { readonly: "" } : !edit ? { required: "" } : {}), rows: "15",
      value: page?.content ?? "", maxlength: "200000" });
    form.finish();
  }

  function foldersPicker(dialog, form, choices, validate = () => true) {
    const current = el("p", "", { role: "status" });
    const entries = el("div", "", { class: "kb-content-stack" });
    const crumbs = el("div", "", { class: "kb-actions", "aria-label": t("Destination folder path", "目标目录路径") });
    let stack = [], request;
    async function load(next) {
      request?.abort();
      const operation = request = new AbortController();
      const signal = AbortSignal.any([operation.signal, dialog.signal]);
      stack = next;
      const destination = stack.at(-1);
      choices.id = destination?.id ?? "";
      choices.ready = true;
      crumbs.replaceChildren(button(t("Wiki root", "Wiki 根目录"), () => void load([])));
      stack.forEach((folder, index) => crumbs.append(button(folder.name || folder.id, () => void load(stack.slice(0, index + 1)))));
      current.textContent = t("Loading child folders…", "正在加载子目录…");
      entries.replaceChildren();
      try {
        const data = await api(path + "/folders" + (destination ? "?parent_id=" + enc(destination.id) : ""), { signal });
        if (signal.aborted) return;
        current.textContent = "";
        for (const folder of rows(data, "folders").slice(0, 120)) {
          if (!opaqueWikiId(folder?.id) || !validate(folder) || stack.some(item => item.id === folder.id)) continue;
          entries.append(button(folder.name || folder.id, () => void load([...stack, folder]), { class: "kb-content-inline-link" }));
        }
        if (!entries.children.length) current.textContent = t("No child folders.", "没有子目录。");
      } catch (cause) {
        if (signal.aborted) return;
        current.textContent = u.errorText(cause);
        entries.append(button(t("Retry folders", "重试目录"), () => void load(stack)));
      }
    }
    form.append(crumbs, current, entries);
    void load([]);
  }

  function movePage(page, trigger) {
    const moving = { id: "", ready: false };
    const dialog = u.dialog(t("Move Wiki page", "移动 Wiki 页面"), trigger);
    dialog.panel.append(el("p", t("Choose the destination. The root is selected initially.", "选择目标目录。初始选择为根目录。")));
    const form = dialog.form(t("Move to selected folder", "移到所选目录"), submit => {
      if (!moving.ready) { submit.disabled = false; return; }
      return write(dialog, path + "/move-page", { method: "PUT", data: { slug: page.slug, folder_id: moving.id } }, () => showPage(page.slug));
    });
    foldersPicker(dialog, form.form, moving);
    form.finish();
  }

  function editFolder(folder, parent, trigger) {
    const current = folder?.id;
    const dialog = u.dialog(folder ? t("Edit folder", "编辑目录") : t("New Wiki folder", "新建 Wiki 目录"), trigger);
    const selected = { id: "", ready: false };
    const form = dialog.form(t("Save folder", "保存目录"), submit => {
      const data = { name: name.value.trim() };
      if (!data.name || /[\\/]/.test(data.name) || (move?.checked && !selected.ready)) {
        submit.disabled = false;
        dialog.error.textContent = t("Enter a folder name without slashes and choose any new parent.", "请输入不含斜杠的目录名称，并选择新父目录（如需）。");
        return;
      }
      if (!folder) data.parent_id = parent?.id ?? "";
      if (move?.checked) { data.parent_id = selected.id; data.move_parent = true; }
      return write(dialog, path + "/folders" + (folder ? "/" + enc(current) : ""), { method: folder ? "PUT" : "POST", data }, refreshDirectory);
    });
    const name = field(form.form, "wiki_folder_name", t("Folder name", "目录名称"), { required: "", value: folder?.name ?? "", maxlength: "255" });
    const move = folder ? field(form.form, "wiki_folder_move", t("Change parent folder", "更换父目录"), { type: "checkbox" }) : null;
    if (move) {
      const picker = el("div", "", { class: "kb-content-stack" });
      picker.hidden = true;
      u.listen(move, "change", () => {
        picker.hidden = !move.checked;
        if (move.checked && !selected.ready) foldersPicker(dialog, picker, selected, row => row.id !== current);
      }, dialog.signal);
      form.form.append(picker);
    }
    form.finish();
  }

  function deleteFolder(folder, trigger) {
    confirm(t("Delete Wiki folder", "删除 Wiki 目录"), t("Delete this folder? WeKnora decides whether it can be removed.", "删除此目录？是否可删除由 WeKnora 判定。"),
      trigger, dialog => write(dialog, path + "/folders/" + enc(folder.id), { method: "DELETE" }, refreshDirectory));
  }

  function revisions(page, trigger) {
    const revisionPath = path + "/revisions/" + wikiSlug(page.slug);
    const dialog = u.dialog(t("Version history", "版本历史"), trigger);
    const frame = el("div", "", { class: "kb-wiki-revisions" });
    const versions = el("aside", "", { class: "kb-content-stack", "aria-label": t("Saved versions", "已保存版本") });
    const snapshot = el("div", "", { class: "kb-wiki-revision-snapshot" });
    const choices = new Map();
    let requested, currentVersion;
    frame.append(versions, snapshot);
    dialog.panel.append(frame);
    snapshot.append(el("p", t("Select a saved version.", "选择已保存版本。"), { class:"kb-muted" }));

    function renderSnapshot(version, data, diff = false) {
      const head = el("header", "", { class:"kb-content-stack" });
      head.append(el("h3", t("Version ", "版本 ") + version));
      const actions = el("div", "", { class:"kb-actions" });
      const body = el("div");
      const canCompare = currentVersion === page.version && page.content_editable !== false && data.content_editable !== false &&
        typeof page.content === "string" && typeof data?.content === "string";
      if (canCompare) actions.append(button(diff ? t("View saved version", "查看历史正文") : t("Compare with current", "与当前版本比较"),
        () => renderSnapshot(version, data, !diff)));
      if (version !== currentVersion) {
        const restore = button(t("Restore this version", "恢复此版本"), () =>
          confirm(t("Restore this version", "恢复此版本"), t("Replace the current Wiki page with this saved version?", "用此历史版本替换当前 Wiki 页面？"),
            trigger, confirmation => write(confirmation, path + "/revert", { method: "POST", data: { slug: page.slug, version, confirm: true } },
              () => showPage(page.slug))), { class: "kb-danger" });
        actions.append(restore);
      }
      head.append(actions);
      if (diff && canCompare) {
        const diffView = el("pre", "", { class:"kb-wiki-revision-diff", "aria-label":t("Changes from saved to current", "从历史版到当前版的差异") });
        const { lines, truncated } = textDiff(data.content, page.content);
        for (const [kind,line] of lines) {
          const marker = {same:"  ",added:"+ ",removed:"- "}[kind];
          diffView.append(el("span", marker+line+"\n", { "data-change":kind }));
        }
        body.append(diffView);
        if (truncated) body.append(el("p",t("Only the beginning of both versions was compared.", "仅比较了两个版本的开头部分。"), { role:"status",class:"kb-muted" }));
      } else if (typeof data?.content === "string") {
        body.append(wikiMarkdown(u, data.content));
      } else {
        body.append(el("p", t("Saved content is unavailable.", "历史正文不可用。"), { class:"kb-muted" }));
      }
      snapshot.replaceChildren(head,body);
    }
    async function loadVersion(version) {
      requested?.abort();
      const controller = requested = new AbortController();
      const signal = AbortSignal.any([dialog.signal, controller.signal]);
      for (const [key,entry] of choices) entry.setAttribute("aria-pressed", String(key === version));
      snapshot.replaceChildren(el("p", t("Loading saved version…", "正在加载历史版本…"), { role:"status" }));
      try {
        const data = await api(revisionPath + "?version=" + version, { signal });
        if (signal.aborted) return;
        if (data?.version !== version || (data?.slug && data.slug !== page.slug)) {
          snapshot.replaceChildren(el("p", t("Saved version is unavailable.", "历史版本不可用。"), { role:"status" }));
          return;
        }
        renderSnapshot(version,data);
      } catch (cause) { if (!signal.aborted) snapshot.replaceChildren(el("p", u.errorText(cause), { role: "alert" })); }
    }
    void dialog.run(async () => {
      const data = await api(revisionPath, { signal: dialog.signal });
      if (dialog.signal.aborted) return;
      if (Number.isSafeInteger(data.current_version) && data.current_version > 0) {
        currentVersion = data.current_version;
        versions.append(el("p", t("Current version: ", "当前版本：")+currentVersion, { class:"kb-muted" }));
      }
      const entries = rows(data, "revisions").filter(row => Number.isSafeInteger(row?.version) && row.version > 0).sort((a,b) => b.version-a.version);
      if (!entries.length) versions.append(el("p", t("No older versions were returned.", "暂无历史版本。")));
      for (const row of entries.slice(0,100)) {
        if (choices.has(row.version)) continue;
        const entry = el("div", "", { class: "kb-content-stack kb-wiki-revision-entry" });
        const pick = button(t("Version ", "版本 ") + row.version, () => void loadVersion(row.version), { class:"kb-content-inline-link", "aria-pressed":"false" });
        choices.set(row.version,pick);
        entry.append(pick);
        if (typeof row.edited_at === "string" && Number.isFinite(Date.parse(row.edited_at)))
          entry.append(el("time",new Date(row.edited_at).toLocaleDateString(), {datetime:row.edited_at, class:"kb-muted" }));
        if (row.summary) entry.append(el("small", row.summary, { class:"kb-muted" }));
        versions.append(entry);
      }
    });
  }

  function maintenance(trigger, initial = "lint", outcome = "") {
    const dialog = u.dialog(t("Wiki maintenance", "Wiki 维护"), trigger);
    const controls = el("div", "", { class: "kb-actions", "aria-label": t("Read-only inspections", "只读检查") });
    const status = el("p", outcome, { role: "status" });
    const view = el("div", "", { class: "kb-content-stack" });
    const writes = el("section", "", { class: "kb-content-pane kb-wiki-maintenance-writes" });
    writes.append(el("h3",t("Repair actions","修复操作")),el("p",t("These actions change the current library. Each requires confirmation.", "这些操作会修改当前知识库，每项均需确认。"), { class:"kb-muted" }));
    const writeControls = el("div", "", { class: "kb-actions" });
    writes.append(writeControls);
    let current;
    dialog.panel.append(controls, status, view, writes);
    const loadLint = button(t("Run read-only lint", "运行只读巡检"), () => void inspect("lint"));
    const loadIssues = button(t("Tracked issues", "已记录问题"), () => void inspect("issues"));
    controls.append(loadLint, loadIssues);
    for (const [id, label, text] of [
      ["rebuild-links", t("Rebuild links", "重建链接"), t("Rebuild the Wiki link index for this library?", "对当前库重建 Wiki 链接索引？")],
      ["auto-fix", t("Auto-fix Wiki issues", "自动修复 Wiki 问题"), t("Apply automatic fixes to this library's Wiki pages?", "对当前库的 Wiki 页面执行自动修复？")],
    ]) {
      const action = button(label, () => confirm(label, text, trigger,
        approval => write(approval, path + "/" + id, { method: "POST", data: { confirm: true } }, () =>
          maintenance(trigger, "lint", t("Maintenance action completed.", "维护操作已完成。")))), { class: "kb-danger" });
      writeControls.append(action);
    }
    async function inspect(kind) {
      loadLint.setAttribute("aria-pressed", String(kind === "lint"));
      loadIssues.setAttribute("aria-pressed", String(kind === "issues"));
      current?.abort();
      const controller = current = new AbortController();
      const signal = AbortSignal.any([dialog.signal, controller.signal]);
      view.replaceChildren(el("p", t("Loading Wiki issues…", "正在加载 Wiki 问题…")));
      try {
        const data = await api(path + "/" + kind, { signal });
        if (signal.aborted) return;
        view.replaceChildren(el("h3",kind === "lint" ? t("Read-only lint findings","只读巡检结果") : t("Tracked issues","已记录问题")));
        if (kind === "lint" && Number.isFinite(data?.health_score))
          view.append(el("p", t("Health score: ", "健康度：") + data.health_score));
        const issues = rows(data, "issues");
        if (!issues.length) view.append(el("p", t("No issues were returned.", "未返回问题。")));
        for (const item of issues.slice(0, 150)) {
          const issue = el("article", "", { class: "kb-content-pane" });
          issue.append(el("h3", item.description || item.issue_type || item.type || t("Wiki issue", "Wiki 问题")));
          const detail = [item.page_slug || item.slug, item.target_slug, item.severity, item.status].filter(value => typeof value === "string" && value);
          if (detail.length) issue.append(el("p", detail.join(" · "), { class: "kb-muted" }));
          if (kind === "issues" && opaqueWikiId(item.id)) {
            const select = field(issue, "wiki_issue_status", t("Issue status", "问题状态"), { kind: "select", value: item.status ?? "pending", choices: [
              ["pending", t("Pending", "待处理")], ["ignored", t("Ignored", "已忽略")], ["resolved", t("Resolved", "已解决")],
            ] });
            issue.append(button(t("Update issue status", "更新问题状态"), () => {
              if (!["pending", "ignored", "resolved"].includes(select.value) || select.value === item.status) return;
              confirm(t("Update issue status", "更新问题状态"), t("Update this tracked Wiki issue?", "更新此 Wiki 问题状态？"), trigger,
                approval => write(approval, path + "/issues/" + enc(item.id) + "/status", { method: "PUT", data: { status: select.value } },
                  () => maintenance(trigger, "issues", t("Issue status updated.", "问题状态已更新。"))));
            }));
          }
          view.append(issue);
        }
      } catch (cause) { if (!signal.aborted) view.replaceChildren(el("p", u.errorText(cause), { role: "alert" })); }
    }
    void inspect(initial);
  }

  function pageActions(page, container) {
    for (const [label, action] of [
      [t("Edit Wiki page", "编辑 Wiki 页面"), trigger => pageForm(page, undefined, trigger)],
      [t("Version history", "版本历史"), trigger => revisions(page, trigger)],
      [t("Move Wiki page", "移动 Wiki 页面"), trigger => movePage(page, trigger)],
      [t("Delete Wiki page", "删除 Wiki 页面"), trigger =>
        confirm(t("Delete Wiki page", "删除 Wiki 页面"), t("Permanently delete this Wiki page?", "永久删除此 Wiki 页面？"), trigger,
          dialog => write(dialog, path + "/pages/" + wikiSlug(page.slug), { method: "DELETE" }, () => refreshDirectory({ removed:page.slug })))],
    ]) {
      const trigger = button(label, () => action(trigger));
      container.append(trigger);
    }
  }
  return { pageForm, editFolder, deleteFolder, pageActions, maintenance };
}
