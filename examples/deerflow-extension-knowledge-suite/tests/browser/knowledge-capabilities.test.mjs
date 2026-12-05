import assert from "node:assert/strict";
import test from "node:test";
import extension from "../../deerflow_extension_knowledge_suite/browser/static/index.mjs";

class Node {
  constructor(tag) { this.tag=tag; this.children=[]; this.attrs={}; this.handlers={}; this.value=""; }
  set textContent(text) { this.text=String(text); this.children=[]; }
  get textContent() { return (this.text ?? "") + this.children.map(child=>child.textContent).join(" "); }
  setAttribute(key,value) { this.attrs[key]=value; if (key==="value") this.value=value; }
  append(...children) {
    this.children.push(...children);
    if (this.tag==="select" && !this.value) this.value=children.find(child=>child.tag==="option")?.value ?? "";
  }
  replaceChildren(...children) { this.children=[]; this.text=""; this.append(...children); }
  addEventListener(name, handler) { this.handlers[name]=handler; }
  emit(name) { return this.handlers[name]?.({ preventDefault(){} }); }
  find(wanted) {
    if (wanted(this)) return this;
    for (const child of this.children) { const found=child.find(wanted); if (found) return found; }
  }
  focus() { this.focused = true; }
  showModal() { this.open=true; }
  close() { this.open=false; this.emit("close"); }
}
const library={resource_id:"alpha",title:"Operations",document_count:1,operations:["browse","manual","ingest","status"]};
const page={slug:"guide/setup",title:"Setup guide",page_type:"concept",status:"published",version:7,
  content:"# Read first\n![No image](https://outside.invalid/a)\n<script>example</script>\n[Blocked](javascript:5)\n[Official](https://docs.example/path)"};
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const json=Response.json;
const model={id:"r1",name:"rerank-fixture",type:"Rerank",source:"remote",status:"active",is_builtin:false,parameters:{base_url:"https://models.example",provider:"generic"}};
const wiki="/libraries/alpha/wiki";
const prefix="/api/extensions/knowledge-platform";
const rev="a".repeat(64);

async function fixture(role, work, options={}) {
  const previous=globalThis.document, previousWindow=globalThis.window;
  globalThis.document={createElement:tag=>new Node(tag),...(options.svg ? {createElementNS:(_ns,tag)=>new Node(tag)} : {})};
  const pages=options.url ? [new URL(options.url)] : [];
  let position=0, onPop;
  if (options.url) globalThis.window={
    get location() { return pages[position]; },
    history:{state:null,pushState(_state,_title,url){ pages.splice(++position,pages.length,new URL(url)); },
      replaceState(_state,_title,url){ pages[position]=new URL(url); }},
    addEventListener(name, listener){ if (name==="popstate") onPop=listener; },
  };
  const root=new Node("root"), calls=[];
  const controller=new AbortController();
  const instance=extension.surfaces[0].mount(root,{
    locale:"en",signal:controller.signal,
    async requestBackend(path,request) {
      assert.ok(path.startsWith(prefix));
      path=path.slice(prefix.length);
      const entry={path,method:request?.method ?? "GET",data:request?.body ? JSON.parse(request.body) : undefined};
      calls.push(entry);
      const match=options.respond?.(entry);
      if(match) return match;
      if (path==="/libraries") return json({items:[library],role});
      if (path==="/libraries/alpha") return json({...library,indexing_strategy:{wiki_enabled:options.enabled!==false}});
      if (path.includes("/spaces/tenant/resources/alpha/documents?"))
        return json({items:[{id:"doc1",title:"Manual.md",status:"completed"}],page:1,page_size:20,total:1});
      if (path==="/libraries/alpha/documents/doc1") return json({id:"doc1",title:"Manual.md",status:"completed"});
      if (path.startsWith("/libraries/alpha/documents/doc1/chunks?"))
        return json({items:[{id:"chunk1",content:"Read-only parsed text",chunk_index:0}],page:1,page_size:20,total:1});
      if (path.startsWith(wiki+"/pages?") || path.startsWith(wiki+"/search?")) return json({pages:[page],page:1,total_pages:1});
      if (path===wiki+"/pages/guide/setup") return json(page);
      if (path.startsWith(wiki+"/folders")) return json({folders:[]});
      if (path.startsWith(wiki+"/graph?")) return json({nodes:[page],edges:[],meta:{truncated:true,total:75,returned:1}});
      if (path==="/models") return json({items:[model]});
      if (path==="/models/providers") return json({items:[]});
      if (path==="/retrieval/settings") return json({revision:rev,config:{embedding_top_k:20,rerank_model_id:"r1",rerank_top_k:10,rerank_threshold:0}});
      if (path.endsWith("/tags")) return json({items:[]});
      return new Response(null,{status:404});
    },
  });
  const btn=label=>root.find(n=>n.tag==="button" && (n.attrs["aria-label"] ?? n.textContent)===label);
  const click=async label=>{ const element=btn(label); assert.ok(element,label); element.emit("click"); await tick(); };
  const input=name=>root.find(n=>n.attrs.name===name);
  const submit=async name=>{
    const form=root.find(n=>n.tag==="form" && n.find(candidate=>candidate.attrs.name===name));
    assert.ok(form,name); form.emit("submit"); await tick();
  };
  const back=async()=>{
    assert.ok(position > 0); position-=1; onPop?.(); await tick();
  };
  try { await tick(); await work({root,calls,btn,click,input,submit,back}); }
  finally { controller.abort(); instance.dispose(); globalThis.document=previous; globalThis.window=previousWindow; }
}

