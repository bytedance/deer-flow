import assert from "node:assert/strict";
import test from "node:test";
import extension from "../../deerflow_extension_knowledge_suite/browser/static/index.mjs";
import { ui } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/shared/ui.mjs";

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
  emit(name, event={}) { return this.handlers[name]?.({ preventDefault(){}, ...event }); }
  find(wanted) {
    if (wanted(this)) return this;
    for (const child of this.children) { const found=child.find(wanted); if (found) return found; }
  }
  focus() { this.focused=true; }
  showModal() { this.open=true; }
  close() { this.open=false; this.emit("close"); }
}

const prefix="/api/extensions/knowledge-platform";
const library={ resource_id:"alpha", title:"Operations", description:"Runbooks", document_count:2, operations:["browse","manual","upload","reprocess","cancel","status"] };
const json=Response.json;
const tick=()=>new Promise(resolve=>setImmediate(resolve));

async function fixture(role, work, custom, {locale="en"}={}) {
  const original=globalThis.document;
  globalThis.document={ createElement:tag=>new Node(tag) };
  const root=new Node("root"), calls=[];
  const controller=new AbortController();
  const instance=extension.surfaces[0].mount(root,{
    locale, signal:controller.signal, async requestBackend(path, options) {
      const entry={ path, method:options?.method ?? "GET", body:options?.body, headers:options?.headers };
      calls.push(entry);
      const response=custom?.(entry);
      if(response) return response;
      if (path===prefix+"/libraries") return json({ items:[library], role });
      if (path===prefix+"/libraries/alpha") return json(library);
      if (path.includes("/spaces/tenant/resources/alpha/documents?"))
        return json({items:[{id:"doc1",title:"Manual.md",status:"completed",type:"manual"}], page:1,page_size:20,total:1});
      if (path===prefix+"/libraries/alpha/documents/doc1") return json({id:"doc1",title:"Manual.md",status:"completed",type:"manual"});
      if (path===prefix+"/libraries/alpha/tags") return json({items:[{id:"tag1",name:"Internal"}]});
      if (path===prefix+"/models") return json({items:[]});
      if (path===prefix+"/models/providers") return json({items:[{id:"openai",name:"OpenAI"}]});
      return new Response(null,{status:404});
    },
  });
  const button=label=>root.find(node=>node.tag==="button" && (node.attrs["aria-label"] ?? node.textContent)===label);
  const input=name=>root.find(node=>node.attrs.name===name);
  const click=async(label)=>{ const element=button(label); assert.ok(element,label); element.emit("click"); await tick(); };
  try { await tick(); await work({root,calls,button,input,click}); }
  finally { controller.abort(); instance.dispose(); globalThis.document=original; }
}

test("viewer uses tenant library cards, filters documents, and never probes administrator endpoints", async()=>{
  await fixture("viewer",async({root,calls,button,input,click})=>{
    assert.match(root.textContent,/Operations/);
    assert.doesNotMatch(root.textContent,/Manual[.]md|New library|Model management|Access management/);
    await click("Operations");
    assert.match(root.textContent,/Manual[.]md/);
    input("keyword").value="FAQ";
    root.find(node=>node.tag==="form" && node.find(child=>child.attrs.name==="keyword")).emit("submit");
    await tick();
    assert.ok(calls.some(call=>call.path.includes("keyword=FAQ")));
    await click("Manual.md");
    assert.match(root.textContent,/Document details/);
    assert.equal(calls.some(call=>/\/admin\/|\/models|\/capabilities|\/edit|\/stages/.test(call.path)),false);
    assert.equal(button("Add document"),undefined);
  });
});

test("admin can load saved manual content before edit; a metadata view is not the editor", async()=>{
  await fixture("manager",async({root,calls,input,click})=>{
    await click("Operations");
    await click("Manual.md");
    await click("Edit document");
    assert.equal(input("content").value,"already saved content");
    assert.ok(root.find(node=>node.tag==="dialog" && node.attrs.class.includes("kb-manual-editor-drawer")));
    assert.equal(input("description"),undefined,"the Markdown edit has no second metadata form");
    input("content").value="verified edited content";
    root.find(node=>node.tag==="form" && node.find(child=>child.attrs.name==="content")).emit("submit");
    await tick();
    const update=calls.find(call=>call.method==="PUT" && call.path.endsWith("/manual"));
    assert.deepEqual(JSON.parse(update.body),{title:"Manual.md",content:"verified edited content"});
  },({path,method})=>{
    if (path.endsWith("/documents/doc1/edit")) return json({id:"doc1",title:"Manual.md",type:"manual",metadata:{content:"already saved content"}});
    if (path.endsWith("/documents/doc1/manual") && method==="PUT") return json({id:"doc1"});
  });
});

test("model manager shows distinct categories and persists only entered create credentials",async()=>{
  await fixture("manager",async({root,calls,input,click})=>{
    await click("Model management");
    assert.match(root.textContent,/Text models/);
    assert.match(root.textContent,/Embedding models/);
    assert.match(root.textContent,/Rerank models/);
    await click("New model");
    input("name").value="text-fixture";
    input("display_name").value="Fixture";
    input("base_url").value="https://approved.example";
    input("api_key").value="fake-credential-for-test";
    root.find(node=>node.tag==="form" && node.find(child=>child.attrs.name==="name")).emit("submit");
    await tick();
    const create=calls.find(call=>call.method==="POST" && call.path.endsWith("/models"));
    assert.equal(JSON.parse(create.body).source,"remote");
    assert.equal(JSON.parse(create.body).parameters.api_key,"fake-credential-for-test");
    assert.doesNotMatch(root.textContent,/fake-credential-for-test/);
  },({path,method})=>{
    if (path.endsWith("/models") && method==="POST") return json({id:"model-1"});
  });
});

test("creates the library with the actual strict workbench shape, without unsupported graph settings",async()=>{
  await fixture("manager",async({root,calls,input,click})=>{
    await click("New library");
    input("name").value="Fixture library";
    input("summary_model_id").value="text-id";
    input("embedding_model_id").value="embedding-id";
    root.find(node=>node.tag==="form" && node.find(child=>child.attrs.name==="summary_model_id")).emit("submit");
    await tick();
    const call=calls.find(row=>row.method==="POST" && row.path.endsWith("/libraries"));
    assert.deepEqual(JSON.parse(call.body), {
      name:"Fixture library", description:"", type:"document", summary_model_id:"text-id", embedding_model_id:"embedding-id",
      indexing_strategy:{ vector_enabled:true, keyword_enabled:true, wiki_enabled:false },
      chunking_config:{chunk_size:512,chunk_overlap:80,separators:["\n\n","\n","。","！","？",";","；"]},
    });
  },({path,method})=>{
    if (path.endsWith("/models")) return json({items:[
      {id:"text-id",type:"KnowledgeQA",name:"Text fixture",status:"active"},
      {id:"embedding-id",type:"Embedding",name:"Embedding fixture",status:"active"},
    ]});
    if (path.endsWith("/libraries") && method==="POST") return json({resource_id:"new-id"});
  });
});

const creatingModels=({path,method})=>{
  if (path.endsWith("/models")) return json({items:[
    {id:"text-id",type:"KnowledgeQA",name:"Text fixture",status:"active"},
    {id:"embedding-id",type:"Embedding",name:"Embedding fixture",status:"active"},
  ]});
  if (path.endsWith("/libraries") && method==="POST") return json({resource_id:"new-id"});
};

test("create exposes separate sections and focuses invalid fields before any write",async()=>{
  await fixture("manager",async({root,calls,input,click})=>{
    await click("New library");
    const pane=key=>root.find(node=>node.attrs["data-create-section"]===key);
    const form=root.find(node=>node.tag==="form" && node.find(child=>child.attrs.name==="summary_model_id"));
    assert.equal(pane("basic")?.hidden,false);
    assert.equal(pane("models")?.hidden,true);
    assert.equal(pane("chunking")?.hidden,true);
    let focus;
    input("summary_model_id").focus=()=>{focus="summary";};
    input("name").focus=()=>{focus="name";};
    await click("Chunking settings");
    form.emit("submit");
    await tick();
    assert.equal(pane("basic").hidden,false);
    assert.equal(focus,"name");
    input("name").value="Existing draft title";
    form.emit("submit");
    await tick();
    assert.equal(pane("models").hidden,false);
    assert.equal(focus,"summary");
    await click("Basic information");
    assert.equal(input("name").value,"Existing draft title");
    assert.equal(calls.some(call=>call.method==="POST"),false);
  },creatingModels);
});

