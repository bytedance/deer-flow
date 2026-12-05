import test from "node:test";
import assert from "node:assert/strict";
import { mountWikiGraph } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/wiki/wiki-graph.mjs";
import { ui } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/shared/ui.mjs";

class Node {
  constructor(tag) {
    this.tag=tag; this.value=""; this.attrs={}; this.children=[]; this.handlers=new Map(); this.captures=new Set();
    this.styles={}; this.style={setProperty:(key,value)=>{this.styles[key]=value;}};
  }
  get tagName() { return this.tag; }
  set textContent(value) { this.text=String(value??""); this.children=[]; }
  get textContent() { return (this.text??"")+this.children.map(n=>n.textContent).join(" "); }
  setAttribute(key,value) { this.attrs[key]=String(value); if (key==="value") this.value=String(value); }
  getAttribute(key) { return this.attrs[key]??null; }
  append(...children) { this.children.push(...children); for (const child of children) child.parent=this; }
  replaceChildren(...children) { this.children=[]; this.text=""; this.append(...children); }
  addEventListener(name,handler,opts={}) {
    if (!this.handlers.has(name)) this.handlers.set(name,[]);
    this.handlers.get(name).push({handler,opts});
  }
  dispatch(name,props={}) {
    const event={target:this,preventDefault(){this.defaultPrevented=true;},...props};
    for (const {handler,opts} of this.handlers.get(name)??[]) if (!opts.signal?.aborted) handler(event);
    return event;
  }
  find(match) {
    if (match(this)) return this;
    for (const child of this.children) {
      const result=child.find(match);
      if(result) return result;
    }
  }
  contains(node) { return Boolean(this.find(n=>n===node)); }
  focus() { this.focused=true; }
  setPointerCapture(id) { this.captures.add(id); }
  hasPointerCapture(id) { return this.captures.has(id); }
  releasePointerCapture(id) { this.captures.delete(id); }
  getBoundingClientRect() { return globalThis.window?.graphRect ?? {left:20,top:40,width:620,height:360}; }
}
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const cls=(node,value)=>node.attrs.class?.split(" ").includes(value);
const prefix="/api/extensions/knowledge-platform";
const path="/libraries/alpha/wiki";
const graphFixture={
  nodes:[{slug:"concept/a",title:"Alpha",page_type:"concept"},{slug:"entity/b",title:"Beta",page_type:"entity"},
    {slug:"summary/c",title:"Report",page_type:"summary"}],
  edges:[{source:"concept/a",target:"entity/b"},{source:"entity/b",target:"summary/c"},
    {source:"concept/a",target:"hidden/unadmitted"}],
  meta:{total:3,returned:3},
};

async function fixture(run,{reduced=false,viewport,data=graphFixture,respond,manager=false,startCenter=""}={}) {
  const before={document:globalThis.document,window:globalThis.window};
  const frames=new Map(), listeners=new Map(), controller=new AbortController(), calls=[], opened=[];
  let id=0,time=0,cancelled=0;
  const media={matches:reduced,addEventListener(key,handler){listeners.set(key,handler);}};
  globalThis.window={
    graphRect:viewport,
    requestAnimationFrame(callback){frames.set(++id,callback);return id;},
    cancelAnimationFrame(frame){if(frames.delete(frame))cancelled++;},
    matchMedia(){return media;},
  };
  globalThis.document={createElement:tag=>new Node(tag),createElementNS:(_ns,tag)=>new Node(tag)};
  const root=new Node("root");
  const parts=ui(root,{locale:"en",signal:controller.signal,async requestBackend(url,{method,signal}) {
    calls.push({url,method});
    const custom=respond?.(url,signal);
    if(custom) return custom;
    if(url.includes("/graph?")) return Response.json(data);
    const page=data.nodes.find(row=>url===prefix+path+"/pages/"+row.slug);
    return page ? Response.json({...page,status:"published",version:2,content:"Published body: "+page.title}) :
      new Response(null,{status:404});
  }});
  mountWikiGraph(root,parts,path,controller.signal,slug=>opened.push(slug),startCenter,{manager});
  const btn=name=>root.find(n=>n.tag==="button" && (n.attrs["aria-label"]??n.textContent)===name);
  const click=async name=>{ const button=btn(name); assert.ok(button,name); button.dispatch("click"); await tick(); };
  function step(iterations=1) {
    for(let n=0;n<iterations;n++){
      const current=[...frames.values()]; frames.clear(); time+=16;
      for(const callback of current) callback(time);
    }
  }
  try {
    await tick();
    await run({root,controller,calls,opened,btn,click,step,frames,media,listeners,cancelled:()=>cancelled});
  } finally {
    controller.abort();
    globalThis.document=before.document;
    globalThis.window=before.window;
  }
}

