/** Hand-entered text editor; the parent owns the document mutation and provider status. */
const MAX_TITLE = 255;
const MAX_CONTENT = 262_144;
const PREVIEW_LIMIT = 32_000;
const PREVIEW_LINES = 1000;

function length(value) {
  let total = 0;
  for (const _ of value) total++;
  return total;
}

function markdownPreview(u, content, target, readOnly = false) {
  const {el,t}=u;
  target.replaceChildren();
  function inline(parent,text) {
    // An intentionally small Markdown subset. Links/images are labels only;
    // arbitrary source HTML remains ordinary text, not a DOM parse.
    const pattern = /(!?\[([^\]\n]{1,300})\]\(([^\n)]{1,1200})\)|\x60([^\x60\n]{1,1000})\x60|\*\*([^*\n]{1,1000})\*\*|~~([^~\n]{1,1000})~~|\*([^*\n]{1,1000})\*)/g;
    let cursor=0;
    for (const match of text.matchAll(pattern)) {
      if (match.index>cursor) parent.append(el("span",text.slice(cursor,match.index)));
      const [whole,,label,,code,bold,strike,italic]=match;
      if (code!==undefined) parent.append(el("code",code));
      else if (bold!==undefined) parent.append(el("strong",bold));
      else if (strike!==undefined) parent.append(el("del",strike));
      else if (italic!==undefined) parent.append(el("em",italic));
      else if (whole.startsWith("!")) parent.append(el("span",t("[Image not loaded] ","[未加载图片] ")+label,{class:"kb-muted"}));
      else parent.append(el("span",label));
      cursor=match.index+whole.length;
    }
    if (cursor<text.length) parent.append(el("span",text.slice(cursor)));
  }
  const preview=content.slice(0,PREVIEW_LIMIT).split(/\r?\n/);
  let fence, list;
  const closeFence=()=>{ if(fence)target.append(el("pre",fence.join("\n"),{class:"kb-manual-code"})); fence=undefined; };
  for(const line of preview.slice(0,PREVIEW_LINES)) {
    if (/^\s*\x60{3,}(?:[A-Za-z0-9_-]+)?\s*$/.test(line)) {
      if (fence) closeFence(); else fence=[];
      list=undefined;
      continue;
    }
    if (fence) { fence.push(line); continue; }
    if (!line.trim()) { list=undefined; continue; }
    const bullet=/^\s*(?:([-+*])|(\d+)\.)\s+(.+)$/.exec(line);
    if (bullet){
      const tag=bullet[2]?"ol":"ul";
      if (!list || list.tag!==tag) {
        list={tag,node:el(tag)};
        target.append(list.node);
      }
      const item=el("li");
      inline(item,bullet[3]);
      list.node.append(item);
      continue;
    }
    list=undefined;
    const heading=/^(#{1,6})\s+(.+)$/.exec(line), quote=/^>\s?(.*)$/.exec(line);
    // Avoid heading levels larger than the actual editor title.
    const kind=heading?"h"+Math.min(6,heading[1].length+3):quote?"blockquote":"p";
    const block=el(kind);
    inline(block,heading?.[2] ?? quote?.[1] ?? line);
    target.append(block);
  }
  closeFence();
  if (!target.children.length) target.append(el("p",t("Nothing to preview yet.","暂无可预览内容。"),{class:"kb-muted"}));
  if (content.length>PREVIEW_LIMIT || preview.length>PREVIEW_LINES)
    target.append(el("p",readOnly ? t("Only part of the stored body is shown.","这里只显示部分已保存的正文。") : t("Preview shortened on this device. Saving uses the full text.","本机预览已截短；保存仍提交完整正文。"),{class:"kb-muted"}));
}