test("create uses the Wiki size preset until the user customizes chunking, and sends ordered literal separators",async()=>{
  await fixture("manager",async({root,calls,input,click})=>{
    await click("New library");
    const rag=input("rag_enabled"), wiki=input("wiki_enabled"), size=input("chunk_size"), overlap=input("chunk_overlap");
    wiki.checked=true; wiki.emit("change"); rag.checked=false; rag.emit("change");
    assert.equal(size.value,"2048");
    assert.equal(overlap.value,"80");
    rag.checked=true; rag.emit("change");
    assert.equal(size.value,"512");
    await click("Chunking settings");
    size.value="1200"; size.emit("input");
    overlap.value="90"; overlap.emit("input");
    await click("Remove Paragraph break");
    const custom=input("custom_separator");
    custom.value=" "; await click("Add separator");
    custom.value="###"; await click("Add separator");
    assert.equal(custom.value,"");
    rag.checked=false; rag.emit("change");
    assert.equal(size.value,"1200");
    assert.equal(overlap.value,"90");
    input("name").value="Custom chunks";
    input("summary_model_id").value="text-id";
    root.find(node=>node.tag==="form" && node.find(child=>child.attrs.name==="summary_model_id")).emit("submit");
    await tick();
    const writes=calls.filter(call=>call.method==="POST" && call.path.endsWith("/libraries"));
    assert.equal(writes.length,1);
    assert.deepEqual(JSON.parse(writes[0].body).chunking_config,
      {chunk_size:1200,chunk_overlap:90,separators:["\n","。","！","？",";","；"," ","###"]});
  },creatingModels);
});

test("a blank overlap and an empty separator selection cannot send a create request",async()=>{
  await fixture("manager",async({root,calls,input,click})=>{
    await click("New library");
    await click("Chunking settings");
    input("name").value="Invalid chunks";
    input("summary_model_id").value="text-id";
    input("embedding_model_id").value="embedding-id";
    const overlap=input("chunk_overlap");
    overlap.value=""; overlap.emit("input");
    const form=root.find(node=>node.tag==="form" && node.find(child=>child.attrs.name==="summary_model_id"));
    form.emit("submit"); await tick();
    assert.match(root.textContent,/overlap must be/i);
    assert.equal(calls.some(call=>call.method==="POST"),false);
    overlap.value="80"; overlap.emit("input");
    assert.doesNotMatch(root.textContent,/overlap must be/i);
    for (const title of ["Paragraph break","Line break","Chinese period","Chinese exclamation","Chinese question mark","Semicolon","Chinese semicolon"])
      await click("Remove "+title);
    form.emit("submit"); await tick();
    assert.match(root.textContent,/Select at least one separator/);
    assert.equal(calls.some(call=>call.method==="POST"),false);
  },creatingModels);
});

test("separator editor lets IME commit Enter finish before adding the composed text",async()=>{
  await fixture("manager",async({root,input,click})=>{
    await click("New library");
    await click("Chunking settings");
    const custom=input("custom_separator");
    custom.value="分隔";
    let captured=false;
    custom.emit("keydown",{key:"Enter",isComposing:true,preventDefault(){captured=true;}});
    assert.equal(captured,false);
    assert.equal(custom.value,"分隔");
    assert.ok(!root.find(node=>node.attrs["aria-label"]==="Remove 分隔"));
    custom.emit("keydown",{key:"Enter",isComposing:false});
    assert.ok(root.find(node=>node.attrs["aria-label"]==="Remove 分隔"));
  },creatingModels);
});

test("model configuration explains if the selected strategy has no eligible embedding model",async()=>{
  await fixture("manager",async({root,calls,input,click})=>{
    await click("New library");
    await click("Model configuration");
    assert.match(root.textContent,/No active embedding model/);
    input("name").value="Wiki library";
    input("summary_model_id").value="text-id";
    const form=root.find(node=>node.tag==="form" && node.find(child=>child.attrs.name==="summary_model_id"));
    form.emit("submit"); await tick();
    assert.equal(calls.some(call=>call.method==="POST"),false);
    input("wiki_enabled").checked=true; input("wiki_enabled").emit("change");
    input("rag_enabled").checked=false; input("rag_enabled").emit("change");
    assert.doesNotMatch(root.textContent,/No active embedding model/);
    form.emit("submit"); await tick();
    assert.equal(calls.filter(call=>call.method==="POST").length,1);
  },request=>request.path.endsWith("/models") ? json({items:[
    {id:"text-id",type:"KnowledgeQA",name:"Text",status:"active"},
    {id:"embedding-id",type:"Embedding",name:"Disabled embedding",status:"inactive"},
  ]}) : creatingModels(request));
});

test("new library submits real Wiki-only or combined indexing, and rejects zero enabled modes",async()=>{
  for (const mode of ["none","wiki","both"]) {
    await fixture("manager",async({root,calls,input,click})=>{
      await click("New library");
      const rag=input("rag_enabled"), wiki=input("wiki_enabled");
      assert.ok(rag?.checked && wiki && !wiki.checked);
      rag.checked=mode==="both"; rag.emit("change");
      wiki.checked=mode!=="none"; wiki.emit("change");
      input("name").value="Indexes";
      input("summary_model_id").value="text-id";
      input("embedding_model_id").value="embedding-id";
      root.find(node=>node.tag==="form" && node.find(child=>child.attrs.name==="summary_model_id")).emit("submit");
      await tick();
      const call=calls.find(row=>row.method==="POST" && row.path.endsWith("/libraries"));
      if (mode==="none") { assert.equal(call,undefined); assert.match(root.textContent,/Select at least one indexing strategy/); return; }
      assert.ok(call);
      const body=JSON.parse(call.body);
      assert.deepEqual(body.indexing_strategy,{vector_enabled:mode==="both",keyword_enabled:mode==="both",wiki_enabled:true});
      assert.equal(body.embedding_model_id,mode==="both"?"embedding-id":"");
      assert.equal(body.summary_model_id,"text-id");
    },({path,method})=>{
      if (path.endsWith("/models")) return json({items:[
        {id:"text-id",type:"KnowledgeQA",name:"Text fixture",status:"active"},
        {id:"embedding-id",type:"Embedding",name:"Embedding fixture",status:"active"},
      ]});
      if (path.endsWith("/libraries") && method==="POST") return json({resource_id:"new-id"});
    });
  }
});

test("new model source is restricted to a supported remote endpoint",async()=>{
  await fixture("manager",async({root,input,click})=>{
    await click("Model management");
    await click("New model");
    const source = root.find(node => node.attrs["data-model-section"] === "source");
    assert.match(source.textContent, /Model source.*API/);
    assert.equal(input("source"), undefined, "source cannot be switched to a local runtime");
  });
});

test("tag deletion sends safe admitted ID with no force/content flags",async()=>{
  await fixture("manager",async({root,calls,click})=>{
    await click("Operations");
    await click("Manage tags");
    await click("Delete");
    const dialog=root.find(row=>row.tag==="dialog");
    dialog.find(row=>row.tag==="form").emit("submit");
    await tick();
    const deleteCall=calls.find(row=>row.method==="DELETE");
    assert.equal(deleteCall.path,prefix+"/libraries/alpha/tags/tag1");
    assert.equal(deleteCall.body,undefined);
  },({path,method})=>{
    if (path.endsWith("/libraries/alpha/tags")) return json({items:[{id:"tag1",seq_id:23,name:"Internal",knowledge_count:0,chunk_count:0}]});
    if (path.endsWith("/tags/tag1") && method==="DELETE") return json({deleted:true});
  });
});

