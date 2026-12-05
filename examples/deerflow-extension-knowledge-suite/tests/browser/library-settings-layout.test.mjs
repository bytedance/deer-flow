import assert from "node:assert/strict";
import test from "node:test";
import { openLibraryCreate } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/libraries/library-create.mjs";
import { mountLibrarySettings } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/libraries/library-settings.mjs";
import { ui } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/shared/ui.mjs";

class Element {
  constructor(tag) { this.tag=tag; this.children=[]; this.attrs={}; this.handlers={}; this.value=""; }
  set textContent(text) { this.text=String(text); this.children=[]; }
  get textContent() { return (this.text ?? "") + this.children.map(child=>child.textContent).join(" "); }
  setAttribute(key,value) { this.attrs[key]=value; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.text=""; this.children=children; }
  addEventListener(name,handler) { this.handlers[name]=handler; }
  emit(name, extra={}) { return this.handlers[name]?.({ preventDefault(){}, target:this, ...extra }); }
  showModal() { this.open=true; }
  close() { this.open=false; this.emit("close"); }
  getRootNode() { return globalThis.document; }
  focus() { this.focused=true; globalThis.document.activeElement=this; }
  contains(node) { return Boolean(this.find(other=>other===node)); }
  find(wanted) {
    if (wanted(this)) return this;
    for (const child of this.children) { const found=child.find(wanted); if (found) return found; }
  }
}

const tick = () => new Promise(resolve=>setImmediate(resolve));
const modelRows = {items:[
  {id:"text-1",name:"Default",type:"KnowledgeQA",status:"active"},
  {id:"text-2",name:"Alternative",type:"KnowledgeQA",status:"active"},
  {id:"embed-1",name:"Embedding",type:"Embedding",status:"active"},
]};

async function fixture(strategy, body, {embeddingModelId="",hasFiles=false,canDelete=false}={}) {
  const previous=globalThis.document;
  globalThis.document={createElement:tag=>new Element(tag),activeElement:null};
  const controller=new AbortController();
  const scope=controller.signal;
  const root=new Element("root"), workspace=new Element("workspace");
  const closes=[], writes=[], reads=[], confirms=[];
  const u=ui(root,{
    locale:"en",signal:scope, async requestBackend(path,request) {
      assert.equal(request.method,"GET");
      reads.push(path);
      if (path.endsWith("/settings")) return Response.json({llmModelId:"text-1",embeddingModelId,hasFiles});
      if (path.endsWith("/models")) return Response.json(modelRows);
      return new Response(null,{status:404});
    },
  });
  root.append(workspace,u.dialogs);
  try {
    await mountLibrarySettings(workspace,u,{
      row:{name:"Guide",type:"document",resource_id:"sample",indexing_strategy:strategy,
        chunking_config:{chunk_size:512,chunk_overlap:64,separators:["\n"]}},
      path:"/libraries/sample",signal:scope,active:signal=>!signal.aborted,
      onClose:()=>closes.push(true),write:(...args)=>writes.push(args), onDelete:canDelete ? ()=>{} : undefined,
      confirm(_title,_text,_trigger,action){ confirms.push(action); },
    });
    const get=fn=>root.find(fn);
    const button=label=>get(node=>node.tag==="button" && (node.attrs["aria-label"] || node.textContent)===label);
    const input=name=>get(node=>node.attrs.name===name);
    await body({workspace,root,u,get,button,input,closes,writes,reads,confirms});
  } finally {
    controller.abort();
    globalThis.document=previous;
  }
}

test("settings is an open, labelled modal and a clean Escape returns without a write",async()=>{
  await fixture({vector_enabled:true,keyword_enabled:true,wiki_enabled:true},({workspace,button,closes,writes,reads})=>{
    const shell=workspace.children[0];
    assert.equal(shell.tag,"dialog");
    assert.equal(shell.open,true);
    assert.equal(shell.find(node=>node.attrs.id===shell.attrs["aria-labelledby"]).textContent,"Library settings");
    assert.ok(button("Close library settings"));
    let prevented=false;
    shell.emit("cancel",{preventDefault(){prevented=true;}});
    assert.equal(prevented,true);
    assert.equal(shell.open,false);
    assert.deepEqual(closes,[true]);
    assert.deepEqual(writes,[]);
    assert.equal(reads.length,2);
  });
});

test("index summary displays reported Wiki without inventing a RAG status",async()=>{
  await fixture({wiki_enabled:true},({get})=>{
    const wiki=get(node=>node.attrs["data-index-kind"]==="wiki");
    const rag=get(node=>node.attrs["data-index-kind"]==="rag");
    assert.match(wiki?.textContent ?? "",/Wiki.*Enabled/);
    assert.match(rag?.textContent ?? "",/RAG.*Unavailable/);
    assert.doesNotMatch(rag.textContent,/Disabled/);
  });
});

