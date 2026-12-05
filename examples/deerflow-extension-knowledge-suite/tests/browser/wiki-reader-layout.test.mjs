import assert from "node:assert/strict";
import test from "node:test";
import { ui } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/shared/ui.mjs";
import { mountWiki } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/wiki/wiki.mjs";

class Node {
  constructor(tag){ this.tag=tag; this.attrs={}; this.children=[]; this.handlers={}; this.value=""; }
  set textContent(text){ this.text=String(text); this.children=[]; }
  get textContent(){ return (this.text ?? "")+this.children.map(node=>node.textContent).join(" "); }
  setAttribute(key,value){ this.attrs[key]=String(value); }
  append(...nodes){ this.children.push(...nodes); }
  replaceChildren(...nodes){ this.text=""; this.children=[...nodes]; }
  addEventListener(name,handler){ this.handlers[name]=handler; }
  emit(name){ this.handlers[name]?.({preventDefault(){}}); }
  find(match){ return match(this) ? this : this.children.map(node=>node.find(match)).find(Boolean); }
  focus(){ this.focused=true; }
}
const base="/api/extensions/knowledge-platform/libraries/fixtures/wiki";
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const entry=(index)=>({slug:"topic/article-"+index,title:"Article "+index,page_type:"concept",status:"published",version:1,
  updated_at:"2026-12-03T10:00:00Z",summary:"Summary "+index,category_path:index>1?["Docs","Setup"]:[]});
const folder={id:"docs-1",name:"Docs",page_count:50,has_children:false};
const byClass=(scope,name)=>scope.find(node=>node.attrs.class?.split(" ").includes(name));
const byButton=(scope,label)=>scope.find(node=>node.tag==="button" && (node.attrs["aria-label"]??node.textContent)===label);
async function fixture(run,{manager=false,initialSlug,index,respond}={}) {
  const previous=globalThis.document;
  globalThis.document={createElement:tag=>new Node(tag),createElementNS:(namespace,tag)=>Object.assign(new Node(tag),{namespace})};
  const root=new Node("root"), scope=new AbortController(), calls=[], route=[];
  const controls=ui(root,{locale:"en",signal:scope.signal,async requestBackend(absolute,opts){
    assert.ok(absolute.startsWith(base));
    assert.equal(opts.method,"GET","browsing Wiki must not mutate data");
    const [path,query=""]=absolute.slice(base.length).split("?");
    const params=new URLSearchParams(query);
    calls.push({path,params});
    const response=respond?.(path,params,opts);
    if(response) return await response;
    if(path==="/index") return Response.json(index??{groups:[{type:"concept",total:1,items:[entry(1)]}]});
    if(path==="/folders") return Response.json({folders:[]});
    if(path==="/pages") return Response.json({pages:[entry(1)],page:1,total_pages:1});
    if(path==="/search") return Response.json({pages:[entry(1)]});
    if(path.startsWith("/pages/")) return Response.json({...entry(1),content:"Safe body"});
    return new Response(null,{status:404});
  }});
  const click=async (label,node=root) => { const control=byButton(node,label); assert.ok(control,label); control.emit("click");await tick(); };
  try{
    mountWiki(root,controls,{path:"/libraries/fixtures/wiki",signal:scope.signal,manager,initialSlug,onNavigate:slug=>route.push(slug)});
    await tick();
    await run({root,calls,click,scope,route});
  } finally { scope.abort(); globalThis.document=previous; }
}

test("a one-type Index starts with real Knowledge counter and a compact folder tree",async()=>{
  await fixture(async({root,calls,click})=>{
    const sidebar=byClass(root,"kb-wiki-sidebar");
    assert.equal(sidebar.children[1].attrs["aria-current"],"page");
    assert.equal(sidebar.children[2].tag,"hr");
    assert.equal(byButton(sidebar,"Knowledge, 1").attrs["aria-pressed"],"true");
    assert.equal(byButton(sidebar,"Summaries, 0"),undefined);
    assert.match(sidebar.textContent,/Article 1/);
    assert.doesNotMatch(sidebar.textContent,/Summary 1|All Wiki pages|No subfolders/);
    assert.ok(calls.some(({path,params})=>path==="/pages"&&params.get("category_depth")==="0"&&params.get("page_type")?.includes("concept")));
    await click("Toggle Wiki outline");
    assert.match(sidebar.textContent,/Summary 1/);
    assert.ok(byClass(sidebar,"kb-wiki-list-date"));
    assert.equal(calls.filter(({path})=>path==="/pages").at(-1).params.has("category_depth"),false);
  });
});

