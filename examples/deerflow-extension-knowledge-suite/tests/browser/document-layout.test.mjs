import assert from "node:assert/strict";
import test from "node:test";
import { createDocuments } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/documents/documents.mjs";
import { createLibraries } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/libraries/libraries.mjs";
import { ui } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/shared/ui.mjs";

class Node {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.attrs = {};
    this.handlers = {};
    this.value = "";
    this.styles = {};
    this.style = { setProperty: (key, value) => { this.styles[key] = value; } };
  }
  set textContent(value) { this.text = String(value); this.children = []; }
  get textContent() { return (this.text ?? "") + this.children.map(node => node.textContent).join(" "); }
  get tagName() { return this.tag.toUpperCase(); }
  setAttribute(key, value) { this.attrs[key] = value; if (key === "value") this.value = value; }
  removeAttribute(key) { delete this.attrs[key]; }
  contains(child) { return !!this.find(node=>node===child); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = []; this.text = ""; this.append(...nodes); }
  addEventListener(event, handler) { this.handlers[event] = handler; }
  emit(event, detail={}) { return this.handlers[event]?.({ preventDefault() {}, target: this, ...detail }); }
  find(match) {
    if (match(this)) return this;
    for (const child of this.children) {
      const hit = child.find(match);
      if (hit) return hit;
    }
  }
  all(match) { return [ ...(match(this) ? [this] : []), ...this.children.flatMap(child => child.all(match)) ]; }
  focus() { this.focused = true; }
  showModal() { this.open = true; }
  close() { this.open = false; this.emit("close"); }
}
const tick = () => new Promise(resolve => setImmediate(resolve));
const cls = (node, value) => node.attrs.class?.split(" ").includes(value);
const catalog = { items: [
  {id:"tag-1", name:"Internal", color:"#1246AF", knowledge_count:3},
  {id:"tag-2", name:"External", color:"not a color", document_count:0},
  {id:"tag-3", name:"Pinned", color:"#a03476"},
  {id:"tag-4", name:"Fourth", color:"#946b45"},
] };
const document = {id:"doc-1",title:"Guide.pdf",parse_status:"completed",source:"web",file_type:"pdf",file_size:2048,updated_at:"2025-05-29T10:00:00Z",tag_ids:["tag-1","tag-2","tag-3","tag-4"]};

async function setup(check, responder, manager = true, operations = ["browse","manual","upload","status"]) {
  const prior = globalThis.document;
  globalThis.document = Object.assign(new Node("document"), {createElement: tag => new Node(tag)});
  const alive = new AbortController();
  const root = new Node("root");
  const sheet = new Node("section");
  const calls = [];
  const context = {locale:"en",signal:alive.signal,async requestBackend(path, options) {
    const request = {path,method:options?.method ?? "GET",body:options?.body,signal:options?.signal};
    calls.push(request);
    const handled = responder?.(request);
    if (handled) return handled;
    if (path.endsWith("/tags")) return Response.json(catalog);
    if (path.endsWith("/documents/doc-1")) return Response.json(document);
    return Response.json({items:[document],page:1,page_size:20,total:23});
  }};
  const parts = ui(root, context);
  root.append(sheet,parts.dialogs);
  const view = createDocuments({
    u:parts, root, context, state:{manager}, active: signal=>!signal.aborted,
    error: cause=>{throw cause;}, write: async(dialog,path,options,onSuccess)=>{
      const result = await parts.api(path,{...options,signal:dialog.signal});
      dialog.close(); onSuccess?.(result);
    },
    confirm(title,question,trigger,action) {
      const modal = parts.dialog(title,trigger,"kb-modal");
      modal.panel.append(parts.el("p",question));
      modal.form("Confirm",()=>action(modal)).finish();
    },
    isWriting: () => false,
  });
  view.begin("res-1");
  view.mount(sheet,"res-1",{operations},alive.signal);
  try {
    await tick();
    const click = async label => {
      const node=root.find(n=>n.tag==="button" && (n.attrs["aria-label"] ?? n.textContent)===label);
      assert.ok(node,label); node.emit("click"); await tick();
    };
    await check({root,sheet,calls,click,input:name=>root.find(node=>node.attrs.name===name)});
  } finally {
    alive.abort(); view.abort(); parts.closeDialog(); globalThis.document=prior;
  }
}

