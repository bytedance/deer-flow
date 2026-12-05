import assert from "node:assert/strict";
import test from "node:test";
import { mountDocumentDetails } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/documents/document-details.mjs";
import { ui } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/shared/ui.mjs";

class Node {
  constructor(tag) { this.tag=tag; this.attrs={}; this.children=[]; this.handlers={}; this.text=""; }
  set textContent(value) { this.text=String(value??""); this.children=[]; }
  get textContent() { return this.text + this.children.map(n=>n.textContent).join(" "); }
  setAttribute(key,value) { this.attrs[key]=String(value); }
  getAttribute(key) { return this.attrs[key] ?? null; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children=[]; this.text=""; this.append(...children); }
  addEventListener(event, handler) { this.handlers[event]=handler; }
  emit(event) { return this.handlers[event]?.({target:this,preventDefault(){}}); }
  find(match) {
    if (match(this)) return this;
    for (const child of this.children) {
      const node=child.find(match);
      if (node) return node;
    }
  }
  all(match) { return [...(match(this)?[this]:[]),...this.children.flatMap(n=>n.all(match))]; }
  showModal() { this.open=true; }
  close() { this.open=false; this.emit("close"); }
  focus() { this.focused=true; }
}
const tick = () => new Promise(resolve=>setImmediate(resolve));
const cls = (node,value) => node.attrs.class?.split(" ").includes(value);
const href = "/libraries/safe-lib/documents/safe-doc";

async function fixture(run, responder, locale = "en", minimalNode = false) {
  const previous=globalThis.document;
  globalThis.document={createElement:tag=>new Node(tag)};
  const root=new Node("root"), trigger=new Node("button"), outer=new AbortController(), calls=[];
  const u=ui(root,{
    locale, signal:outer.signal, async requestBackend(path,options) {
      calls.push({path,signal:options.signal,method:options.method});
      return responder ? responder(path) : Response.json({items:[{id:"chunk-1",content:"One scoped fragment",chunk_index:0}],page_size:20,total:21});
    },
  });
  root.append(u.dialogs);
  const dialog=u.dialog(locale.startsWith("zh") ? "文档详情" : "Document details",trigger,"drawer kb-document-drawer");
  if (minimalNode) dialog.node.getAttribute=undefined;
  const view=mountDocumentDetails(u,dialog,{href,title:"Initial title"});
  const click=async label=>{
    const node=dialog.node.find(n=>n.tag==="button" && (n.attrs["aria-label"] ?? n.textContent)===label);
    assert.ok(node,label);
    node.emit("click");
    await tick();
    return node;
  };
  try { await run({dialog,view,u,calls,click,trigger}); }
  finally { u.closeDialog(); outer.abort(); globalThis.document=previous; }
}

test("detail has one visible filename, separate real info/summary/content and a preserved dialog name",async()=>{
  await fixture(async({dialog,view,u,calls})=>{
    const close=dialog.closeButton;
    const existingAction=u.button("Real existing action",()=>{});
    const headerAction=u.button("Real existing header action",()=>{});
    view.actions.append(existingAction);
    view.headerActions.append(headerAction);
    const icon=u.el("span","",{class:"supplied-icon"});
    const tags=u.el("span","Operations");
    const created=u.el("time","25-01-01 10:00",{datetime:"2025-01-01T10:00:00Z"});
    const updated=u.el("time","25-01-02 09:00",{datetime:"2025-01-02T09:00:00Z"});
    view.render({file_type:"pdf",description:"Observed description <img src=x>",custom_metadata:{team:"Operations",score:0,usable:false,malformed:{illegal:true},api_token:"sensitive",url:"https://private.invalid/x?sig=private"}},
      {title:"Real.pdf",icon,status:u.el("span","Completed"),source:"File · pdf",size:"2 KB",created,updated,tags});
    assert.equal(dialog.node.attrs["aria-labelledby"],dialog.heading.attrs.id);
    assert.equal(dialog.heading.textContent,"Document details");
    assert.equal(dialog.node.all(n=>n.textContent==="Real.pdf").filter(n=>n.tag==="h3").length,1);
    assert.ok(dialog.header.find(n=>n===close));
    assert.ok(dialog.header.find(n=>n===icon));
    assert.ok(dialog.header.find(n=>n===headerAction));
    const info=dialog.panel.find(n=>cls(n,"kb-document-info-section"));
    const metadata=dialog.panel.find(n=>cls(n,"kb-document-metadata-section"));
    const summary=dialog.panel.find(n=>cls(n,"kb-document-summary-section"));
    const content=dialog.panel.find(n=>cls(n,"kb-document-content-section"));
    assert.equal(info.find(n=>n.tag==="h4").textContent,"Basic information");
    assert.ok(cls(info,"kb-document-overview"));
    assert.match(info.textContent,/Uploaded.*25-01-01 10:00.*Type.*PDF.*Updated.*25-01-02 09:00.*Tags.*Operations/);
    assert.equal(metadata.find(n=>n.tag==="h4").textContent,"Custom metadata");
    assert.match(metadata.textContent,/score.*0.*usable.*false/);
    assert.doesNotMatch(metadata.textContent,/malformed|api_token|sensitive|private[.]invalid/);
    assert.match(summary.textContent,/Observed description <img src=x>/);
    assert.equal(dialog.node.find(n=>n.tag==="img"),undefined);
    assert.match(content.textContent,/File content/);
    assert.ok(dialog.panel.find(n=>n===existingAction));
    assert.equal(calls.length,0);

    view.render({}, {title:"Refreshed.pdf"});
    assert.match(metadata.textContent,/not exposed in this view/);
    assert.match(dialog.header.textContent,/Refreshed[.]pdf/);
    assert.doesNotMatch(info.textContent,/Operations|2025|Updated/);
    assert.ok(summary.hidden);
    assert.ok(dialog.panel.find(n=>n===existingAction));
    assert.ok(dialog.header.find(n=>n===headerAction));
  });
});