test("a real folder expands inline, pages stay under it, and collapse keeps the root directory",async()=>{
  await fixture(async({root,calls,click})=>{
    const sidebar=byClass(root,"kb-wiki-sidebar");
    assert.equal(byButton(sidebar,"Docs").attrs["aria-expanded"],"false");
    assert.equal(calls.some(({params})=>params.has("folder_id")),false);
    await click("Docs");
    const branch=byClass(sidebar,"kb-wiki-folder-branch");
    assert.ok(branch);
    assert.equal(byButton(sidebar,"Docs").attrs["aria-expanded"],"true");
    assert.ok(byButton(branch,"Article 2"));
    assert.ok(byButton(sidebar,"Article 1"));
    assert.ok(calls.some(({path,params})=>path==="/pages"&&params.get("folder_id")==="docs-1"));
    await click("Docs");
    assert.equal(byButton(sidebar,"Docs").attrs["aria-expanded"],"false");
    assert.equal(branch.hidden,true);
    assert.ok(byButton(sidebar,"Article 1"));
  },{respond(path,params){
    if(path==="/folders")return Response.json({folders:params.has("parent_id")?[]:[folder]});
    if(path==="/pages"&&params.has("folder_id"))return Response.json({pages:[entry(2)],page:1,total_pages:1});
  }});
});

test("Index renders counts, real nested categories and all visible entries before its exact cursor",async()=>{
  const items=Array.from({length:50},(_,i)=>entry(i+1));
  items[1].summary="<script>escaped</script> only text";
  await fixture(async({root,calls,click})=>{
    const reader=byClass(root,"kb-wiki-reading");
    assert.match(reader.textContent,/Concepts\s*\(51\)/);
    assert.ok(byButton(reader,"Article 50"),"do not skip entries 41–50");
    const category=byClass(reader,"kb-wiki-index-category");
    assert.match(category.textContent,/Docs.*Setup.*Article 2/);
    assert.match(category.textContent,/<script>escaped<\/script> only text/);
    assert.equal(category.find(node=>node.tag==="script"),undefined);
    await click("More index entries",reader);
    assert.ok(byButton(reader,"Article 51"));
    assert.equal(reader.find(node=>node.tag==="button"&&node.textContent==="More index entries").hidden,true);
    assert.ok(calls.some(({path,params})=>path==="/index"&&params.get("cursor")==="concept:50"));
  },{index:{groups:[{type:"concept",total:51,items,next_cursor:"concept:50"}]},respond(path,params){
    if(path==="/index"&&params.get("cursor")==="concept:50") return Response.json({groups:[{type:"concept",total:51,items:[entry(51)]}]});
  }});
});

test("search hides directory chrome and keeps contextual date on results",async()=>{
  await fixture(async({root,calls})=>{
    const sidebar=byClass(root,"kb-wiki-sidebar"), form=byClass(root,"kb-wiki-search");
    form.find(node=>node.attrs.name==="wiki_query").value="abc";
    form.emit("submit");
    await tick();
    assert.equal(byButton(sidebar,"Wiki index").hidden,true);
    assert.equal(byClass(sidebar,"kb-wiki-sidebar-heading").hidden,true);
    assert.ok(byClass(sidebar,"kb-wiki-list-date"));
    assert.ok(calls.some(({path,params})=>path==="/search"&&params.get("q")==="abc"));
    byButton(sidebar,"Clear Wiki search").emit("click");
    await tick();
    assert.equal(byButton(sidebar,"Wiki index").hidden,false);
    assert.equal(byClass(sidebar,"kb-wiki-sidebar-heading").hidden,false);
  });
});

test("a collapsed folder ignores its late response so reopening only shows the current request",async()=>{
  let reply, branchCount=0;
  await fixture(async({root,click})=>{
    const sidebar=byClass(root,"kb-wiki-sidebar");
    await click("Docs");
    assert.equal(branchCount,1);
    await click("Docs");
    await click("Docs");
    const branch=byClass(sidebar,"kb-wiki-folder-branch");
    assert.ok(byButton(branch,"Article 3"));
    reply(Response.json({pages:[entry(2)],page:1,total_pages:1}));
    await tick();
    assert.ok(byButton(branch,"Article 3"));
    assert.equal(byButton(branch,"Article 2"),undefined);
  },{respond(path,params){
    if(path==="/folders")return Response.json({folders:params.has("parent_id")?[]:[folder]});
    if(path==="/pages"&&params.has("folder_id")) {
      if(++branchCount===1) return new Promise(resolve=>{reply=resolve;});
      return Response.json({pages:[entry(3)],page:1,total_pages:1});
    }
  }});
});