test("knowledge base overview has search, sort and one count, and each card is one navigation target",async()=>{
  await fixture("viewer",async({root,button,click})=>{
    const hasClass=(node,name)=>node.attrs.class?.split(" ").includes(name);
    const count=(node,match)=>Number(!!match(node))+node.children.reduce((total,child)=>total+count(child,match),0);
    const toolbar=root.find(node=>hasClass(node,"kb-library-tools"));
    const header=root.find(node=>hasClass(node,"kb-library-header"));
    assert.ok(toolbar?.find(node=>node.attrs.name==="library_search"));
    assert.ok(header?.find(node=>node.attrs.name==="library_sort"));
    assert.equal(count(root,node=>hasClass(node,"kb-library-result-count")),1);
    assert.equal(count(root,node=>hasClass(node,"kb-library-scope-count")),0);
    const first=button("Operations");
    assert.ok(first && hasClass(first,"kb-card-entry"));
    assert.equal(count(first,node=>node.tag==="button"),1);
    assert.equal(first.attrs.type,"button");
    assert.match(first.textContent,/Operations.*Runbooks.*Documents: 2/);
    const grid=root.find(node=>node.attrs.class==="kb-library-grid");
    assert.deepEqual(grid.children[0].children,[first]);
    assert.equal(grid.attrs["data-view"],undefined);
    assert.ok(!button("List view") && !button("Card view"));
    assert.ok(first.find(node=>node.attrs.class==="kb-card-footer"));
    await click("Operations");
    assert.match(root.textContent,/Manual[.]md/);
  });
});

test("catalog puts sort and create in the header and only renders supported live card actions",async()=>{
  await fixture("manager",async({root,button,click})=>{
    const header=root.find(n=>n.attrs.class==="kb-header kb-library-header");
    assert.ok(header.find(n=>n.attrs.name==="library_sort"));
    assert.ok(header.find(n=>n.attrs["aria-label"]==="New library"));
    assert.equal(header.find(n=>n.attrs.name==="library_search"),undefined);
    const tools=root.find(n=>n.attrs.class==="kb-library-tools");
    assert.ok(tools.find(n=>n.attrs.name==="library_search"));
    assert.match(tools.find(n=>n.attrs.role==="status").textContent,/All.*1/);
    const card=button("Operations");
    assert.match(card.textContent,/Documents: 2/);
    const menu=button("Library settings: Operations");
    assert.ok(menu && !card.find(n=>n===menu),"the context action is a sibling, not a nested button");
    assert.doesNotMatch(root.textContent,/Favorites|Gallery/);
    await click("Library settings: Operations");
    assert.equal(button("Library settings").attrs["aria-current"],"page");
  });
});

const catalogSearchRows=[
  {resource_id:"alpha",title:"合成回归示例",description:"用于临时开发回归，内容均为合成内容。",updated_at:"2026-12-03T08:00:00Z",operations:["browse"]},
  {resource_id:"beta",title:"Release Manual",description:"Guide to synthetic operations",updated_at:"2026-12-02T08:00:00Z",operations:["browse"]},
  {resource_id:"gamma",title:"Release Guide",description:"Reference for day-to-day work",updated_at:"2026-12-01T08:00:00Z",operations:["browse"]},
  {resource_id:"delta",title:"Cache runbook",description:"Operational notes",internal_note:"private-token",updated_at:"2026-11-30T08:00:00Z",operations:["browse"]},
];

async function catalogFixture(work,{rows=catalogSearchRows,locale="en"}={}) {
  await fixture("viewer",async({root,input,calls})=>{
    const inClass=className=>root.find(node=>node.attrs.class===className);
    const search=input("library_search"), sort=input("library_sort");
    const empty=inClass("kb-library-empty"), result=inClass("kb-library-result-count");
    const titles=()=>inClass("kb-library-grid").children.map(card=>
      card.find(node=>node.attrs.class==="kb-card-entry").attrs["aria-label"]);
    const query=value=>{ search.value=value; search.emit("input"); };
    await work({root,search,sort,empty,result,titles,query,calls});
  },({path})=>path===prefix+"/libraries"?json({items:rows,role:"viewer"}):undefined,{locale});
}

test("catalog search matches all case-insensitive terms from displayed names and descriptions only",async()=>{
  await catalogFixture(({root,titles,query,result,calls})=>{
    query("临时开发回归\t 合成内容");
    assert.deepEqual(titles(),["合成回归示例"]);
    assert.match(result.textContent,/1 matching/);
    query("  syntHetic  RELEASE  ");
    assert.deepEqual(titles(),["Release Manual"]);
    query("release non-matching");
    assert.deepEqual(titles(),[],"every term must match");
    query("private-token");
    assert.deepEqual(titles(),[],"hidden provider fields never participate");
    assert.equal(root.find(node=>node.attrs["aria-label"]==="New library"),undefined);
    assert.deepEqual(calls.map(({path,method})=>({path,method})),[{path:"/api/extensions/knowledge-platform/libraries",method:"GET"}]);
  });
});

test("Clear search appears only for no-match queries, restores sort/results and focuses the existing search",async()=>{
  await catalogFixture(({empty,search,sort,titles,query,result,calls})=>{
    sort.value="desc";
    sort.emit("change");
    const original=titles();
    query("无匹配项");
    assert.equal(empty.hidden,false);
    const clear=empty.find(node=>node.attrs.class==="kb-library-clear-search");
    assert.ok(clear);
    assert.equal(clear.textContent,"清除搜索");
    assert.equal(clear.hidden,false);
    clear.emit("click");
    assert.equal(search.value,"");
    assert.equal(search.focused,true);
    assert.equal(empty.hidden,true);
    assert.equal(clear.hidden,true);
    assert.equal(sort.value,"desc");
    assert.deepEqual(titles(),original);
    assert.equal(result.textContent,"全部 4");
    assert.equal(calls.length,1);
  },{locale:"zh-CN"});

  await catalogFixture(({empty})=>{
    assert.equal(empty.hidden,false);
    assert.equal(empty.find(node=>node.attrs.class==="kb-library-clear-search").hidden,true,"a genuinely empty catalog has no filter to reset");
  },{rows:[]});
});

test("a role downgrade on refresh removes manager chrome and does not probe manager routes", async()=>{
  let role="manager";
  await fixture(role,async({calls,button,click})=>{
    assert.ok(button("Model management"));
    role="viewer";
    await click("Refresh");
    assert.equal(button("Model management"),undefined);
    assert.equal(button("Library settings: Operations"),undefined);
    assert.ok(button("Operations"));
    assert.ok(!calls.some(call=>call.path.includes("/models") || call.path.includes("/retrieval")));
  },({path})=>path===prefix+"/libraries" ? json({items:[library],role}) : null);
});

test("library chrome keeps the actual title, section switcher, and manager settings on a single breadcrumb bar", async()=>{
  await fixture("manager",async({root,button,click})=>{
    await click("Operations");
    const header=root.find(node=>node.attrs.class==="kb-library-detail-shell");
    assert.equal(header.children.length,1);
    const row=header.children[0];
    assert.equal(row.attrs.class,"kb-library-pathbar");
    assert.equal(row.find(node=>node.tag==="h2").textContent,"Operations");
    const tabs=row.find(node=>node.attrs.class==="kb-library-section-switch");
    assert.deepEqual(tabs.children.map(node=>node.attrs["aria-label"]),["Documents","Wiki","Wiki graph"]);
    assert.equal(button("Documents").attrs["aria-current"],"page");
    assert.equal(tabs.find(node=>node.attrs["aria-label"]==="Library settings"),undefined);
    assert.ok(row.find(node=>node.tag==="details" && node.textContent.includes("Runbooks")));
    assert.ok(button("Library settings"));
  },({path})=>{
    if(path===prefix+"/libraries/alpha")
      return json({...library,indexing_strategy:{wiki_enabled:true}});
  });
});