test("same-library Wiki and graph preserve the nav and all available tabs throughout switching", async()=>{
  await fixture("viewer",async({root,calls,btn,click,back})=>{
    await click("Operations");
    const header=root.find(n=>n.attrs.class==="kb-library-detail-shell");
    const wikiButton=btn("Wiki"), graphButton=btn("Wiki graph");
    assert.ok(header && wikiButton && graphButton);
    wikiButton.emit("click");
    assert.equal(root.find(n=>n.attrs.class==="kb-library-detail-shell"),header);
    assert.equal(btn("Wiki graph"),graphButton);
    assert.equal(wikiButton.attrs["aria-current"],"page");
    await tick();
    graphButton.emit("click");
    assert.equal(btn("Wiki"),wikiButton);
    assert.equal(graphButton.attrs["aria-current"],"page");
    await tick();
    assert.equal(calls.filter(call=>call.path==="/libraries/alpha").length,1);
    await back();
    assert.equal(btn("Wiki"),wikiButton);
    assert.equal(wikiButton.attrs["aria-current"],"page");
  },{url:"http://localhost/workspace/extensions/knowledge-center/library"});
});

test("viewer lazily reads enabled Wiki and graph; external images and executable links never become DOM",async()=>{
  await fixture("viewer",async({root,calls,btn,click})=>{
    assert.equal(btn("Retrieval settings"),undefined);
    await click("Operations");
    assert.equal(calls.some(r=>r.path.includes("/wiki/")),false);
    await click("Wiki");
    assert.ok(calls.some(r=>r.path.startsWith(wiki+"/pages?")));
    assert.equal(calls.some(r=>r.path.startsWith(wiki+"/graph?")),false);
    await click("Setup guide");
    assert.ok(calls.some(r=>r.path===wiki+"/pages/guide/setup"));
    assert.match(root.textContent,/Read first/);
    assert.equal(root.find(n=>["script","img"].includes(n.tag)),undefined);
    const anchor=root.find(n=>n.tag==="a");
    assert.equal(anchor.attrs.href,"https://docs.example/path");
    assert.equal(anchor.attrs.rel,"noopener noreferrer");
    assert.equal(btn("Edit Wiki page"),undefined);
    await click("Wiki graph");
    assert.ok(calls.some(r=>r.path.startsWith(wiki+"/graph?mode=overview")));
    assert.match(root.textContent,/truncated/i);
  });
  await fixture("viewer",async({btn,click})=>{
    await click("Operations");
    assert.equal(btn("Wiki"),undefined);
    assert.equal(btn("Wiki graph"),undefined);
  },{enabled:false});
});