export function mountManualEditor(u,dialog,{title,content,contentPreview,libraryName,updatedAt,onSave}) {
  const {el,t,button,field,listen}=u;
  const rawTitle=typeof title==="string"?title:"";
  const readOnly=typeof content!=="string";
  const validDate=typeof updatedAt==="string"&&Number.isFinite(Date.parse(updatedAt));
  const validLibrary=typeof libraryName==="string"&&libraryName.trim().length>0;

  const form=dialog.form(t("Save","保存"),async () => {
    const trimmed=titleField.value.trim();
    const editedContent=body && body.value!==initialText ? body.value : undefined;
    if (!trimmed || length(trimmed)>MAX_TITLE) {
      form.submit.disabled=false;
      dialog.error.textContent=t("Enter a title of up to 255 characters.","请输入不超过 255 个字符的标题。");
      titleField.focus?.();
      return;
    }
    if (editedContent!==undefined && (!editedContent.trim() || length(editedContent)>MAX_CONTENT)) {
      form.submit.disabled=false;
      dialog.error.textContent=t("Enter a body of up to 262,144 characters.","请输入不超过 262,144 个字符的正文。");
      setMode("edit");
      body.focus?.();
      return;
    }
    // Do not turn opening or previewing an unchanged editor into an update.
    if (!dirty()) { form.submit.disabled=false; return; }
    await onSave(editedContent===undefined ? {title:trimmed} : {title:trimmed,content:editedContent});
  });
  form.form.setAttribute("class","kb-manual-form");
  const info=el("div","",{class:"kb-manual-context"});
  const titleField=field(info,"title",t("Title","标题"),{required:"",maxlength:String(MAX_TITLE),value:rawTitle,placeholder:t("Document title","文档标题")});
  if (validLibrary || validDate) {
    const metadata=el("dl","",{class:"kb-manual-meta"});
    if (validLibrary) {
      const pair=el("div");
      pair.append(el("dt",t("Knowledge base","知识库")),el("dd",libraryName));
      metadata.append(pair);
    }
    if (validDate) {
      const pair=el("div"), value=el("dd");
      const caption=new Intl.DateTimeFormat(u.zh?"zh-CN":"en-US",{dateStyle:"medium",timeStyle:"short"}).format(new Date(updatedAt));
      value.append(el("time",caption,{datetime:updatedAt}));
      pair.append(el("dt",t("Last updated","上次更新")),value);
      metadata.append(pair);
    }
    info.append(metadata);
  }
  const stage=el("section","",{class:"kb-manual-stage","aria-label":t("Markdown document","Markdown 文档")});
  const bar=el("div","",{class:"kb-manual-bar"});
  const formats=el("div","",{class:"kb-manual-markdown-actions",role:"group","aria-label":t("Markdown formatting","Markdown 格式")});
  const modes=el("div","",{class:"kb-manual-modes",role:"group","aria-label":t("Editor views","编辑器视图")});
  const panes=el("div","",{class:"kb-manual-panes"});
  const source=el("div","",{class:"kb-manual-source"});
  const body=readOnly ? null : field(source,"content",t("Markdown body","Markdown 正文"),{
    kind:"textarea",required:"",rows:"16",value:content,spellcheck:"false",
  });
  const initialText=body?.value, initialTitle=titleField.value;
  const preview=el("section","",{class:"kb-manual-preview","aria-label":t("Local Markdown preview","本地 Markdown 预览")});
  const shown=el("div","",{class:"kb-manual-preview-body"});
  preview.append(el("p",readOnly
    ? t("Preview of a read-only Markdown body. The stored text exceeds the editing limit; you can still rename this document.","正文超过编辑上限，仅供预览；仍可重命名文档。")
    : t("Local preview · not saved","本地预览 · 未提交"),{class:"kb-muted kb-manual-preview-caption"}),shown);
  const count=el("span","",{class:"kb-manual-count"});
  const confirmDiscard=el("section","",{class:"kb-manual-discard",role:"alert","aria-label":t("Unsaved changes","未保存修改")});
  confirmDiscard.hidden=true;
  let mode, allowDiscard=false;

  function dirty(){ return titleField.value!==initialTitle || body?.value!==initialText; }
  function mayClose(){
    if (allowDiscard || !dirty()) return true;
    confirmDiscard.hidden=false;
    keep.focus?.();
    return false;
  }
  function requestClose(){
    if (typeof dialog.setBeforeClose==="function"&&typeof dialog.requestClose==="function") dialog.requestClose();
    else if (mayClose()) {
      if (typeof dialog.requestClose==="function") dialog.requestClose(); else dialog.close();
    }
  }
  const cancel=button(t("Cancel","取消"),requestClose);
  const keep=button(t("Keep editing","继续编辑"),()=>{
    confirmDiscard.hidden=true;
    setMode(mode==="preview" && !readOnly ? "edit" : mode);
    (body ?? titleField).focus?.();
  });
  const discard=button(t("Discard changes","放弃修改"),()=>{allowDiscard=true;requestClose();},{class:"kb-danger"});
  const decision=el("div","",{class:"kb-actions"});
  decision.append(keep,discard);
  confirmDiscard.append(el("p",t("Discard your unsaved changes?","放弃未保存的修改？")),decision);
  dialog.setBeforeClose?.(mayClose);

  function update(){
    const value=body?.value ?? contentPreview ?? "";
    const lines=value ? value.split(/\r?\n/).length : 0;
    const chars=length(value);
    count.textContent=u.zh ? chars+" 个字符 · "+lines+" 行" :
      chars+(chars===1?" character · ":" characters · ")+lines+(lines===1?" line":" lines");
    if (mode!=="edit") markdownPreview(u,value,shown,readOnly);
  }
  const modeControls=new Map();
  function setMode(next) {
    mode=next;
    panes.setAttribute("data-mode",next);
    source.hidden=next==="preview";
    preview.hidden=next==="edit";
    for (const [name,control] of modeControls) control.setAttribute("aria-pressed",String(name===next));
    for (const control of formats.children) control.disabled=next==="preview";
    update();
  }
  for (const [key,label] of [["edit",t("Edit","编辑")],["split",t("Split","分屏")],["preview",t("Preview","预览")]]) {
    if (readOnly && key!=="preview") continue;
    const control=button(label,()=>setMode(key),{"aria-pressed":"false"});
    modeControls.set(key,control);
    modes.append(control);
  }

  function insert({prefix,suffix="",kind="inline",lineTransform}) {
    if (!body || mode==="preview" || dialog.signal.aborted) return;
    const value=body.value;
    let start=body.selectionStart ?? value.length, end=body.selectionEnd ?? start;
    let replacement, from, to;
    if (kind==="line") {
      const lastPosition=end>start && value[end-1]==="\n" ? end-1 : end;
      start=start===0 ? 0 : value.lastIndexOf("\n",start-1)+1;
      const boundary=value.indexOf("\n",lastPosition);
      end=boundary<0 ? value.length : boundary;
      replacement=value.slice(start,end).split("\n").map((line,index)=>lineTransform ? lineTransform(line,index) : prefix+line).join("\n");
      from=start; to=start+replacement.length;
    } else {
      replacement=prefix+value.slice(start,end)+suffix;
      from=start+prefix.length;
      to=end+prefix.length;
    }
    const next=value.slice(0,start)+replacement+value.slice(end);
    if (length(next)>MAX_CONTENT) {
      dialog.error.textContent=t("Formatting would exceed the body limit.","格式化后将超过正文长度限制。");
      return;
    }
    body.value=next;
    body.focus?.();
    body.setSelectionRange?.(from,to);
    update();
  }
  for (const [symbol,label,opts] of [
    ["B",t("Bold","粗体"),{prefix:"**",suffix:"**"}],
    ["I",t("Italic","斜体"),{prefix:"*",suffix:"*"}],
    ["S",t("Strikethrough","删除线"),{prefix:"~~",suffix:"~~"}],
    ["<>",t("Inline code","行内代码"),{prefix:"\x60",suffix:"\x60"}],
    ["H",t("Heading","标题"),{prefix:"## ",kind:"line"}],
    ["•",t("Bulleted list","项目列表"),{prefix:"- ",kind:"line"}],
    ["1.",t("Numbered list","编号列表"),{kind:"line",lineTransform:(line,index)=>(index+1)+". "+line}],
    ["❯",t("Blockquote","引用"),{prefix:"> ",kind:"line"}],
    ["{}",t("Code block","代码块"),{prefix:"\n\x60\x60\x60\n",suffix:"\n\x60\x60\x60\n"}],
  ]) if (!readOnly) formats.append(button(symbol,()=>insert(opts),{"aria-label":label,title:label}));

  if (body) listen(body,"input",update,dialog.signal);
  bar.append(formats,modes);
  panes.append(source,preview);
  stage.append(bar,panes);
  form.form.append(info,stage,confirmDiscard);
  form.finish({actions:[cancel],feedback:count});
  setMode(readOnly ? "preview" : globalThis.matchMedia?.("(min-width: 900px)").matches ? "split" : "edit");
}