test("model creation stays blocked while loading or on request failure, then unlocks on retry",async()=>{
  let release, failure=true;
  const queued=new Promise(resolve=>{release=resolve;});
  await fixture("manager",async({root,button,click,input})=>{
    await click("Model management");
    assert.equal(button("New model").disabled,true);
    assert.match(root.textContent,/Loading models/);
    await click("New model");
    assert.equal(input("base_url"),undefined);
    release(new Response(null,{status:404}));
    await tick();
    assert.equal(button("New model").disabled,true);
    assert.match(root.textContent,/Could not load model providers/);
    failure=false;
    await click("Retry model loading");
    assert.equal(button("New model").disabled,false);
    await click("New model");
    assert.ok(input("base_url"));
  },({path})=>{
    if(path.endsWith("/models/providers") && failure) return queued;
  });
});

test("an empty provider catalog blocks creation, but an empty model registry does not",async()=>{
  let empty=true;
  await fixture("manager",async({root,button,click,input})=>{
    await click("Model management");
    assert.equal(button("New model").disabled,true);
    assert.match(root.textContent,/No supported model providers/);
    await click("New model");
    assert.equal(input("base_url"),undefined);
    empty=false;
    await click("Retry model loading");
    assert.equal(button("New model").disabled,false);
    await click("New model");
    assert.deepEqual(input("type").children.map(node=>node.value),["Embedding"]);
    assert.equal(input("provider").value,"openai");
  },({path})=>{
    if (path.endsWith("/models/providers"))
      return json({items:empty ? [] : [{id:"openai",name:"OpenAI",modelTypes:["Embedding"]}]});
  });
});

test("new model requires an explicitly entered service URL",async()=>{
  await fixture("manager",async({root,calls,click,input})=>{
    await click("Model management");
    await click("New model");
    assert.equal(input("base_url").value,"");
    assert.equal(input("base_url").attrs.required,"");
    input("name").value="fixture";
    input("base_url").value=" ";
    root.find(node=>node.tag==="form" && node.find(child=>child.attrs.name==="base_url")).emit("submit");
    await tick();
    assert.match(root.textContent,/Enter the service URL/);
    assert.equal(calls.some(call=>call.path.endsWith("/models") && call.method==="POST"),false);
  });
});

test("native WeKnora provider slugs enable creation but the mutation sends the platform model enum",async()=>{
  await fixture("manager",async({root,calls,input,button,click})=>{
    await click("Model management");
    assert.equal(button("New model").disabled,false);
    await click("New model");
    assert.deepEqual(input("type").children.map(node=>node.value),["KnowledgeQA","Embedding","Rerank"]);
    assert.equal(input("provider").value,"openai");
    input("type").value="Embedding";
    input("type").emit("change");
    input("name").value="example-embedding";
    input("base_url").value="https://approved.example";
    input("dimension").value="1024";
    root.find(node=>node.tag==="form" && node.find(child=>child.attrs.name==="dimension")).emit("submit");
    await tick();
    const body=JSON.parse(calls.find(call=>call.method==="POST" && call.path.endsWith("/models")).body);
    assert.equal(body.type,"Embedding");
    assert.equal(body.parameters.embedding_parameters.dimension,1024);
  },({path,method})=>{
    if (path.endsWith("/models/providers"))
      return json({items:[{value:"openai",label:"OpenAI",modelTypes:["chat","embedding","rerank"]}]});
    if (path.endsWith("/models") && method==="POST") return json({id:"new-embedding"});
  });
});

test("embedding creation exposes mandatory dimension outside the optional collapsed settings",async()=>{
  await fixture("manager",async({root,click,input})=>{
    await click("Model management");
    await click("New model");
    assert.equal(input("dimension").disabled,true);
    input("type").value="Embedding";
    input("type").emit("change");
    assert.equal(input("dimension").required,true);
    assert.equal(input("dimension").disabled,false);
    const section=root.find(node=>node.attrs.class==="kb-model-dimension");
    assert.equal(section.hidden,false);
    assert.ok(section.find(node=>node.attrs.name==="dimension"));
    const advanced=root.find(node=>node.attrs.class==="kb-model-advanced");
    assert.equal(advanced.find(node=>node.attrs.name==="dimension"),undefined);
    const connection=root.find(node=>node.attrs["data-model-section"]==="connection");
    assert.equal(connection.find(node=>node.attrs.name==="dimension"),input("dimension"));
    assert.ok(advanced.find(node=>node.attrs.name==="truncate_prompt_tokens"));
    assert.ok(advanced.find(node=>node.attrs.role==="switch"));
    assert.ok(advanced.find(node=>node.attrs.name==="compat_json"));
    input("type").value="KnowledgeQA";
    input("type").emit("change");
    assert.equal(section.hidden,true);
    assert.equal(input("dimension").required,false);
    assert.equal(input("dimension").disabled,true);
  });
});

test("document list and fresh detail normalize provider states without leaking transport messages", async()=>{
  await fixture("manager",async({root,button,click})=>{
    await click("Operations");
    const row=title=>root.find(node=>node.tag==="tr" && node.textContent.includes(title));
    assert.match(row("Pending note").textContent,/Queued/);
    assert.match(row("Active note").textContent,/Processing/);
    assert.match(row("Failed note").textContent,/Failed/);
    assert.doesNotMatch(row("Failed note").textContent,/connection|fresh read/);
    assert.match(row("Cancelled note").textContent,/Cancelled/);
    await click("Active note");
    assert.match(root.textContent,/Status.*Completed/);
    assert.equal(button("Cancel processing"),undefined);
    assert.ok(button("Reprocess"));
  },({path})=>{
    if (path.includes("/spaces/tenant/resources/alpha/documents?"))
      return json({items:[
        {id:"pending",title:"Pending note",parse_status:"pending"},
        {id:"active",title:"Active note",status:"processing"},
        {id:"failed",title:"Failed note",status:"failed"},
        {id:"cancelled",title:"Cancelled note",status:"CANCELLED"},
      ],page:1,page_size:20,total:4});
    if (path.endsWith("/documents/active")) return json({id:"active",title:"Active note",parse_status:"completed"});
  });
});

test("assign tags reconciles scalar, array, and projected tag objects against the admitted catalog",async()=>{
  await fixture("manager",async({root,calls,click})=>{
    await click("Operations"); await click("Manual.md"); await click("Assign tag");
    function checkbox(label) {
      const dialog=root.find(node=>node.tag==="dialog");
      return dialog.find(node=>node.tag==="label" && node.textContent.includes(label)).find(node=>node.attrs.type==="checkbox");
    }
    assert.equal(checkbox("Scalar tag").checked,true);
    assert.equal(checkbox("Array tag").checked,true);
    assert.equal(checkbox("Projected tag").checked,true);
    const extra=checkbox("Untouched tag");
    assert.equal(extra.checked,false);
    extra.checked=true;
    extra.emit("change");
    root.find(node=>node.tag==="form" && node.find(child=>child.attrs.name==="tag_option")).emit("submit");
    await tick();
    const submitted = JSON.parse(calls.find(call=>call.method==="PUT" && call.path.endsWith("/tags")).body);
    assert.deepEqual(new Set(submitted.tag_ids),new Set(["scalar","array","object","other"]));
  },({path,method})=>{
    if (path.endsWith("/documents/doc1")) return json({
      id:"doc1",title:"Manual.md",status:"completed",tag_id:"scalar",tag_ids:["array","bad/tag","array"],tags:[{id:"object"},null],
    });
    if (path.endsWith("/libraries/alpha/tags")) return json({items:[
      {id:"scalar",name:"Scalar tag"},{id:"array",name:"Array tag"},{id:"object",name:"Projected tag"},{id:"other",name:"Untouched tag"},
    ]});
    if (path.endsWith("/documents/doc1/tags") && method==="PUT") return json({submitted:true});
  });
});