test("a stale graph URL for a RAG-only library falls back to documents without a Wiki request",async()=>{
  await fixture("viewer",async({root,calls,btn})=>{
    assert.equal(globalThis.window.location.searchParams.get("tab"),"documents");
    assert.equal(btn("Documents").attrs["aria-current"],"page");
    assert.match(root.textContent,/Manual[.]md/);
    assert.ok(!calls.some(row=>row.path.includes("/wiki/")));
  },{enabled:false,url:"http://localhost/workspace/extensions/knowledge-center/library?kb=alpha&tab=graph"});
});

test("Wiki edit carries version and preserves the draft on conflict, with no auto replay",async()=>{
  await fixture("manager",async({root,calls,input,click,submit,btn})=>{
    await click("Operations"); await click("Wiki"); await click("Setup guide"); await click("Edit Wiki page");
    input("wiki_content").value="my draft";
    await submit("wiki_content");
    const writes=calls.filter(r=>r.method==="PUT");
    assert.equal(writes.length,1);
    assert.equal(writes[0].data.version,7);
    assert.equal(writes[0].data.status,"published");
    assert.equal(input("wiki_content").value,"my draft");
    assert.match(root.textContent,/relo(ad|ading)/i);
    assert.ok(btn("Reload saved page"));
  },{respond:r=>r.method==="PUT" ? json({detail:{code:"wiki_version_conflict"}},{status:409}) : undefined});
});

test("opening viewer document details defaults to indexed chunks, scoped to the admitted document",async()=>{
  await fixture("viewer",async({root,calls,click})=>{
    await click("Operations"); await click("Manual.md");

    assert.match(root.textContent,/Read-only parsed text/);
    assert.ok(calls.some(r=>r.path==="/libraries/alpha/documents/doc1/chunks?page=1&page_size=20"));
    assert.ok(!calls.some(r=>/\/files|gallery|download/.test(r.path)));
  });
});

test("retrieval settings save only edited fields with revision and show returned canonical values",async()=>{
  await fixture("manager",async({root,calls,click,input,submit})=>{
    assert.equal(calls.some(r=>r.path==="/retrieval/settings"),false);
    await click("Retrieval settings");
    assert.match(root.textContent,/tenant/i);
    input("embedding_top_k").value="32";
    await submit("embedding_top_k");
    assert.deepEqual(calls.find(r=>r.method==="PUT")?.data,{revision:rev,config:{embedding_top_k:32}});
    assert.equal(input("embedding_top_k").value,"32");
    const reload = root.find(n=>n.tag==="button" && n.attrs["aria-label"]==="Reload settings");
    assert.equal(reload.textContent.trim(),"");
    assert.ok(reload.find(n=>n.attrs["data-glyph"]==="refresh"));
    assert.match(root.find(n=>n.attrs.class==="kb-settings-toast").textContent,/Saved/);
  },{respond:r=>r.method==="PUT" ? json({revision:"b".repeat(64),config:{embedding_top_k:32,rerank_model_id:"r1",rerank_top_k:10,rerank_threshold:0}}) : undefined});
});

test("protected Wiki content stays read-only and title-only publishing never clobbers the hidden body",async()=>{
  await fixture("manager",async({calls,click,input,submit})=>{
    await click("Operations"); await click("Wiki"); await click("Setup guide"); await click("Edit Wiki page");
    assert.equal(input("wiki_content").attrs.readonly,"");
    input("wiki_title").value="New title";
    await submit("wiki_title");
    assert.deepEqual(calls.find(r=>r.method==="PUT")?.data,{title:"New title",status:"published",version:7});
  },{respond:r=>{
    if (r.path===wiki+"/pages/guide/setup") return json({...page,content_editable:false});
  }});
});