const svgIn=root=>root.find(n=>cls(n,"kb-wiki-svg"));
const nodeIn=(root,slug)=>root.find(n=>n.tag==="circle" && n.attrs["data-node"]===slug);
const worldIn=root=>root.find(n=>cls(n,"kb-wiki-graph-world"));
function camera(root) {
  const match=/translate\(([-.0-9]+) ([-.0-9]+)\) scale\(([-.0-9]+)\)/.exec(worldIn(root).attrs.transform);
  assert.ok(match);
  return match.slice(1).map(Number);
}

test("layout starts with real SVG positions, pauses, replays and settles without more reads",async()=>{
  await fixture(async({root,click,step,calls,frames,controller,cancelled})=>{
    const canvas=root.find(n=>cls(n,"kb-wiki-graph-canvas"));
    const node=nodeIn(root,"concept/a");
    assert.ok(node);
    const initial=[node.attrs.cx,node.attrs.cy];
    assert.equal(canvas.attrs["data-animation"],"running");
    assert.equal(frames.size,1);
    step(3);
    assert.notDeepEqual([node.attrs.cx,node.attrs.cy],initial);
    await click("Pause layout");
    assert.equal(canvas.attrs["data-animation"],"paused");
    assert.equal(frames.size,0);
    const paused=[node.attrs.cx,node.attrs.cy];
    step(15);
    assert.deepEqual([node.attrs.cx,node.attrs.cy],paused);
    await click("Resume layout");
    step(1);
    assert.notDeepEqual([node.attrs.cx,node.attrs.cy],paused);
    await click("Replay layout");
    assert.deepEqual([node.attrs.cx,node.attrs.cy],initial);
    step(75);
    assert.equal(canvas.attrs["data-animation"],"settled");
    assert.equal(frames.size,0);
    await click("Replay layout");
    assert.equal(frames.size,1);
    controller.abort();
    assert.equal(frames.size,0);
    assert.ok(cancelled()>=2);
    assert.deepEqual(calls,[{url:prefix+path+"/graph?mode=overview&limit=50",method:"GET"}]);
  });
});

test("reduced motion gets the finite settled geometry without a playback frame",async()=>{
  await fixture(async({root,frames,btn,calls})=>{
    assert.ok(nodeIn(root,"concept/a"));
    assert.equal(root.find(n=>cls(n,"kb-wiki-graph-canvas")).attrs["data-animation"],"reduced");
    assert.equal(frames.size,0);
    assert.ok(btn("Replay layout").disabled);
    assert.equal(calls.length,1);
  },{reduced:true});
});