test("an assigned id missing from the tag catalog cannot be silently deleted by the editor",async()=>{
  await fixture("manager",async({root,calls,click})=>{
    await click("Operations"); await click("Manual.md"); await click("Assign tag");
    const dialog=root.find(node=>node.tag==="dialog");
    const form=dialog.find(node=>node.tag==="form");
    form?.emit("submit");
    await tick();
    assert.ok(!calls.some(call=>call.method==="PUT" && call.path.endsWith("/tags")));
  },({path,method})=>{
    if (path.endsWith("/documents/doc1")) return json({id:"doc1",title:"Manual.md",tag_ids:["missing","tag1"]});
    if (path.endsWith("/documents/doc1/tags") && method==="PUT") return json({submitted:true});
  });
});

test("tag confirmation rejects an assignment changed elsewhere after opening the picker",async()=>{
  let detailReads=0;
  await fixture("manager",async({root,calls,click})=>{
    await click("Operations"); await click("Manual.md"); await click("Assign tag");
    const dialog=root.find(node=>node.tag==="dialog");
    const form=dialog.find(node=>node.tag==="form");
    const extra=form.find(node=>node.tag==="label" && node.textContent.includes("Other")).find(node=>node.attrs.type==="checkbox");
    extra.checked=true; extra.emit("change");
    form.emit("submit"); await tick();
    assert.ok(detailReads>=3);
    assert.ok(!calls.some(call=>call.method==="PUT" && call.path.endsWith("/tags")));
    assert.match(dialog.textContent,/has changed/);
  },({path,method})=>{
    if (path.endsWith("/documents/doc1")) return json({id:"doc1",title:"Manual.md",
      tag_ids: ++detailReads>=3 ? ["tag1","concurrent"] : ["tag1"]});
    if (path.endsWith("/libraries/alpha/tags")) return json({items:[
      {id:"tag1",name:"Internal"},{id:"other",name:"Other"},{id:"concurrent",name:"Concurrent"},
    ]});
    if (path.endsWith("/documents/doc1/tags") && method==="PUT") return json({submitted:true});
  });
});

test("oversized manual content is a read-only preview and renaming uses only metadata",async()=>{
  await fixture("manager",async({root,calls,input,click})=>{
    await click("Operations"); await click("Manual.md"); await click("Edit document");
    assert.equal(input("content"),undefined);
    assert.match(root.textContent,/Preview of a read-only Markdown body/);
    assert.match(root.textContent,/Preview starts here/);
    input("title").value="Renamed";
    root.find(node=>node.tag==="form" && node.find(child=>child.attrs.name==="title")).emit("submit");
    await tick();
    const writes=calls.filter(call=>call.method==="PUT");
    assert.equal(writes.length,1);
    assert.equal(writes[0].path,prefix+"/libraries/alpha/documents/doc1");
    assert.deepEqual(JSON.parse(writes[0].body),{title:"Renamed"});
  },({path,method})=>{
    if (path.endsWith("/documents/doc1/edit")) return json({id:"doc1",title:"Manual.md",type:"manual",metadata:{
      content_editable:false,content_preview:"Preview starts here",status:"publish",
    }});
    if (path.endsWith("/documents/doc1") && method==="PUT") return json({id:"doc1"});
  });
});

test("a missing manual source does not open an empty editable body",async()=>{
  await fixture("manager",async({root,input,click})=>{
    await click("Operations"); await click("Manual.md"); await click("Edit document");
    assert.equal(input("content"),undefined);
    assert.match(root.textContent,/stored Markdown body is unavailable/);
    await click("Edit metadata");
    assert.ok(input("description"),"metadata remains separately editable");
  },({path})=>{
    if (path.endsWith("/documents/doc1/edit")) return json({id:"doc1",title:"Manual.md",type:"manual"});
  });
});

test("a tag refresh preserves an unapplied selection made while the request is in flight",async()=>{
  let release, tagsRequests=0;
  const delayed=new Promise(resolve=>{release=resolve;});
  const catalog=()=>json({items:[{id:"tag1",name:"First"},{id:"tag2",name:"Second"}]});
  await fixture("manager",async({root,calls,click,input})=>{
    await click("Operations");
    input("tag_ids").value="tag1";
    await click("Refresh");
    assert.equal(tagsRequests,2);
    input("tag_ids").value="tag2";
    release(catalog()); await tick();
    assert.equal(input("tag_ids").value,"tag2");
    root.find(node=>node.tag==="form" && node.find(child=>child.attrs.name==="tag_ids")).emit("submit");
    await tick();
    assert.ok(calls.some(call=>call.path.includes("tag_ids=tag2")));
  },({path})=>{
    if (path.endsWith("/libraries/alpha/tags")) return ++tagsRequests===1 ? catalog() : delayed;
  });
});

test("an empty first documents page shows neither a placeholder nor a pager and can still take uploads", async () => {
  await fixture("manager",async({root,button,click})=>{
    await click("Operations");
    assert.ok(button("Add document"));
    assert.doesNotMatch(root.textContent,/No documents on this page|Documents: 0/);
    assert.equal(root.find(n=>n.attrs.class==="kb-actions kb-document-pages"),undefined);
  },({path})=>path.includes("/spaces/tenant/resources/alpha/documents?")
    ? json({items:[],page:1,page_size:20,total:0}) : undefined);
});

test("sidebar Delete opens confirmation without doing any work until the exact name is confirmed", async () => {
  await fixture("manager",async({root,calls,input,click})=>{
    await click("Library settings: Operations");
    const rail=root.find(n=>n.attrs.class==="kb-library-settings-side");
    const remove=rail.find(n=>n.tag==="button" && n.textContent.trim()==="Delete library");
    assert.ok(remove);
    assert.equal(root.find(n=>n.attrs["data-section"]==="danger"),undefined);
    remove.emit("click"); await tick();
    assert.equal(calls.filter(c=>c.method==="DELETE").length,0);
    const form=root.find(n=>n.tag==="form" && n.find(field=>field.attrs.name==="confirm_name"));
    input("confirm_name").value="Wrong";
    form.emit("submit"); await tick();
    assert.equal(calls.filter(c=>c.method==="DELETE").length,0);
    input("confirm_name").value="Operations";
    form.emit("submit"); await tick();
    assert.deepEqual(calls.filter(c=>c.method==="DELETE").map(c=>c.path),[prefix+"/libraries/alpha?confirm_name=Operations"]);
  },({method})=>method==="DELETE" ? new Response(null,{status:204}) : undefined);
});

test("uploads cannot close in flight and fully accepted batches close with an in-page submission notice", async () => {
  let finish;
  const outstanding=new Promise(resolve=>{finish=resolve;});
  await fixture("manager",async({root,calls,click,input})=>{
    await click("Operations"); await click("Add document"); await click("Upload document");
    const picker=input("upload_files");
    picker.files=[{name:"one.txt",size:8},{name:"two.txt",size:9}];
    picker.emit("change"); await tick();
    const dialog=root.find(n=>n.attrs.class==="kb-modal kb-upload-dialog");
    const form=dialog.find(n=>n.tag==="form");
    form.emit("submit"); await tick();
    assert.equal(calls.filter(c=>c.method==="POST").length,2);
    assert.equal(dialog.open,true);
    assert.equal(dialog.find(n=>n.tag==="button" && n.textContent==="Cancel").disabled,true);
    dialog.emit("cancel"); await tick();
    assert.equal(dialog.open,true);
    assert.doesNotMatch(root.textContent,/Parsing jobs submitted/);
    finish(json({document_id:"doc-two",state:"queued"},{status:202})); await tick(); await tick();
    assert.equal(root.find(n=>n===dialog),undefined);
    assert.match(root.textContent,/Parsing jobs submitted · 2 files/);
  },({path,method})=>{
    if (path.endsWith("/capabilities")) return json({});
    if (method==="POST" && path.endsWith("one.txt")) return json({document_id:"doc-one",state:"queued"},{status:202});
    if (method==="POST" && path.endsWith("two.txt")) return outstanding;
  });
});