test("conflict reconciliation does not discard the Wiki draft until the administrator confirms",async()=>{
  await fixture("manager",async({calls,click,input,submit,btn})=>{
    await click("Operations"); await click("Wiki"); await click("Setup guide"); await click("Edit Wiki page");
    input("wiki_content").value="unsaved draft";
    await submit("wiki_content"); await click("Reload saved page");
    assert.equal(input("wiki_content").value,"unsaved draft");
    assert.ok(btn("Discard draft and reload"));
    assert.equal(calls.filter(record=>record.path===wiki+"/pages/guide/setup" && record.method==="GET").length,1);
    await click("Discard draft and reload");
    assert.equal(calls.filter(record=>record.path===wiki+"/pages/guide/setup" && record.method==="GET").length,2);
  },{respond:r=>r.method==="PUT" ? json({detail:{code:"wiki_version_conflict"}},{status:409}) : undefined});
});

test("a single parsed chunk is requested only by explicit action within its known document",async()=>{
  await fixture("viewer",async({root,calls,click})=>{
    await click("Operations"); await click("Manual.md");
    assert.ok(!calls.some(record=>record.path.endsWith("/chunks/chunk1")));
    await click("Read chunk 1");
    assert.match(root.textContent,/Expanded chunk with verified text/);
    assert.ok(calls.some(record=>record.path==="/libraries/alpha/documents/doc1/chunks/chunk1"));
  },{respond:r=>r.path.endsWith("/documents/doc1/chunks/chunk1") ? json({id:"chunk1",content:"Expanded chunk with verified text"}) : undefined});
});

test("maintenance and historical restore send a mutation only after separate confirmation",async()=>{
  await fixture("manager",async({root,calls,click})=>{
    const confirm = async () => {
      const form = root.find(n=>n.tag==="dialog").find(n=>n.tag==="form");
      assert.ok(form); form.emit("submit"); await tick();
    };
    await click("Operations"); await click("Wiki");
    await click("Wiki maintenance"); await click("Auto-fix Wiki issues");
    assert.ok(!calls.some(record=>record.method==="POST"));
    await confirm();
    assert.deepEqual(calls.find(record=>record.method==="POST")?.data,{confirm:true});
    assert.ok(calls.some(record=>record.path===wiki+"/auto-fix" && record.method==="POST"));
    await click("Close");
    await click("Setup guide"); await click("Version history"); await click("Version 3"); await click("Restore this version");
    assert.ok(!calls.some(record=>record.path===wiki+"/revert"));
    await confirm();
    assert.deepEqual(calls.find(record=>record.path===wiki+"/revert")?.data,{slug:"guide/setup",version:3,confirm:true});
  },{respond:r=>{
    if (r.path===wiki+"/lint") return json({issues:[],health_score:100});
    if (r.path===wiki+"/auto-fix") return json({fixed_count:0});
    if (r.path===wiki+"/revisions/guide/setup") return json({revisions:[{version:3}],current_version:7});
    if (r.path===wiki+"/revisions/guide/setup?version=3") return json({...page,version:3});
    if (r.path===wiki+"/revert") return json(page);
  }});
});

test("ordinary viewer requires explicit publication on Wiki lists/details, not on the derived index",async()=>{
  await fixture("viewer",async({root,btn,click})=>{
    await click("Operations"); await click("Wiki");
    const directory=root.find(node=>node.attrs.class==="kb-wiki-sidebar");
    assert.equal(directory.find(node=>node.tag==="button"&&node.textContent==="Unproven page"),undefined);
    assert.ok(btn("Unproven page"),"default reader may show a stateless entry from the derived index");
    await click("Unproven page");
    assert.match(root.textContent,/not available/);
    assert.doesNotMatch(root.textContent,/Must not render/);
  },{respond:r=>{
    const {status,...stateless}=page;
    if (r.path.startsWith(wiki+"/pages?")) return json({pages:[{...stateless,title:"Unproven page"}],total_pages:1});
    if (r.path===wiki+"/index") return json({groups:[{type:"concept",items:[{...stateless,title:"Unproven page"}]}]});
    if (r.path===wiki+"/pages/guide/setup") return json({...stateless,content:"Must not render"});
  }});
});