test("primary document search remains visible; optional filters disclose, count and clear independently",async()=>{
  await setup(async ({root,calls,input,click})=>{
    const toolbar=root.find(n=>cls(n,"kb-document-toolbar"));
    assert.equal(toolbar.tag,"form");
    const primary=toolbar.find(n=>cls(n,"kb-document-primary"));
    const disclosure=toolbar.find(n=>cls(n,"kb-filter-disclosure"));
    assert.equal(disclosure.tag,"details");
    assert.ok(!disclosure.open);
    const search=primary.find(n=>cls(n,"kb-document-search"));
    assert.ok(search.find(n=>n.attrs.name==="keyword"));
    assert.equal(search.find(n=>n.attrs.name==="tag_ids"),undefined);
    assert.ok(disclosure.find(n=>n.attrs.name==="tag_ids"));
    assert.ok(primary.find(n=>n.tag==="button" && n.textContent==="Add document"));
    input("keyword").value="guide";
    input("tag_ids").value="tag-1";
    input("parse_status").value="completed";
    toolbar.emit("submit"); await tick();
    assert.equal(disclosure.find(n=>cls(n,"kb-filter-count")).textContent,"2");
    assert.ok(calls.some(call=>call.path.includes("keyword=guide") && call.path.includes("tag_ids=tag-1") && call.path.includes("parse_status=completed")));
    await click("Clear filters");
    assert.equal(input("keyword").value,"guide");
    assert.equal(input("tag_ids").value,"");
    assert.equal(input("parse_status").value,"");
    assert.equal(disclosure.find(n=>cls(n,"kb-filter-count")).hidden,true);
    assert.match(calls.at(-1).path,/keyword=guide/);
    assert.doesNotMatch(calls.at(-1).path,/tag_ids|parse_status/);
  });
});

test("document table exposes a status badge and safe colored tag chips from the scope catalogue",async()=>{
  await setup(async({root})=>{
    const table=root.find(n=>cls(n,"kb-document-table"));
    assert.equal(table.tag,"table");
    assert.match(table.find(n=>cls(n,"kb-status-badge")).textContent,/Completed/);
    assert.equal(table.find(n=>cls(n,"kb-status-badge")).attrs["data-state"],"completed");
    const chips=table.all(n=>cls(n,"kb-tag-chip"));
    assert.equal(chips.length,3);
    assert.match(chips[0].textContent,/Internal/);
    assert.equal(chips[0].find(n=>cls(n,"kb-tag-color-dot")).styles["--kb-tag-color"],"#1246af");
    assert.equal(chips[1].find(n=>cls(n,"kb-tag-color-dot")).styles["--kb-tag-color"],undefined);
    assert.equal(table.find(n=>cls(n,"kb-tag-extra")).textContent,"+1");
    assert.match(root.find(n=>cls(n,"kb-document-summary")).textContent,/23/);
    assert.ok(root.find(n=>cls(n,"kb-document-pages")));
  });
});

test("tag management drawer searches named color tiles and avoids resubmitting an unchanged color",async()=>{
  await setup(async({root,calls,click,input})=>{
    await click("Manage tags");
    const drawer=root.find(n=>n.tag==="dialog");
    assert.ok(drawer.find(n=>cls(n,"kb-tag-grid")));
    const search=input("tag_search");
    search.value="int"; search.emit("input");
    const visible=drawer.all(n=>cls(n,"kb-tag-tile"));
    assert.equal(visible.length,1);
    assert.match(visible[0].textContent,/Internal.*3/);
    assert.equal(visible[0].find(n=>cls(n,"kb-tag-color-dot")).styles["--kb-tag-color"],"#1246af");
    await click("Edit");
    const editor=root.find(n=>n.tag==="dialog");
    assert.ok(editor.find(n=>cls(n,"kb-tag-color-picker")));
    assert.ok(editor.find(n=>cls(n,"kb-tag-color-swatch")));
    input("tag_name").value="Updated";
    editor.find(n=>n.tag==="form").emit("submit"); await tick();
    const changed=calls.find(row=>row.method==="PUT");
    assert.deepEqual(JSON.parse(changed.body),{name:"Updated"});
  },({method})=>method==="PUT" ? Response.json({id:"tag-1"}) : undefined);
});

test("selecting a preset swatch submits its valid hex for a new tag",async()=>{
  await setup(async({root,calls,click,input})=>{
    await click("Manage tags");
    await click("New tag");
    input("tag_name").value="Review";
    await click("Blue");
    const editor=root.find(n=>n.tag==="dialog");
    editor.find(n=>n.tag==="form").emit("submit"); await tick();
    const created=calls.find(row=>row.method==="POST");
    assert.deepEqual(JSON.parse(created.body),{name:"Review",color:"#2563eb"});
  },({method})=>method==="POST" ? Response.json({id:"new-tag"}) : undefined);
});

test("catalog remains cards-only with one count and native search and sort controls",()=>{
  const prior=globalThis.document;
  globalThis.document={createElement:tag=>new Node(tag)};
  const panel=new Node("root");
  const scope=new AbortController();
  const context={locale:"en",signal:scope.signal};
  try {
    const library=createLibraries({u:ui(panel,context),panel,context,state:{manager:false,listing:[{resource_id:"1",title:"Operations",document_count:4}]},
      name:row=>row.title,start:()=>scope.signal,markOverview:()=>{}});
    library.showOverview();
    const toolbar=panel.find(n=>cls(n,"kb-library-tools"));
    assert.ok(toolbar.find(n=>n.attrs.name==="library_search"));
    assert.ok(panel.find(n=>cls(n,"kb-library-header")).find(n=>n.attrs.name==="library_sort"));
    assert.equal(panel.all(n=>cls(n,"kb-library-result-count")).length,1);
    assert.equal(panel.all(n=>cls(n,"kb-library-scope-count")).length,0);
    const entry=panel.find(n=>cls(n,"kb-card-entry"));
    assert.equal(entry.tag,"button");
    assert.equal(entry.all(n=>n.tag==="button").length,1);
  } finally { scope.abort(); globalThis.document=prior; }
});

