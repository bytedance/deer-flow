/** Library editor panels use the existing B02/B04/B07 contracts. */
import { modelChoice } from "../models/models.mjs";
import { beginDialogExit, items } from "../shared/ui.mjs";

const known = value => typeof value === "string" ? value : "";
const boundedInt = (value, min, max) => Number.isSafeInteger(value) && value >= min && value <= max;
const parseInteger = raw => /^[0-9]{1,5}$/.test(raw) ? Number(raw) : NaN;

export async function mountLibrarySettings(workspace, u, {row, path, signal, active, write, confirm, onReload, onEdit, onDelete, onClose, initialSection = "basic", focusInitial = false}) {
  const {el,t,button,field,listen,api} = u;
  const sectionNames = {
    basic:t("Basic information","基本信息"), models:t("Model bindings","模型绑定"),
    indexing:t("Indexing and chunking","索引与分块"),
  };
  const layout = el("div","",{class:"kb-library-settings-layout"});
  const dashboard = el("aside","",{class:"kb-library-settings-side"});
  const nav = el("nav","",{class:"kb-library-settings-nav","aria-label":t("Library setting sections","库设置分区")});
  const responsive = el("div","",{class:"kb-library-settings-select"});
  const picker = field(responsive,"library_settings_section",t("Settings section","设置分区"),{
    kind:"select",choices:Object.entries(sectionNames),value:"basic",
  });
  const content = el("div","",{class:"kb-library-settings-content"});
  const panes = new Map(), links = new Map();
  let currentSection = "basic";
  const status = el("p","",{role:"status",class:"kb-muted"});
  const shell = el("dialog","",{class:"kb-library-settings","data-kb-dialog-motion":"modal","aria-labelledby":"df-kb-library-settings-heading"});
  const railTitle = el("div","",{class:"kb-library-settings-rail-title"});
  const dismiss = button("", requestClose, {
    class:"kb-library-settings-close", "aria-label":t("Close library settings","关闭库设置"),
  });
  dismiss.append(el("span","×",{"aria-hidden":"true"}));
  railTitle.append(el("h2",t("Library settings","库设置"),{id:"df-kb-library-settings-heading"}));
  let closed = false, pendingDiscard, hasDraft = () => false;
  function done() {
    if (closed || !active(signal)) return;
    closed = true;
    const finish = () => {
      if (!active(signal)) return;
      if (shell.open) shell.close?.();
      else shell.removeAttribute?.("open");
      onClose?.();
    };
    const exit = beginDialogExit(shell);
    if (exit) void exit.then(finish);
    else finish();
  }
  function requestClose() {
    if (closed || !active(signal) || (pendingDiscard && !pendingDiscard.signal.aborted)) return;
    if (!hasDraft()) return done();
    // Put an explicit, non-writing confirmation above the native settings modal.
    const dialog = pendingDiscard = u.dialog(t("Discard unsaved settings?","放弃未保存的设置？"),dismiss,"kb-modal");
    dialog.panel.append(el("p",t("Unsaved changes in any section will be lost.","各分区的未保存修改将丢失。")));
    const form = dialog.form(t("Discard changes","放弃修改"),async () => {
      await dialog.close();
      done();
    },{write:false});
    form.finish({actions:[button(t("Keep editing","继续编辑"),() => dialog.requestClose())]});
  }
  listen(shell,"cancel",event => { event.preventDefault(); requestClose(); },signal);
  signal.addEventListener("abort",() => {
    if (pendingDiscard && !pendingDiscard.signal.aborted) pendingDiscard.closeNow();
    if (shell.open) shell.close?.();
  },{once:true});
  // Native WeKnora shell: title and grouped navigation belong to the rail;
  // the content starts at the top, with a separately positioned close button.
  const groupFor = new Map();
  for (const [label,keys] of [
    [t("Basic","基础"),["basic","models"]],
    [t("Document processing","索引与解析"),["indexing"]],
  ]) {
    if (!keys.length) continue;
    const group = el("div","",{role:"group","aria-label":label,class:"kb-library-settings-nav-group"});
    group.append(el("p",label,{class:"kb-library-settings-group-title","aria-hidden":"true"}));
    for (const key of keys) groupFor.set(key,group);
    nav.append(group);
  }
  dashboard.append(railTitle,nav,responsive);
  if (onDelete) {
    const remove = button(t("Delete library","删除知识库"),() => onDelete(remove),
      {class:"kb-library-settings-delete kb-danger","aria-haspopup":"dialog"});
    remove.append(el("span","",{class:"kb-glyph","data-glyph":"kb-setting-danger","aria-hidden":"true"}));
    dashboard.append(remove);
  }
  layout.append(dashboard,content);
  content.append(status);
  shell.append(dismiss,layout);
  workspace.replaceChildren(shell);
  function choose(key, focus = false) {
    if (!panes.has(key)) return;
    currentSection = key;
    picker.value = key;
    for (const [id,pane] of panes) {
      pane.hidden = key !== id;
      links.get(id).setAttribute("aria-current", key === id ? "page" : "false");
    }
    if (focus) {
      content.scrollTop = 0;
      panes.get(key).focus?.();
    }
  }
  function section(key, description) {
    const titleId="df-kb-library-settings-section-"+key;
    const pane=el("section","",{class:"kb-library-settings-pane","data-section":key,tabindex:"-1","aria-labelledby":titleId});
    const heading=el("div","",{class:"kb-library-settings-section-header"});
    heading.append(el("h3",sectionNames[key],{id:titleId}),el("p",description,{class:"kb-muted"}));
    pane.append(heading);
    const action=button(sectionNames[key],() => choose(key,true));
    action.append(el("span","",{class:"kb-glyph","data-glyph":"kb-setting-"+key,"aria-hidden":"true"}));
    links.set(key,action); panes.set(key,pane); groupFor.get(key).append(action); content.append(pane);
    return pane;
  }

  const basic=section("basic",t("The name and description are shown to people who can browse this library.","名称和说明会显示给可浏览此库的用户。"));
  const typeFacts = el("dl","",{class:"kb-library-settings-facts kb-library-settings-type"});
  const metadata = el("dl","",{class:"kb-library-settings-facts"});
  const displayed = { name:known(row.title || row.name), description:row.description, type:row.type };
  function refreshBasicFacts(readback) {
    if (closed || !active(signal)) return;
    if (readback && typeof readback === "object") {
      if (row.resource_id && readback.resource_id && row.resource_id !== readback.resource_id) return;
      // B04 reports the canonical native name, not the old card's display title.
      displayed.name = known(readback.name) || known(readback.title) || displayed.name;
      if (typeof readback.description === "string") displayed.description = readback.description;
      if (["document","faq"].includes(readback.type)) displayed.type = readback.type;
    }
    typeFacts.replaceChildren();
    metadata.replaceChildren();
    const knownType=displayed.type === "document" ? t("Documents","文档") :
      displayed.type === "faq" ? t("FAQ","常见问题") : "";
    function pair(target,label,value,attr = {}) {
      const row = el("div");
      row.append(el("dt",label),el("dd",value,attr));
      target.append(row);
    }
    if (knownType) pair(typeFacts,t("Library type","知识库类型"),knownType);
    typeFacts.hidden=!knownType;
    if (displayed.name) pair(metadata,t("Library name","库名称"),displayed.name);
    if (typeof displayed.description==="string") pair(metadata,t("Description","说明"),displayed.description || t("No description","暂无描述"),
      displayed.description ? {} : {class:"kb-muted"});
  }
  refreshBasicFacts();
  basic.append(typeFacts);
  const indexSummary = el("div","",{class:"kb-library-index-summary"});
  function describeIndex(value) {
    return value === true ? t("Enabled","已启用") : value === false ? t("Disabled","未启用") : t("Unavailable","未知");
  }
  function refreshIndexSummary(strategy) {
    const vector = strategy?.vector_enabled, keyword = strategy?.keyword_enabled, wiki = strategy?.wiki_enabled;
    indexFacts.hidden = indexSummary.hidden = ![vector,keyword,wiki].some(value => typeof value === "boolean");
    indexSummary.replaceChildren();
    if (indexSummary.hidden) return;
    const rag = vector === true || keyword === true ? true : vector === false && keyword === false ? false : undefined;
    for (const [key,label,value,description] of [
      ["rag","RAG",rag,t("Vector and keyword indexes","向量和关键词索引")],
      ["wiki","Wiki",wiki,t("Structured articles from library documents","从知识库文档整理结构化条目")],
    ]) {
      const card = el("div","",{class:"kb-library-index-card","data-index-kind":key,
        "data-index-state":value === true ? "enabled" : value === false ? "disabled" : "unknown"});
      const row = el("div","",{class:"kb-library-index-status"});
      row.append(el("strong",label),el("span",describeIndex(value)));
      card.append(row,el("p",description,{class:"kb-muted"}));
      indexSummary.append(card);
    }
  }
  const indexFacts = el("div","",{class:"kb-library-settings-index-facts",role:"group","aria-label":t("Saved indexing modes","已保存的索引模式")});
  indexFacts.append(el("h4",t("Indexing strategy","索引策略")),
    el("p",t("Saved processing modes for this library.","此知识库已保存的文档处理方式。"),{class:"kb-muted"}),indexSummary);
  refreshIndexSummary(row.indexing_strategy);
  basic.append(indexFacts,metadata);
  if (onEdit) {
    const edit = button(t("Edit library","编辑知识库"),() => onEdit(edit,refreshBasicFacts));
    const footer = el("footer","",{class:"kb-library-settings-footer"});
    footer.append(edit);
    basic.append(footer);
  }

  const modelPane=section("models",t("Choose which saved text and embedding models this library uses.","选择此库使用的已保存文本模型和向量模型。"));
  const indexPane=section("indexing",t("Changes here affect how documents are processed and which library views are available.","这里的设置影响文档处理方式和可用的知识库视图。"));
  choose(panes.has(initialSection) ? initialSection : "basic");
  if (shell.showModal) shell.showModal();
  else shell.setAttribute("open","");
  if (focusInitial === true) choose(currentSection,true);
  listen(picker,"change",() => choose(picker.value,true),signal);
  status.textContent=t("Loading library settings…","正在加载库设置…");

  const [settingsRead, modelsRead]=await Promise.allSettled([api(path+"/settings",{signal}),api("/models",{signal})]);
  if (closed || !active(signal)) return;
  status.textContent="";
  const readySettings=settingsRead.status==="fulfilled", readyModels=modelsRead.status==="fulfilled";
  const loaded=readySettings ? settingsRead.value?.config ?? settingsRead.value ?? {} : {};
  const models=readyModels ? items(modelsRead.value) : [];
  const seenFiles=readySettings ? settingsRead.value?.hasFiles ?? loaded.hasFiles : undefined;
  const embedLocked=seenFiles !== false;
  const modelBaseline={
    llmModelId:known(loaded.llmModelId ?? row.summary_model_id),
    embeddingModelId:known(loaded.embeddingModelId ?? row.embedding_model_id),
  };
  const indexBaseline={};
  for (const key of ["vector_enabled","keyword_enabled","wiki_enabled"]) {
    if (typeof row.indexing_strategy?.[key] === "boolean") indexBaseline[key]=row.indexing_strategy[key];
  }
  const chunkBaseline={};
  for (const [key,min,max] of [["chunk_size",100,10000],["chunk_overlap",0,10000]]) {
    if (boundedInt(row.chunking_config?.[key],min,max)) chunkBaseline[key]=row.chunking_config[key];
  }
  const canEditChunks=Object.keys(chunkBaseline).length===2 && Array.isArray(row.chunking_config?.separators) && row.chunking_config.separators.length>0;
  let synthesisBaseline=known(row.wiki_config?.synthesis_model_id);
  const wikiAvailable=typeof indexBaseline.wiki_enabled==="boolean";

  function panelForm(parent) {
    const form=el("form","",{class:"kb-library-setting-form"});
    const body=el("div","",{class:"kb-library-settings-fields"});
    const state=el("p","",{role:"status",class:"kb-muted"});
    const error=el("p","",{role:"alert",class:"kb-error"});
    const footer=el("footer","",{class:"kb-library-settings-footer"});
    form.append(body,error,state,footer);
    parent.append(form);
    return {form,body,state,error,footer};
  }

  const modelForm=panelForm(modelPane);
  const summary=modelChoice(u,modelForm.body,"llmModelId",t("Summary model","摘要模型"),models,"KnowledgeQA",modelBaseline.llmModelId);
  const embed=modelChoice(u,modelForm.body,"embeddingModelId",t("Embedding model","向量模型"),models,"Embedding",modelBaseline.embeddingModelId);
  summary.disabled=!readySettings || !readyModels;
  embed.disabled=!readySettings || !readyModels || embedLocked;
  if (!readySettings || !readyModels) modelForm.error.textContent=u.errorText(!readySettings ? settingsRead.reason : modelsRead.reason);
  else if (embedLocked) modelForm.body.append(el("p",seenFiles===true ?
    t("The embedding model is locked because this library has documents.","已有文档，向量模型已锁定。") :
    t("Document presence could not be verified; the embedding model cannot be changed.","无法核实是否已有文档，暂不能更改向量模型。"),{class:"kb-muted"}));

  const indexForm=panelForm(indexPane);
  const flags={};
  for (const [key,label] of [
    ["vector_enabled",t("Enable vector index","启用向量索引")],
    ["keyword_enabled",t("Enable keyword index","启用关键词索引")],
    ["wiki_enabled",t("Enable Wiki","启用 Wiki")],
  ]) {
    if (!Object.hasOwn(indexBaseline,key)) continue;
    const input = field(indexForm.body,key,label,{type:"checkbox"});
    input.checked=indexBaseline[key];
    flags[key]=input;
  }
  const wiki=el("div","",{class:"kb-library-settings-fields"});
  const synthesis=modelChoice(u,wiki,"synthesis_model_id",t("Wiki synthesis model","Wiki 合成模型"),models,"KnowledgeQA",synthesisBaseline);
  synthesis.disabled=!readyModels || !wikiAvailable || !row.wiki_config;
  wiki.hidden=!flags.wiki_enabled?.checked;
  if (wikiAvailable) indexForm.body.append(wiki);
  const chunks={};
  if (canEditChunks) {
    for (const [key,label,min] of [
      ["chunk_size",t("Chunk size","分块长度"),100],["chunk_overlap",t("Chunk overlap","分块重叠"),0],
    ]) chunks[key]=field(indexForm.body,key,label,{type:"number",min:String(min),max:"10000",step:"1",value:String(chunkBaseline[key])});
  } else {
    indexForm.body.append(el("p",t("Current chunk settings could not be verified and are not editable.","无法核实现有分块设置，暂不能编辑。"),{class:"kb-muted"}));
  }

  const modelChanges=()=>{
    const result={};
    if (!summary.disabled && summary.value && summary.value!==modelBaseline.llmModelId) result.llmModelId=summary.value;
    if (!embed.disabled && embed.value && embed.value!==modelBaseline.embeddingModelId) result.embeddingModelId=embed.value;
    return result;
  };
  const indexChanges=()=>{
    const indexing={}, chunking={}, result={};
    for (const [key,input] of Object.entries(flags)) if (input.checked!==indexBaseline[key]) indexing[key]=input.checked;
    for (const [key,input] of Object.entries(chunks)) if (String(input.value)!==String(chunkBaseline[key])) chunking[key]=parseInteger(input.value);
    if (Object.keys(indexing).length) result.indexing_strategy=indexing;
    if (Object.keys(chunking).length) result.chunking_config=chunking;
    if (flags.wiki_enabled?.checked && !synthesis.disabled && synthesis.value && synthesis.value!==synthesisBaseline) result.wiki_config={synthesis_model_id:synthesis.value};
    return result;
  };
  hasDraft = () => Object.keys(modelChanges()).length>0 || Object.keys(indexChanges()).length>0;
  function retryReload() {
    if (!hasDraft()) onReload?.(currentSection);
    else status.textContent=t("Saved. Unsaved changes in the other section were kept.","已保存。另一分区的未保存改动已保留。");
  }
  function presentModel() {
    summary.value=modelBaseline.llmModelId;
    embed.value=modelBaseline.embeddingModelId;
  }
  function presentIndex() {
    for (const [key,input] of Object.entries(flags)) input.checked=indexBaseline[key];
    for (const [key,input] of Object.entries(chunks)) input.value=String(chunkBaseline[key]);
    synthesis.value=synthesisBaseline;
    wiki.hidden=!flags.wiki_enabled?.checked;
  }
  function modelSave() {
    const patch=modelChanges();
    if (!Object.keys(patch).length) return;
    const label=t("Save model bindings","保存模型绑定");
    confirm(label,t("Apply these model bindings to this library?","将这些模型绑定应用到当前知识库？"),modelSaveButton,dialog =>
      write(dialog,path+"/settings",{method:"PUT",data:patch},() => {
        Object.assign(modelBaseline,patch);
        presentModel(); update(); retryReload();
      }));
  }
  function indexSave() {
    const patch=indexChanges();
    if (!Object.keys(patch).length) return;
    indexForm.error.textContent="";
    const chunksNow={...chunkBaseline,...patch.chunking_config};
    if (patch.chunking_config && (!boundedInt(chunksNow.chunk_size,100,10000) || !boundedInt(chunksNow.chunk_overlap,0,10000) || chunksNow.chunk_overlap>=chunksNow.chunk_size)) {
      indexForm.error.textContent=t("Chunk overlap must be non-negative and smaller than the chunk size.","分块重叠必须非负且小于分块长度。");
      return;
    }
    if (patch.indexing_strategy && !Object.values({...indexBaseline,...patch.indexing_strategy}).some(Boolean)) {
      indexForm.error.textContent=t("Keep at least one enabled index.","至少保留一种已启用的索引。");
      return;
    }
    // A Wiki-only library can deliberately omit an embedding. Only a confirmed
    // model binding (not a draft in the other pane) can enable either RAG flag.
    const enablingRag=["vector_enabled","keyword_enabled"].some(key =>
      patch.indexing_strategy?.[key]===true && indexBaseline[key]!==true);
    if (enablingRag && !modelBaseline.embeddingModelId.trim()) {
      if (seenFiles===true) {
        indexForm.error.textContent=t("Cannot enable this index. The embedding model is locked because this library has documents.",
          "无法启用此索引。此库已有文档，向量模型已锁定。");
      } else if (embed.disabled) {
        indexForm.error.textContent=t("Cannot enable this index without a saved embedding model. Model bindings are currently unavailable.",
          "没有已保存的向量模型，无法启用此索引。当前无法修改模型绑定。");
      } else {
        indexForm.error.textContent=t("Save an embedding model in Model bindings before enabling vector or keyword indexing.",
          "请先在模型绑定中保存向量模型，再启用向量或关键词索引。");
      }
      return;
    }
    const label=t("Save indexing and chunking","保存索引与分块");
    confirm(label,t("Apply these indexing, Wiki and chunking changes?","应用这些索引、Wiki 与分块更改？"),indexSaveButton,dialog =>
      write(dialog,path,{method:"PUT",data:{config:patch}},() => {
        Object.assign(indexBaseline,patch.indexing_strategy); Object.assign(chunkBaseline,patch.chunking_config);
        if (patch.wiki_config) synthesisBaseline=patch.wiki_config.synthesis_model_id;
        refreshIndexSummary(indexBaseline);
        presentIndex(); update(); retryReload();
      }));
  }
  const modelSaveButton=button(t("Save model bindings","保存模型绑定"),modelSave,{class:"kb-primary"});
  const indexSaveButton=button(t("Save indexing and chunking","保存索引与分块"),indexSave,{class:"kb-primary"});
  const modelCancel=button(t("Cancel model changes","取消模型修改"),() => {presentModel();update();});
  const indexCancel=button(t("Cancel indexing changes","取消索引修改"),() => {presentIndex();indexForm.error.textContent="";update();});
  modelForm.footer.append(modelForm.state,modelCancel,modelSaveButton);
  indexForm.footer.append(indexForm.state,indexCancel,indexSaveButton);
  function update() {
    wiki.hidden=!flags.wiki_enabled?.checked;
    for (const [form,save,cancel,changes] of [[modelForm,modelSaveButton,modelCancel,modelChanges],[indexForm,indexSaveButton,indexCancel,indexChanges]]) {
      const dirty=Object.keys(changes()).length>0;
      save.disabled=cancel.disabled=!dirty;
      form.state.textContent=dirty ? t("Unsaved changes","有未保存修改") : "";
    }
  }
  for (const target of [modelForm.form,indexForm.form]) {
    listen(target,"input",update,signal);
    listen(target,"change",update,signal);
    listen(target,"submit",event => { event.preventDefault(); (target===modelForm.form ? modelSave : indexSave)(); },signal);
  }
  update();
}