test("administrator uses explicit folder actions rather than an invisible last-opened creation target",async()=>{
  await fixture(async({root,click})=>{
    const sidebar=byClass(root,"kb-wiki-sidebar");
    await click("Docs");
    const menu=byClass(sidebar,"kb-wiki-folder-menu");
    assert.ok(menu);
    assert.ok(byButton(menu,"New subfolder in Docs"));
    assert.ok(byButton(menu,"New page in Docs"));
    assert.ok(byButton(sidebar,"New Wiki folder"),"global creation still has a top-level destination");
  },{manager:true,respond(path,params){
    if(path==="/folders")return Response.json({folders:params.has("parent_id")?[]:[folder]});
  }});
});

test("native Wiki mode control has connected tree/list buttons and one simple Index title",async()=>{
  await fixture(async({root,click,calls})=>{
    const modes=byClass(root,"kb-wiki-view-mode");
    assert.ok(modes);
    assert.equal(byButton(modes,"Tree view").attrs["aria-pressed"],"true");
    assert.equal(byButton(modes,"Toggle Wiki outline").attrs["aria-pressed"],"false");
    const reader=byClass(root,"kb-wiki-reading");
    const header=byClass(reader,"kb-wiki-index-header");
    assert.equal(header.find(node=>node.tag==="h3").textContent,"Index");
    assert.equal(byClass(header,"kb-wiki-index-badge").textContent,"Directory");
    await click("Toggle Wiki outline",modes);
    assert.equal(byButton(modes,"Tree view").attrs["aria-pressed"],"false");
    assert.equal(calls.filter(({path})=>path==="/pages").at(-1).params.has("category_depth"),false);
    await click("Tree view",modes);
    assert.equal(byButton(modes,"Tree view").attrs["aria-pressed"],"true");
    assert.equal(calls.filter(({path})=>path==="/pages").at(-1).params.get("category_depth"),"0");
  });
});

test("Wiki keeps the selected entity and its route in sync as links, article back and Index are used",async()=>{
  const rows=[
    {...entry(1),page_type:"entity",version:3,summary:"Real entity lead",
      content:"# Article 1\n\nThe [[topic/article-2|related entity]] body."},
    {...entry(2),page_type:"entity",version:5,content:"Related body."},
  ];
  await fixture(async({root,click,route})=>{
    const sidebar=byClass(root,"kb-wiki-sidebar"), reader=byClass(root,"kb-wiki-reading");
    await click("Article 1",reader);
    assert.equal(byButton(sidebar,"Article 1").attrs["aria-current"],"page");
    assert.match(byClass(reader,"kb-wiki-article-summary").textContent,/Real entity lead/);
    assert.equal(reader.find(n=>n.attrs["data-wiki-meta"]==="type").textContent.trim(),"Entity");
    assert.equal(reader.find(n=>n.attrs["data-wiki-meta"]==="version").textContent,"v3");
    const primary=byClass(reader,"kb-wiki-markdown");
    assert.equal(primary.find(n=>n.tag==="h4"),undefined,"do not repeat first # title");
    assert.ok(byClass(primary,"kb-wiki-inline-link"));
    await click("related entity",primary);
    assert.equal(byButton(sidebar,"Article 1").attrs["aria-current"],"false");
    assert.equal(byButton(sidebar,"Article 2").attrs["aria-current"],"page");
    assert.match(reader.textContent,/Related body/);
    await click("Back to Article 1",reader);
    assert.equal(byButton(sidebar,"Article 1").attrs["aria-current"],"page");
    await click("Back to Index",reader);
    assert.equal(byButton(sidebar,"Wiki index").attrs["aria-current"],"page");
    assert.deepEqual(route,["topic/article-1","topic/article-2","topic/article-1",""]);
  },{index:{groups:[{type:"entity",total:2,items:rows}]},respond(path){
    if(path==="/pages")return Response.json({pages:rows,page:1,total_pages:1});
    if(path.startsWith("/pages/"))return Response.json(rows.find(row=>path==="/pages/"+row.slug));
  }});
});

test("the Wiki reader renders real nested Markdown lists and bounded MathML without trusting raw HTML",async()=>{
  const body=String.raw`# Article 1

1. Compare **factors**.
   - Give $A^T A=GG^T$ and $\frac{x_1}{\sqrt{2}}$.
   - Hide [Unsafe](javascript:alert) and ![Image](https://example.invalid/a.svg).
2. Then check $\unsupported{X}$.

$$
B=\begin{pmatrix}0& D^T\\D&0\end{pmatrix}
$$

<script>not executable</script>`;
  await fixture(async({root,click})=>{
    await click("Article 1",byClass(root,"kb-wiki-sidebar"));
    const reader=byClass(root,"kb-wiki-markdown");
    assert.ok(reader.find(n=>n.tag==="ol")?.find(n=>n.tag==="li")?.find(n=>n.tag==="ul"));
    assert.equal(reader.find(n=>n.tag==="math")?.namespace,"http://www.w3.org/1998/Math/MathML");
    for(const type of ["msup","msub","mfrac","msqrt","mtable","mtr","mtd"]) assert.ok(reader.find(n=>n.tag===type),type);
    assert.match(byClass(reader,"kb-wiki-math-fallback").textContent,/unsupported/);
    assert.equal(reader.find(n=>["img","script"].includes(n.tag)),undefined);
    assert.equal(reader.find(n=>n.attrs.href?.includes("javascript")),undefined);
  },{respond(path){
    if(path==="/pages/topic/article-1")return Response.json({...entry(1),content:body});
  }});
});

