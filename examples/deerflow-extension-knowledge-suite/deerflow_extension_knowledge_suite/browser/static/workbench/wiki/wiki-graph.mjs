/** W03 visualization uses only the scoped, backend-filtered Wiki link graph. */
import { wikiMarkdown, wikiSlug } from "./wiki-markup.mjs";
import { WIDTH, HEIGHT, clamp, graphSimulation, pointInViewport, pointInGraph, zoomCamera, fitCamera, graphEdgeLine, graphComponents, graphHull } from "./wiki-graph-geometry.mjs";

const SVG = "http://www.w3.org/2000/svg";
const ARROW_ID = "df-kb-wiki-graph-arrow";
const TYPES = ["summary", "entity", "concept", "synthesis", "comparison", "index"];
const nodeRadius = degree => clamp(4.05 + Math.sqrt(degree) * .85, 4.3, 7.7);
// A small graph should name its nodes, without covering a nearby node or an
// already placed label. Keep the selected node's label on crowded graphs.
function labelPlacements(nodes, locations, adjacent, selected, camera, displayUnit) {
  const scale = camera.scale;
  const lo = pointInGraph({ x: 8, y: 8 }, camera), hi = pointInGraph({ x: WIDTH - 8, y: HEIGHT - 8 }, camera);
  const shown = nodes.size <= 14 ? [...nodes.keys()] : [...nodes.keys()]
    .filter(slug => adjacent.get(slug)?.size > 1)
    .sort((a,b) => adjacent.get(b).size - adjacent.get(a).size || a.localeCompare(b))
    .slice(0, scale >= 1.25 ? 12 : 5);
  if (selected && locations.has(selected)) shown.unshift(selected);
  const boxes=[], result=[];
  const hits=(a,b) => a.x < b.x+b.w+2 && a.x+a.w+2 > b.x && a.y < b.y+b.h+2 && a.y+a.h+2 > b.y;
  const dots=[...locations].map(([slug,p]) => {
    const r=(nodeRadius(adjacent.get(slug)?.size ?? 0)+1)*displayUnit;
    return {slug,x:p.x-r,y:p.y-r,w:r*2,h:r*2};
  });
  for (const slug of new Set(shown)) {
    const pos=locations.get(slug);
    if (!pos || pos.x < lo.x - 8 || pos.x > hi.x + 8 || pos.y < lo.y - 8 || pos.y > hi.y + 8) continue;
    const letters=Array.from(nodes.get(slug)?.title || slug);
    const text=letters.length > 16 ? letters.slice(0,15).join("")+"…" : letters.join("");
    const w=Math.min(175,Array.from(text).reduce((sum,c)=>sum+(c.codePointAt(0)>0x2ff ? 10.8 : 5.6),6))*displayUnit;
    const r=nodeRadius(adjacent.get(slug)?.size ?? 0)*displayUnit;
    const h=12*displayUnit, floor=hi.y-h, right=hi.x-w;
    const preferred={x:clamp(pos.x-w/2,lo.x,right),y:clamp(pos.y+r+3*displayUnit,lo.y,floor),w,h};
    let box;
    for (const [dx,dy] of [[0,0],[-9,0],[9,0],[-17,0],[17,0],[0,10],[-17,10],[17,10],[0,-23]]) {
      const candidate={...preferred,x:clamp(preferred.x+dx*displayUnit,lo.x,right),y:clamp(preferred.y+dy*displayUnit,lo.y,floor)};
      if (boxes.some(other=>hits(candidate,other)) || dots.some(other=>hits(candidate,other))) continue;
      box=candidate;
      break;
    }
    if (!box && selected===slug) box=preferred;
    if (!box) continue;
    boxes.push(box);
    result.push({slug,text,x:box.x+box.w/2,y:box.y+9*displayUnit});
  }
  return result;
}

