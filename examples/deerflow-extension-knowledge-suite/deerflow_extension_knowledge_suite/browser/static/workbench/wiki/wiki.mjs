/** W01/W02/W04/W05: library-local browse and view; admin mutations live separately. */
import { enc } from "../shared/transport.mjs";
import { opaqueWikiId, wikiAdministrator } from "./wiki-admin.mjs";
import { wikiMarkdown, wikiSlug } from "./wiki-markup.mjs";

const list = (data, key) => Array.isArray(data?.[key]) ? data[key] : [];
const knowledgeTypes = ["concept", "entity", "synthesis", "comparison"];
const indexOrder = ["summary", "entity", "concept", "synthesis", "comparison", "index"];
const displayableTotal = value => Number.isSafeInteger(value) && value >= 0;
const groupTypes = group => group === "summary" ? "summary" : group === "knowledge" ? knowledgeTypes.join(",") : "";

export function mountWiki(workspace, u, { path, signal, manager, write, confirm, initialSlug, onNavigate, showDocument, showGraph }) {
  const { el, t, field, button, listen, api } = u;
  const sidebar = el("aside", "", { class: "kb-wiki-sidebar", tabindex: "-1", "aria-label": t("Wiki directory", "Wiki 目录") });
  const body = el("section", "", { class: "kb-content-stack kb-wiki-reading", tabindex: "-1", "aria-label": t("Wiki pages", "Wiki 页面") });
  const layout = el("div", "", { class: "kb-wiki-layout", "data-pane": "directory" });
  const frame = el("section", "", { class:"kb-wiki-workspace", "aria-label":t("Library Wiki","库内 Wiki") });
  const actionBar = el("div", "", { class: "kb-actions kb-wiki-sidebar-actions", "aria-label":t("Wiki navigation and actions","Wiki 导航与操作") });
  const glyph = kind => el("span","",{class:"kb-glyph","data-glyph":kind,"aria-hidden":"true"});
  const iconAction = (label, kind, run) => {
    const control = button("", run, {class:"kb-wiki-icon", "aria-label":label,title:label});
    control.append(glyph(kind));
    return control;
  };
  const controls = el("form", "", { class: "kb-wiki-search" });
  const query = field(controls, "wiki_query", t("Search Wiki pages", "搜索 Wiki 页面"), { type: "search", maxlength: "200", placeholder:t("Search Wiki pages","搜索 Wiki 页面") });
  const directory = el("ul", "", { class: "kb-content-list", "aria-label": t("Subfolders", "子目录") });
  const pageList = el("div", "", { class: "kb-wiki-page-list", "aria-label": t("Wiki page results", "Wiki 页面结果") });
  const responsive = el("div", "", { class: "kb-wiki-mobile-nav", "aria-label": t("Wiki panes", "Wiki 面板") });
  const directoryTab = button(t("Directory", "目录"), () => displayPane("directory", true));
  const readerTab = button(t("Article", "正文"), () => displayPane("reader", true));
  responsive.append(directoryTab, readerTab);
  const searchButton=el("button","",{type:"submit",class:"kb-wiki-icon", "aria-label":t("Search","搜索"), title:t("Search","搜索")});
  searchButton.append(glyph("search"));
  const clearSearch = button("×", () => {
    query.value = "";
    search = "";
    clearSearch.hidden = true;
    refreshSidebar();
    query.focus?.();
  }, { class: "kb-wiki-icon", "aria-label":t("Clear Wiki search","清除 Wiki 搜索"), title:t("Clear Wiki search","清除 Wiki 搜索") });
  // The submit icon leads the field, as in the native Wiki directory.
  const fieldLabel=controls.children[0];
  controls.replaceChildren(searchButton,fieldLabel,clearSearch);
  clearSearch.hidden = true;
  frame.append(responsive,layout);
  workspace.append(frame);
  const directoryTitle=el("div","",{class:"kb-wiki-sidebar-heading"});

  const groups=el("div","",{class:"kb-wiki-page-groups"});
  groups.hidden=true;
  directoryTitle.append(groups,actionBar);
  const tree=el("div","",{class:"kb-wiki-directory-tree"});
  tree.append(directory);
  layout.append(sidebar, body);
  const readerTitle = (tag, value, attrs = {}) => el(tag, value, { ...attrs, tabindex:"-1",
    class:["kb-wiki-reader-focus",attrs.class].filter(Boolean).join(" ") });
  let readerTarget = body;

  let search = "", page = 1, reading, loadingDirectory, loadingPages, selected = "";
  let flat = false, group = "", indexAvailable = false, catalogRequest, catalog;
  const entries = new Map();
  const titles = new Map();
  const trail = [];
  let activeArticle;
  const linkTitle = slug => titles.get(slug) || slug.split("/").at(-1) || slug;
  function selectEntry(slug, entry, current) {
    const links = entries.get(slug) ?? new Set();
    links.add(entry);
    entries.set(slug,links);
    entry.setAttribute("aria-current", slug===selected ? "page" : "false");
    current.addEventListener("abort", () => {
      links.delete(entry);
      if (!links.size && entries.get(slug)===links) entries.delete(slug);
    }, {once:true});
  }
  function displayPane(pane, focus = false) {
    layout.setAttribute("data-pane", pane);
    directoryTab.setAttribute("aria-pressed", String(pane === "directory"));
    readerTab.setAttribute("aria-pressed", String(pane === "reader"));
    if (focus) (pane === "directory" ? sidebar : readerTarget)?.focus?.();
  }
  function setSelected(slug) {
    selected = slug;
    for (const [key, links] of entries) for (const entry of links)
      entry.setAttribute("aria-current", key === selected ? "page" : "false");
  }
  displayPane("directory");
  const visible = row => !!wikiSlug(row?.slug) && (manager || row.status === "published");
  // W04 is a derived, publication-filtered index; its safe DTO omits status.
  const visibleIndex = row => visible(row) || (!!wikiSlug(row?.slug) && row.status === undefined);
  const name = row => row.title || row.slug;
  const pageType = type => ({
    concept: t("Concept", "概念"), entity: t("Entity", "实体"), summary: t("Summary", "摘要"),
    synthesis: t("Synthesis", "综合"), comparison: t("Comparison", "比较"), index: t("Index", "索引"),
  })[type] || "";
  function refreshAfterWrite() {
    // A mutation can alter both the visible type counts and the folder tree.
    const updated=reloadCatalog();
    const refresh=()=>{ if (catalog===updated) refreshSidebar(page); };
    void updated.then(refresh,refresh);
  }
  const admin = manager ? wikiAdministrator({ u, path, write, confirm, showPage: slug => {
    refreshAfterWrite();
    return showPage(slug);
  }, refreshDirectory: ({ removed = "" } = {}) => {
    if (removed && selected === removed) {
      reading?.abort();
      setSelected("");
      activeArticle=undefined;
      trail.splice(0);
      onNavigate?.("");
      body.replaceChildren(el("p", t("Page removed.", "页面已删除。"), { role: "status" }));
      displayPane("directory");
    }
    refreshAfterWrite();
  } }) : null;
  const index = button("", () => void auxiliary("index"), { class:"kb-wiki-system-index", "aria-label":t("Wiki index","Wiki 索引"), "aria-current":"false" });
  index.append(glyph("wiki-index"),el("span",t("Index","索引")));
  const separator=el("hr","",{class:"kb-wiki-index-rule"});
  const modeGroup=el("div","",{class:"kb-wiki-view-mode",role:"group","aria-label":t("Directory view mode","目录视图模式")});
  const treeMode=iconAction(t("Tree view","树形视图"),"wiki-tree",()=>switchMode(false));
  const listMode=iconAction(t("Toggle Wiki outline","切换 Wiki 目录"),"wiki-list",()=>switchMode(true));
  listMode.setAttribute("title",t("List view","列表视图"));
  listMode.setAttribute("aria-description",t("Show the Wiki directory as a list.","以列表显示 Wiki 目录。"));
  modeGroup.append(treeMode,listMode);
  actionBar.append(modeGroup);
  function markMode() {
    treeMode.setAttribute("aria-pressed",String(!flat));
    listMode.setAttribute("aria-pressed",String(flat));
    if (addFolder) addFolder.disabled=flat;
  }
  function switchMode(next) {
    if (next===flat) return;
    flat=next;
    markMode();
    refreshSidebar();
  }
  let addFolder;
  index.hidden=separator.hidden=true;
  sidebar.append(controls,index,separator,directoryTitle,tree,pageList);

  function renderGroups(data) {
    const typed = new Map();
    for (const row of list(data,"groups")) {
      if (!indexOrder.includes(row?.type) || !displayableTotal(row.total) || typed.has(row.type)) {
        groups.replaceChildren();
        groups.hidden=true;
        group="";
        return;
      }
      typed.set(row.type,row.total);
    }
    const knowledge = knowledgeTypes.reduce((count,type)=>count+(typed.get(type) ?? 0),0);
    const available = [
      ["knowledge",t("Knowledge","知识"),knowledge],["summary",t("Summaries","摘要"),typed.get("summary")],
    ].filter(([, ,total]) => displayableTotal(total) && total>0);
    // Counts describe the admitted, unpaginated index; missing/empty groups
    // need neither placeholders nor numbers inferred from a partial page.
    if (!available.some(([key]) => key===group)) group=available[0]?.[0] ?? "";
    groups.replaceChildren();
    if (available.length) groups.setAttribute("aria-label",t("Wiki page groups","Wiki 页面分组"));
    const tabs = new Map();
    for (const [key,label,total] of available) {
      const control=button("",()=>{
        if (key===group) return;
        group=key;
        for (const [name,entry] of tabs) entry.setAttribute("aria-pressed",String(name===group));
        refreshSidebar();
      },{"aria-label":label+", "+total,"aria-pressed":String(key===group)});
      control.append(el("span",label),el("small",total));
      groups.append(control);
      tabs.set(key,control);
    }
    groups.hidden=!available.length;
  }
  function reloadCatalog() {
    catalogRequest?.abort();
    catalogRequest=new AbortController();
    const current=AbortSignal.any([signal,catalogRequest.signal]);
    catalog=api(path+"/index",{signal:current}).then(data=>{
      current.throwIfAborted();
      indexAvailable=list(data,"groups").some(bucket => list(bucket,"items").some(visibleIndex));
      for (const bucket of list(data,"groups")) rememberTitles(list(bucket,"items").filter(visibleIndex));
      renderGroups(data);
      syncSidebar();
      return data;
    },cause=>{
      if (!current.aborted && cause?.status===404) { indexAvailable=false; syncSidebar(); }
      throw cause;
    });
    return catalog;
  }
  if (admin) {
    addFolder=iconAction(t("New Wiki folder","新建 Wiki 目录"),"wiki-add-folder",()=>{
      if (!flat) admin.editFolder(undefined,undefined,addFolder);
    });
    const add=iconAction(t("New Wiki page","新建 Wiki 页面"),"wiki-add-page",()=>admin.pageForm(undefined,undefined,add));
    // Existing statistics and maintenance remain available without making the
    // directory band taller than the native single-row controls.
    const tools=el("details","",{class:"kb-wiki-tools"});
    const label=t("Wiki tools","Wiki 工具");
    const trigger=el("summary","",{"aria-label":label,title:label});
    trigger.append(glyph("wiki-more"));
    const actions=el("div","",{class:"kb-wiki-folder-actions"});
    actions.append(
      button(t("Wiki statistics","Wiki 统计"),()=>{ tools.open=false; void auxiliary("stats"); }),
      button(t("Wiki maintenance","Wiki 维护"),()=>{ tools.open=false; admin.maintenance(trigger); }),
    );
    tools.append(trigger,actions);
    actionBar.append(addFolder,add,tools);
  } else {
    actionBar.append(iconAction(t("Wiki statistics","Wiki 统计"),"wiki-stats",()=>void auxiliary("stats")));
  }
  markMode();


  function begin() {
    reading?.abort();
    reading = new AbortController();
    readerTarget = readerTitle("p",t("Loading Wiki…","正在加载 Wiki…"),{role:"status"});
    body.replaceChildren(readerTarget);
    return AbortSignal.any([signal, reading.signal]);
  }
  function failed(cause, request, retry, target = body) {
    if (request.aborted) return;
    const alert=readerTitle("p",u.errorText(cause),{role:"alert",class:"kb-error"});
    if (target===body) readerTarget=alert;
    target.replaceChildren(alert,button(t("Retry Wiki","重试 Wiki"),retry));
  }
  function rememberTitles(rows) {
    for (const row of rows) {
      if (wikiSlug(row?.slug) && typeof row.title==="string" && row.title.trim()) {
        if (titles.size>=1000 && !titles.has(row.slug)) titles.delete(titles.keys().next().value);
        titles.set(row.slug,row.title);
      }
    }
  }
  const articleGlyph = type => ({ entity:"wiki-entity", concept:"wiki-concept", summary:"wiki-index",
    synthesis:"book", comparison:"wiki-compare", index:"wiki-index" })[type] || "document";
  function listButton(row) {
    const link = button(name(row), () => void showPage(row.slug), { class: "kb-content-inline-link kb-wiki-entry", title:name(row) });
    link.append(glyph(articleGlyph(row.page_type)));
    return link;
  }

  function syncSidebar() {
    index.hidden=separator.hidden=!!search || !indexAvailable;
    directoryTitle.hidden=!!search;
    tree.hidden=!!search || flat;
    sidebar.setAttribute("data-directory-mode",search?"search":flat?"list":"tree");
  }

  function refreshSidebar(requestedPage = 1) {
    if (signal.aborted) return;
    syncSidebar();
    loadingDirectory?.abort();
    if (!search && !flat) {
      loadingDirectory = new AbortController();
      void loadFolders(directory,[],AbortSignal.any([signal,loadingDirectory.signal]));
    } else directory.replaceChildren();
    void showList(requestedPage);
  }

  function dateText(value) {
    if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}T/.test(value) || !Number.isFinite(Date.parse(value))) return "";
    return new Intl.DateTimeFormat(u.zh?"zh-CN":"en",{dateStyle:"medium"}).format(new Date(value));
  }

  // Folder branches load on demand, in the directory and authorization scope
  // that created them. Closing a branch aborts only that branch's reads.
  async function loadFolders(target,trail,current) {
    const folder=trail.at(-1);
    const params=new URLSearchParams();
    if (folder) params.set("parent_id",folder.id);
    if (!manager && groupTypes(group)) params.set("page_types",groupTypes(group));
    const to=path+"/folders"+(params.size?"?"+params:"");
    const loading=el("li",t("Loading folders…","正在加载目录…"),{role:"status",class:"kb-muted"});
    target.replaceChildren(loading);
    try {
      const data=await api(to,{signal:current});
      if (current.aborted) return;
      target.replaceChildren();
      const seen=new Set(trail.map(item=>item.id));
      const rows=list(data,"folders");
      function appendFolders(offset) {
        for (const row of rows.slice(offset,offset+100)) {
          if (!opaqueWikiId(row?.id) || seen.has(row.id)) continue;
          seen.add(row.id);
          const item=el("li","",{class:"kb-wiki-folder"});
          const bar=el("div","",{class:"kb-wiki-folder-bar"});
          const branch=el("div","",{class:"kb-wiki-folder-branch"});
          branch.hidden=true;
          const nextTrail=[...trail,row];
          let branchRequest;
          const entry=button(row.name || row.id,()=>{
            const opening=branch.hidden;
            branch.hidden=!opening;
            entry.setAttribute("aria-expanded",String(opening));
            branchRequest?.abort();
            if (!opening) return;
            branchRequest=new AbortController();
            const partial=AbortSignal.any([current,branchRequest.signal]);
            const childFolders=el("ul","",{class:"kb-content-list","aria-label":t("Subfolders","子目录")});
            const childPages=el("div","",{class:"kb-wiki-folder-articles","aria-label":t("Wiki page results","Wiki 页面结果")});
            branch.replaceChildren(childFolders,childPages);
            if (row.has_children!==false) void loadFolders(childFolders,nextTrail,partial);
            let childRequest;
            const loadChildPage=requested=>{
              childRequest?.abort();
              childRequest=new AbortController();
              void browsePages(childPages,requested,AbortSignal.any([partial,childRequest.signal]),{folder:row,replacePage:loadChildPage});
            };
            loadChildPage(1);
          },{class:"kb-content-inline-link kb-wiki-entry","aria-expanded":"false","aria-label":row.name || row.id,title:row.name || row.id});
          entry.append(glyph("wiki-folder-toggle"),glyph("folder"));
          bar.append(entry);
          if (displayableTotal(row.page_count)) bar.append(el("small",row.page_count,{class:"kb-muted"}));
          if (admin) {
            const folderTitle=row.name || row.id;
            const label=t("Folder actions: ","目录操作：")+folderTitle;
            const menu=el("details","",{class:"kb-wiki-folder-menu",name:"kb-wiki-folder-actions"});
            const trigger=el("summary","",{"aria-label":label,title:label});
            trigger.append(glyph("wiki-more"));
            const actions=el("div","",{class:"kb-wiki-folder-actions"});
            const launch=(title,aria,run)=>button(title,()=>{
              menu.open=false;
              run(trigger);
            },{"aria-label":aria});
            actions.append(
              launch(t("New subfolder","新建子目录"),t("New subfolder in ","新建子目录于 ")+folderTitle,
                origin=>admin.editFolder(undefined,row,origin)),
              launch(t("New page","新建页面"),t("New page in ","新建页面于 ")+folderTitle,
                origin=>admin.pageForm(undefined,row,origin)),
              launch(t("Edit folder","编辑目录"),t("Edit folder ","编辑目录 ")+folderTitle,
                origin=>admin.editFolder(row,folder,origin)),
              launch(t("Delete folder","删除目录"),t("Delete folder ","删除目录 ")+folderTitle,
                origin=>admin.deleteFolder(row,origin)),
            );
            menu.append(trigger,actions);
            bar.append(menu);
          }
          item.append(bar,branch);
          target.append(item);
        }
        if (offset+100 < rows.length) {
          const extra=el("li");
          extra.append(button(t("More folders","更多目录"),()=>{
            if(current.aborted) return;
            extra.remove();
            appendFolders(offset+100);
          }));
          target.append(extra);
        }
      }
      appendFolders(0);
    } catch (cause) {
      if (current.aborted) return;
      const retry=el("li",u.errorText(cause),{role:"alert"});
      retry.append(button(t("Reload directory","重新加载目录"),()=>void loadFolders(target,trail,current)));
      target.replaceChildren(retry);
    }
  }

  async function showList(requestedPage = 1) {
    page=requestedPage;
    loadingPages?.abort();
    loadingPages=new AbortController();
    return browsePages(pageList,requestedPage,AbortSignal.any([signal,loadingPages.signal]),{searchTerm:search,flatMode:flat});
  }

  async function browsePages(target,requestedPage,current,{searchTerm="",flatMode=false,folder,replacePage}={}) {
    if (current.aborted) return;
    target.replaceChildren(el("p",t("Loading Wiki pages…","正在加载 Wiki 页面…"),{role:"status"}));
    const params=searchTerm ? new URLSearchParams({q:searchTerm,limit:"20"}) :
      new URLSearchParams({page:String(requestedPage),page_size:"20"});
    if (!searchTerm) {
      if (!flatMode) {
        if (folder) params.set("folder_id",folder.id);
        else params.set("category_depth","0");
      }
      if (groupTypes(group)) params.set("page_type",groupTypes(group));
    }
    const again=replacePage ?? (next=>void showList(next));
    try {
      const data=await api(path+(searchTerm?"/search?":"/pages?")+params,{signal:current});
      if (current.aborted) return;
      const rows=list(data,"pages").slice(0,20).filter(visible);
      rememberTitles(rows);
      target.replaceChildren();
      if (!rows.length && searchTerm)
        target.append(el("p",t("No matching Wiki pages.","没有匹配的 Wiki 页面。"),{class:"kb-muted"}));
      for (const row of rows) {
        const enriched=!!searchTerm||flatMode;
        const card=el("article","",{class:"kb-wiki-directory-page","data-style":enriched?"list":"tree"});
        const entry=listButton(row);
        selectEntry(row.slug,entry,current);
        card.append(entry);
        if (enriched) {
          if (typeof row.summary==="string" && row.summary) card.append(el("p",row.summary,{class:"kb-wiki-directory-summary kb-muted"}));
          const display=dateText(row.updated_at);
          if (display) card.append(el("time",display,{datetime:row.updated_at,class:"kb-wiki-list-date kb-muted"}));
        }
        if (manager && ["draft","archived"].includes(row.status))
          card.append(el("small",row.status==="draft"?t("Draft","草稿"):t("Archived","已归档"),{class:"kb-wiki-entry-status kb-muted"}));
        target.append(card);
      }
      if (!searchTerm) {
        const paging=el("div","",{class:"kb-actions kb-wiki-page-paging"});
        const previous=button("‹",()=>again(requestedPage-1),{"aria-label":t("Previous Wiki page of results","上一页 Wiki 结果")});
        const next=button("›",()=>again(requestedPage+1),{"aria-label":t("Next Wiki page of results","下一页 Wiki 结果")});
        previous.disabled=requestedPage<=1;
        next.disabled=displayableTotal(data?.total_pages)?requestedPage>=data.total_pages:rows.length<20;
        paging.append(previous,el("span",t("Page ","页码 ")+requestedPage,{role:"status"}),next);
        if (!previous.disabled||!next.disabled) target.append(paging);
      }
    } catch (cause) { failed(cause,current,()=>again(requestedPage),target); }
  }

  function articleBack(recover) {
    const previous=recover ?? trail.at(-1);
    const name=previous?.title || t("Index","索引");
    const back=button("",()=>{
      if (previous) void showPage(previous.slug,true,{returning:!recover});
      else void auxiliary("index");
    },{class:"kb-wiki-reader-back","aria-label":t("Back to ","返回")+name});
    back.append(glyph("wiki-reader-back"),el("span",name));
    return back;
  }

  async function showPage(slug, navigate = true, {returning=false}={}) {
    const safe=wikiSlug(slug);
    if (!safe || signal.aborted) return;
    const previous=activeArticle;
    index.setAttribute("aria-current","false");
    body.setAttribute("data-reading-kind","article");
    displayPane("reader");
    const current=begin();
    const returnToDirectory=()=>displayPane("directory",true);
    const mobileBack=()=>button(t("Back to Wiki results","返回 Wiki 列表"),returnToDirectory,{class:"kb-wiki-return"});
    try {
      const data=await api(path+"/pages/"+safe,{signal:current});
      if (current.aborted) return;
      if (!visible(data) || data.slug!==slug) {
        readerTarget=readerTitle("p",t("This Wiki page is not available.","此 Wiki 页面不可用。"),{role:"status"});
        body.replaceChildren(mobileBack(),articleBack(previous),readerTarget);
        return;
      }
      if (returning) trail.pop();
      else if (navigate && previous && previous.slug!==slug) {
        trail.push(previous);
        if (trail.length>32) trail.shift();
      }
      rememberTitles([data]);
      activeArticle={slug,title:name(data)};
      setSelected(slug);
      if (navigate) onNavigate?.(slug);
      const heading=el("header","",{class:"kb-wiki-article-header"});
      const headline=el("div","",{class:"kb-wiki-article-headline"});
      const primary=el("div","",{class:"kb-wiki-article-lead"});
      readerTarget=readerTitle("h3",name(data));
      primary.append(readerTarget);
      const badges=el("div","",{class:"kb-wiki-article-badges"});
      const typeLabel=pageType(data.page_type);
      if (typeLabel) {
        const badge=el("span","",{"data-wiki-meta":"type"});
        badge.append(glyph(articleGlyph(data.page_type)),el("span",typeLabel));
        badges.append(badge);
      }
      if (Number.isSafeInteger(data.version) && data.version>0) badges.append(el("span","v"+data.version,{"data-wiki-meta":"version"}));
      if (manager && ["draft","archived"].includes(data.status)) badges.append(el("span",data.status==="draft"?t("Draft","草稿"):t("Archived","已归档"),{"data-wiki-meta":"status"}));
      for (const alias of list(data,"aliases").filter(value=>typeof value==="string"&&value.trim()).slice(0,12))
        badges.append(el("span",alias,{"data-wiki-meta":"alias",title:t("Alias: ","别名：")+alias}));
      if (badges.children.length) primary.append(badges);
      if (typeof data.summary==="string" && data.summary.trim()) primary.append(el("p",data.summary,{class:"kb-wiki-article-summary"}));
      const aside=el("div","",{class:"kb-wiki-article-aside"});
      const actions=el("div","",{class:"kb-actions kb-wiki-article-actions","aria-label":t("Wiki page actions","Wiki 页面操作")});
      if (showGraph) actions.append(button(t("Show one-hop links","查看一跳链接"),()=>showGraph(slug)));
      if (admin) admin.pageActions(data,actions);
      if (actions.children.length) aside.append(actions);
      const date=dateText(data.updated_at);
      if (date) {
        const updated=el("time",date,{datetime:data.updated_at,class:"kb-wiki-article-updated"});
        updated.setAttribute("title",t("Last updated","上次更新"));
        aside.append(updated);
      }
      headline.append(primary);
      if (aside.children.length) headline.append(aside);
      heading.append(headline);
      const knownBacklinks=data.in_link_titles && typeof data.in_link_titles==="object" ? data.in_link_titles : {};
      const refs=list(data,"in_links").filter(wikiSlug).slice(0,100);
      function admittedTitle(slug) {
        return Object.hasOwn(knownBacklinks,slug) && typeof knownBacklinks[slug]==="string" ? knownBacklinks[slug] : linkTitle(slug);
      }
      body.replaceChildren(mobileBack(),articleBack(),heading,
        wikiMarkdown(u,data.content,target=>void showPage(target),{title:name(data),linkTitle:admittedTitle}));
      if (navigate) readerTarget.focus?.();

      const footer=el("footer","",{class:"kb-wiki-reader-footer"});
      function footerRow(key,label,items) {
        const row=el("div","",{class:"kb-wiki-footer-row","data-wiki-footer":key});
        const links=el("div","",{class:"kb-wiki-footer-links"});
        links.append(...items);
        row.append(el("span",label,{class:"kb-wiki-footer-label"}),links);
        footer.append(row);
      }
      if (refs.length) footerRow("backlinks",t("Linked from","反向链接"),refs.map(target=>
        button(admittedTitle(target),()=>void showPage(target),{class:"kb-content-inline-link kb-wiki-inline-link"})));
      const sources=list(data,"sources").slice(0,100).filter(source=>typeof source?.title==="string"&&source.title&&opaqueWikiId(source.id));
      if (sources.length) footerRow("sources",t("Source documents","来源文档"),sources.map(source=>{
        if (!showDocument) return el("span",source.title);
        const trigger=button(source.title,()=>showDocument(source,trigger),{class:"kb-content-inline-link kb-wiki-inline-link"});
        return trigger;
      }));
      if (footer.children.length) body.append(footer);
    } catch (cause) {
      failed(cause,current,()=>void showPage(slug,navigate,{returning}));
      if (!current.aborted) body.append(articleBack(previous),mobileBack());
    }
  }

  async function auxiliary(kind, initial = false) {
    activeArticle=undefined;
    trail.splice(0);
    setSelected("");
    index.setAttribute("aria-current","false");
    body.setAttribute("data-reading-kind",kind);
    if (!initial) {
      displayPane("reader");
      onNavigate?.("");
    }
    const current = begin();
    try {
      const data = await (kind==="index" ? (catalog??reloadCatalog()) : api(path+"/stats",{signal:current}));
      if (current.aborted) return;
      if (kind==="index") {
        index.setAttribute("aria-current","page");
      }
      readerTarget=readerTitle("h3",kind==="stats" ? t("Wiki statistics","Wiki 统计") : t("Index","索引"));
      body.replaceChildren(button(t("Back to Wiki results", "返回 Wiki 列表"), () => displayPane("directory", true), { class: "kb-wiki-return" }),readerTarget);
      if (kind === "stats") {
        const facts = { total_pages: t("Visible pages", "可见页面"), total_links: t("Links", "链接") };
        if (manager) Object.assign(facts, { orphan_count: t("Orphan pages", "孤立页面"), pending_tasks: t("Pending tasks", "待处理任务"), pending_issues: t("Pending issues", "待处理问题") });
        const stats = el("dl", "", { class: "kb-content-stats" });
        for (const [key, label] of Object.entries(facts)) {
          if (!Number.isSafeInteger(data?.[key])) continue;
          const chunk = el("div");
          chunk.append(el("dt", label), el("dd", data[key]));
          stats.append(chunk);
        }
        body.append(stats.children.length ? stats : el("p", t("No statistics are available.", "暂无统计。")));
        return;
      }
      renderIndex(data,current);
      if (!initial) readerTarget.focus?.();
    } catch (cause) {
      if (kind==="index" && !current.aborted) catalog=undefined; // A deliberate retry may recover a failed read.
      if (!current.aborted && initial && cause?.status === 404) {
        readerTarget=body;
        body.replaceChildren();
      } else failed(cause,current,() => void auxiliary(kind));
    }
  }

  function renderIndex(data,current) {
    const header=el("header","",{class:"kb-wiki-index-header"});
    header.append(readerTarget,el("span",t("Directory","分类目录"),{class:"kb-wiki-index-badge"}));
    const back=button(t("Back to Wiki results","返回 Wiki 列表"),()=>displayPane("directory",true),{class:"kb-wiki-return"});
    const sections=el("div","",{class:"kb-wiki-index-sections"});
    // Entries are ordinary text and scoped in-app buttons, not Markdown generated
    // from titles, summaries or folders that could reinterpret those fields.
    const groups=list(data,"groups");
    for (const kind of indexOrder) {
      const group=groups.find(candidate=>candidate?.type===kind);
      if (!group) continue;
      const title=({concept:t("Concepts","概念"),entity:t("Entities","实体"),summary:t("Summaries","摘要"),
        synthesis:t("Syntheses","综合"),comparison:t("Comparisons","比较"),index:t("Index pages","索引页")})[kind];
      const section=el("section","",{class:"kb-wiki-index-section"});
      const lines=el("div","",{class:"kb-wiki-index-lines"});
      const paths=new Map(), seen=new Set(), cursors=new Set();
      function append(items) {
        // Default gateway index page is 50; never suppress entries before its cursor.
        for (const item of items.slice(0,50).filter(visibleIndex)) {
          if (seen.has(item.slug)) continue;
          seen.add(item.slug);
          rememberTitles([item]);
          let cursor=lines, parts=[];
          const folder=Array.isArray(item.category_path)?item.category_path.slice(0,20):[];
          for (const name of folder) {
            if (typeof name!=="string" || !name.trim()) break;
            parts.push(name);
            const key=JSON.stringify(parts);
            if (!paths.has(key)) {
              const category=el("div","",{class:"kb-wiki-index-category"});
              const nested=el("div","",{class:"kb-wiki-index-nested"});
              category.append(el("strong",name),nested);
              cursor.append(category);
              paths.set(key,nested);
            }
            cursor=paths.get(key);
          }
          const row=el("p","",{class:"kb-wiki-index-row"});
          row.append(button(item.title || item.slug,()=>void showPage(item.slug),{class:"kb-wiki-index-link"}));
          if (typeof item.summary==="string" && item.summary) row.append(el("span"," — "+item.summary));
          cursor.append(row);
        }
      }
      append(list(group,"items"));
      if (!seen.size) continue;
      section.append(el("h4",title+(displayableTotal(group.total)?" ("+group.total+")":"")),lines);
      sections.append(section);
      let cursor=group.next_cursor;
      const valid=()=>typeof cursor==="string" && !!cursor && cursor.length<=500 && !cursors.has(cursor);
      if (!valid()) continue;
      const status=el("p","",{role:"status",class:"kb-muted"});
      const more=button(t("More index entries","更多索引条目"),async()=>{
        if (more.disabled||current.aborted||!valid()) return;
        const requested=cursor;
        more.disabled=true;
        status.textContent=t("Loading more index entries…","正在加载更多索引条目…");
        try {
          const chunk=await api(path+"/index?cursor="+enc(requested),{signal:current});
          if (current.aborted) return;
          const next=list(chunk,"groups").find(row=>row.type===kind);
          cursors.add(requested);
          const before=seen.size;
          append(list(next,"items"));
          cursor=next?.next_cursor;
          status.textContent=seen.size>before?"":t("No more visible index entries.","没有更多可见索引条目。");
          more.hidden=!valid();
        } catch (cause) {
          if (!current.aborted) status.textContent=u.errorText(cause);
        } finally { more.disabled=false; }
      },{class:"kb-wiki-index-more"});
      section.append(more,status);
    }
    if (sections.children.length) body.replaceChildren(back,header,sections);
    else {
      readerTarget=body;
      body.replaceChildren();
    }
  }

  listen(query,"input",() => { clearSearch.hidden=!query.value; },signal);
  listen(controls,"submit",event=>{
    event.preventDefault();
    search=query.value.trim();
    refreshSidebar();
  },signal);
  const initialCatalog=reloadCatalog();
  // Both direct article links and the Index reader use the same admitted
  // directory snapshot. Do not start an unfiltered page fetch and immediately
  // replace it when the real tab totals arrive.
  const startDirectory=()=>{ if (!search && (catalog===undefined || catalog===initialCatalog)) refreshSidebar(); };
  void initialCatalog.then(startDirectory,startDirectory);
  if (wikiSlug(initialSlug)) void showPage(initialSlug,false);
  else void auxiliary("index",true);
}
