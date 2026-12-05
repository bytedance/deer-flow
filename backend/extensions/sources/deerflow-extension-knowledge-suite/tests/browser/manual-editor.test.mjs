import assert from "node:assert/strict";
import test from "node:test";
import { mountManualEditor } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/documents/manual-editor.mjs";

class Node {
  constructor(tag,text="",attrs={}) {
    this.tag=tag; this.text=text; this.attrs={ ...attrs }; this.children=[];
    this.handlers={}; this.value=""; this.selectionStart=0; this.selectionEnd=0;
  }
  get textContent() { return this.text+this.children.map(child=>child.textContent).join(""); }
  set textContent(text) { this.text=text; this.children=[]; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children=nodes; this.text=""; }
  setAttribute(key,value) { this.attrs[key]=String(value); }
  setSelectionRange(start,end) { this.selectionStart=start; this.selectionEnd=end; }
  focus() { this.focused=true; }
  find(criterion) {
    return criterion(this) ? this : this.children.map(node=>node.find(criterion)).find(Boolean);
  }
}

function fixture(values={},zh=false) {
  const ctrl=new AbortController(), panel=new Node("div"), saves=[];
  let requestCloseCount=0, closed=0, beforeClose;
  const ui={
    zh, el:(...args)=>new Node(...args), t:(en,cn)=>zh ? cn : en,
    button(label,action,attrs={}) {
      const control=new Node("button",label,{type:"button",...attrs});
      control.handlers.click=action;
      return control;
    },
    field(parent,name,title,{kind="input",value="",...attrs}) {
      const label=new Node("label",title);
      const input=new Node(kind,"",{ name,...attrs });
      input.value=value;
      label.append(input);
      parent.append(label);
      return input;
    },
    listen(node,event,fn,signal) {
      assert.equal(signal,ctrl.signal);
      node.handlers[event]=fn;
    },
  };
  const dialog={
    panel,signal:ctrl.signal,error:new Node("p"),
    setBeforeClose(fn){beforeClose=fn;},
    requestClose() {
      requestCloseCount++;
      if (!beforeClose || beforeClose()!==false) this.close();
    },
    close() { closed++; ctrl.abort(); },
    form(label,fn) {
      const form=new Node("form");
      const submit=new Node("button",label,{type:"submit"});
      submit.disabled=false;
      form.handlers.submit=()=>fn(submit);
      return {
        form,submit,finish({actions=[],feedback}={}) {
          form.append(new Node("footer"));
          form.children.at(-1).append(feedback,...actions,submit);
          panel.append(form);
        },
      };
    },
  };
  mountManualEditor(ui,dialog,{
    title:"Existing",content:"Original",libraryName:"Testing knowledge base",updatedAt:"2026-12-03T09:32:00Z",
    ...values,onSave(payload){saves.push(payload);return values.onSave?.(payload)??Promise.resolve();},
  });
  return {
    ui,dialog,panel,saves,
    get closed(){return closed;},get requests(){return requestCloseCount;},
    button(label){return panel.find(node=>node.tag==="button"&&(node.attrs["aria-label"]??node.textContent)===label);},
    input(name){return panel.find(node=>node.attrs.name===name);},
    submit(){return panel.find(node=>node.tag==="form").handlers.submit();},
  };
}

