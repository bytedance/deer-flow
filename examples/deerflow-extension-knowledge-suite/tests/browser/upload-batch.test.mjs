import assert from "node:assert/strict";
import test from "node:test";
import { submitUploadBatch, uploadProcessing, validateUploadFiles } from "../../deerflow_extension_knowledge_suite/browser/static/workbench/documents/upload-batch.mjs";

const UPLOAD="/spaces/tenant/resources/alpha/files";
const TAG=id=>"/libraries/alpha/documents/"+id+"/tags";
const file=name=>new File(["fixture"],name,{type:"text/plain"});
const maxSize=50*1024*1024;
const files=()=>[file("文档 #1.md"),file("second.md"),file("third.md")];

test("validates a whole 50-file root batch and rejects path names or invalid sizes before network admission",()=>{
  assert.deepEqual(validateUploadFiles([]),{code:"empty",file:null});
  const list=Array.from({length:51},(_,i)=>({name:"note-"+i+".md",size:1}));
  assert.equal(validateUploadFiles(list.slice(0,50)),null);
  assert.deepEqual(validateUploadFiles(list),{code:"too-many",file:list[50]});
  assert.equal(validateUploadFiles({files:[{name:"😀".repeat(255),size:maxSize}]}),null);
  assert.equal(validateUploadFiles(files()),null);
  for(const name of ["", ".", "..", "reports/a.md","reports\\a.md","control\0.md","line\n.md","del\x7f.md","c1\x81.md","x".repeat(256),"😀".repeat(256),"bad\ud800.md"]) {
    const token={name,size:1};
    assert.deepEqual(validateUploadFiles([token]),{code:"name",file:token},JSON.stringify(name));
  }
  for(const size of [0,-1,1.5,NaN,2**32,maxSize+1]) {
    const token={name:"a.md",size};
    assert.deepEqual(validateUploadFiles([token]),{code:"size",file:token});
  }
});

test("detects locale-independent Unicode casefold and NFC filename collisions without renaming bytes",()=>{
  for(const [first,next] of [["Report.MD","report.md"],["café.md","cafe\u0301.md"],["Straße.md","STRASSE.MD"],["ẞ.md","ss.MD"],["Σ.md","ς.md"],["Ꮳ.md","ꮳ.MD"]]) {
    const pair=[file(first),file(next)];
    assert.deepEqual(validateUploadFiles(pair),{code:"duplicate",file:pair[1]},first+" vs. "+next);
  }
  assert.equal(validateUploadFiles([file("I.md"),file("ı.md"),file("İ.md")]),null);
});

test("serializes only advertised processing with boolean false and strict complete chunk pairs",()=>{
  const all=new Set(["summary_enabled","chunk_size","chunk_overlap","graph_enabled"]);
  assert.deepEqual(uploadProcessing(all,{}),{});
  assert.deepEqual(uploadProcessing(new Set(),{summary:"nonsense",chunkSize:"bad",chunkOverlap:"bad"}),{});
  assert.deepEqual(uploadProcessing(new Set(["chunk_size"]),{chunkSize:"512",chunkOverlap:"80"}),{});
  assert.deepEqual(uploadProcessing(all,{summary:"false",chunkSize:"512",chunkOverlap:"0",graph_enabled:true}),
    {summary_enabled:false,chunk_size:512,chunk_overlap:0});
  assert.deepEqual(uploadProcessing(all,{summary:"true",chunk_size:"8192",chunk_overlap:"4096"}),
    {summary_enabled:true,chunk_size:8192,chunk_overlap:4096});
  for(const requested of [{summary:"0"},{summary:false},{chunkSize:"64"},{chunkOverlap:"0"},{chunkSize:"63",chunkOverlap:"0"},
    {chunkSize:"8193",chunkOverlap:"1"},{chunkSize:"8192",chunkOverlap:"4097"},{chunkSize:"64",chunkOverlap:"64"},
    {chunkSize:"64.5",chunkOverlap:"1"},{chunkSize:"1e2",chunkOverlap:"10"},{chunkSize:" 512",chunkOverlap:"8"},
    {chunkSize:"512",chunkOverlap:"-1"},{chunkSize:512,chunkOverlap:"80"}]) {
    assert.throws(()=>uploadProcessing(all,requested),RangeError,JSON.stringify(requested));
  }
});

test("sends each original File once, serializes a nonempty header, then tags only a returned verified document",async()=>{
  const input=files().slice(0,2), signal=new AbortController().signal, calls=[], events=[];
  const ids=["doc_1","doc-2"];
  const api=async(path,options)=>{
    calls.push({path,...options});
    return options.method==="POST"?{document_id:ids.shift(),state:"queued"}:null;
  };
  const result=await submitUploadBatch({api,uploadPath:UPLOAD,tagPath:TAG,files:input,tagIds:["tag-1","tag-2"],
    processing:{summary_enabled:false,chunk_size:512,chunk_overlap:80},signal,onState:(...event)=>events.push(event)});
  assert.deepEqual(result,{completed:2,stopped:false,stage:null});
  assert.deepEqual(calls.map(c=>[c.method,c.path]),[
    ["POST",UPLOAD+"?filename="+encodeURIComponent(input[0].name)],["PUT",TAG("doc_1")],
    ["POST",UPLOAD+"?filename=second.md"],["PUT",TAG("doc-2")],
  ]);
  assert.equal(calls[0].body,input[0]); assert.equal(calls[2].body,input[1]);
  assert.equal(calls[0].headers["Content-Type"],"application/octet-stream");
  assert.deepEqual(JSON.parse(calls[0].headers["X-Processing-Options"]),{summary_enabled:false,chunk_size:512,chunk_overlap:80});
  assert.deepEqual(calls[1].data,{tag_ids:["tag-1","tag-2"]});
  assert.ok(calls.every(c=>c.signal===signal));
  assert.deepEqual(events,[[0,"sending"],[0,"submitted"],[0,"tagged"],[1,"sending"],[1,"submitted"],[1,"tagged"]]);
});

