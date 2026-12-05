/** File/folder picker and native-style upload review. All operations stay on the scoped Gateway. */
import { MAX_UPLOAD_MIB, uploadProcessing, submitUploadBatch, validateUploadFiles } from "./upload-batch.mjs";

export function mountUploadDialog(u, { kind, trigger, uploadPath, tagPath, readCapabilities, readTags, writeBatch, onSubmitted = () => {} }) {
  const { el, t, button, field, listen, api } = u;
  const title = t("Confirm document upload", "上传文档确认");
  const dialog = u.dialog(title, trigger, "kb-modal kb-upload-dialog");
  dialog.closeButton.textContent = "×";
  dialog.closeButton.setAttribute("aria-label", t("Close", "关闭"));
  let files = [], outcomes = [], supported = new Set(), sent = false, running = false, capabilityReady = false, tagRows = [];
  const chosen = new Set();
  const glyph = name => el("span", "", {class:"kb-glyph", "data-glyph":name, "aria-hidden":"true"});
  const form = dialog.form(t("Upload and parse", "确认上传并解析"), submit);
  form.form.setAttribute("class", "kb-upload-form");
  form.form.setAttribute("novalidate", "");
  const layout = el("div", "", {class:"kb-upload-layout"});
  const queue = el("aside", "", {class:"kb-upload-queue", "aria-label":t("Upload queue", "待上传文件")});
  const queueHead = el("div", "", {class:"kb-upload-queue-head"});
  const count = el("span", "0", {class:"kb-upload-file-count", role:"status"});
  const queueTools = el("div", "", {class:"kb-upload-queue-toolbar"});
  const appendFiles = button("", () => filesInput.click?.(), { "aria-label":t("Select files","选择文件"), title:t("Select files","选择文件") });
  const appendFolder = button("", () => folderInput.click?.(), { "aria-label":t("Select folder","选择文件夹"), title:t("Select folder","选择文件夹") });
  appendFiles.append(glyph("add"));
  appendFolder.append(glyph("folder"));
  const filesInput = el("input", "", {type:"file", name:"upload_files", multiple:"", hidden:"", tabindex:"-1"});
  const folderInput = el("input", "", {type:"file", name:"upload_folders", multiple:"", webkitdirectory:"", hidden:"", tabindex:"-1"});
  const list = el("ul", "", {class:"kb-upload-file-list", "aria-label":t("Files", "文件")});
  queueTools.append(el("h3", title), count, appendFiles, appendFolder);
  queueHead.append(queueTools,
    el("p", t("Upload location: library root", "上传位置：知识库根目录"), {class:"kb-upload-destination kb-muted"}));
  queue.append(queueHead, list,
    el("p",t("Folder uploads do not recreate subfolders.", "上传文件夹不会重建子目录。"),{class:"kb-upload-folder-notice kb-muted"}),
    filesInput, folderInput);

  const settingsTitle = "df-upload-processing-title";
  const workspace = el("div", "", {class:"kb-upload-workspace", role:"region", "aria-labelledby":settingsTitle});
  workspace.append(el("h3", t("Processing configuration", "解析配置"), {id:settingsTitle, class:"kb-upload-settings-title"}));
  const config = el("div", "", {class:"kb-upload-config"});
  workspace.append(config);
  function addSection(key, heading, description, icon) {
    const id = "df-upload-" + key;
    const pane = el("section", "", {id, class:"kb-upload-section", "data-upload-section":key, "aria-labelledby":id+"-title"});
    const label = el("div", "", {class:"kb-upload-section-label"});
    label.append(glyph(icon), el("h4", heading, {id:id+"-title"}));
    pane.append(label, el("p", description, {class:"kb-upload-description"}));
    config.append(pane);
    return pane;
  }

  const tagsPane = addSection("tags", t("Document tags", "文档标签"),
    t("Choose existing tags for this batch. Tags are applied separately after each file is accepted.",
      "选择当前知识库已有标签。文件上传成功后再单独设置标签。"), "wiki-entity");
  const tagsStatus = el("p", t("Loading tags…", "正在读取标签…"), {role:"status",class:"kb-muted"});
  const options = el("fieldset", "", {class:"kb-upload-tag-options","aria-label":t("Select tags", "选择标签")});
  const selector=el("details","",{class:"kb-upload-tag-picker"});
  const tagTrigger=el("summary",t("Select tags (multiple)","请选择标签（可多选）"));
  const tagContent=el("div","",{class:"kb-upload-tag-panel"});
  const tagSearch=field(tagContent,"upload_tag_search",t("Find a tag","搜索标签"),{type:"search"});
  const names=[];
  listen(tagSearch,"keydown",event=>{ if (event.key==="Enter") event.preventDefault(); },dialog.signal);
  listen(tagSearch,"input",()=>{
    const query=tagSearch.value.trim().toLocaleLowerCase();
    for (const [name,row] of names) row.hidden=!name.toLocaleLowerCase().includes(query);
  },dialog.signal);
  tagContent.append(options);
  selector.append(tagTrigger,tagContent);
  tagsPane.append(selector,tagsStatus);

  const summaryPane = addSection("summary", t("Document summary", "文档摘要"),
    t("Choose whether the parser should generate a summary for incoming documents.", "为本批次选择解析时是否生成摘要，不影响已有文档。"), "document");
  const summaryStatus = el("p", "", {class:"kb-muted", id:"df-upload-summary-status", role:"status"});
  const summaryRow = el("div", "", {class:"kb-upload-summary-row"});
  const summary = field(summaryRow,"upload_summary",t("Generate summary","生成文档摘要"),{
    type:"checkbox", role:"switch", "aria-describedby":"df-upload-summary-status",
  });
  summary.checked = true;
  summaryPane.append(summaryRow, summaryStatus);
  const feedback = el("div", "", {class:"kb-upload-feedback"});
  feedback.append(dialog.error, dialog.status);
  const dismiss = button(t("Cancel", "取消"), () => dialog.requestClose());
  layout.append(queue,workspace);
  form.form.append(layout);
  form.finish({feedback,actions:[dismiss]});
  form.submit.disabled = true;

  const states = {
    pending:t("Not submitted","未提交"), sending:t("Submitting; keep this page open","提交中，请保持页面打开"),
    submitted:t("Submitted for parsing","已提交解析"),
    "processing-review":t("Accepted; check parsing status","文件已接收，解析待核对"),
    rejected:t("Rejected","未接收"), unknown:t("Upload outcome unknown","上传结果待核对"),
    tagged:t("Submitted and tagged","已提交并设置标签"),
    "tag-error":t("Uploaded; tag result needs verification","已上传；标签结果待核对"),
  };
  function updateOptions() {
    const canSummarize = supported.has("summary_enabled");
    summary.disabled = !canSummarize || sent;
    if (capabilityReady && !canSummarize) summary.checked = false;
    summaryStatus.textContent = !capabilityReady ? t("Checking available settings…","正在读取可用设置…")
      : !canSummarize ? t("A per-upload summary override was not advertised. Defaults will be used.",
        "未获得单次摘要覆盖能力，将沿用默认设置。") : "";
    tagTrigger.textContent = chosen.size
      ? tagRows.filter(row=>chosen.has(row.id)).map(row=>row.name).join(t(", ","、"))
      : t("Select tags (multiple)","请选择标签（可多选）");
  }

  function formatSize(n) {
    return n<1024 ? n+" B" : n<1048576 ? (n/1024).toFixed(1)+" KB" : (n/1048576).toFixed(1)+" MB";
  }
  function drawQueue() {
    count.textContent=String(files.length);
    appendFiles.disabled=appendFolder.disabled=sent;
    const oldScroll = list.scrollTop;
    list.replaceChildren();
    if (!files.length) {
      list.append(el("li", t("Choose documents or a folder to review before uploading.",
        "请选择文档或文件夹，检查清单后再上传。"), {class:"kb-muted kb-upload-queue-empty"}));
    }
    files.forEach((file,index)=>{
      const row = el("li", "", {class:"kb-upload-file","data-upload-state":outcomes[index]??"pending"});
      const info = el("div", "", {class:"kb-upload-file-meta"});
      const name = el("strong",file.name,{class:"kb-upload-file-name",title:file.name});
      const path = typeof file.webkitRelativePath==="string" ? file.webkitRelativePath : "";
      info.append(name, el("small",formatSize(file.size)+" · "+states[outcomes[index]??"pending"], {role:"status"}));
      if (path && path!==file.name) info.append(el("small",path,{class:"kb-upload-file-path",title:path}));
      row.append(glyph("document"),info);
      if (!sent) row.append(button("×",()=>{
        files=files.filter((_,current)=>current!==index);
        dialog.error.textContent="";
        drawQueue();
        appendFiles.focus();
      }, {"aria-label":t("Remove ","移除")+file.name}));
      list.append(row);
    });
    if (Number.isFinite(oldScroll)) list.scrollTop = oldScroll;
    form.submit.disabled = sent || files.length===0 || !capabilityReady;
  }

  function addFiles(input) {
    if (sent) return;
    const next = Array.from(input.files??[]);
    if (!next.length) return;
    const combined=[...files,...next];
    const problem=validateUploadFiles(combined);
    input.value="";
    if (problem?.code==="too-many") { dialog.error.textContent=issueText(problem); return; }
    files=combined;
    dialog.error.textContent="";
    drawQueue();
  }
  for (const input of [filesInput,folderInput]) listen(input,"change",()=>addFiles(input),dialog.signal);
  listen(summary,"change",updateOptions,dialog.signal);
  updateOptions();
  drawQueue();
  // Call from the activation gesture. The confirmation remains available if the picker is cancelled.
  (kind==="folder"?folderInput:filesInput).click?.();

  const loaded = readCapabilities(dialog.signal).then(response=>{
    if (!dialog.signal.aborted) supported=new Set(Array.isArray(response?.processing_options)?response.processing_options:[]);
  }).catch(()=>{}).finally(()=>{
    if (!dialog.signal.aborted) { capabilityReady=true; updateOptions(); drawQueue(); }
  });
  void loaded;
  void readTags(dialog.signal).then(result=>{
    if (dialog.signal.aborted) return;
    tagRows=result;
    tagsStatus.textContent=tagRows.length ? "" : t("There are no existing tags in this library.", "当前知识库还没有标签。");
    for (const tag of tagRows) {
      const wrapper=el("label","",{class:"kb-checkbox"});
      const box=el("input","",{type:"checkbox",name:"upload_tag_"+tag.id,"aria-label":tag.name});
      box.disabled=sent;
      listen(box,"change",()=>{
        if (sent) return;
        if (!box.checked) chosen.delete(tag.id);
        else if (chosen.size<32) chosen.add(tag.id);
        else {
          box.checked=false;
          tagsStatus.textContent=t("Select up to 32 tags.","最多选择 32 个标签。");
          return;
        }
        tagsStatus.textContent="";
        updateOptions();
      },dialog.signal);
      wrapper.append(box,el("span",tag.name));
      names.push([tag.name,wrapper]);
      options.append(wrapper);
    }
  }).catch(()=>{
    if (!dialog.signal.aborted) tagsStatus.textContent=t("Tags could not be loaded. You can upload without tags.", "无法读取标签，仍可不设标签上传。");
  });

  function issueText(problem) {
    const message = ({
      empty:t("Select at least one file.","请至少选择一个文件。"),
      "too-many":t("Upload up to 50 files at a time. Remove files or split the batch.","每批最多上传 50 个文件，请移除部分文件或分批选择。"),
      name:t("This filename cannot be uploaded; remove it or rename it first.","这个文件名不受支持，请先移除或重命名。"),
      size:t(`Every file must be non-empty and at most ${MAX_UPLOAD_MIB} MiB.`,`单个文件须非空且不超过 ${MAX_UPLOAD_MIB} MiB。`),
      duplicate:t("Duplicate filenames cannot be sent to the same root in one batch.","存在同名文件；同一批不能将同名文件上传到知识库根目录。"),
    })[problem.code];
    return message+(problem.file?.name ? " "+problem.file.name : "");
  }
  async function submit() {
    if (sent || running) return;
    const problem=validateUploadFiles(files);
    if (problem) {
      dialog.error.textContent=issueText(problem);
      form.submit.disabled=false;
      appendFiles.focus();
      return;
    }
    const processing=uploadProcessing(supported,{summary:String(summary.checked)});
    sent=running=true;
    dismiss.disabled=dialog.closeButton.disabled=true;
    const selectedFiles=[...files], tagIds=[...chosen];
    for (const choice of options.children) if (choice.children[0]) choice.children[0].disabled=true;
    updateOptions();
    drawQueue();
    let last;
    try {
      const result=await writeBatch(dialog,()=>submitUploadBatch({
        api,uploadPath,tagPath,files:selectedFiles,tagIds,processing,signal:dialog.signal,
        onState(index,state,cause) {
          outcomes[index]=state;
          last={state,cause};
          dialog.status.textContent=t("File ","文件 ")+String(index+1)+" / "+selectedFiles.length+" · "+states[state];
          drawQueue();
        },
      }));
      if (!result || dialog.signal.aborted) return;
      if (!result.stopped && !result.processingNeedsReview && result.completed === selectedFiles.length) {
        await dialog.close();
        onSubmitted(result.completed);
        return;
      }
      dialog.status.textContent=t("Submitted ","已提交 ")+String(result.completed)+" / "+selectedFiles.length;
      if (result.stopped && result.stage==="tag") {
        dialog.error.textContent=t("The file was accepted. Verify the tag assignment separately; remaining files were not sent.",
          "文件已接收，请单独核对其标签；剩余文件未上传。");
      } else if (result.stopped && last?.cause) {
        dialog.error.textContent=u.errorText(last.cause,{write:true});
      } else if (result.processingNeedsReview) {
        const count=result.processingNeedsReview;
        dialog.error.textContent=t("Parsing could not be confirmed for " + count +
          " saved file(s). Check the document statuses; do not upload those files again.",
          "有 " + count + " 个文件已接收，但解析任务未确认。请查看文档状态，不要重复上传这些文件。");
      }
      dismiss.disabled=dialog.closeButton.disabled=false;
      dismiss.textContent=t("Close","关闭");
      dismiss.focus();
    } finally {
      running=false;
      if (!dialog.signal.aborted) dismiss.disabled=dialog.closeButton.disabled=false;
    }
  }
}