test("document rows keep metadata and expose an icon-only direct trace for managers only",async()=>{
  await setup(async({root,calls,click})=>{
    const identity=root.find(n=>cls(n,"kb-document-identity"));
    assert.ok(identity.find(n=>cls(n,"kb-document-file-icon")));
    assert.match(identity.textContent,/Upload.*2 KB.*25-05-(29|30) \d{2}:\d{2}/);
    assert.equal(root.find(n=>cls(n,"kb-document-row-menu")),undefined);
    const action=root.find(n=>cls(n,"kb-document-row-trace"));
    assert.equal(action.tag,"button");
    assert.equal(action.textContent.trim(),"");
    assert.equal(action.attrs["aria-label"],"Processing trace: Guide.pdf");
    assert.equal(action.find(n=>n.attrs["data-glyph"]==="trace-chart").attrs["aria-hidden"],"true");
    assert.ok(!calls.some(call=>call.path.endsWith("/stages")));
    await click("Processing trace: Guide.pdf");
    assert.ok(root.find(n=>cls(n,"kb-processing-drawer")));
    assert.equal(calls.filter(call=>call.path.endsWith("/documents/doc-1/stages")).length,1);
    assert.equal(calls.filter(call=>call.method!=="GET").length,0);
    await click("Close");
    assert.ok(action.focused);
  },request=>request.path.endsWith("/stages") ? Response.json(traceFixture(1)) : undefined);
  await setup(async({root,calls})=>{
    assert.equal(root.find(n=>cls(n,"kb-document-row-trace")),undefined);
    assert.ok(root.find(n=>cls(n,"kb-status-badge")));
    assert.ok(!calls.some(call=>call.path.includes("/stages")));
  },undefined,false);
});

test("document overview displays parsed text by default and returns focus to the originating row",async()=>{
  await setup(async({root,calls,click})=>{
    const original=root.find(n=>cls(n,"kb-row-link"));
    await click("Guide.pdf");
    const drawer=root.find(n=>n.tag==="dialog");
    assert.match(drawer.textContent,/Basic information/);

    assert.match(drawer.textContent,/Fixture parsed text/);
    assert.ok(!drawer.find(n=>cls(n,"kb-document-overview")).hidden,"reading chunks does not hide core metadata");
    assert.ok(drawer.find(n=>cls(n,"kb-parsed-pager")));
    await click("Close");
    assert.ok(original.focused);
    assert.equal(calls.filter(r=>r.path.includes("/chunks?")).length,1);
  },r=>r.path.includes("/chunks?") ? Response.json({items:[{id:"1",chunk_index:0,content:"Fixture parsed text"}],page_size:20,total:42}) : undefined,false);
});

const at = ms => new Date(Date.UTC(2025,0,1) + ms).toISOString();
const traceFixture = (attempt, stage="Trace sample") => ({
  attempt,latest_attempt:3,current_attempt:attempt,current_stage:"embedding",parse_status:"processing",last_error:{code:"FIXTURE"},
  trace:{name:stage,started_at:at(0),duration_ms:100,status:"done",children:[
    {name:"chunking",started_at:at(25),completed_at:at(120),status:"done"},
    {name:"embedding",started_at:at(100),duration_ms:125,status:"done",children:[
      {name:"embed.single",started_at:at(220),duration_ms:80,status:"done"},
    ]},
    {name:"unobserved-stage",status:"skipped"},
  ]},
});