test("closing a dirty modal preserves the draft on cancel and discards only on explicit approval",async()=>{
  await fixture({vector_enabled:true,keyword_enabled:true,wiki_enabled:true},async({workspace,u,root,button,input,closes,writes})=>{
    const shell=workspace.children[0];
    button("Model bindings").emit("click");
    const model=input("llmModelId");
    model.value="text-2";
    model.emit("change");
    button("Close library settings").emit("click");
    assert.equal(shell.open,true);
    assert.match(u.dialogs.textContent,/Discard unsaved settings/);
    button("Keep editing").emit("click");
    assert.equal(model.value,"text-2");
    assert.deepEqual(closes,[]);
    button("Close library settings").emit("click");
    const discard=root.find(node=>node.tag==="form" && node.find(child=>child.textContent==="Discard changes"));
    assert.ok(discard);
    discard.emit("submit");
    await tick();
    assert.equal(shell.open,false);
    assert.deepEqual(closes,[true]);
    assert.deepEqual(writes,[]);
  });
});

test("either new RAG flag requires a saved embedding, not an unsaved model choice",async()=>{
  await fixture({vector_enabled:false,keyword_enabled:false,wiki_enabled:true},({root,button,input,confirms,writes})=>{
    button("Model bindings").emit("click");
    const model=input("embeddingModelId");
    model.value="embed-1";
    model.emit("change");
    button("Indexing and chunking").emit("click");
    for (const key of ["vector_enabled","keyword_enabled"]) {
      const flag=input(key);
      flag.checked=true;
      flag.emit("change");
      button("Save indexing and chunking").emit("click");
      assert.equal(confirms.length,0);
      assert.equal(writes.length,0);
      assert.match(root.textContent,/Save an embedding model/);
      flag.checked=false;
    }
  });
});

test("a missing locked embedding never asks an administrator to change it",async()=>{
  await fixture({vector_enabled:false,keyword_enabled:false,wiki_enabled:true},({root,button,input,confirms})=>{
    button("Indexing and chunking").emit("click");
    const vector=input("vector_enabled");
    vector.checked=true;
    vector.emit("change");
    button("Save indexing and chunking").emit("click");
    assert.equal(confirms.length,0);
    assert.match(root.textContent,/embedding model is locked because this library has documents/i);
    assert.doesNotMatch(root.textContent,/Save an embedding model/);
  },{hasFiles:true});
});

test("saved embedding permits a RAG transition and existing RAG does not block unrelated edits",async()=>{
  await fixture({vector_enabled:false,keyword_enabled:false,wiki_enabled:true},({button,input,confirms,writes})=>{
    button("Indexing and chunking").emit("click");
    input("keyword_enabled").checked=true;
    input("keyword_enabled").emit("change");
    button("Save indexing and chunking").emit("click");
    assert.equal(confirms.length,1);
    confirms[0]({});
    assert.deepEqual(writes[0].slice(1,3),["/libraries/sample",{method:"PUT",data:{config:{indexing_strategy:{keyword_enabled:true}}}}]);
  },{embeddingModelId:"embed-1"});
  await fixture({vector_enabled:true,keyword_enabled:false,wiki_enabled:true},({button,input,confirms})=>{
    button("Indexing and chunking").emit("click");
    input("chunk_size").value="600";
    input("chunk_size").emit("input");
    button("Save indexing and chunking").emit("click");
    assert.equal(confirms.length,1);
  });
});

test("native settings hierarchy keeps the modal title in the rail and stacked basics in the content pane",async()=>{
  await fixture({vector_enabled:true,keyword_enabled:true,wiki_enabled:false},({workspace,button})=>{
    const shell=workspace.children[0];
    const title=shell.find(node=>node.attrs.id===shell.attrs["aria-labelledby"]);
    const rail=shell.find(node=>node.tag==="aside");
    const nav=rail?.find(node=>node.tag==="nav");
    assert.equal(rail?.find(node=>node===title),title);
    assert.deepEqual(nav.children.map(group=>group.attrs["aria-label"]),["Basic","Document processing"]);
    assert.ok(nav.children[0].find(node=>node===button("Basic information")));
    assert.ok(nav.children[1].find(node=>node===button("Indexing and chunking")));
    assert.ok(rail.find(node=>node===button("Delete library")));
    assert.equal(shell.find(node=>node.attrs["data-section"]==="danger"),undefined);
    const pane=shell.find(node=>node.attrs["data-section"]==="basic");
    assert.equal(pane.children[0].find(node=>node.tag==="h3")?.textContent,"Basic information");
    const fields=pane.children.slice(1,4);
    assert.equal(fields[0].find(node=>node.tag==="dt")?.textContent,"Library type");
    assert.equal(fields[1].attrs["aria-label"],"Saved indexing modes");
    assert.equal(fields[2].find(node=>node.tag==="dt")?.textContent,"Library name");
  },{canDelete:true});
});