test("Wiki article routing handles browser back, refresh and valid scope without inactive reads",async()=>{
  const entry="https://deerflow.example/workspace/extensions/knowledge-center/library";
  await fixture("viewer",async({calls,click,back})=>{
    await click("Operations"); await click("Wiki");
    assert.ok(!calls.some(r=>r.path.includes("/wiki/pages/")));
    await click("Setup guide");
    assert.equal(window.location.searchParams.get("kb"),"alpha");
    assert.equal(window.location.searchParams.get("wikiPage"),"guide/setup");
    assert.equal(calls.filter(r=>r.path===wiki+"/pages/guide/setup").length,1);
    await back();
    assert.equal(window.location.searchParams.has("wikiPage"),false);
    assert.equal(calls.filter(r=>r.path===wiki+"/pages/guide/setup").length,1);
  },{url:entry});
  await fixture("viewer",async({root,calls})=>{
    assert.match(root.textContent,/Read first/);
    assert.ok(calls.some(r=>r.path===wiki+"/pages/guide/setup"));
    assert.equal(calls.filter(r=>r.path.includes("/wiki/pages?")).length,1,"the visible Wiki directory also loads on a deep link");
    assert.ok(!calls.some(r=>r.path.includes("/wiki/graph?") || r.path.includes("/resources/alpha/documents?")));
  },{url:entry+"?kb=alpha&tab=wiki&wikiPage=guide%2Fsetup"});
  await fixture("viewer",async({calls})=>{
    assert.ok(!calls.some(r=>r.path.includes("/wiki/")));
  },{url:entry+"?kb=no-such-library&tab=wiki&wikiPage=guide%2Fsetup"});
  await fixture("viewer",async({calls})=>{
    assert.ok(!calls.some(r=>r.path.includes("/wiki/")));
  },{url:entry+"?kb=alpha&tab=documents&wikiPage=guide%2Fsetup"});
});

test("Wiki keeps its search results and selected article in separate panes",async()=>{
  await fixture("viewer",async({root,calls,btn,click,input,submit})=>{
    await click("Operations");
    await click("Wiki");
    const directory=root.find(node=>node.attrs.class==="kb-wiki-sidebar");
    const article=root.find(node=>node.attrs.class?.split(" ").includes("kb-wiki-reading"));
    assert.ok(directory && article);
    assert.ok(directory.find(node=>node.tag==="button" && node.textContent==="Setup guide"),"article links live in persistent directory");
    input("wiki_query").value="setup";
    await submit("wiki_query");
    await click("Setup guide");
    assert.match(article.textContent,/Read first/);
    assert.equal(input("wiki_query").value,"setup");
    assert.equal(directory.find(node=>node.tag==="button" && node.textContent==="Setup guide").attrs["aria-current"],"page");
    const before=calls.length;
    await click("Back to Wiki results");
    assert.equal(input("wiki_query").value,"setup");
    assert.equal(calls.length,before,"switching responsive panes does not reload or discard search");
    assert.ok(btn("Setup guide"));
  });
});