test("processing trace derives one measured ruler across completed descendants, never an untimed bar",async()=>{
  await setup(async({root,calls,click})=>{
    assert.ok(!calls.some(r=>r.path.includes("/stages")));
    await click("Guide.pdf");
    assert.ok(!calls.some(r=>r.path.includes("/stages")));
    const trigger=root.find(n=>cls(n,"kb-document-detail-header-actions")).find(n=>n.tag==="button" && n.attrs["aria-label"]==="Processing trace");
    trigger.emit("click"); await tick();
    const trace=root.find(n=>cls(n,"kb-processing-drawer"));
    assert.match(trace.find(n=>cls(n,"kb-trace-header")).textContent,/Attempt #3|#3/);
    assert.match(trace.find(n=>cls(n,"kb-trace-header")).textContent,/FIXTURE/);
    const ruler=trace.find(n=>cls(n,"kb-trace-ruler"));
    assert.match(ruler.textContent,/300 ms/);
    assert.equal(trace.all(n=>cls(n,"kb-trace-bar")).length,4);
    const timed=trace.find(n=>cls(n,"kb-trace-row") && n.textContent.includes("embed.single"));
    assert.match(timed.textContent,/80 ms/);
    const untimed=trace.find(n=>cls(n,"kb-trace-row") && n.textContent.includes("unobserved-stage"));
    assert.match(untimed.textContent,/No timing/);
    assert.equal(untimed.find(n=>cls(n,"kb-trace-bar")),undefined);
    await click("Back to document details");
    assert.ok(root.find(n=>cls(n,"kb-document-overview")));
  },r=>r.path.endsWith("/stages") ? Response.json(traceFixture(3)) : undefined);
});

test("changing processing attempts ignores and cancels an older response",async()=>{
  let settle;
  await setup(async({root,calls,click,input})=>{
    await click("Guide.pdf");
    root.find(n=>cls(n,"kb-document-detail-header-actions")).find(n=>n.tag==="button" && n.attrs["aria-label"]==="Processing trace").emit("click");
    await tick();
    await click("Attempt #2");
    await click("Attempt #1");
    assert.ok(calls.find(r=>r.path.endsWith("/stages?attempt=2")).signal.aborted);
    assert.match(root.textContent,/Chosen result/);
    settle(Response.json(traceFixture(2,"Obsolete result"))); await tick();
    assert.match(root.textContent,/Chosen result/);
    assert.doesNotMatch(root.textContent,/Obsolete result/);
  },r=>{
    if (r.path.endsWith("/stages")) return Response.json(traceFixture(3));
    if (r.path.endsWith("/stages?attempt=2")) return new Promise(resolve=>{settle=resolve;});
    if (r.path.endsWith("/stages?attempt=1")) return Response.json(traceFixture(1,"Chosen result"));
  });
});

test("zero-attempt placeholders are not presented as recorded processing or timed bars",async()=>{
  await setup(async({root,click})=>{
    await click("Guide.pdf");
    root.find(n=>cls(n,"kb-document-detail-header-actions")).find(n=>n.tag==="button" && n.attrs["aria-label"]==="Processing trace").emit("click");
    await tick();
    const panel=root.find(n=>cls(n,"kb-processing-trace"));
    assert.match(panel.textContent,/No recorded processing trace/);
    assert.equal(panel.find(n=>cls(n,"kb-trace-row")),undefined);
    assert.equal(panel.find(n=>cls(n,"kb-trace-bar")),undefined);
  },r=>r.path.endsWith("/stages") ? Response.json({attempt:0,latest_attempt:0,parse_status:"completed",trace:{
    name:"knowledge_processing",status:"done",children:[{name:"docreader",status:"done"}],
  }}) : undefined);
});

test("historical trace never attributes a summary error from another proven attempt",async()=>{
  await setup(async({root,click,input})=>{
    await click("Guide.pdf");
    root.find(n=>cls(n,"kb-document-detail-header-actions")).find(n=>n.tag==="button" && n.attrs["aria-label"]==="Processing trace").emit("click");
    await tick();
    await click("Attempt #2");
    const trace=root.find(n=>cls(n,"kb-processing-drawer"));
    assert.match(trace.find(n=>cls(n,"kb-trace-header")).textContent,/Attempt #2/);
    assert.doesNotMatch(trace.textContent,/LATEST_ONLY/);
  },r=>{
    if (r.path.endsWith("/stages")) return Response.json(traceFixture(3));
    if (r.path.endsWith("/stages?attempt=2"))
      return Response.json({...traceFixture(2),last_error:{code:"LATEST_ONLY",attempt:3}});
  });
});

test("list and detail summarize sources without displaying raw addresses or query credentials",async()=>{
  const privateUrl = "https://private.invalid/doc?signature=not-for-display";
  const uri = {...document, type:"url", source:privateUrl};
  const unknown = {...document, id:"doc-2",title:"Fallback.pdf",type:"file",source:"private source secret",file_type:"pdf"};
  const manual = {...document, id:"doc-3",title:"Manual record",type:"manual",source:"manual",file_type:"manual"};
  await setup(async({root,click})=>{
    const table=root.find(n=>cls(n,"kb-document-table"));
    const urlRow=table.find(n=>cls(n,"kb-document-identity"));
    assert.match(urlRow.find(n=>cls(n,"kb-document-source")).textContent,/URL/);
    assert.equal(urlRow.find(n=>cls(n,"kb-document-format")).textContent,"PDF");
    assert.match(table.find(n=>cls(n,"kb-document-identity") && n.textContent.includes("Fallback.pdf"))
      .find(n=>cls(n,"kb-document-source")).textContent,/File/);
    assert.match(table.find(n=>cls(n,"kb-document-identity") && n.textContent.includes("Manual record")).textContent,/Manual/);
    assert.doesNotMatch(root.textContent,/private\.invalid|signature=|not-for-display|private source secret/);
    await click("Guide.pdf");
    assert.match(root.find(n=>cls(n,"kb-document-overview")).textContent,/URL.*pdf/);
    assert.doesNotMatch(root.textContent,/private\.invalid|signature=|not-for-display|private source secret/);
  },r=>{
    if (r.path.includes("/documents?")) return Response.json({items:[uri,unknown,manual],page:1,page_size:20,total:3});
    if (r.path.endsWith("/documents/doc-1")) return Response.json(uri);
  });
});

test("quiet terminal polling updates an existing focused row while a drawer is open",async t=>{
  t.mock.timers.enable({apis:["setTimeout"]});
  let polls=0;
  await setup(async({root,click})=>{
    const row=root.find(n=>cls(n,"kb-document-row"));
    const title=row.find(n=>cls(n,"kb-row-link"));
    assert.match(row.find(n=>cls(n,"kb-status-badge")).textContent,/Processing/);
    await click("Guide.pdf");
    t.mock.timers.tick(7000); await tick();
    assert.equal(root.find(n=>cls(n,"kb-document-row")),row);
    assert.match(row.find(n=>cls(n,"kb-status-badge")).textContent,/Completed/);
    await click("Close");
    assert.ok(title.focused);
    t.mock.timers.tick(7000); await tick();
    assert.equal(polls,2);
  },r=>{
    if (r.path.includes("/documents?")) return Response.json({items:[{...document,parse_status:polls++ ? "completed" : "processing"}],page:1,page_size:20,total:1});
  });
});

test("an echoed historical attempt without timing or an observed failure stays unverified",async()=>{
  await setup(async({root,click,input})=>{
    await click("Guide.pdf");
    root.find(n=>cls(n,"kb-document-detail-header-actions")).find(n=>n.tag==="button" && n.attrs["aria-label"]==="Processing trace").emit("click");
    await tick();
    await click("Attempt #2");
    const trace=root.find(n=>cls(n,"kb-processing-trace"));
    assert.match(trace.textContent,/No verified processing trace/);
    assert.equal(trace.find(n=>cls(n,"kb-trace-row")),undefined);
    assert.equal(trace.find(n=>cls(n,"kb-trace-bar")),undefined);
  },r=>{
    if (r.path.endsWith("/stages")) return Response.json(traceFixture(3));
    if (r.path.endsWith("/stages?attempt=2")) return Response.json({attempt:2,latest_attempt:3,current_attempt:2,
      trace:{name:"knowledge_processing",status:"done",children:[{name:"docreader",status:"done"}]},
    });
  });
});

test("trace parity has one compact identity, keyboard attempt chips and a shared waterfall grid",async()=>{
  await setup(async({root,calls,click})=>{
    await click("Guide.pdf");
    root.find(n=>cls(n,"kb-document-detail-header-actions")).find(n=>n.tag==="button" && n.attrs["aria-label"]==="Processing trace").emit("click");
    await tick();
    const dialog=root.find(n=>cls(n,"kb-processing-drawer"));
    const header=dialog.find(n=>cls(n,"kb-trace-header"));
    assert.match(header.find(n=>cls(n,"kb-trace-kicker")).textContent,/Processing pipeline/);
    const identity=header.find(n=>cls(n,"kb-trace-identity"));
    assert.match(identity.textContent,/Guide[.]pdf.*Running/);
    assert.equal((dialog.textContent.match(/Guide[.]pdf/g)??[]).length,1);
    const attempts=header.find(n=>n.attrs.role==="tablist");
    const chips=attempts.all(n=>n.attrs.role==="tab");
    assert.equal(chips.length,3);
    assert.equal(chips[2].attrs["aria-selected"],"true");
    chips[2].emit("keydown",{key:"ArrowLeft"}); await tick();
    assert.ok(chips[1].focused);
    assert.equal(chips[1].attrs["aria-selected"],"true");
    assert.ok(calls.some(r=>r.path.endsWith("/stages?attempt=2")));
    assert.equal(calls.filter(r=>r.path.includes("/stages")).length,2);
    const chart=dialog.find(n=>cls(n,"kb-trace-chart"));
    assert.equal(chart.all(n=>cls(n,"kb-trace-gridlines")).length,1);
    assert.ok(chart.find(n=>cls(n,"kb-trace-ruler")));
    const branch=chart.all(n=>cls(n,"kb-trace-branch"));
    assert.equal(branch[0].open,true);
    assert.ok(!branch[1].open);
    const row=chart.find(n=>cls(n,"kb-trace-row") && n.textContent.includes("Split into chunks"));
    assert.equal(row.find(n=>cls(n,"kb-trace-dot")).attrs["data-state"],"completed");
    row.emit("click");
    assert.equal(row.attrs["data-selected"],"true");
    assert.equal(row.attrs["aria-pressed"],"true");
  },r=>{
    if (r.path.endsWith("/stages")) return Response.json(traceFixture(3));
    if (r.path.endsWith("/stages?attempt=2")) return Response.json(traceFixture(2));
  });
});

test("toolbar popovers discard outside without applying drafts, stealing focus or adding Escape",async()=>{
  await setup(async({root,sheet,calls,input})=>{
    const filter=root.find(n=>cls(n,"kb-filter-disclosure"));
    const sort=root.find(n=>cls(n,"kb-sort-disclosure"));
    const filterToggle=filter.find(n=>n.tag==="summary");
    const sortToggle=sort.find(n=>n.tag==="summary");
    const outside=input("keyword"), field=input("parse_status");
    const gesture=(down,up)=> {
      globalThis.document.emit("pointerdown",{button:0,target:down,composedPath:()=>[down, sheet]});
      globalThis.document.emit("click",{detail:1,target:up,composedPath:()=>[up, sheet]});
    };
    filterToggle.emit("click");
    assert.equal(filter.open,true);
    field.value="failed";
    gesture(field,field);
    assert.equal(filter.open,true);
    gesture(field,outside);
    assert.equal(filter.open,true,"dragging out from a filter is not an outside click");
    const requests=calls.length;
    gesture(outside,outside);
    assert.equal(filter.open,false);
    assert.equal(filterToggle.focused,undefined);
    assert.equal(field.value,"");
    assert.equal(calls.length,requests);
    filterToggle.emit("click"); sortToggle.emit("click");
    assert.equal(filter.open,false);
    assert.equal(sort.open,true);
    sort.emit("keydown",{key:"Escape"});
    assert.equal(sort.open,true);
    input("sort_by").value="file_name";
    gesture(outside,outside);
    assert.equal(sort.open,false);
    assert.equal(input("sort_by").value,"updated_at");
  });
});

test("Manage tags dismisses on its backdrop but not an inside-to-outside gesture",async()=>{
  await setup(async({root,click})=>{
    const trigger=root.find(node=>node.tag==="button" && node.textContent==="Manage tags");
    await click("Manage tags");
    const drawer=root.find(node=>node.tag==="dialog");
    drawer.getBoundingClientRect=()=>({left:400,right:800,top:0,bottom:650});
    const gesture=(x1,x2)=>{
      drawer.emit("pointerdown",{button:0,clientX:x1,clientY:70});
      drawer.emit("click",{clientX:x2,clientY:70});
    };
    gesture(500,100);
    assert.equal(drawer.open,true);
    drawer.emit("cancel");
    assert.equal(drawer.open,true);
    gesture(100,100);
    assert.equal(drawer.open,false);
    assert.equal(trigger.focused,true);
  });
});

test("sort and filter are distinct controls; sorting does not apply a filter or search draft",async()=>{
  await setup(async({root,calls,input})=>{
    const toolbar=root.find(n=>cls(n,"kb-document-toolbar"));
    const sort=toolbar.find(n=>cls(n,"kb-sort-disclosure"));
    const filter=toolbar.find(n=>cls(n,"kb-filter-disclosure"));
    assert.ok(sort.find(n=>n.attrs.name==="sort_by"));
    assert.ok(!filter.find(n=>n.attrs.name==="sort_by"));
    assert.ok(filter.find(n=>n.attrs.name==="parse_status"));
    input("keyword").value="not submitted";
    input("parse_status").value="failed";
    input("sort_by").value="file_name";
    input("sort_order").value="asc";
    sort.open=true;
    const apply=sort.find(n=>n.tag==="button" && n.textContent==="Apply sort");
    toolbar.emit("submit",{submitter:apply}); await tick();
    assert.match(calls.at(-1).path,/sort_by=file_name.*sort_order=asc/);
    assert.doesNotMatch(calls.at(-1).path,/keyword|parse_status/);
    assert.equal(input("parse_status").value,"failed");
    assert.equal(input("keyword").value,"not submitted");
    assert.ok(!sort.open);
    assert.ok(sort.find(n=>n.tag==="summary").focused);
    assert.match(sort.find(n=>n.tag==="summary").attrs.title,/File name.*Ascending/);
  });
});

test("document rows use recorded file format and source-specific icons without inventing rows or selection",async()=>{
  const rows=[
    document,
    {...document,id:"sheet",title:"Report.xlsx",file_type:"xlsx"},
    {...document,id:"manual",title:"Manual text",type:"manual",source:"manual",file_type:"manual"},
    {...document,id:"unknown",title:"Looks like a PDF.pdf",file_type:"https://private.invalid/secret"},
  ];
  await setup(async({root})=>{
    const cells=root.all(node=>cls(node,"kb-document-identity"));
    assert.deepEqual(cells.map(cell=>cell.find(n=>cls(n,"kb-document-file-icon")).attrs["data-file"]),["pdf","spreadsheet","manual","generic"]);
    assert.deepEqual(cells.map(cell=>cell.find(n=>cls(n,"kb-document-format"))?.textContent),["PDF","XLSX",undefined,undefined]);
    assert.equal(cells[0].find(n=>cls(n,"kb-row-link")).textContent,"Guide.pdf");
    assert.ok(!root.find(n=>n.attrs.type==="checkbox"));
    assert.doesNotMatch(root.textContent,/private[.]invalid/);
  },r=>r.path.includes("/documents?") ? Response.json({items:rows,page:1,page_size:20,total:4}) : undefined);
});

test("only an administrator gets the empty inline tag action; it uses the existing scoped assign flow",async()=>{
  const item={...document,tag_ids:[]};
  const responder=r=>{
    if (r.path.includes("/documents?")) return Response.json({items:[item],page:1,page_size:20,total:1});
    if (r.path.endsWith("/documents/doc-1")) return Response.json(item);
    if (r.method==="PUT" && r.path.endsWith("/documents/doc-1/tags")) return Response.json({ok:true});
  };
  await setup(async({root,calls,click})=>{
    const add=root.find(n=>cls(n,"kb-inline-add-tag"));
    assert.equal(add.tag,"button");
    await click("Add tag: Guide.pdf");
    assert.ok(calls.some(r=>r.path.endsWith("/res-1/documents/doc-1")));
    const form=root.find(n=>n.tag==="dialog").find(n=>n.tag==="form");
    const choice=form.find(n=>n.attrs.name==="tag_option");
    choice.checked=true;
    choice.emit("change");
    form.emit("submit"); await tick();
    const write=calls.find(r=>r.method==="PUT");
    assert.match(write.path,/\/libraries\/res-1\/documents\/doc-1\/tags$/);
    assert.deepEqual(JSON.parse(write.body),{tag_ids:["tag-1"]});
    assert.ok(add.focused);
  },responder);
  await setup(async({root})=>{
    assert.equal(root.find(n=>cls(n,"kb-inline-add-tag")),undefined);
    assert.ok(root.find(n=>cls(n,"kb-tag-empty")));
  },responder,false);
});

test("compact toolbar orders search, filter and sort; document metadata uses real local time without zero-byte noise",async()=>{
  const first="2025-05-29T10:07:00Z", second="2025-05-30T11:12:00Z";
  const manual={...document,title:"Manual with time",source:"manual",type:"manual",file_type:"manual",file_size:0,updated_at:first};
  const fallback={...document,id:"doc-fallback",title:"Created only.pdf",updated_at:"invalid",created_at:second};
  const datetime=new Intl.DateTimeFormat("en",{year:"2-digit",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hourCycle:"h23"});
  const local=value=>{
    const d=Object.fromEntries(datetime.formatToParts(new Date(value)).map(x=>[x.type,x.value]));
    return d.year+"-"+d.month+"-"+d.day+" "+d.hour+":"+d.minute;
  };
  await setup(async({root})=>{
    const controls=root.find(n=>cls(n,"kb-document-primary")).children;
    const search=controls.findIndex(n=>cls(n,"kb-document-search"));
    const filter=controls.findIndex(n=>cls(n,"kb-filter-disclosure"));
    const sort=controls.findIndex(n=>cls(n,"kb-sort-disclosure"));
    assert.ok(search>=0 && search<filter && filter<sort);
    const sources=root.all(n=>cls(n,"kb-document-source"));
    assert.match(sources[0].textContent,/Manual/);
    assert.doesNotMatch(sources[0].textContent,/0 B/);
    assert.equal(sources[0].find(n=>cls(n,"kb-document-source-icon")).attrs["data-source"],"manual");
    assert.equal(sources[0].find(n=>n.tag==="time").textContent,local(first));
    assert.equal(sources[1].find(n=>n.tag==="time").textContent,local(second));
    assert.match(sources[1].textContent,/2 KB/);
  },r=>r.path.includes("/documents?") ? Response.json({items:[manual,fallback],page:1,page_size:20,total:2}) : undefined);
});

test("the Add document toolbar discloses only the two upload modes without writing",async()=>{
  await setup(async({root,calls,click})=>{
    const menu=root.find(n=>cls(n,"kb-document-upload-menu"));
    assert.ok(menu);
    const add=menu.find(n=>n.tag==="button"&&n.textContent==="Add document");
    const options=menu.find(n=>cls(n,"kb-document-upload-options"));
    assert.equal(add.attrs["aria-expanded"],"false");
    assert.equal(options.hidden,true);
    await click("Add document");
    assert.equal(add.attrs["aria-expanded"],"true");
    assert.equal(options.hidden,false);
    assert.deepEqual(options.all(n=>n.tag==="button").map(n=>n.attrs["aria-label"]),
      ["Upload document","Upload folder"]);
    assert.deepEqual(options.all(n=>n.tag==="button").map(n=>n.attrs["data-upload-kind"]),["files","folder"]);
    assert.equal(root.find(n=>n.tag==="dialog"),undefined);
    assert.ok(calls.every(call=>call.method==="GET"));
    menu.emit("keydown",{key:"Escape"});
    assert.equal(options.hidden,true);
    assert.equal(add.attrs["aria-expanded"],"false");
    assert.equal(add.focused,true);
  });
});

test("the upload toolbar is not offered to viewers or managers lacking actual upload capability",async()=>{
  for(const [manager,operations] of [[false,["browse","upload"]],[true,["browse","manual","url"]]]) {
    await setup(async({root})=>{
      assert.equal(root.find(n=>cls(n,"kb-document-upload-menu")),undefined);
      assert.equal(root.find(n=>n.tag==="button"&&n.textContent==="Add document"),undefined);
    },undefined,manager,operations);
  }
});

test("detail actions are grouped beneath Custom metadata; parsing gates still apply",async()=>{
  await setup(async({root,click,calls})=>{
    await click("Guide.pdf");
    const drawer=root.find(node=>node.tag==="dialog");
    const metadata=drawer.find(node=>cls(node,"kb-document-metadata-section"));
    const actions=metadata.find(node=>cls(node,"kb-document-metadata-actions"));
    assert.ok(actions);
    assert.deepEqual(actions.children.map(node=>node.textContent.trim()),["Edit document","Assign tag","Cancel processing"]);
    assert.equal(drawer.find(node=>node.tag==="button" && node.textContent==="Delete document"),undefined);
    assert.equal(drawer.find(node=>node.tag==="button" && node.textContent==="Preview"),undefined);
    assert.ok(drawer.find(node=>node.tag==="button" && node.textContent==="View chunks"));
    assert.equal(calls.some(request=>request.method==="DELETE"),false);
  },request=>request.path.endsWith("/documents/doc-1") ?
    Response.json({...document,parse_status:"processing"}) : undefined,true,["browse","reprocess","cancel"]);
  await setup(async({root,click})=>{
    await click("Guide.pdf");
    const drawer=root.find(node=>node.tag==="dialog");
    const actions=drawer.find(node=>cls(node,"kb-document-metadata-actions"));
    assert.deepEqual(actions.children.map(node=>node.textContent.trim()),["Edit document","Assign tag","Reprocess"]);
  },undefined,true,["browse","reprocess","cancel"]);
});

test("manager Delete is next to the row status, names the target and restores focus after confirmation",async()=>{
  let removed=false;
  const neighbor={...document,id:"doc-2",title:"Next.pdf"};
  await setup(async({root,click,calls})=>{
    const status=root.find(node=>cls(node,"kb-document-status"));
    const remove=status.find(node=>cls(node,"kb-document-delete"));
    assert.ok(remove);
    assert.equal(remove.attrs["aria-label"],"Delete document: Guide.pdf");
    const actions=root.find(node=>cls(node,"kb-document-row-actions"));
    assert.ok(actions.find(node=>cls(node,"kb-document-row-trace")));
    assert.equal(actions.find(node=>cls(node,"kb-document-delete")),undefined);

    await click("Delete document: Guide.pdf");
    assert.match(root.find(node=>node.tag==="dialog").textContent,/Permanently delete.*Guide[.]pdf/);
    assert.equal(calls.some(request=>request.method==="DELETE"),false);
    await click("Close");
    assert.equal(remove.focused,true);

    await click("Delete document: Guide.pdf");
    const form=root.find(node=>node.tag==="dialog").find(node=>node.tag==="form");
    form.emit("submit");
    await tick();
    assert.deepEqual(calls.filter(request=>request.method==="DELETE").map(request=>request.path),
      ["/api/extensions/knowledge-platform/libraries/res-1/documents/doc-1"]);
    assert.equal(root.find(node=>node.attrs["aria-label"]==="Delete document: Guide.pdf"),undefined);
    assert.equal(root.find(node=>cls(node,"kb-row-link") && node.textContent==="Next.pdf").focused,true);
  },request=>{
    if(request.method==="DELETE") { removed=true; return Response.json({deleted:true}); }
    if(request.path.includes("/documents?")) return Response.json({items:removed?[neighbor]:[document,neighbor],page:1,page_size:20,total:removed?1:2});
  });
  await setup(async({root})=>{
    assert.equal(root.find(node=>cls(node,"kb-document-delete")),undefined);
  },undefined,false);
});

test("reopening a closing filter does not let the old animation hide it",async()=>{
  await setup(async({root})=>{
    const filter=root.find(n=>cls(n,"kb-filter-disclosure"));
    const toggle=filter.find(n=>n.tag==="summary");
    const pane=filter.find(n=>cls(n,"kb-filter-panel"));
    let finish;
    const finished=new Promise(resolve=>{finish=resolve;});
    pane.getAnimations=()=>[{animationName:"kb-toolbar-panel-out",finished}];
    toggle.emit("click");
    toggle.emit("click");
    assert.equal(pane.inert,true);
    assert.equal(toggle.attrs["aria-expanded"],"false");
    toggle.emit("click");
    finish();
    await tick();
    assert.equal(filter.open,true);
    assert.equal(pane.inert,false);
    assert.equal(toggle.attrs["aria-expanded"],"true");
  });
});