test("upload confirmation keeps tags and summary only, with summary on by default",async()=>{
  const fileA={name:"a.txt",size:8,webkitRelativePath:"Folder/one/a.txt"};
  const fileB={name:"b.txt",size:9,webkitRelativePath:"Folder/two/b.txt"};
  await fixture("manager",async({root,calls,click,input})=>{
    await click("Operations"); await click("Add document"); await click("Upload folder");
    const picker=input("upload_folders");
    assert.equal(picker.attrs.webkitdirectory,"");
    picker.files=[fileA,fileB]; picker.emit("change"); await tick();
    assert.match(root.textContent,/Folder\/one\/a[.]txt/);
    const config=root.find(node=>node.attrs.class==="kb-upload-workspace");
    assert.equal(config.find(node=>node.tag==="h3").textContent,"Processing configuration");
    assert.ok(!config.find(node=>node.attrs["data-upload-section"]==="tags").hidden);
    assert.ok(!config.find(node=>node.attrs["data-upload-section"]==="summary").hidden);
    assert.equal(root.find(node=>node.attrs.class==="kb-upload-rail"),undefined);
    const checkbox=input("upload_tag_tag1");
    checkbox.checked=true; checkbox.emit("change");
    assert.equal(root.find(node=>node.attrs["data-upload-section"]==="chunking"),undefined);
    assert.equal(root.find(node=>node.attrs["data-upload-section"]==="questions"),undefined);
    const summary=input("upload_summary");
    assert.equal(summary.attrs.role,"switch");
    assert.equal(summary.checked,true);
    summary.checked=false;
    assert.equal(calls.some(c=>c.method==="POST"),false);
    const form=root.find(node=>node.tag==="form" && node.find(child=>child.attrs.name==="upload_folders"));
    form.emit("submit"); await tick(); await tick();
    const writes=calls.filter(c=>["POST","PUT"].includes(c.method));
    assert.equal(writes.length,4);
    assert.equal(writes[0].path,prefix+"/spaces/tenant/resources/alpha/files?filename=a.txt");
    assert.equal(writes[0].body,fileA);
    assert.deepEqual(JSON.parse(writes[0].headers["X-Processing-Options"]),{summary_enabled:false});
    assert.equal(writes[1].path,prefix+"/libraries/alpha/documents/new-a/tags");
    assert.deepEqual(JSON.parse(writes[1].body),{tag_ids:["tag1"]});
    assert.match(writes[2].path,/filename=b[.]txt$/);
    assert.match(writes[3].path,/documents\/new-b\/tags$/);
  },({path,method})=>{
    if(path.endsWith("/capabilities")) return json({processing_options:["chunk_size","chunk_overlap","summary_enabled"]});
    if(method==="POST" && path.includes("/files?")) return json({document_id:path.endsWith("a.txt")?"new-a":"new-b"},{status:202});
    if(method==="PUT" && path.endsWith("/tags")) return json({submitted:true});
  });
});

test("first upload sends summary on by default when advertised; no override when unsupported",async()=>{
  for (const allowed of [true,false]) {
    await fixture("manager",async({root,calls,click,input})=>{
      await click("Operations"); await click("Add document"); await click("Upload document");
      const picker=input("upload_files");
      picker.files=[{name:"summary.txt",size:8}]; picker.emit("change"); await tick();
      assert.equal(input("upload_summary").disabled,!allowed);
      root.find(node=>node.tag==="form" && node.find(child=>child.attrs.name==="upload_files")).emit("submit");
      await tick();
      const headers=calls.find(c=>c.method==="POST").headers;
      assert.equal(headers["X-Processing-Options"],allowed?'{"summary_enabled":true}':undefined);
    },({path,method})=>{
      if(path.endsWith("/capabilities")) return json({processing_options:allowed?["summary_enabled"]:[]});
      if(method==="POST" && path.includes("/files?")) return json({document_id:"new-doc"},{status:202});
    });
  }
});

test("uncertain upload stops the queue and cannot replay submitted files",async()=>{
  let finish;
  const outcome=new Promise(resolve=>{finish=resolve;});
  await fixture("manager",async({root,calls,input,click,button})=>{
    await click("Operations"); await click("Add document"); await click("Upload document");
    const picker=input("upload_files");
    picker.files=[{name:"first.txt",size:8},{name:"tail.txt",size:9}];
    picker.emit("change"); await tick();
    const form=root.find(node=>node.tag==="form" && node.find(child=>child.attrs.name==="upload_files"));
    const submit=form.find(node=>node.attrs.type==="submit");
    form.emit("submit"); form.emit("submit"); await tick();
    assert.equal(calls.filter(c=>c.method==="POST").length,1);
    finish(new Response(null,{status:503})); await tick();
    assert.match(root.textContent,/outcome is unknown.*refresh.*before submitting/i);
    assert.doesNotMatch(root.textContent,/Parsing jobs submitted/);
    assert.ok(root.find(n=>n.attrs.class==="kb-modal kb-upload-dialog")?.open);
    assert.match(root.textContent,/Not submitted/);
    assert.equal(submit.disabled,true);
    form.emit("submit"); await tick();
    assert.equal(calls.filter(c=>c.method==="POST").length,1);
  },({path,method})=>{
    if(path.endsWith("/capabilities")) return json({processing_options:[]});
    if(method==="POST" && path.includes("/files?")) return outcome;
  });
});

test("saved files with failed or unverified parsing stay open without a parsing-submitted notice",async()=>{
  for (const state of ["failed","unknown",undefined]) {
    await fixture("manager",async({root,calls,input,click})=>{
      await click("Operations"); await click("Add document"); await click("Upload document");
      const picker=input("upload_files");
      picker.files=[{name:"one.txt",size:8},{name:"two.txt",size:9}];
      picker.emit("change"); await tick();
      const dialog=root.find(n=>n.attrs.class==="kb-modal kb-upload-dialog");
      dialog.find(n=>n.tag==="form").emit("submit"); await tick(); await tick();
      assert.equal(dialog.open,true);
      assert.match(dialog.textContent,/Parsing could not be confirmed/);
      assert.doesNotMatch(root.textContent,/Parsing jobs submitted/);
      const dismiss=dialog.find(n=>n.tag==="footer").find(n=>n.tag==="button" && n.textContent==="Close");
      assert.equal(dismiss.disabled,false);
      assert.equal(dismiss.focused,true);
      assert.equal(calls.filter(c=>c.method==="POST").length,2);
    },({method,path})=>{
      if(path.endsWith("/capabilities")) return json({});
      if(method==="POST" && path.endsWith("one.txt")) return json({document_id:"first",state},{status:202});
      if(method==="POST" && path.endsWith("two.txt")) return json({document_id:"second",state:"queued"},{status:202});
    });
  }
});

test("a parse-already-finished conflict offers a safe status refresh, not another cancel",async()=>{
  let details=0, cancellations=0;
  await fixture("manager",async({root,button,click})=>{
    await click("Operations"); await click("Manual.md"); await click("Cancel processing");
    const dialog=root.find(node=>node.tag==="dialog");
    const form=dialog.find(node=>node.tag==="form");
    form.emit("submit"); await tick();
    assert.match(root.textContent,/Parsing has already finished. Refresh the status/);
    assert.doesNotMatch(root.textContent,/resource is in use/);
    assert.equal(form.find(node=>node.attrs.type==="submit").disabled,true);
    assert.equal(cancellations,1);
    await click("Refresh document status");
    assert.equal(details,2);
    assert.equal(cancellations,1);
    assert.match(root.textContent,/Status.*Completed/);
    assert.equal(button("Cancel processing"),undefined);
  },({path,method})=>{
    if (path.endsWith("/documents/doc1"))
      return json({id:"doc1",title:"Manual.md",parse_status:++details===1 ? "parsing" : "completed"});
    if (method==="POST" && path.endsWith("/cancel")) {
      cancellations++;
      return json({detail:{code:"parse_already_finished"}},{status:409});
    }
  });
});