test("a late article read never changes the active route or the real source/backlink footer",async()=>{
  const first={...entry(1),content:"Entity body",in_links:["topic/article-2"],
    in_link_titles:{"topic/article-2":"Verified backlink title"},
    sources:[{id:"doc-1",title:"Original paper"}]};
  const second={...entry(2),content:"Late body"};
  let finishSecond;
  await fixture(async({root,click,route})=>{
    const sidebar=byClass(root,"kb-wiki-sidebar"), reader=byClass(root,"kb-wiki-reading");
    await click("Article 1",sidebar);
    const footer=byClass(reader,"kb-wiki-reader-footer");
    assert.match(footer.find(node=>node.attrs["data-wiki-footer"]==="sources").textContent,/Original paper/);
    await click("Verified backlink title",footer);
    assert.equal(typeof finishSecond,"function");
    await click("Article 1",sidebar);
    finishSecond(Response.json(second));
    await tick();
    assert.doesNotMatch(reader.textContent,/Late body/);
    assert.equal(byButton(sidebar,"Article 1").attrs["aria-current"],"page");
    assert.ok(route.every(slug=>slug==="topic/article-1"));
  },{respond(path){
    if(path==="/pages/topic/article-1")return Response.json(first);
    if(path==="/pages/topic/article-2")return new Promise(resolve=>{finishSecond=resolve;});
  }});
});

test("a populated Wiki tree never shows the empty-root message, even before collapsed folders finish loading",async()=>{
  let loadFolders;
  await fixture(async({root,calls})=>{
    const sidebar=byClass(root,"kb-wiki-sidebar");
    assert.ok(byButton(sidebar,"Knowledge, 27"));
    assert.ok(calls.some(({path,params})=>path==="/pages"&&params.get("category_depth")==="0"));
    assert.doesNotMatch(sidebar.textContent,/No visible Wiki pages here/);
    loadFolders(Response.json({folders:[folder]}));
    await tick();
    assert.equal(byButton(sidebar,"Docs").attrs["aria-expanded"],"false");
    assert.doesNotMatch(sidebar.textContent,/No visible Wiki pages here/);
  },{index:{groups:[{type:"concept",total:27,items:[entry(2)]}]},respond(path){
    if(path==="/folders")return new Promise(resolve=>{loadFolders=resolve;});
    if(path==="/pages")return Response.json({pages:[],page:1,total:0,total_pages:0});
  }});
});

test("empty Wiki tree and index stay blank, but explicit search reports no matches",async()=>{
  let loadFolders;
  await fixture(async({root})=>{
    const sidebar=byClass(root,"kb-wiki-sidebar");
    const form=byClass(sidebar,"kb-wiki-search");
    assert.doesNotMatch(sidebar.textContent,/No visible Wiki pages here/);
    loadFolders(Response.json({folders:[]}));
    await tick();
    assert.doesNotMatch(sidebar.textContent,/No visible Wiki pages here/);
    assert.ok(byButton(sidebar,"Wiki index").hidden);
    assert.doesNotMatch(root.textContent,/No indexed pages are available/);
    form.find(node=>node.attrs.name==="wiki_query").value="does-not-match";
    form.emit("submit");
    await tick();
    assert.match(sidebar.textContent,/No matching Wiki pages/);
    assert.doesNotMatch(sidebar.textContent,/No visible Wiki pages here/);
  },{index:{groups:[]},respond(path){
    if(path==="/folders")return new Promise(resolve=>{loadFolders=resolve;});
    if(path==="/pages"||path==="/search")return Response.json({pages:[],page:1,total:0,total_pages:0});
  }});

  await fixture(async({root})=>{
    const sidebar=byClass(root,"kb-wiki-sidebar");
    assert.ok(byButton(sidebar,"Docs"));
    assert.doesNotMatch(sidebar.textContent,/No visible Wiki pages here/);
  },{index:{groups:[]},respond(path){
    if(path==="/folders")return Response.json({folders:[{...folder,page_count:0}]});
    if(path==="/pages")return Response.json({pages:[],page:1,total:0,total_pages:0});
  }});
});