test("Wiki graph filters and zoom uses only the current backend scope",async()=>{
  await fixture("viewer",async({root,calls,click,input,submit})=>{
    await click("Operations");
    await click("Wiki graph");
    const nodesToggle=root.find(node=>node.attrs["aria-label"]==="Show graph pages");
    const popover=root.find(node=>node.attrs.class==="kb-wiki-graph-sidebar");
    assert.equal(nodesToggle.attrs["aria-expanded"],"false");
    assert.equal(popover.hidden,true,"node results do not form an always-visible bottom list");
    await click("Show graph pages");
    assert.equal(popover.hidden,false);
    assert.equal(nodesToggle.attrs["aria-expanded"],"true");
    await click("Graph help and filters");
    assert.equal(input("wiki_graph_type").value,"");
    input("wiki_graph_type").value="concept";
    await submit("wiki_graph_limit");
    assert.ok(calls.some(row=>row.path.startsWith(wiki+"/graph?") && row.path.includes("types=concept")));
    await click("Zoom in");
    const zoom=root.find(node=>node.attrs["aria-label"]==="Graph zoom");
    assert.match(zoom.textContent,/125%/);
    await click("Fit graph");
    assert.match(zoom.textContent,/100%/);
    await click("Select graph page: Setup guide");
    assert.equal(popover.hidden,true,"choosing a real graph page closes the local selector");
    const selection=root.find(node=>node.attrs["aria-label"]==="Selected graph page");
    assert.ok(selection.find(node=>node.tag==="h3" && node.attrs.tabindex==="-1").focused);
    assert.ok(calls.some(row=>row.path===wiki+"/pages/guide/setup" && row.method==="GET"));
    await click("Close Wiki preview");
    assert.equal(selection.hidden,true);
    assert.ok(root.find(node=>node.attrs.class==="kb-wiki-graph-stage").focused);
    await click("Show graph pages");
    await click("One-hop links: Setup guide");
    assert.ok(calls.some(row=>row.path.includes("mode=ego") && row.path.includes("center=guide%2Fsetup") && row.path.includes("depth=1")));
    const requests=calls.length;
    input("wiki_graph_search").value="never-a-published-node";
    input("wiki_graph_search").emit("input");
    await tick();
    assert.match(root.textContent,/No matching shown pages/);
    assert.equal(calls.length,requests,"local search must not request a hidden slug");
  });
});

