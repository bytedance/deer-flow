/** D21: admitted individual chunks; never substitute them for an original file or merged preview. */
import { enc } from "../shared/transport.mjs";
import { items } from "../shared/ui.mjs";

export function parsedDocument(u, dialog, documentPath, { onCount = () => {} } = {}) {
  const { el, t, button, api } = u;
  const pageSize = 20, maxPage = 10_000;
  const panel = el("section", "", { class:"kb-parsed-view", "aria-label":t("Read-only indexed chunks", "只读索引分块") });
  const status = el("p", "", { role:"status" });
  const content = el("div", "", { class:"kb-parsed-chunks" });
  const pagination = el("nav", "", { class:"kb-actions kb-parsed-pager", "aria-label":t("Parsed text pages", "解析文本分页") });
  const pageLabel = el("span", "", { "aria-current":"page" });
  const previous = button(t("Previous page", "上一页"), () => void load(page - 1, true));
  const next = button(t("Next page", "下一页"), () => void load(page + 1, true));
  const retry = button(t("Refresh parsed text", "刷新解析文本"), () => void load(page, true));
  let running, page = 1;
  panel.hidden = pagination.hidden = true;
  pagination.append(previous, pageLabel, next, retry);
  panel.append(el("p", t("Read-only indexed text; the original file is not shown.", "仅显示只读解析文本，不展示原件。"), { class:"kb-muted" }),
    status, content, pagination);

  function open() {
    panel.hidden = false;
    void load(page);
  }
  function stop() {
    panel.hidden = true;
    // The page signal also owns each explicitly opened chunk detail.
    running?.abort();
    running = undefined;
    status.textContent = "";
    content.replaceChildren();
    pagination.hidden = true;
  }

  async function load(target, focus = false) {
    if (dialog.signal.aborted || panel.hidden || !Number.isSafeInteger(target) || target < 1 || target > maxPage) return;
    running?.abort();
    running = new AbortController();
    const signal = AbortSignal.any([dialog.signal, running.signal]);
    page = target;
    status.textContent = t("Loading parsed text…", "正在加载解析文本…");
    content.replaceChildren();
    pagination.hidden = true;

    try {
      const data = await api(documentPath + "/chunks?page=" + target + "&page_size=" + pageSize, { signal });
      if (signal.aborted) return;
      const chunks = items(data);
      if ((data?.page !== undefined && data.page !== target) || (data?.page_size !== undefined && data.page_size !== pageSize) ||
          chunks.length > pageSize || chunks.some(chunk => !chunk || typeof chunk !== "object")) {
        throw new Error("Invalid chunk page");
      }
      const count = Number.isSafeInteger(data?.total) && data.total >= chunks.length ? data.total : null;
      const pages = count === null ? null : Math.max(1, Math.ceil(count / pageSize));
      onCount(count);
      pageLabel.textContent = pages === null ? t("Page " + target, "第 " + target + " 页") : t("Page " + target + " / " + pages, "第 " + target + " / " + pages + " 页");
      status.textContent = chunks.length ? "" : t("No parsed text is available for this document yet.", "该文档暂时没有可用的解析文本。");
      chunks.forEach((chunk, offset) => {
        const card = el("article", "", { class:"kb-parsed-segment",
          ...(typeof chunk.is_enabled === "boolean" ? { "data-enabled":String(chunk.is_enabled) } : {}) });
        const position = Number.isSafeInteger(chunk.chunk_index) && chunk.chunk_index >= 0 ? chunk.chunk_index + 1 : (target - 1) * pageSize + offset + 1;
        const header = el("header", "", { class:"kb-parsed-label" });
        const text = el("pre", typeof chunk.content === "string" ? chunk.content : "", { class:"kb-plain-text" });
        header.append(el("h5", t("Chunk ", "片段 ") + position));
        if (chunk.is_enabled === false)
          header.append(el("small", t("Not used for retrieval", "未用于检索"), { class:"kb-muted" }));
        if (typeof chunk.id === "string" && /^[A-Za-z0-9_-]{1,160}$/.test(chunk.id)) {
          const note = el("small", "", { role:"status" });
          const read = button(t("Read chunk ", "读取分块 ") + position, async () => {
            if (signal.aborted || read.disabled || panel.hidden) return;
            read.disabled = true;
            note.textContent = t("Loading chunk…", "正在加载分块…");
            try {
              const current = await api(documentPath + "/chunks/" + enc(chunk.id), { signal });
              if (signal.aborted) return;
              if (current?.id !== chunk.id || typeof current.content !== "string") {
                note.textContent = t("This chunk is not available.", "该分块不可用。");
                return;
              }
              text.textContent = current.content;
              note.textContent = t("Chunk loaded.", "分块已加载。");
            } catch (cause) {
              if (!signal.aborted) note.textContent = u.errorText(cause);
            } finally {
              if (!signal.aborted) read.disabled = false;
            }
          }, { class:"kb-quiet" });
          header.append(read, note);
        }
        card.append(header, text);
        content.append(card);
      });
      pagination.hidden = false;
      previous.disabled = target <= 1;
      next.disabled = chunks.length === 0 || target >= maxPage || (pages === null ? chunks.length < pageSize : target >= pages);
      retry.hidden = chunks.length > 0;
      if (focus) {
        const first = content.children[0] ?? pageLabel;
        first.setAttribute("tabindex", "-1");
        first.focus?.();
      }
    } catch (cause) {
      if (signal.aborted) return;
      onCount(null);
      status.textContent = u.errorText(cause);
      pageLabel.textContent = "";
      previous.disabled = target <= 1;
      next.disabled = true;
      retry.hidden = pagination.hidden = false;
    }
  }
  return { panel, open, stop };
}