test("manual editor presents actual context, formats selected text, and writes only on Save",async()=>{
  const editor=fixture({content:"Intro\nTerm\nNext"});
  const {panel,saves,dialog}=editor, body=editor.input("content");
  assert.match(panel.textContent,/Testing knowledge base/);
  assert.ok(panel.find(node=>node.tag==="time"&&node.attrs.datetime==="2026-12-03T09:32:00Z"));
  assert.equal(editor.input("title").attrs.maxlength,"255");
  body.setSelectionRange(6,10);
  editor.button("Bold").handlers.click();
  assert.equal(body.value,"Intro\n**Term**\nNext");
  assert.ok(body.focused);
  body.setSelectionRange(body.value.indexOf("Next"),body.value.length);
  editor.button("Blockquote").handlers.click();
  assert.equal(body.value,"Intro\n**Term**\n> Next");
  editor.button("Split").handlers.click();
  assert.equal(editor.button("Split").attrs["aria-pressed"],"true");
  assert.ok(panel.find(node=>node.tag==="strong"&&node.textContent==="Term"));
  assert.equal(saves.length,0);
  editor.input("title").value="   Revised title  ";
  await editor.submit();
  assert.deepEqual(saves,[{title:"Revised title",content:"Intro\n**Term**\n> Next"}]);
  assert.equal(dialog.error.textContent,"");
});

test("preview renders only safe textual elements without runnable markup, external links or image loads",()=>{
  const editor=fixture({libraryName:null,updatedAt:"invalid",content:"# Literal editor\n<script>alert(1)</script>\n![Tracking](https://outside.invalid/pixel)\n[External](https://outside.invalid)\n[Unsafe](javascript:123)\n~~obsolete~~"});
  assert.equal(editor.panel.find(node=>node.tag==="time"),undefined);
  assert.equal(editor.panel.find(node=>node.attrs.class==="kb-manual-meta"),undefined);
  editor.button("Preview").handlers.click();
  const shown=editor.panel.find(node=>node.attrs.class==="kb-manual-preview-body");
  assert.match(shown.textContent,/Literal editor/);
  assert.match(shown.textContent,/External/);
  assert.ok(shown.find(node=>node.tag==="del"&&node.textContent==="obsolete"));
  assert.equal(shown.find(node=>["a","img","script","iframe"].includes(node.tag)||Object.hasOwn(node.attrs,"src")||Object.hasOwn(node.attrs,"href")),undefined);
  assert.equal(editor.saves.length,0);
});

test("dirty close and explicit cancellation preserve the draft unless discard is confirmed",()=>{
  const editor=fixture();
  const body=editor.input("content");
  body.value="Unsaved";
  body.handlers.input();
  editor.dialog.requestClose();
  assert.equal(editor.closed,0);
  assert.equal(editor.button("Discard changes").hidden,undefined);
  editor.button("Keep editing").handlers.click();
  assert.ok(body.focused);
  assert.equal(body.value,"Unsaved");
  editor.button("Cancel").handlers.click();
  assert.equal(editor.closed,0);
  editor.button("Discard changes").handlers.click();
  assert.equal(editor.closed,1);
  assert.equal(editor.requests,3);
  assert.equal(editor.saves.length,0);
});

test("clean close is immediate and invalid title/body never submit",async()=>{
  const invalid=fixture();
  invalid.input("title").value="   ";
  await invalid.submit();
  assert.equal(invalid.saves.length,0);
  assert.match(invalid.dialog.error.textContent,/title/i);
  invalid.input("title").value="Title";
  invalid.input("content").value="";
  await invalid.submit();
  assert.equal(invalid.saves.length,0);
  assert.match(invalid.dialog.error.textContent,/body/i);
  const clean=fixture();
  clean.button("Cancel").handlers.click();
  assert.equal(clean.closed,1);
  assert.equal(clean.saves.length,0);
});

test("a rejected save retains local text and does not replay, including original line endings on a title-only edit",async()=>{
  const editor=fixture({content:"First\r\nSecond",onSave(){return Promise.reject(new Error("write uncertain"));}});
  editor.input("title").value="Changed title";
  await assert.rejects(editor.submit(),/write uncertain/);
  assert.deepEqual(editor.saves,[{title:"Changed title",content:"First\r\nSecond"}]);
  assert.equal(editor.closed,0);
  editor.dialog.requestClose();
  assert.equal(editor.closed,0);
  assert.equal(editor.saves.length,1);
  assert.equal(editor.input("content").value,"First\r\nSecond");
});