export function mountWikiGraph(workspace, u, path, signal, openPage, startCenter = "", {manager = false} = {}) {
  const { el, t, button, field, listen, api } = u;
  const typeLabels = {
    summary: t("Summary", "摘要"), entity: t("Entity", "实体"), concept: t("Concept", "概念"),
    synthesis: t("Synthesis", "综合"), comparison: t("Comparison", "比较"), index: t("Index", "索引"),
  };
  const title = type => TYPES.includes(type) ? typeLabels[type] : t("Other page", "其他页面");
  const intro = el("p", t("Links between pages in this library. Select a page to see its one-hop neighborhood or read it.",
    "此图仅显示当前库内的 Wiki 页面链接。选择页面可查看一跳邻域或阅读正文。"), { class: "kb-wiki-graph-caption" });
  const controls = el("form", "", { class: "kb-actions kb-wiki-graph-controls" });
  const limit = field(controls, "wiki_graph_limit", t("Maximum pages", "页面上限"), { kind: "select", choices: [["20", "20"], ["50", "50"], ["100", "100"]], value: "50" });
  const type = field(controls, "wiki_graph_type", t("Page type", "页面类型"), { kind: "select", choices: [["",t("All types","全部类型")], ...TYPES.map(key => [key, title(key)])] });
  controls.append(el("button", t("Apply page limit", "应用页面上限"), { type: "submit" }));
  const actions = el("div", "", { class: "kb-wiki-graph-action-list", "aria-label": t("Graph viewport controls", "图谱视图控制") });
  const zoomControls = el("div", "", { class: "kb-actions kb-wiki-graph-nav" });
  const zoomStatus = el("output", "", { "aria-label": t("Graph zoom", "图谱缩放"), "aria-live": "polite" });
  const motionToggle = button(t("Pause layout", "暂停布局"), toggleLayout, { class: "kb-wiki-graph-command kb-wiki-graph-motion", "data-command": "motion" });
  const replay = button(t("Replay layout", "重放布局"), replayLayout, { class: "kb-wiki-graph-command kb-wiki-graph-motion", "data-command": "replay" });
  const command = (label, kind, action) => button(label, action, { class: "kb-wiki-graph-command", "data-command": kind });
  zoomControls.append(
    button("−", () => setZoom(camera.scale - .25), { "aria-label": t("Zoom out", "缩小"), title: t("Zoom out", "缩小") }),
    zoomStatus,
    button("+", () => setZoom(camera.scale + .25), { "aria-label": t("Zoom in", "放大"), title: t("Zoom in", "放大") }),
  );
  actions.append(command(t("Fit graph", "适应画面"), "fit", fitView),
    command(t("Graph overview", "图谱概览"), "overview", () => void load()), motionToggle, replay, zoomControls);
  const legend = el("ul", "", { class:"kb-wiki-graph-legend", "aria-label":t("Graph legend","图谱图例") });
  const hud = el("div", "", { class:"kb-wiki-graph-hud" });
  const status = el("p", "", { class:"kb-wiki-graph-count", role:"status" });
  hud.append(legend, actions, status);
  const graph = el("div", "", { class: "kb-wiki-graph-stage", role: "region", tabindex: "0",
    "aria-label": t("Wiki graph canvas: arrow keys pan, plus or minus zoom, zero fits.", "Wiki 图谱画布：方向键平移，加减键缩放，0 键适应画面。") });
  const detail = el("aside", "", { class: "kb-wiki-graph-reader", "aria-label": t("Selected graph page", "已选图谱页面") });
  const readerHeader = el("header", "", {class:"kb-wiki-graph-reader-header"});
  const readerTitle = el("h3", "", {class:"kb-wiki-graph-reader-title",tabindex:"-1"});
  const closeReader = button("×", () => clearSelection(graph), {class:"kb-wiki-graph-reader-close",
    "aria-label":t("Close Wiki preview", "关闭 Wiki 预览"),title:t("Close Wiki preview","关闭 Wiki 预览")});
  const readerBody = el("div", "", {class:"kb-wiki-graph-reader-body"});
  const readerStatus = el("p", "", {class:"kb-wiki-graph-reader-status",role:"status"});
  const article = el("div", "", {class:"kb-wiki-graph-reader-article"});
  const meta = el("div", "", {class:"kb-wiki-graph-reader-meta"});
  const badges = el("div", "", {class:"kb-wiki-graph-reader-badges"});
  const expand = button(t("Expand neighbors","展开邻居"), () => {
    if (readerSlug && readerAdmitted && !graphLoading && !expand.disabled) void load(readerSlug,true);
  }, {class:"kb-wiki-graph-reader-expand"});
  const neighbors = el("p", "", {class:"kb-wiki-graph-reader-neighbors kb-muted"});
  readerHeader.append(readerTitle,closeReader);
  meta.append(badges,expand);
  readerBody.append(meta,neighbors,readerStatus,article);
  detail.append(readerHeader,readerBody);
  detail.hidden = true;
  listen(detail,"keydown",event => {
    if (event.key !== "Escape" || detail.hidden || event.defaultPrevented) return;
    event.preventDefault();
    clearSelection(graph);
  },signal);
  const overlay = el("div","",{class:"kb-wiki-graph-overlay","aria-label":t("Find a Wiki page","查找 Wiki 页面")});
  const searchBox = el("div", "", { class: "kb-wiki-graph-selector" });
  const searchLabel=t("Search shown pages", "搜索已显示页面");
  const search = field(searchBox, "wiki_graph_search", searchLabel, { type:"search", maxlength:"200",placeholder:searchLabel,
    "aria-controls":"kb-wiki-graph-results","aria-expanded":"false" });
  const searchIcon=el("span","",{class:"kb-glyph","data-glyph":"search","aria-hidden":"true"});
  const toggle=button("⌄",() => setSelector(aside.hidden,true),{class:"kb-wiki-graph-chevron","aria-label":t("Show graph pages","显示图谱页面"),
    "aria-expanded":"false","aria-controls":"kb-wiki-graph-results"});
  const searchField=searchBox.children[0];
  searchBox.replaceChildren(searchIcon,searchField,toggle);
  const nodesList = el("ul", "", { class: "kb-wiki-graph-nodes", "aria-label": t("Graph pages", "图谱页面") });
  const aside = el("div", "", { id:"kb-wiki-graph-results",class: "kb-wiki-graph-sidebar" });
  aside.hidden=true;
  aside.append(nodesList);
  const helpPanel=el("div","",{id:"kb-wiki-graph-help",class:"kb-wiki-graph-help-panel"});
  const help=button("?",() => setHelp(helpPanel.hidden),{class:"kb-wiki-graph-help","aria-label":t("Graph help and filters","图谱帮助和筛选"),
    "aria-expanded":"false","aria-controls":"kb-wiki-graph-help"});
  helpPanel.hidden=true;
  helpPanel.append(el("p",t("Drag a node to move it, or drag the background to pan. Scroll or pinch to zoom. Click a node to select it; click it again or click the background to clear.",
    "拖动节点可移动该节点，拖动空白处可平移；滚轮或双指捏合可缩放。点击节点选中，再点同一节点或空白处取消。")),controls);
  overlay.append(searchBox,help,aside,helpPanel);
  const graphLayout = el("div", "", { class: "kb-wiki-graph-layout","data-reading":"false" });
  const stage=el("div","",{class:"kb-wiki-graph-canvas"});
  const hint = el("p", t("Drag a node to move it · Drag the background to pan", "拖动节点 · 拖动空白处平移"), { class: "kb-wiki-graph-hint", "aria-hidden": "true" });
  stage.append(graph,overlay,hud,hint);
  graphLayout.append(stage,detail);
  workspace.append(el("h2",t("Wiki link graph","Wiki 链接图"),{class:"kb-wiki-graph-caption"}),intro,graphLayout);

  const win = globalThis.window;
  const raf = win?.requestAnimationFrame?.bind(win);
  const cancelFrame = win?.cancelAnimationFrame?.bind(win);
  const motion = win?.matchMedia?.("(prefers-reduced-motion: reduce)");
  let request, center = "", selected = "", camera = { x:0, y:0, scale:1 }, svg, layer, suppressVisualClick = false;
  let readerRequest, readerSlug = "", readerAdmitted = false, graphLoading = false, loadedCenter = "";
  let nodes = new Map(), edges = [], adjacent = new Map(), visualNodes = new Map(), visualEdges = [];
  let visualLocations, visualLabels, arrowMarkers = [], animation, geometrySignal, frame, turn = 0, frameEpoch = 0, mode = "empty";
  let hulls = [], displayUnit = 1;
  const graphControls = new Map();
  function setSelector(open, focus=false) {
    aside.hidden=!open;
    toggle.setAttribute("aria-expanded",String(open));
    search.setAttribute("aria-expanded",String(open));
    if (open) setHelp(false);
    if (focus && open) search.focus?.();
  }
  function setHelp(open) {
    helpPanel.hidden=!open;
    help.setAttribute("aria-expanded",String(open));
    if (open) setSelector(false);
  }
  listen(search,"input",() => {setSelector(true);redrawList();},signal);
  listen(search,"keydown",event => {
    if (event.key==="ArrowDown" || (event.key==="Enter" && aside.hidden)) {
      event.preventDefault();
      setSelector(true);
      graphControls.values().next().value?.focus?.();
    } else if (event.key==="Enter" && graphControls.size===1) {
      event.preventDefault();
      const match=graphControls.keys().next().value;
      if (match) focusNode(match,true);
    }
  },signal);
  listen(overlay,"keydown",event => {
    if (event.key!=="Escape") return;
    if (!aside.hidden) {
      event.preventDefault();
      setSelector(false);
      search.focus?.();
    } else if (!helpPanel.hidden) {
      event.preventDefault();
      setHelp(false);
      help.focus?.();
    }
  },signal);
  listen(stage,"pointerdown",event => {
    if (overlay.contains?.(event.target)) return;
    setSelector(false);
    setHelp(false);
  },signal);
  listen(controls, "submit", event => { event.preventDefault(); setHelp(false); void load(center); }, signal);

  function animateMode(next) {
    mode = next;
    stage.setAttribute("data-animation", next);
    motionToggle.textContent = next === "paused" ? t("Resume layout", "继续布局") : t("Pause layout", "暂停布局");
    motionToggle.disabled = next !== "running" && next !== "paused";
    replay.disabled = !["running", "paused", "settled"].includes(next) || !raf;
  }
  function stopFrame() {
    frameEpoch++;
    if (frame !== undefined) cancelFrame?.(frame);
    frame = undefined;
  }
  function settleImmediately() {
    if (!animation) return;
    stopFrame();
    while (!animation.settled) animation.step();
    refreshGeometry(true);
    animateMode(motion?.matches ? "reduced" : "settled");
  }
  function scheduleLayout() {
    stopFrame();
    if (geometrySignal?.aborted || !animation) return;
    if (!raf || motion?.matches || animation.settled) { settleImmediately(); return; }
    animateMode("running");
    const model = animation, signal = geometrySignal, epoch = frameEpoch;
    const drawFrame = () => {
      if (signal.aborted || model !== animation || mode !== "running" || epoch !== frameEpoch) return;
      frame = undefined;
      model.step();
      refreshGeometry(++turn % 5 === 0 || model.settled);
      if (model.settled) animateMode("settled");
      else frame = raf(drawFrame);
    };
    frame = raf(drawFrame);
  }
  function toggleLayout() {
    if (mode === "running") { stopFrame(); animateMode("paused"); }
    else if (mode === "paused") scheduleLayout();
  }
  function replayLayout() {
    if (replay.disabled || geometrySignal?.aborted || motion?.matches || !nodes.size) return;
    stopFrame();
    animation = graphSimulation(nodes, edges, center);
    visualLocations = animation.positions;
    turn = 0;
    fitView(); // Replaying restores the safely inset view rather than a stale pan or zoom.
    refreshGeometry(true);
    scheduleLayout();
  }
  if (motion?.addEventListener) listen(motion, "change", () => {
    if (motion.matches && geometrySignal && !geometrySignal.aborted && animation) settleImmediately();
    else if (mode === "reduced") animateMode("settled");
  }, signal);
  signal.addEventListener("abort", stopFrame, { once:true });

  function applyCamera(next) {
    const scale = next.scale;
    camera = { x:clamp(next.x,-2*WIDTH,2*WIDTH), y:clamp(next.y,-2*HEIGHT,2*HEIGHT), scale };
    const label = Math.round(scale*100) + "%";
    if (zoomStatus.textContent !== label) zoomStatus.textContent = label;
    const decimal = value => Number(value.toFixed(4));
    layer?.setAttribute("transform", `translate(${decimal(camera.x)} ${decimal(camera.y)}) scale(${decimal(scale)})`);
    if (updateDensity()) refreshGeometry(true);
  }
  function updateDensity() {
    if (!svg) return false;
    const rect = svg.getBoundingClientRect?.();
    const ratio = rect ? Math.min(rect.width / WIDTH, rect.height / HEIGHT) : 0;
    const unit = clamp(ratio > 0 ? 1 / (ratio * camera.scale) : 1, .035, 3.2);
    const changed = Math.abs(displayUnit - unit) > .001;
    displayUnit = unit;
    svg.style?.setProperty("--kb-graph-label-size", (11 * unit).toFixed(3) + "px");
    svg.style?.setProperty("--kb-graph-label-halo", (2 * unit).toFixed(3) + "px");
    for (const marker of arrowMarkers) {
      marker.setAttribute("markerWidth", String(6 * unit));
      marker.setAttribute("markerHeight", String(6 * unit));
    }
    return changed;
  }
  function setZoom(next, pivot) {
    applyCamera(zoomCamera(camera, next, pivot));
    redrawLabels();
  }
  function resetView() { applyCamera({ x:0, y:0, scale:1 }); }
  function fitView() {
    applyCamera(fitCamera(visualLocations, (svg?.getBoundingClientRect?.()?.width ?? 0) > 760));
    redrawLabels();
  }
  function pan(dx,dy) {
    applyCamera({ ...camera, x:camera.x+dx, y:camera.y+dy });
    redrawLabels();
  }
  listen(graph, "keydown", event => {
    if (!svg || event.target !== graph) return;
    if (event.key === "ArrowRight") pan(-24,0);
    else if (event.key === "ArrowLeft") pan(24,0);
    else if (event.key === "ArrowUp") pan(0,24);
    else if (event.key === "ArrowDown") pan(0,-24);
    else if (event.key === "+" || event.key === "=") setZoom(camera.scale+.25);
    else if (event.key === "-") setZoom(camera.scale-.25);
    else if (event.key === "0") fitView();
    else if (event.key === "Escape" && (selected || readerSlug)) clearSelection();
    else return;
    event.preventDefault();
  }, signal);
  function resetReader() {
    readerRequest?.abort();
    readerRequest = undefined;
    readerSlug = "";
    readerAdmitted = false;
    detail.hidden = true;
    graphLayout.setAttribute("data-reading","false");
    readerTitle.textContent = "";
    readerStatus.textContent = "";
    article.replaceChildren();
    badges.replaceChildren();
    meta.hidden = neighbors.hidden = true;
  }
  function clearSelection(restoreFocus) {
    if (!selected && !readerSlug) return;
    resetReader();
    selected = "";
    refreshSelection();
    redrawList();
    restoreFocus?.focus?.();
  }
  function showHighlight(slug) {
    selected = nodes.has(slug) ? slug : "";
    const point = visualLocations?.get(slug);
    if (point) {
      const x = point.x * camera.scale + camera.x, y = point.y * camera.scale + camera.y;
      if (x < 20 || x > WIDTH - 20 || y < 20 || y > HEIGHT - 20)
        pan(WIDTH / 2 - x, HEIGHT / 2 - y);
    }
    refreshSelection();
    redrawList();
  }
  function focusNode(slug, restoreFocus = false) {
    if (!nodes.has(slug)) return;
    setSelector(false);
    if (readerSlug === slug) { clearSelection(restoreFocus ? toggle : undefined); return; }
    openReader(slug,restoreFocus);
  }
  function syncReaderGraph() {
    if (!readerAdmitted) return;
    const count = adjacent.get(readerSlug)?.size ?? 0;
    const alreadyCentered = loadedCenter === readerSlug;
    expand.disabled = graphLoading || alreadyCentered;
    const hint = alreadyCentered ? t("One-hop view is open.", "已打开一跳邻域。") : "";
    const shown = count ? t("Neighbors currently shown: ", "当前图中邻居：") + count : "";
    neighbors.textContent = [shown,hint].filter(Boolean).join(" · ");
    neighbors.hidden = !neighbors.textContent;
  }
  async function openReader(slug, focus = false) {
    const safe = wikiSlug(slug);
    if (!safe || signal.aborted) return;
    const controller = new AbortController();
    readerRequest?.abort();
    readerRequest = controller;
    const reading = AbortSignal.any([signal,controller.signal]);
    readerSlug = slug;
    readerAdmitted = false;
    readerTitle.textContent = nodes.get(slug)?.title || slug;
    readerStatus.textContent = t("Loading Wiki page…","正在读取 Wiki 页面…");
    article.replaceChildren();
    badges.replaceChildren();
    meta.hidden = neighbors.hidden = true;
    detail.hidden = false;
    detail.scrollTop = 0;
    graphLayout.setAttribute("data-reading","true");
    showHighlight(slug);
    if (focus || (graphLayout.getBoundingClientRect?.()?.width ?? Infinity) <= 840) readerTitle.focus?.();
    try {
      const data = await api(path+"/pages/"+safe,{signal:reading});
      if (reading.aborted) return;
      if (data?.slug !== slug || (manager !== true && data.status !== "published")) {
        readerStatus.textContent = t("This Wiki page is not available.","此 Wiki 页面不可用。");
        return;
      }
      readerAdmitted = true;
      readerStatus.textContent = "";
      const heading = typeof data.title === "string" && data.title.trim() ? data.title : slug;
      readerTitle.textContent = heading;
      if (TYPES.includes(data.page_type)) badges.append(el("span",title(data.page_type),{
        class:"kb-wiki-graph-reader-kind","data-kind":data.page_type,
      }));
      if (Number.isSafeInteger(data.version) && data.version > 0)
        badges.append(el("span","v"+data.version,{class:"kb-muted"}));
      if (manager === true && ["archived","draft"].includes(data.status))
        badges.append(el("span",data.status==="draft" ? t("Draft","草稿") : t("Archived","已归档"),{class:"kb-muted"}));
      meta.hidden = false;
      syncReaderGraph();
      const content = typeof data.content === "string" ? data.content : "";
      article.append(el("h4",heading,{class:"kb-wiki-graph-reader-headline"}));
      if (content.trim()) article.append(wikiMarkdown(u,content,target => {
        if (readerSlug === slug && !reading.aborted && target !== slug) void openReader(target,true);
      },{title:heading,linkTitle:target=>nodes.get(target)?.title}));
      else article.append(el("p",t("No readable Wiki content is available.","暂无可读取的 Wiki 正文。"),{class:"kb-muted"}));
      const openFull = button(t("Open Wiki page","阅读 Wiki 页面"),() => {
        if (readerSlug === slug && !reading.aborted) openPage?.(slug);
      },{class:"kb-quiet"});
      article.append(el("footer","",{class:"kb-wiki-graph-reader-footer"}));
      article.children[article.children.length-1].append(openFull);
    } catch (cause) {
      if (reading.aborted) return;
      readerStatus.textContent = u.errorText(cause);
      article.append(button(t("Retry Wiki page","重试 Wiki 页面"),() => void openReader(slug,true)));
    }
  }
  function redrawList() {
    nodesList.replaceChildren();
    graphControls.clear();
    const needle = search.value.trim().toLocaleLowerCase();
    const visible = [...nodes.values()].filter(node => !needle || (node.title || node.slug).toLocaleLowerCase().includes(needle) || node.slug.toLocaleLowerCase().includes(needle));
    if (!visible.length) {
      if (needle) nodesList.append(el("li", t("No matching shown pages.", "没有匹配的已显示页面。"), { class: "kb-muted" }));
      return;
    }
    for (const node of visible) {
      const row = el("li", "", { class: "kb-actions" });
      const label = node.title || node.slug;
      const select = button(label, () => focusNode(node.slug,true), { class:"kb-wiki-graph-result",
        "aria-label": t("Select graph page: ", "选择图谱页面：")+label, "aria-pressed": String(node.slug === selected) });
      graphControls.set(node.slug,select);
      row.append(select,
        button("↗", () => {setSelector(false); void load(node.slug);}, {class:"kb-wiki-graph-shortcut",
          "aria-label":t("One-hop links: ", "一跳链接：")+label,title:t("One-hop links", "一跳链接")}),
      );
      const related = adjacent.get(node.slug);
      if (related?.size) {
        const links = el("details", "");
        links.append(el("summary", related.size + t(" shown links", " 个已显示链接")));
        for (const slug of related) links.append(button(nodes.get(slug).title || slug, () => openPage(slug), { class:"kb-content-inline-link" }));
        row.append(links);
      }
      nodesList.append(row);
    }
  }
  function refreshSelection() {
    svg?.setAttribute("data-has-selection", String(Boolean(selected)));
    for (const [slug, point] of visualNodes) {
      point.setAttribute("data-selected", String(slug === selected));
      point.setAttribute("data-adjacent", String(adjacent.get(selected)?.has(slug) ?? false));
    }
    for (const { edge, item } of visualEdges) {
      const incident = edge.source === selected || edge.target === selected;
      item.setAttribute("data-adjacent", String(incident));
      item.setAttribute("marker-end", "url(#" + ARROW_ID + (incident ? "-selected" : "") + ")");
    }
    redrawLabels();
  }
  function redrawLabels() {
    if (!visualLabels || !visualLocations) return;
    visualLabels.replaceChildren();
    for (const row of labelPlacements(nodes,visualLocations,adjacent,selected,camera,displayUnit)) {
      const label=make("text",{x:row.x,y:row.y,"text-anchor":"middle","data-label":row.slug,
        "data-selected":String(row.slug===selected),"data-adjacent":String(adjacent.get(selected)?.has(row.slug) ?? false)});
      label.textContent=row.text;
      visualLabels.append(label);
    }
  }
  function radius(slug) { return nodeRadius(adjacent.get(slug)?.size ?? 0)*displayUnit; }
  function positionNode(slug, circle) {
    const { x, y } = visualLocations.get(slug);
    circle.setAttribute("cx", String(x));
    circle.setAttribute("cy", String(y));
    circle.setAttribute("r", String(radius(slug)));
  }
  function positionEdge({ edge, item }) {
    const a = visualLocations.get(edge.source), b = visualLocations.get(edge.target);
    if (edge.source === edge.target) {
      const r = radius(edge.source), x = a.x, y = a.y;
      item.setAttribute("d", `M ${x-r*.64} ${y-r} C ${x-r*3} ${y-r*3} ${x+r*3} ${y-r*3} ${x+r*.68} ${y-r*1.15}`);
    } else {
      const line = graphEdgeLine(a,b,radius(edge.source),radius(edge.target));
      for (const [key, val] of Object.entries(line)) item.setAttribute(key,String(val));
    }
  }
  function positionHull({ members, outline }) {
    outline.setAttribute("d",graphHull(members,visualLocations,17*displayUnit));
  }
  function refreshGeometry(labels) {
    if (!visualLocations) return;
    for (const [slug, circle] of visualNodes) positionNode(slug, circle);
    for (const outline of hulls) positionHull(outline);
    for (const edge of visualEdges) positionEdge(edge);
    if (labels) redrawLabels();
  }
  function placeDraggedNode(slug, pointer, offset) {
    const point = pointInGraph(pointer, camera);
    if (!animation?.place(slug, point.x - offset.x, point.y - offset.y)) return;
    positionNode(slug, visualNodes.get(slug));
    for (const link of visualEdges)
      if (link.edge.source === slug || link.edge.target === slug) positionEdge(link);
    for (const component of hulls)
      if (component.members.includes(slug)) positionHull(component);
    redrawLabels();
  }
  function gestures(canvas, reading) {
    const active = new Map();
    let dragging = "";
    const markDrag = (slug = "") => {
      if (dragging === slug) return;
      visualNodes.get(dragging)?.setAttribute("data-dragging", "false");
      dragging = slug;
      visualNodes.get(dragging)?.setAttribute("data-dragging", "true");
      canvas.setAttribute("data-node-drag", String(Boolean(dragging)));
    };
    const nodeAt = target => {
      const slug = target?.getAttribute?.("data-node") || target?.closest?.("[data-node]")?.getAttribute("data-node");
      return nodes.has(slug) ? slug : "";
    };
    const coords = event => pointInViewport(canvas.getBoundingClientRect(), event.clientX, event.clientY);
    const midpoint = (a,b) => ({ x:(a.x+b.x)/2, y:(a.y+b.y)/2 });
    const gap = (a,b) => Math.max(4,Math.hypot(a.x-b.x,a.y-b.y));
    const capture = id => {
      try { if (!canvas.hasPointerCapture?.(id)) canvas.setPointerCapture?.(id); } catch { /* pointer already ended */ }
    };
    const release = id => {
      try { if (canvas.hasPointerCapture?.(id)) canvas.releasePointerCapture(id); } catch { /* capture already gone */ }
    };
    canvas.addEventListener("wheel", event => {
      if (!Number.isFinite(event.deltaY) || !event.deltaY) return;
      event.preventDefault(); // Includes the browser's ctrl+wheel trackpad pinch, on this canvas only.
      const profile = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? 140 : 1;
      const delta = clamp(event.deltaY * profile, -130, 130);
      setZoom(camera.scale * Math.exp(-delta * .0035), coords(event));
    }, { signal:reading, passive:false });
    listen(canvas,"pointerdown",event => {
      if (!Number.isFinite(event.pointerId) || (event.pointerType !== "touch" && event.button !== 0)) return;
      if (!active.size) suppressVisualClick = false;
      const touch = event.pointerType === "touch";
      if ([...active.values()].some(contact => !touch || !contact.touch)) return;
      const node = nodeAt(event.target), point = coords(event);
      const world = pointInGraph(point, camera), origin = visualLocations?.get(node);
      const offset = origin && { x: world.x - origin.x, y: world.y - origin.y };
      active.set(event.pointerId, { point, node, offset, startX:event.clientX, startY:event.clientY, touch, moved:false, pinched:false });
      const touches = [...active.entries()].filter(([, contact]) => contact.touch);
      if (touches.length >= 2) {
        suppressVisualClick = true;
        markDrag();
        for (const [id, contact] of touches) { contact.pinched = true; capture(id); }
      }
    }, reading);
    listen(canvas,"pointermove",event => {
      const current = active.get(event.pointerId);
      if (!current) return;
      const next = coords(event);
      const pair = [...active.entries()].filter(([, contact]) => contact.touch).slice(0,2);
      if (pair.length === 2) {
        const [moving, still] = pair[0][0] === event.pointerId ? [pair[0],pair[1]] : [pair[1],pair[0]];
        if (moving[0] !== event.pointerId) return;
        const previous = midpoint(current.point, still[1].point), destination = midpoint(next, still[1].point);
        const scale = camera.scale * gap(next,still[1].point) / gap(current.point,still[1].point);
        applyCamera(zoomCamera(camera, scale, previous, destination));
        current.point = next;
        suppressVisualClick = true;
        redrawLabels();
        return;
      }
      // Remaining fingers after a pinch must lift before any new node drag or pan.
      if (current.pinched || (!current.moved && Math.hypot(event.clientX-current.startX,event.clientY-current.startY) < 4)) return;
      current.moved = suppressVisualClick = true;
      capture(event.pointerId);
      if (current.node && current.offset) {
        markDrag(current.node);
        placeDraggedNode(current.node, next, current.offset);
      } else pan(next.x-current.point.x,next.y-current.point.y);
      current.point = next;
    }, reading);
    function end(event, cancelled = false) {
      const contact = active.get(event.pointerId);
      if (!contact) return;
      active.delete(event.pointerId);
      if (contact.node === dragging) markDrag();
      if (cancelled) suppressVisualClick = true;
      release(event.pointerId);
    }
    listen(canvas,"pointerup",end,reading);
    listen(canvas,"pointercancel",event => end(event,true),reading);
    // Taking capture from a touch's original circle dispatches a lost event on that circle.
    listen(canvas,"lostpointercapture",event => { if (event.target === canvas) end(event,true); },reading);
    listen(canvas,"pointerleave",event => { if (!canvas.hasPointerCapture?.(event.pointerId)) end(event,true); },reading);
    listen(canvas,"click",event => {
      if (suppressVisualClick) { suppressVisualClick = false; return; }
      const slug = nodeAt(event.target);
      if (slug) focusNode(slug);
      else clearSelection();
    },reading);
    reading.addEventListener("abort", () => {
      for (const id of active.keys()) release(id);
      active.clear();
      markDrag();
    }, { once:true });
  }
  function draw(data, reading, priorSelection) {
    const points = (Array.isArray(data?.nodes) ? data.nodes : []).slice(0, 100).filter(row => wikiSlug(row?.slug));
    nodes = new Map(points.map(row => [row.slug, { ...row, title: typeof row.title === "string" ? row.title.slice(0, 512) : "" }]));
    const pairs = new Set();
    edges = (Array.isArray(data?.edges) ? data.edges : []).slice(0,2000).filter(edge => {
      if (!nodes.has(edge?.source) || !nodes.has(edge?.target)) return false;
      const key = edge.source + "\0" + edge.target;
      if (pairs.has(key)) return false;
      pairs.add(key);
      return true;
    });
    adjacent = new Map([...nodes.keys()].map(slug => [slug,new Set()]));
    for (const edge of edges) {
      if (edge.source === edge.target) continue;
      adjacent.get(edge.source).add(edge.target);
      adjacent.get(edge.target).add(edge.source);
    }
    const count = Number.isSafeInteger(data?.meta?.total) && data.meta.total >= nodes.size ? data.meta.total : undefined;
    const notice = data?.meta?.truncated === true ? t(" · Results truncated.", " · 结果已截断。") : "";
    status.textContent = nodes.size ?
      t("Shown: ", "当前显示：") + nodes.size + (count === undefined ? "" : " / " + count) + t(" pages", " 页") + notice :
      t("No visible linked pages are available.", "暂无可见的链接页面。") + notice;
    selected = nodes.has(readerSlug) ? readerSlug : nodes.has(center) ? center : nodes.has(priorSelection) ? priorSelection : "";
    if (center && nodes.has(center)) graph.append(el("h3",t("One-hop neighborhood: ","一跳邻域：") + (nodes.get(center).title || center)));
    legend.replaceChildren(...TYPES.filter(key => [...nodes.values()].some(node => node.page_type === key))
      .map(kind => el("li",title(kind),{ "data-kind":kind })));
    legend.hidden = !legend.children.length;
    hint.hidden = !nodes.size;
    if (nodes.size && document.createElementNS) {
      svg = make("svg",{viewBox:`0 0 ${WIDTH} ${HEIGHT}`,preserveAspectRatio:"xMidYMid meet",class:"kb-wiki-svg","aria-hidden":"true"});
      const defs = make("defs");
      arrowMarkers = [false,true].map(highlight => {
        const arrow = make("marker",{id:ARROW_ID+(highlight ? "-selected" : ""),viewBox:"0 0 10 10",refX:9,refY:5,markerWidth:6,markerHeight:6,orient:"auto",markerUnits:"userSpaceOnUse"});
        arrow.append(make("path",{d:"M1 1L9 5L1 9Z",class:"kb-wiki-graph-arrow","data-adjacent":String(highlight)}));
        defs.append(arrow);
        return arrow;
      });
      svg.append(defs);
      layer = make("g",{class:"kb-wiki-graph-world"});
      animation = graphSimulation(nodes,edges,center);
      geometrySignal = reading;
      visualLocations = animation.positions;
      turn = 0;
      visualNodes = new Map();
      visualEdges = [];
      hulls = graphComponents(adjacent).map(members => ({
        members, outline:make("path",{class:"kb-wiki-graph-hull","data-connected-size":members.length,"aria-hidden":"true"}),
      }));
      for (const { outline } of hulls) layer.append(outline);
      for (const edge of edges) {
        const item = make(edge.source === edge.target ? "path" : "line",{
          class:"kb-wiki-graph-edge","data-source":edge.source,"data-target":edge.target,"marker-end":"url(#"+ARROW_ID+")",
        });
        visualEdges.push({edge,item});
        layer.append(item);
      }
      for (const node of nodes.values()) {
        const circle = make("circle",{r:radius(node.slug),"data-node":node.slug,
          "data-kind":TYPES.includes(node.page_type) ? node.page_type : "other","data-selected":String(node.slug === selected)});
        const caption = make("title");
        caption.textContent = node.title || node.slug;
        circle.append(caption);
        visualNodes.set(node.slug,circle);
        layer.append(circle);
      }
      visualLabels = make("g",{class:"kb-wiki-graph-labels","pointer-events":"none"});
      layer.append(visualLabels);
      svg.append(layer);
      gestures(svg,reading);
      graph.append(svg);
      const canvas = svg;
      if (typeof win?.ResizeObserver === "function") {
        const observer = new win.ResizeObserver(() => {
          if (!reading.aborted && svg === canvas && updateDensity()) refreshGeometry(true);
        });
        observer.observe(canvas);
        reading.addEventListener("abort",() => observer.disconnect(),{once:true});
      }
      updateDensity();
      refreshGeometry(true);
      scheduleLayout();
    }
    resetView();
    refreshSelection();
    redrawList();
    syncReaderGraph();
  }
  function make(tag, attrs = {}) {
    const node = document.createElementNS(SVG, tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
    return node;
  }
  async function load(target = "", preserveReader = false) {
    if (signal.aborted || (target && !wikiSlug(target))) return;
    if (!preserveReader) resetReader();
    graphLoading = true;
    request?.abort();
    stopFrame();
    const current = request = new AbortController();
    const reading = AbortSignal.any([signal,current.signal]);
    const priorSelection = selected;
    center = target;
    graph.replaceChildren();
    svg = layer = visualLabels = visualLocations = animation = geometrySignal = undefined;
    arrowMarkers = [];
    visualNodes = new Map();
    visualEdges = [];
    hulls = [];
    displayUnit = 1;
    suppressVisualClick = false;
    animateMode("empty");
    legend.replaceChildren();
    legend.hidden = hint.hidden = true;
    nodes = new Map();
    adjacent = new Map();
    redrawList();
    syncReaderGraph();
    status.textContent = t("Loading Wiki links…", "正在加载 Wiki 链接…");
    try {
      const query = new URLSearchParams({ mode:center ? "ego" : "overview", limit:["20","50","100"].includes(limit.value) ? limit.value : "50" });
      if (TYPES.includes(type.value)) query.set("types",type.value);
      if (center) { query.set("center",center); query.set("depth","1"); }
      const data = await api(path + "/graph?" + query,{signal:reading});
      if (!reading.aborted) {
        graphLoading = false;
        loadedCenter = target;
        draw(data,reading,priorSelection);
      }
    } catch (cause) {
      if (!reading.aborted) {
        graphLoading = false;
        loadedCenter = "";
        syncReaderGraph();
        status.textContent = u.errorText(cause);
        graph.append(button(t("Retry graph", "重试图谱"),() => void load(target,preserveReader)));
      }
    }
  }
  resetView();
  void load(wikiSlug(startCenter) ? startCenter : "");
}