test("parsing defaults to visible after scoped read, is paginated and returns focus normally",async()=>{
  await fixture(async({dialog,view,click,calls,trigger})=>{
    const toggle=await click("View chunks");
    assert.equal(toggle.disabled,true);
    assert.equal(calls.length,0);
    view.enableParsed();
    assert.equal(toggle.disabled,false);
    await tick();
    assert.equal(toggle.attrs["aria-expanded"],"true");
    assert.equal(calls[0].path,"/api/extensions/knowledge-platform"+href+"/chunks?page=1&page_size=20");
    assert.equal(calls[0].method,"GET");
    assert.match(dialog.panel.textContent,/One scoped fragment/);
    assert.ok(!dialog.panel.find(n=>cls(n,"kb-document-overview")).hidden);
    await click("Next page");
    assert.equal(calls[1].path,"/api/extensions/knowledge-platform"+href+"/chunks?page=2&page_size=20");
    await click("View chunks");
    assert.equal(toggle.attrs["aria-expanded"],"false");
    assert.equal(calls.length,2);
    await click("Close");
    assert.ok(trigger.focused);
  });
});

test("closing or hiding a lazy preview cancels the in-flight scoped read",async()=>{
  let finish;
  await fixture(async({dialog,view,click,calls})=>{
    view.enableParsed();
    await tick();
    assert.equal(calls.length,1);
    await click("View chunks");
    assert.ok(calls[0].signal.aborted);
    finish(Response.json({items:[{id:"chunk-ghost",content:"late fragment"}],page_size:20,total:1}));
    await tick();
    assert.doesNotMatch(dialog.panel.textContent,/late fragment/);
  },()=>new Promise(resolve=>{finish=resolve;}));
});


test("Chinese basic information remains present and document details has its exact accessible title",async()=>{
  await fixture(async({dialog})=>{
    const info=dialog.panel.find(n=>cls(n,"kb-document-overview"));
    assert.equal(info.find(n=>n.tag==="h4").textContent,"基本信息");
    assert.ok(!info.hidden);
    assert.equal(dialog.heading.textContent,"文档详情");
    assert.match(dialog.node.attrs.class,/drawer kb-document-drawer kb-document-details-drawer/);
  },undefined,"zh-CN",true);
});

test("only the real chunks disclosure exists; its verified count and page do not claim an original",async()=>{
  await fixture(async({dialog,view,click,calls})=>{
    view.render({file_type:"pdf"},{title:"Guide.pdf"});
    view.enableParsed();
    assert.equal(dialog.panel.find(n=>n.tag==="button" && n.textContent==="Preview"),undefined);
    assert.equal(dialog.panel.find(n=>cls(n,"kb-document-preview-unavailable")),undefined);
    await tick();
    const toggle=dialog.panel.find(n=>cls(n,"kb-document-content-mode"));
    assert.equal(toggle.attrs["aria-expanded"],"true");
    assert.equal(dialog.panel.find(n=>cls(n,"kb-document-chunk-count")).textContent,"21 chunks");
    assert.equal(dialog.panel.find(n=>cls(n,"kb-parsed-pager")).find(n=>n.attrs["aria-current"]==="page").textContent,"Page 1 / 2");
    assert.ok(dialog.panel.find(n=>n.tag==="article" && cls(n,"kb-parsed-segment")));
    assert.deepEqual(calls.map(r=>r.path),["/api/extensions/knowledge-platform"+href+"/chunks?page=1&page_size=20"]);
  });
});

test("zero is a reported chunk count, but no exact count is invented on a failed scoped read",async()=>{
  await fixture(async({dialog,view,click})=>{
    view.enableParsed();
    await tick();
    const badge=dialog.panel.find(n=>cls(n,"kb-document-chunk-count"));
    assert.equal(badge.hidden,false);
    assert.equal(badge.textContent,"0 chunks");
    assert.match(dialog.panel.textContent,/No parsed text is available/);
    const next=await click("Next page");
    assert.equal(next.disabled,true);
  },()=>Response.json({items:[],page:1,page_size:20,total:0}));
  await fixture(async({dialog,view,click})=>{
    view.enableParsed();
    await tick();
    assert.equal(dialog.panel.find(n=>cls(n,"kb-document-chunk-count")).hidden,true);
    assert.match(dialog.panel.textContent,/Refresh parsed text/);
  },()=>new Response(null,{status:502}));
});

test("an accepted dismiss does not re-run a dirty guard during the visual exit", async () => {
  await fixture(async ({dialog,u,trigger}) => {
    let finish, checks=0;
    const finished=new Promise(resolve => { finish=resolve; });
    dialog.node.getAnimations=() => [{animationName:"kb-model-drawer-out",finished}];
    dialog.setBeforeClose(() => { checks++; return false; });
    assert.equal(u.allowsNavigation(),false);
    const closed=dialog.close();
    assert.equal(dialog.node.open,true);
    assert.equal(dialog.signal.aborted,true);
    assert.equal(u.allowsNavigation(),true);
    assert.equal(checks,1);
    assert.equal(trigger.focused,undefined);
    finish();
    await closed;
    assert.equal(dialog.node.open,false);
    assert.equal(trigger.focused,true);
  });
});