test("an unfamiliar fresh parse status does not inherit stale action eligibility from the list",async()=>{
  await fixture("manager",async({root,button,click})=>{
    await click("Operations"); await click("Manual.md");
    const dialog=root.find(node=>node.tag==="dialog");
    assert.match(dialog.textContent,/Status.*Unknown/);
    assert.equal(button("Cancel processing"),undefined);
    assert.equal(button("Reprocess"),undefined);
  },({path})=>{
    if (path.includes("/spaces/tenant/resources/alpha/documents?"))
      return json({items:[{id:"doc1",title:"Manual.md",status:"processing"}],page:1,page_size:20,total:1});
    if (path.endsWith("/documents/doc1"))
      return json({id:"doc1",title:"Manual.md",parse_status:"provider-future-state"});
  });
});

test("management uses a labeled modal and closes back to the original catalog without another library lookup", async () => {
  await fixture("manager", async ({root,calls,button,click}) => {
    const overviewTools = root.find(n=>n.attrs.class?.includes("kb-library-actions"));
    assert.ok(overviewTools.find(n=>n.tag==="button" && n.attrs["data-kb-management-return"]==="models"));
    assert.ok(overviewTools.find(n=>n.tag==="button" && n.attrs["data-kb-management-return"]==="retrieval"));
    assert.equal(overviewTools.find(n=>n.tag==="summary"), undefined);
    await click("Model management");
    const bar=root.find(n=>n.tag==="nav" && n.attrs["aria-label"]==="Knowledge management");
    assert.ok(bar,"models have a shared management navigation");
    const frame=root.find(n=>n.tag==="dialog" && n.attrs.class==="kb-management-frame");
    assert.ok(frame?.open,"settings open as a native modal");
    assert.equal(frame.find(n=>n.tag==="nav"),bar);
    assert.ok(frame.find(n=>n.attrs.id===frame.attrs["aria-labelledby"]));
    assert.ok(frame.find(n=>n.attrs.class==="kb-management-body"));
    assert.ok(button("Operations"),"the catalog remains mounted behind the modal");
    assert.equal(frame.find(n=>n.tag==="button" && n.attrs["aria-label"]==="Model management").attrs["aria-current"],"page");
    frame.find(n=>n.tag==="button" && n.attrs["aria-label"]==="Retrieval settings").emit("click");
    await tick();
    const nextFrame=root.find(n=>n.tag==="dialog" && n.attrs.class==="kb-management-frame");
    assert.equal(nextFrame.find(n=>n.tag==="button" && n.attrs["aria-label"]==="Retrieval settings").attrs["aria-current"],"page");
    assert.notEqual(nextFrame.find(n=>n.tag==="button" && n.attrs["aria-label"]==="Model management").attrs["aria-current"],"page");
    assert.equal(calls.filter(call=>call.path===prefix+"/libraries").length,1);
    root.find(n=>n.tag==="dialog" && n.attrs.class==="kb-management-frame").emit("cancel");
    await tick();
    assert.ok(button("Operations"));
    assert.equal(root.find(n=>n.tag==="nav" && n.attrs["aria-label"]==="Knowledge management"),undefined);
  }, ({path}) => {
    if (path===prefix+"/retrieval/settings") return json({revision:"a".repeat(64),config:{rerank_model_id:""}});
  });
});

test("same-workbench navigation does not abort a pending write even without a custom close hook", async ()=>{
  const previous=globalThis.document;
  const scope=new AbortController();
  globalThis.document={createElement:tag=>new Node(tag)};
  try {
    const u=ui(new Node("root"),{locale:"en",signal:scope.signal});
    const dialog=u.dialog("Assign tag");
    let finish;
    const done=new Promise(resolve=>{finish=resolve;});
    const form=dialog.form("Confirm",()=>done);
    form.finish();
    form.form.emit("submit");
    await tick();
    try {
      assert.equal(u.allowsNavigation(),false);
      assert.match(dialog.status.textContent,/wait for the current submission/i);
      assert.equal(dialog.signal.aborted,false);
    } finally { finish(); }
    await tick();
    assert.equal(u.allowsNavigation(),true);
    u.closeDialog();
  } finally { scope.abort(); globalThis.document=previous; }
});

test("shared dialog keeps a labeled header, scroll body, and close action", async () => {
  await fixture("viewer",async({root,click,button})=>{
    await click("Operations");
    await click("Manual.md");
    const drawer=root.find(n=>n.tag==="dialog");
    const head=drawer.find(n=>n.tag==="header" && n.attrs.class?.split(" ").includes("kb-dialog-header"));
    assert.ok(head,"dialog uses the shared fixed heading region");
    assert.ok(head.find(n=>n.attrs.id===drawer.attrs["aria-labelledby"]));
    assert.ok(drawer.find(n=>n.attrs.class?.split(" ").includes("kb-dialog-body")));
    assert.ok(button("Close"));
  });
});

test("the manager opens grouped library settings and preserves the existing document lock", async () => {
  await fixture("manager",async({root,input,click,calls})=>{
    await click("Operations");
    await click("Library settings");
    const nav = root.find(n=>n.tag==="nav" && n.attrs["aria-label"]==="Library setting sections");
    assert.ok(nav,"settings mounted inside the existing authorized library tab");
    assert.equal(input("library_settings_section").value,"basic");
    await click("Model bindings");
    assert.equal(input("library_settings_section").value,"models");
    assert.equal(input("embeddingModelId").disabled,true);
    assert.equal(calls.filter(call=>call.path===prefix+"/libraries/alpha/settings").length,1);
    assert.ok(calls.every(call=>call.method==="GET"));
  },({path})=>{
    if (path===prefix+"/libraries/alpha/settings") return json({hasFiles:true,llmModelId:"chat",embeddingModelId:"embed"});
    if (path===prefix+"/models") return json({items:[{id:"chat",type:"KnowledgeQA",status:"active",name:"Text"},{id:"embed",type:"Embedding",status:"active",name:"Vector"}]});
  });
});

test("editing library metadata preserves the settings tab and the separate model draft", async () => {
  await fixture("manager",async({root,input,click,calls})=>{
    await click("Operations");
    await click("Library settings");
    await click("Model bindings");
    input("llmModelId").value="chat-next";
    await click("Basic information");
    await click("Edit library");
    input("name").value="Operations (renamed)";
    root.find(n=>n.tag==="form" && n.find(c=>c.attrs.name==="name")).emit("submit");
    await tick();
    assert.ok(calls.some(c=>c.method==="PUT" && c.path===prefix+"/libraries/alpha"));
    assert.match(root.textContent,/Operations \(renamed\)/);
    assert.equal(input("library_settings_section").value,"basic");
    await click("Model bindings");
    assert.equal(input("llmModelId").value,"chat-next");
    assert.ok(!calls.some(c=>c.method==="PUT" && c.path.endsWith("/settings")));
  },({path,method})=>{
    if (path===prefix+"/libraries/alpha/settings") return json({hasFiles:true,llmModelId:"chat",embeddingModelId:"embed"});
    if (path===prefix+"/models") return json({items:[{id:"chat",type:"KnowledgeQA",status:"active",name:"Text"},{id:"chat-next",type:"KnowledgeQA",status:"active",name:"Other"},{id:"embed",type:"Embedding",status:"active",name:"Vector"}]});
    if (path===prefix+"/libraries/alpha" && method==="PUT") return json({...library,name:"Operations (renamed)",description:"Runbooks"});
  });
});

test("saving model bindings keeps the focused settings section after readback", async () => {
  let saved="chat";
  await fixture("manager",async({input,click,root})=>{
    await click("Operations");
    await click("Library settings");
    await click("Model bindings");
    input("llmModelId").value="chat-next";
    const form=root.find(n=>n.tag==="form" && n.find(c=>c.attrs.name==="llmModelId"));
    form.emit("input");
    await click("Save model bindings");
    root.find(n=>n.tag==="dialog").find(n=>n.tag==="form").emit("submit");
    await tick(); await tick();
    assert.equal(saved,"chat-next");
    assert.equal(input("library_settings_section").value,"models");
    assert.equal(input("llmModelId").value,"chat-next");
  },({path,method,body})=>{
    if (path===prefix+"/libraries/alpha/settings") {
      if(method==="PUT") saved=JSON.parse(body).llmModelId;
      return json({hasFiles:true,llmModelId:saved,embeddingModelId:"embed"});
    }
    if (path===prefix+"/models") return json({items:[{id:"chat",type:"KnowledgeQA",status:"active",name:"Text"},{id:"chat-next",type:"KnowledgeQA",status:"active",name:"Other"},{id:"embed",type:"Embedding",status:"active",name:"Vector"}]});
  });
});