test("Wiki history shows a bounded text diff and no restore without confirmation",async()=>{
  await fixture("manager",async({root,calls,click})=>{
    await click("Operations");
    await click("Wiki");
    await click("Setup guide");
    await click("Version history");
    await click("Version 6");
    await click("Compare with current");
    const diff=root.find(node=>node.attrs.class==="kb-wiki-revision-diff");
    assert.ok(diff);
    assert.match(diff.textContent,/- Old instruction/);
    assert.match(diff.textContent,/\+ # Read first/);
    assert.equal(diff.find(node=>["script","img"].includes(node.tag)),undefined);
    await click("Restore this version");
    assert.equal(calls.some(row=>row.path===wiki+"/revert"),false);
  },{respond({path}) {
    if (path===wiki+"/revisions/guide/setup") return json({current_version:7,revisions:[{version:6,edited_at:"2026-12-03T12:00:00Z"}]});
    if (path===wiki+"/revisions/guide/setup?version=6") return json({slug:"guide/setup",version:6,content:"Old instruction"});
  }});
});

test("grouped library settings keep model and index saves separate and preserve a locked embedding",async()=>{
  const { mountLibrarySettings } = await import("../../deerflow_extension_knowledge_suite/browser/static/workbench/libraries/library-settings.mjs");
  const { ui } = await import("../../deerflow_extension_knowledge_suite/browser/static/workbench/shared/ui.mjs");
  const previous=globalThis.document;
  globalThis.document={createElement:tag=>new Node(tag)};
  const root=new Node("root"), writes=[], requests=[];
  const ctl=new AbortController();
  const reloads=[];
  const run=ui(root,{locale:"en",signal:ctl.signal,async requestBackend(path,request) {
    requests.push({path,method:request.method});
    if(path.endsWith("/settings")) return json({llmModelId:"text-1",embeddingModelId:"embed-1",hasFiles:true});
    if(path.endsWith("/models")) return json({items:[
      {id:"text-1",name:"Text 1",type:"KnowledgeQA",status:"active"},{id:"text-2",name:"Text 2",type:"KnowledgeQA",status:"active"},
      {id:"embed-1",name:"Embed 1",type:"Embedding",status:"active"},{id:"embed-2",name:"Embed 2",type:"Embedding",status:"active"},
    ]});
    return new Response(null,{status:404});
  }});
  const paths="/libraries/alpha";
  try {
    await mountLibrarySettings(root,run,{row:{name:"Operations",description:"Existing", document_count:1,
      indexing_strategy:{vector_enabled:true,keyword_enabled:true,wiki_enabled:false},
      chunking_config:{chunk_size:512,chunk_overlap:64,separators:["\n"]},wiki_config:{synthesis_model_id:"text-1"}},
      path:paths, signal:ctl.signal, active:signal=>!signal.aborted, onEdit(){},onDelete(){},
      onReload(section){reloads.push(section);},
      confirm(_heading,_message,_trigger,action){return action({close(){}});},
      write(_dialog,path,options,saved) { writes.push({path,...options}); saved(null); },
    });
    const button=label=>root.find(node=>node.tag==="button" && node.textContent===label);
    const input=name=>root.find(node=>node.attrs.name===name);
    assert.match(root.textContent,/Basic information/);
    assert.match(root.textContent,/Delete library/);
    assert.equal(input("embeddingModelId").disabled,true);
    button("Model bindings").emit("click");
    input("llmModelId").value="text-2";
    input("llmModelId").emit("change");
    input("embeddingModelId").value="embed-2";
    button("Indexing and chunking").emit("click");
    input("chunk_size").value="384";
    input("chunk_size").emit("input");
    button("Model bindings").emit("click");
    assert.equal(input("llmModelId").value,"text-2","other section preserves unsaved selections");
    button("Save model bindings").emit("click");
    assert.deepEqual(writes,[{path:paths+"/settings",method:"PUT",data:{llmModelId:"text-2"}}]);
    assert.deepEqual(reloads,[],"saving one section preserves another pending draft");
    button("Indexing and chunking").emit("click");
    assert.equal(input("chunk_size").value,"384");
    button("Save indexing and chunking").emit("click");
    assert.deepEqual(writes[1],{path:paths,method:"PUT",data:{config:{chunking_config:{chunk_size:384}}}});
    assert.deepEqual(reloads,["indexing"],"the last save returns to the current settings section");
    assert.deepEqual(requests.map(({path})=>path).sort(),[prefix+"/libraries/alpha/settings",prefix+"/models"]);
  } finally {
    ctl.abort();
    globalThis.document=previous;
  }
});

test("library settings Basic readback stays mounted and only explicit restores move focus",async()=>{
  const { mountLibrarySettings } = await import("../../deerflow_extension_knowledge_suite/browser/static/workbench/libraries/library-settings.mjs");
  const { ui } = await import("../../deerflow_extension_knowledge_suite/browser/static/workbench/shared/ui.mjs");
  const previous=globalThis.document;
  const focused=[];
  globalThis.document={createElement:tag=>{
    const node=new Node(tag);
    node.focus=()=>focused.push(node.attrs["data-section"]);
    return node;
  }};
  const ctl=new AbortController();
  const root=new Node("root");
  const run=ui(root,{locale:"en",signal:ctl.signal,async requestBackend(path) {
    if(path.endsWith("/settings")) return json({llmModelId:"text-1",embeddingModelId:"embed-1",hasFiles:true});
    return json({items:[{id:"text-1",name:"Text 1",type:"KnowledgeQA",status:"active"},{id:"text-2",name:"Text 2",type:"KnowledgeQA",status:"active"}]});
  }});
  const options={
    row:{title:"Display title",name:"Original name",description:"Original description"},
    path:"/libraries/alpha", signal:ctl.signal, active:signal=>!signal.aborted,
    onEdit(_trigger,readback){readback({name:"Canonical title",description:"Canonical description"});},
    onReload(){assert.fail("Basic edit must not reload this workspace");},onDelete(){},
  };
  function button(label) { return root.find(node=>node.tag==="button" && node.textContent===label); }
  function input(name) { return root.find(node=>node.attrs.name===name); }
  try {
    await mountLibrarySettings(root,run,{...options,initialSection:"models",focusInitial:false});
    assert.deepEqual(focused,[]);
    assert.equal(button("Model bindings").attrs["aria-current"],"page");
    input("llmModelId").value="text-2";
    button("Basic information").emit("click");
    button("Edit library").emit("click");
    assert.match(root.textContent,/Canonical title/);
    assert.match(root.textContent,/Canonical description/);
    assert.doesNotMatch(root.textContent,/Original description|Display title/);
    assert.equal(input("llmModelId").value,"text-2","Basic edit preserves another pane's draft");

    focused.length=0;
    await mountLibrarySettings(root,run,{...options,initialSection:"indexing",focusInitial:true});
    assert.equal(button("Indexing and chunking").attrs["aria-current"],"page");
    assert.deepEqual(focused,["indexing"]);

    focused.length=0;
    await mountLibrarySettings(root,run,{...options,initialSection:"invalid",focusInitial:true});
    assert.equal(button("Basic information").attrs["aria-current"],"page");
    assert.deepEqual(focused,["basic"]);
  } finally {
    ctl.abort();
    globalThis.document=previous;
  }
});

test("Wiki puts the real index above a compact divider and only shows proven grouped counts",async()=>{
  await fixture("viewer",async({root,calls,btn,click})=>{
    await click("Operations");
    await click("Wiki");
    const sidebar=root.find(node=>node.attrs.class==="kb-wiki-sidebar");
    assert.equal(sidebar.children[0].attrs.class,"kb-wiki-search");
    assert.equal(sidebar.children[1],btn("Wiki index"));
    assert.equal(sidebar.children[1].attrs["aria-current"],"page");
    assert.equal(sidebar.children[2].tag,"hr");
    assert.match(root.textContent,/Index guide/);
    const grouping=root.find(node=>node.attrs["aria-label"]==="Wiki page groups");
    assert.match(grouping.textContent,/Knowledge.*2.*Summaries.*1/);
    await click("Summaries, 1");
    assert.ok(calls.some(item=>item.path.startsWith(wiki+"/pages?") && item.path.includes("page_type=summary")));
    await click("Toggle Wiki outline");
    assert.equal(btn("Toggle Wiki outline").attrs["aria-pressed"],"true");
  },{respond({path}){
    if(path===wiki+"/index")return json({groups:[
      {type:"concept",total:2,items:[{slug:"guide/setup",title:"Index guide"}]},
      {type:"summary",total:1,items:[]},
    ]});
  }});
  await fixture("viewer",async({root,click})=>{
    await click("Operations");
    await click("Wiki");
    assert.equal(root.find(node=>node.attrs["aria-label"]==="Wiki page groups"),undefined);
  });
});


test("an article selection focuses its heading instead of the whole reader",async()=>{
  await fixture("viewer",async({root,click})=>{
    await click("Operations");
    await click("Wiki");
    await click("Setup guide");
    const reader=root.find(node=>node.attrs.class?.includes("kb-wiki-reading"));
    const heading=reader.find(node=>node.tag==="h3"&&node.textContent==="Setup guide");
    assert.equal(heading.attrs.tabindex,"-1");
    assert.equal(heading.focused,true);
    assert.notEqual(reader.focused,true);
  });
});

test("small Wiki graphs label nodes on the diagram and retain keyboard selection",async()=>{
  await fixture("viewer",async({root,click})=>{
    await click("Operations");
    await click("Wiki graph");
    const canvas=root.find(node=>node.tag==="svg");
    for (const label of ["Setup guide","Deployment notes"]) {
      const text=canvas.find(node=>node.tag==="text"&&node.textContent===label);
      assert.ok(text,label);
      assert.ok(Number(text.attrs.y)>=0 && Number(text.attrs.y)<=360);
    }
    await click("Show graph pages");
    await click("Select graph page: Setup guide");
    assert.equal(canvas.find(node=>node.tag==="text"&&node.textContent==="Setup guide").attrs["data-selected"],"true");
  },{svg:true,respond({path}) {
    if (path.startsWith(wiki+"/graph?")) return json({nodes:[page,{...page,slug:"guide/deployment",title:"Deployment notes"}],
      edges:[{source:"guide/setup",target:"guide/deployment"}],meta:{total:2,returned:2}});
  }});
});