test("omits empty processing headers and distinguishes rejection from unknown, never retrying or submitting an untouched tail",async()=>{
  for(const [cause,expected] of [[Object.assign(new Error("sensitive"),{status:422}),"rejected"],
    [Object.assign(new Error("sensitive"),{status:502}),"unknown"], [new Error("sensitive"),"unknown"]]){
    const input=files(), calls=[], events=[];
    const api=async(path,options)=>{
      calls.push({path,...options});
      if(calls.length===2) throw cause;
      return {document_id:"doc1",state:"queued"};
    };
    const result=await submitUploadBatch({api,uploadPath:UPLOAD,files:input,onState:(...event)=>events.push(event)});
    assert.deepEqual(result,{completed:1,stopped:true,stage:"upload"});
    assert.deepEqual(calls.map(c=>c.body),input.slice(0,2));
    assert.deepEqual(calls[0].headers,{"Content-Type":"application/octet-stream"});
    assert.deepEqual(events.map(e=>e.slice(0,2)),[[0,"sending"],[0,"submitted"],[1,"sending"],[1,expected]]);
    assert.equal(events.at(-1)[2].status,cause.status);
    assert.doesNotMatch(events.at(-1)[2].message,/sensitive/);
  }
});

test("an invalid success identity never authorizes a tag PUT or a subsequent file",async()=>{
  for(const bad of [null,{}, {document_id:42},{document_id:".."}, {document_id:"../escape"}, {document_id:"resolved%2Fid"},
    {document_id:"a".repeat(257)}, {document_id:"id#fragment"}, {document_id:"new-id\n"}]){
    const requests=[], events=[];
    const result=await submitUploadBatch({api:async(path)=>{requests.push(path);return bad;},uploadPath:UPLOAD,tagPath:TAG,files:files(),tagIds:["tag"],
      onState:(...event)=>events.push(event)});
    assert.deepEqual(result,{completed:0,stopped:true,stage:"upload"});
    assert.equal(requests.length,1);
    assert.equal(events.at(-1)[1],"unknown");
    assert.equal(events.at(-1)[2].status,undefined);
  }
});

test("tag failure stops the batch but the successfully accepted file is never resent",async()=>{
  for(const status of [403,504]){
    const events=[],calls=[];
    const result=await submitUploadBatch({api:async(path,options)=>{
      calls.push([path,options.method]);
      if(options.method==="PUT")throw Object.assign(new Error("raw diagnostics"),{status});
      return {document_id:"new_doc",state:"queued"};
    },uploadPath:UPLOAD,tagPath:TAG,files:files(),tagIds:["tag_a"],onState:(...event)=>events.push(event)});
    assert.deepEqual(result,{completed:1,stopped:true,stage:"tag"});
    assert.deepEqual(calls.map(x=>x[1]),["POST","PUT"]);
    assert.deepEqual(events.map(e=>e[1]),["sending","submitted","tag-error"]);
    assert.equal(events.at(-1)[2].status,status);
  }
});

test("abort checks prevent the first call and stop next requests after an accepted response",async()=>{
  const controller=new AbortController(), calls=[], events=[];
  const opts={uploadPath:UPLOAD,tagPath:TAG,files:files(),tagIds:["tag"],signal:controller.signal,
    onState:(...event)=>events.push(event),api:async(path,options)=>{
      calls.push([path,options.method]);
      controller.abort();
      return {document_id:"verified",state:"queued"};
    }};
  assert.deepEqual(await submitUploadBatch(opts),{completed:1,stopped:true,stage:"aborted"});
  assert.deepEqual(calls.map(x=>x[1]),["POST"]);
  assert.deepEqual(events,[[0,"sending"]]);
  assert.deepEqual(await submitUploadBatch(opts),{completed:0,stopped:true,stage:"aborted"});
  assert.equal(calls.length,1);
});

test("invalid batches and tags fail closed before sending anything",async()=>{
  const calls=[], api=async(...args)=>calls.push(args);
  for(const bad of [
    {files:[]},
    {files:[file("Readme.md"),file("README.MD")]},
    {files:files(),tagIds:["tag","tag"]},
    {files:files(),tagIds:["../tag"]},
  ]) {
    await assert.rejects(submitUploadBatch({api,uploadPath:UPLOAD,tagPath:TAG,...bad}),RangeError);
  }
  assert.deepEqual(calls,[]);
});