test("the model drawer presents connection testing and saving together without starting a request", async () => {
  await fixture("manager",async({root,click,calls})=>{
    await click("Model management");
    await click("New model");
    const footer=root.find(n=>n.tag==="footer" && n.attrs.class==="kb-dialog-footer");
    assert.ok(footer,"a complete footer keeps actions off the editor fields");
    assert.ok(footer.find(n=>n.tag==="button" && n.textContent==="Test connection"));
    assert.ok(footer.find(n=>n.tag==="button" && n.textContent==="Save"));
    assert.equal(footer.find(n=>n.tag==="button" && n.textContent==="Cancel"), undefined);
    const editor=root.find(n=>n.tag==="dialog" && n.attrs.class.includes("kb-model-editor"));
    assert.ok(editor.find(n=>n.tag==="h2" && n.textContent==="New model"));
    assert.ok(editor.find(n=>n.tag==="button" && n.attrs["aria-label"]==="Close"));
    assert.ok(calls.every(c=>c.method==="GET"));
  });
});

test("an unchanged model save is local and a rejected edit shows only the save failure toast", async () => {
  const saved={id:"existing-chat",type:"KnowledgeQA",name:"Existing chat",status:"active",source:"remote",is_builtin:false,
    parameters:{provider:"openai",base_url:"https://example.test/v1",context_window:8192}};
  await fixture("manager",async({root,click,calls,input})=>{
    await click("Model management");
    await click("Edit model: Existing chat");
    const drawer=root.find(n=>n.tag==="dialog" && n.attrs.class.includes("kb-model-editor"));
    const form=drawer.find(n=>n.tag==="form");
    const toast=drawer.find(n=>n.attrs.class==="kb-settings-toast");
    const updates=()=>calls.filter(n=>n.path===prefix+"/models/existing-chat" && n.method==="PUT");
    form.emit("submit"); await tick();
    assert.equal(updates().length,0,"unchanged save must not issue a model write");
    assert.match(toast.textContent,/Saved/);
    assert.equal(toast.attrs["data-tone"],"success");

    input("display_name").value="Changed"; form.emit("input");
    form.emit("submit"); await tick();
    assert.equal(updates().length,1);
    assert.deepEqual(JSON.parse(updates()[0].body),{display_name:"Changed"});
    assert.match(toast.textContent,/Save failed/);
    assert.equal(toast.attrs["data-tone"],"error");
    assert.doesNotMatch(drawer.textContent,/Check the values and available provider capabilities[.]/);
    assert.equal(input("display_name").value,"Changed");

    form.emit("submit"); await tick();
    assert.equal(updates().length,2,"a rejected edit is still retryable");
  },({path,method})=>{
    if(path===prefix+"/models") return json({items:[saved]});
    if(path===prefix+"/models/existing-chat") return method==="GET" ? json(saved) : new Response(null,{status:422});
  });
});

test("unreferenced model deletes immediately once and refreshes without a prompt", async () => {
  const row = {id:"rm", name:"Free model", type:"KnowledgeQA", source:"remote", is_builtin:false};
  let release, deleted=false;
  const pending=new Promise(resolve=>{release=resolve;});
  await fixture("manager",async({root,calls,button,click})=>{
    await click("Model management");
    const remove=button("Delete model: Free model");
    remove.emit("click");
    remove.emit("click");
    await tick();
    assert.equal(calls.filter(c=>c.method==="DELETE" && c.path===prefix+"/models/rm").length,1);
    assert.equal(root.find(n=>n.tag==="dialog" && /Delete model/.test(n.textContent) && n.attrs.class!=="kb-management-frame"),undefined);
    deleted=true;
    release(json({deleted:true}));
    await tick(); await tick();
    assert.equal(button("Delete model: Free model"),undefined);
    assert.equal(calls.filter(c=>c.method==="GET" && c.path===prefix+"/models").length,2);
  },({path,method})=>{
    if(path===prefix+"/models/rm" && method==="DELETE") return pending;
    if(path===prefix+"/models") return json({items:deleted ? [] : [row]});
  });
});

test("only a typed model reference conflict opens a read-only popup with its actual references", async () => {
  const row={id:"rm",name:"Bound model",type:"Embedding",source:"remote",is_builtin:false};
  await fixture("manager",async({root,calls,button,click})=>{
    await click("Model management");
    await click("Delete model: Bound model");
    const popup=root.find(n=>n.tag==="dialog" && n.attrs.class==="kb-modal kb-model-usage");
    assert.ok(popup);
    assert.match(popup.textContent,/Model is still in use/);
    assert.match(popup.textContent,/Library fixture/);
    assert.match(popup.textContent,/Agent fixture/);
    assert.match(popup.textContent,/Long-term memory/);
    assert.doesNotMatch(popup.textContent,/Confirm|raw-provider-message/);
    assert.ok(button("Delete model: Bound model"));
    assert.equal(calls.filter(c=>c.method==="DELETE").length,1);
  },({path,method})=>{
    if(path===prefix+"/models") return json({items:[row]});
    if(path===prefix+"/models/rm" && method==="DELETE") return json({detail:{code:"model_in_use",message:"raw-provider-message",usage:{
      knowledge_bases:[{name:"Library fixture"}],knowledge_base_total:2,agents:[{name:"Agent fixture"}],
      long_term_memory:{bindings:["embedding_model"]},
    }}},{status:409});
  });
});

test("uncertain model deletion blocks another write until explicit readback, with no usage popup", async () => {
  const row={id:"rm",name:"Uncertain model",type:"Rerank",source:"remote",is_builtin:false};
  await fixture("manager",async({root,calls,button,click})=>{
    await click("Model management");
    const remove=button("Delete model: Uncertain model");
    remove.emit("click");
    await tick();
    assert.equal(remove.disabled,true);
    remove.emit("click");
    assert.equal(calls.filter(c=>c.method==="DELETE").length,1);
    assert.equal(root.find(n=>n.tag==="dialog" && n.attrs.class==="kb-modal kb-model-usage"),undefined);
    assert.match(root.textContent,/outcome is unknown/);
    await click("Refresh model list");
    assert.equal(button("Delete model: Uncertain model").disabled,false);
    assert.equal(calls.filter(c=>c.method==="DELETE").length,1);
  },({path,method})=>{
    if(path===prefix+"/models") return json({items:[row]});
    if(path===prefix+"/retrieval/settings") return json({revision:"a".repeat(64),config:{}});
    if(path===prefix+"/models/rm" && method==="DELETE") return new Response(null,{status:502});
  });
});

test("a newly pinned tenant rerank default is explained without sending DELETE", async () => {
  const row={id:"rank",name:"Pinned fixture",type:"Rerank",source:"remote",is_builtin:false};
  let pinned=false;
  await fixture("manager",async({root,calls,click})=>{
    await click("Model management");
    pinned=true;
    await click("Delete model: Pinned fixture");
    const popup=root.find(n=>n.tag==="dialog" && n.attrs.class==="kb-modal kb-model-usage");
    assert.ok(popup);
    assert.match(popup.textContent,/Tenant retrieval settings/);
    assert.ok(!calls.some(c=>c.method==="DELETE"));
    assert.equal(calls.filter(c=>c.path===prefix+"/retrieval/settings").length,2);
  },({path,method})=>{
    if(path===prefix+"/models") return json({items:[row]});
    if(path===prefix+"/retrieval/settings") return json({revision:"a".repeat(64),config:{rerank_model_id:pinned ? "rank" : ""}});
    if(path===prefix+"/models/rank" && method==="DELETE") return json({deleted:true});
  });
});