async function createDraftFixture(run, { modelResponse, onSave } = {}) {
  const previous=globalThis.document;
  globalThis.document={createElement:tag=>new Element(tag),activeElement:null};
  const root=new Element("root"), trigger=new Element("button"), scope=new AbortController();
  const calls=[], saves=[];
  const u=ui(root,{locale:"en",signal:scope.signal, async requestBackend(path,opts) {
    calls.push({path,method:opts.method});
    if (path.endsWith("/models")) return modelResponse ? modelResponse() : Response.json(modelRows);
    return new Response(null,{status:404});
  }});
  root.append(trigger,u.dialogs);
  try {
    openLibraryCreate(u,trigger,(dialog,data)=>{
      saves.push(data);
      return onSave?.(dialog,data);
    });
    const drawer=u.dialogs.children[0];
    const form=drawer.find(node=>node.tag==="form");
    const input=name=>drawer.find(node=>node.attrs.name===name);
    const button=name=>drawer.find(node=>node.tag==="button" && (node.attrs["aria-label"] ?? node.textContent.trim())===name);
    const set=(key,value,event="input")=>{
      const control=input(key); assert.ok(control,key); control.value=value; control.emit(event); return control;
    };
    const prompt=()=>drawer.find(node=>node.attrs.role==="alertdialog");
    const click=label=>{ const control=button(label); assert.ok(control,label); control.emit("click"); return control; };
    await tick();
    await run({u,drawer,form,trigger,input,set,button,prompt,click,calls,saves});
  } finally {
    u.closeDialog();
    scope.abort();
    globalThis.document=previous;
  }
}

test("Escape asks before closing a dirty create form; continue editing keeps the section, data and focus",async()=>{
  await createDraftFixture(async({drawer,set,input,prompt,click,saves})=>{
    set("name","Unsaved project").focus();
    drawer.emit("cancel");
    assert.equal(drawer.open,true);
    assert.equal(prompt()?.hidden,false);
    assert.match(prompt().textContent,/Unsaved changes/);
    click("Continue editing");
    assert.equal(prompt().hidden,true);
    assert.equal(input("name").value,"Unsaved project");
    assert.equal(globalThis.document.activeElement,input("name"));
    assert.deepEqual(saves,[]);
  });
});

test("close and cancel require explicit discard; discarding never submits and restores launcher focus",async()=>{
  for (const via of ["Close","Cancel"]) {
    await createDraftFixture(async({drawer,trigger,set,prompt,click,saves,calls})=>{
      set("description","Draft text");
      click(via);
      assert.equal(drawer.open,true);
      assert.equal(prompt()?.hidden,false);
      click("Discard changes");
      assert.equal(drawer.open,false);
      assert.equal(globalThis.document.activeElement,trigger);
      assert.deepEqual(saves,[]);
      assert.deepEqual(calls.map(call=>call.method),["GET"]);
    });
  }
});

test("same-workbench navigation is blocked without losing a dirty draft even during the model read",async()=>{
  let resolveModels;
  await createDraftFixture(async({u,drawer,input,set,prompt,click,saves})=>{
    set("name","Draft while loading");
    assert.equal(u.allowsNavigation(),false);
    assert.equal(drawer.open,true);
    assert.equal(prompt()?.hidden,false);
    resolveModels(Response.json(modelRows)); await tick();
    click("Continue editing");
    assert.equal(input("name").value,"Draft while loading");
    assert.equal(input("summary_model_id").value,"");
    assert.equal(u.allowsNavigation(),false);
    assert.deepEqual(saves,[]);
  },{modelResponse:()=>new Promise(resolve=>{resolveModels=resolve;})});
});

test("draft changes include model, indexing and unsaved separator input; reverting data and navigating panes stay clean",async()=>{
  await createDraftFixture(async({u,drawer,input,set,prompt,click})=>{
    click("Model configuration");
    assert.equal(u.allowsNavigation(),true);
    set("summary_model_id","text-1","change");
    assert.equal(u.allowsNavigation(),false);
    click("Continue editing");
    set("summary_model_id","","change");
    const wiki=input("wiki_enabled");
    wiki.checked=true; wiki.emit("change");
    assert.equal(u.allowsNavigation(),false);
    click("Continue editing");
    wiki.checked=false; wiki.emit("change");
    click("Chunking settings");
    set("custom_separator","###");
    assert.equal(u.allowsNavigation(),false);
    click("Continue editing");
    set("custom_separator","");
    const size=input("chunk_size");
    const before=size.value;
    set("chunk_size","768");
    assert.equal(u.allowsNavigation(),false);
    click("Continue editing");
    set("chunk_size",before);
    assert.equal(u.allowsNavigation(),true);
    assert.equal(prompt().hidden,true);
    click("Cancel");
    assert.equal(drawer.open,false);
  });
});

test("a submitted create remains protected by the shared in-flight guard, not a discard prompt",async()=>{
  let finishSave;
  await createDraftFixture(async({u,drawer,form,set,prompt,click,saves})=>{
    set("name","Explicit submit");
    set("summary_model_id","text-1","change");
    set("embedding_model_id","embed-1","change");
    form.emit("submit"); await tick();
    assert.equal(saves.length,1);
    click("Cancel"); drawer.emit("cancel");
    assert.equal(u.allowsNavigation(),false);
    assert.equal(drawer.open,true);
    assert.equal(prompt()?.hidden,true);
    assert.match(drawer.textContent,/Wait for the current submission to finish/);
    finishSave(); await tick();
    assert.equal(drawer.open,false);
  },{onSave:dialog=>new Promise(resolve=>{
    finishSave=()=>{dialog.close();resolve();};
  })});
});