test("wheel and trackpad zoom anchor at the cursor, arrow keys pan and selected pages stay scoped",async()=>{
  await fixture(async({root,step,calls,opened,click})=>{
    step(75);
    const svg=svgIn(root);
    const event=svg.dispatch("wheel",{deltaY:-80,deltaMode:0,clientX:120,clientY:140,ctrlKey:true});
    assert.ok(event.defaultPrevented);
    const [x,y,scale]=camera(root);
    assert.ok(scale>1);
    assert.ok(Math.abs((x + 100*scale)-100)<.01 && Math.abs((y + 100*scale)-100)<.01,"world point under the cursor remains fixed");
    const mouse=svg.dispatch("wheel",{deltaY:35,deltaMode:0,clientX:120,clientY:140});
    assert.ok(mouse.defaultPrevented);
    const [oldX,oldY,oldScale]=camera(root);
    assert.ok(oldScale<scale && Math.abs(oldX + 100*oldScale - 100)<.01 && Math.abs(oldY + 100*oldScale - 100)<.01);
    const canvas=root.find(n=>cls(n,"kb-wiki-graph-stage"));
    canvas.dispatch("keydown",{key:"ArrowRight"});
    assert.notEqual(camera(root)[0],oldX);
    await click("Show graph pages");
    await click("Select graph page: Alpha");
    assert.equal(nodeIn(root,"concept/a").attrs["data-selected"],"true");
    await click("Open Wiki page");
    assert.deepEqual(opened,["concept/a"]);
    assert.equal(calls.length,2);
    const first=svg.find(n=>n.tag==="line" && n.attrs["data-source"]==="concept/a");
    assert.equal(first.attrs["data-target"],"entity/b");
    assert.match(first.attrs["marker-end"],/^url\(#/);
    assert.ok(!svg.find(n=>n.attrs["data-target"]==="hidden/unadmitted"));
  });
});

test("single-pointer background drag and two-pointer pinch change only the local camera",async()=>{
  await fixture(async({root,step,calls})=>{
    step(75);
    const svg=svgIn(root);
    svg.dispatch("pointerdown",{pointerId:1,pointerType:"mouse",button:0,clientX:100,clientY:100});
    svg.dispatch("pointermove",{pointerId:1,pointerType:"mouse",clientX:130,clientY:112});
    svg.dispatch("pointerup",{pointerId:1,pointerType:"mouse"});
    const panned=camera(root);
    assert.ok(panned[0]>0);
    assert.equal(panned[2],1);
    svg.dispatch("pointerdown",{pointerId:8,pointerType:"touch",button:0,clientX:180,clientY:130});
    svg.dispatch("pointerdown",{pointerId:9,pointerType:"touch",button:0,clientX:220,clientY:130});
    svg.dispatch("pointermove",{pointerId:9,pointerType:"touch",clientX:260,clientY:130});
    const pinched=camera(root);
    assert.ok(pinched[2]>panned[2]);
    svg.dispatch("pointercancel",{pointerId:8,pointerType:"touch"});
    svg.dispatch("pointerup",{pointerId:9,pointerType:"touch"});
    assert.equal(svg.captures.size,0);
    assert.equal(calls.length,1);
  });
});

test("switching the scoped dataset cancels its old frame and reduced-motion changes settle the current graph only",async()=>{
  await fixture(async({root,step,calls,click,frames,media,listeners,cancelled})=>{
    const old=nodeIn(root,"concept/a");
    const position=[old.attrs.cx,old.attrs.cy];
    assert.equal(frames.size,1);
    await click("Show graph pages");
    await click("One-hop links: Alpha");
    assert.equal(calls.length,2);
    assert.match(calls[1].url,/mode=ego.*center=concept%2Fa.*depth=1/);
    assert.ok(cancelled()>0);
    assert.equal(frames.size,1);
    step(2);
    assert.deepEqual([old.attrs.cx,old.attrs.cy],position,"old SVG was never repainted");
    const current=nodeIn(root,"concept/a");
    assert.notEqual(current,old);
    media.matches=true;
    listeners.get("change")?.();
    assert.equal(frames.size,0);
    assert.equal(root.find(n=>cls(n,"kb-wiki-graph-canvas")).attrs["data-animation"],"reduced");
    assert.equal(current.attrs["data-selected"],"true");
  });
});

test("native-style rail and replay keep labels, arrows and measured nodes inside a usable desktop view",async()=>{
  const viewport={left:0,top:0,width:1072,height:624};
  await fixture(async({root,click,step,calls})=>{
    const hud=root.find(n=>cls(n,"kb-wiki-graph-hud"));
    assert.deepEqual(hud.children.map(node=>node.attrs.class?.split(" ")[0]), [
      "kb-wiki-graph-legend","kb-wiki-graph-action-list","kb-wiki-graph-count",
    ]);
    assert.match(hud.children[2].textContent,/3 \/ 3 pages/);
    assert.equal(hud.children[0].children.length,3);
    const svg=svgIn(root);
    const hull=svg.find(n=>cls(n,"kb-wiki-graph-hull") && n.attrs["data-connected-size"]==="3");
    assert.ok(hull?.attrs.d);
    const marker=svg.find(n=>n.tag==="marker");
    await click("Replay layout");
    const [x,y,scale]=camera(root);
    const density=Math.min(viewport.width/620,viewport.height/360)*scale;
    assert.ok(parseFloat(svg.styles["--kb-graph-label-size"])*density<=12.1);
    assert.ok(Number(marker.attrs.markerWidth)*density<=7);
    for(const row of graphFixture.nodes) {
      const node=nodeIn(root,row.slug);
      const sx=x+Number(node.attrs.cx)*scale, sy=y+Number(node.attrs.cy)*scale;
      assert.ok(sx>=50 && sx<=502 && sy>=40 && sy<=312,"node " + row.slug + " follows the safe viewport insets");
      assert.ok(Number(node.attrs.r)*density<=8);
    }
    step(75);
    assert.equal(calls.length,1);
  },{viewport});
});

test("dragging one node moves it and its incident edge in world coordinates without selecting or panning",async()=>{
  const viewport={left:100,top:100,width:930,height:645};
  await fixture(async({root,step,calls,opened,click})=>{
    step(75);
    await click("Zoom in");
    const svg=svgIn(root), a=nodeIn(root,"concept/a"), b=nodeIn(root,"entity/b");
    const coordinates=node=>[Number(node.attrs.cx),Number(node.attrs.cy)];
    const edge=(from,to)=>svg.find(n=>n.attrs["data-source"]===from && n.attrs["data-target"]===to);
    const incident=edge("concept/a","entity/b"), other=edge("entity/b","summary/c");
    const positions=[coordinates(a),coordinates(b)], line=incident.attrs.x1, otherLine={...other.attrs};
    const [x,y,zoom]=camera(root), ratio=1.5, topLetterbox=(viewport.height-360*ratio)/2;
    const cx=viewport.left+(x+positions[0][0]*zoom)*ratio;
    const cy=viewport.top+topLetterbox+(y+positions[0][1]*zoom)*ratio;
    const pointer={pointerId:1,pointerType:"mouse",button:0};
    svg.dispatch("pointerdown",{...pointer,target:a,clientX:cx,clientY:cy});
    svg.dispatch("pointermove",{...pointer,clientX:cx+3,clientY:cy});
    assert.deepEqual(coordinates(a),positions[0],"threshold preserves a click");
    svg.dispatch("pointermove",{...pointer,clientX:cx+60,clientY:cy+30});
    assert.ok(Math.abs(coordinates(a)[0]-positions[0][0]-60/(ratio*zoom))<.001);
    assert.ok(Math.abs(coordinates(a)[1]-positions[0][1]-30/(ratio*zoom))<.001);
    assert.notEqual(incident.attrs.x1,line);
    assert.deepEqual(other.attrs,otherLine);
    assert.deepEqual(coordinates(b),positions[1]);
    assert.deepEqual(camera(root),[x,y,zoom]);
    svg.dispatch("pointerup",pointer);
    svg.dispatch("click",{target:a});
    assert.equal(svg.captures.size,0);
    assert.equal(a.attrs["data-selected"],"false","synthetic click after drag is swallowed");
    assert.deepEqual(opened,[]);
    assert.equal(calls.length,1);
  },{viewport});
});

test("a moved node stays pinned through finite settling, while adding a touch transitions to pinch without jump",async()=>{
  await fixture(async({root,step,calls,click})=>{
    const svg=svgIn(root), a=nodeIn(root,"concept/a");
    const pos=()=>[Number(a.attrs.cx),Number(a.attrs.cy)];
    const before=pos();
    const pointer=(pointerId,clientX,clientY)=>({pointerId,clientX,clientY,pointerType:"touch",button:0});
    svg.dispatch("pointerdown",{...pointer(8,before[0]+20,before[1]+40),target:a});
    svg.dispatch("pointermove",pointer(8,before[0]+42,before[1]+48));
    const pinned=pos();
    assert.notDeepEqual(pinned,before);
    svg.dispatch("pointerdown",pointer(9,before[0]+100,before[1]+48));
    svg.dispatch("pointermove",pointer(9,before[0]+135,before[1]+48));
    assert.ok(camera(root)[2]>1);
    svg.dispatch("pointercancel",pointer(9,before[0]+135,before[1]+48));
    svg.dispatch("pointermove",pointer(8,before[0]+52,before[1]+62));
    svg.dispatch("pointerup",pointer(8,before[0]+52,before[1]+62));
    step(75);
    assert.deepEqual(pos(),pinned);
    assert.equal(a.attrs["data-selected"],"false");
    assert.equal(svg.captures.size,0);
    await click("Replay layout");
    assert.deepEqual(pos(),before,"replay deliberately discards manual coordinates");
    assert.equal(calls.length,1);
  });
});

test("selecting a graph node emphasizes the matching label and incident edges, supports toggle/clear and uses explicit navigation",async()=>{
  await fixture(async({root,step,calls,opened,click,btn})=>{
    step(75);
    const svg=svgIn(root), a=nodeIn(root,"concept/a"), b=nodeIn(root,"entity/b");
    const incident=svg.find(n=>n.attrs["data-source"]==="concept/a" && n.attrs["data-target"]==="entity/b");
    const other=svg.find(n=>n.attrs["data-source"]==="entity/b" && n.attrs["data-target"]==="summary/c");
    const detail=root.find(n=>n.attrs["aria-label"]==="Selected graph page");
    const stage=root.find(n=>cls(n,"kb-wiki-graph-stage"));
    svg.dispatch("click",{target:a});
    assert.equal(a.attrs["data-selected"],"true");
    assert.equal(b.attrs["data-adjacent"],"true");
    assert.equal(incident.attrs["data-adjacent"],"true");
    assert.equal(other.attrs["data-adjacent"],"false");
    assert.equal(root.find(n=>n.attrs["data-label"]==="concept/a").attrs["data-selected"],"true");
    assert.match(detail.textContent,/Alpha/);
    assert.deepEqual(opened,[]);
    await tick();
    assert.ok(btn("Open Wiki page"));
    svg.dispatch("click",{target:a});
    assert.equal(a.attrs["data-selected"],"false");
    assert.equal(detail.hidden,true);
    svg.dispatch("click",{target:b});
    assert.equal(b.attrs["data-selected"],"true");
    const down={pointerId:1,pointerType:"mouse",button:0,clientX:100,clientY:100};
    svg.dispatch("pointerdown",down);
    svg.dispatch("pointermove",{...down,clientX:120});
    svg.dispatch("pointerup",down);
    svg.dispatch("click");
    assert.equal(b.attrs["data-selected"],"true","background pan is not a clear gesture");
    svg.dispatch("pointerdown",down);
    svg.dispatch("pointerup",down);
    svg.dispatch("click");
    assert.equal(b.attrs["data-selected"],"false");
    await click("Show graph pages");
    await click("Select graph page: Alpha");
    assert.equal(a.attrs["data-selected"],"true");
    await click("Open Wiki page");
    assert.deepEqual(opened,["concept/a"]);
    stage.dispatch("keydown",{key:"Escape"});
    assert.equal(a.attrs["data-selected"],"false");
    svg.dispatch("click",{target:a});
    await click("Close Wiki preview");
    assert.equal(detail.hidden,true);
    assert.equal(stage.focused,true);
    assert.equal(calls.length,5);
  });
});

const readUrl = slug => prefix + path + "/pages/" + slug;
const paneIn = root => root.find(n=>cls(n,"kb-wiki-graph-reader"));
const layoutIn = root => root.find(n=>cls(n,"kb-wiki-graph-layout"));

test("one explicit node click loads the real article in a sibling split with safe MathML and one-hop action",async()=>{
  const content = "## Evidence\n\nInline $a+b$\n\n![Private](https://external.invalid/a)\n\n[Executable](javascript:alert)\n\n<script>unsafe</script>";
  await fixture(async({root,calls,click,opened,btn})=>{
    const canvas=svgIn(root), a=nodeIn(root,"concept/a"), workspace=layoutIn(root);
    const pane=paneIn(root);
    assert.ok(pane?.hidden);
    assert.equal(calls.length,1,"graph construction does not preload any Wiki page");
    canvas.dispatch("click",{target:a});
    assert.equal(workspace.attrs["data-reading"],"true");
    assert.equal(pane.hidden,false);
    assert.ok(workspace.children.includes(pane),"article is a separate column, not an overlay in the SVG");
    await tick();
    assert.deepEqual(calls.map(c=>c.url),[prefix+path+"/graph?mode=overview&limit=50",readUrl("concept/a")]);
    assert.match(pane.textContent,/Article Alpha/);
    assert.match(pane.textContent,/Evidence/);
    assert.ok(pane.find(n=>n.tag==="math"));
    assert.equal(pane.find(n=>["script","iframe","img"].includes(n.tag)),undefined);
    assert.equal(pane.find(n=>String(n.attrs.href).startsWith("javascript:")),undefined);
    const action=btn("Expand neighbors");
    assert.ok(pane.contains(action));
    assert.equal(btn("Focus one hop"),undefined);
    await click("Expand neighbors");
    assert.match(calls[2].url,/mode=ego.*center=concept%2Fa.*depth=1/);
    assert.equal(calls.length,3,"opening the neighborhood does not fetch the article again");
    assert.equal(pane.hidden,false);
    assert.match(pane.textContent,/Evidence/);
    await click("Open Wiki page");
    assert.deepEqual(opened,["concept/a"]);
    await click("Close Wiki preview");
    assert.equal(workspace.attrs["data-reading"],"false");
    assert.equal(pane.hidden,true);
    assert.equal(nodeIn(root,"concept/a").attrs["data-selected"],"false");
  },{respond(url){
    if(url===readUrl("concept/a"))return Response.json({slug:"concept/a",title:"Article Alpha",status:"published",page_type:"concept",version:4,content});
  }});
});

test("changing or closing selection aborts stale article work; viewer rejects drafts and mismatched identity",async()=>{
  const deferred=new Map(), signals=new Map();
  await fixture(async({root,click,calls})=>{
    const canvas=svgIn(root), a=nodeIn(root,"concept/a"), b=nodeIn(root,"entity/b"), c=nodeIn(root,"summary/c");
    canvas.dispatch("click",{target:a});
    canvas.dispatch("click",{target:b});
    assert.ok(signals.get("concept/a").aborted);
    deferred.get("concept/a")(Response.json({slug:"concept/a",status:"published",content:"Late unrelated content"}));
    deferred.get("entity/b")(Response.json({slug:"entity/b",status:"draft",content:"Secret draft"}));
    await tick();
    assert.match(paneIn(root).textContent,/not available/i);
    assert.doesNotMatch(paneIn(root).textContent,/Late unrelated content|Secret draft/);
    canvas.dispatch("click",{target:c});
    deferred.get("summary/c")(Response.json({slug:"different",status:"published",content:"Wrong page content"}));
    await tick();
    assert.doesNotMatch(paneIn(root).textContent,/Wrong page content/);
    canvas.dispatch("click",{target:a});
    await click("Close Wiki preview");
    assert.ok(signals.get("concept/a").aborted);
    deferred.get("concept/a")(Response.json({slug:"concept/a",status:"published",content:"Closed pane secret"}));
    await tick();
    assert.equal(paneIn(root).hidden,true);
    assert.doesNotMatch(paneIn(root).textContent,/Closed pane secret/);
    assert.equal(calls.every(c=>c.method==="GET"),true);
  },{respond(url,signal){
    if(!url.includes("/pages/"))return;
    const slug=url.split("/pages/")[1];
    signals.set(slug,signal);
    return new Promise(resolve=>deferred.set(slug,resolve));
  }});
});

test("a trusted manager can preview a same-scope draft; opening a centered graph alone does not read a page",async()=>{
  await fixture(async({root,calls})=>{
    assert.equal(calls.length,1);
    assert.match(calls[0].url,/mode=ego/);
    assert.equal(paneIn(root).hidden,true);
    svgIn(root).dispatch("click",{target:nodeIn(root,"concept/a")});
    await tick();
    assert.match(paneIn(root).textContent,/Managed draft/);
    assert.equal(calls[1].url,readUrl("concept/a"));
  },{manager:true,startCenter:"concept/a",respond(url){
    if(url===readUrl("concept/a"))return Response.json({slug:"concept/a",title:"Alpha",status:"draft",content:"Managed draft"});
  }});
});
