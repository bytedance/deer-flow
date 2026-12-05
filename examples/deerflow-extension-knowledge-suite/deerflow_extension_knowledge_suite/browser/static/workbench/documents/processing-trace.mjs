/** Render only timing already admitted by the scoped stages DTO. */
import { enc } from "../shared/transport.mjs";

const stamp = val => typeof val === "string" && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d.*(?:Z|[+-]\d\d:\d\d)$/i.test(val) ? Date.parse(val) : NaN;
const number = value => Number.isFinite(value) && value >= 0;
const attemptNumber = value => Number.isSafeInteger(value) && value > 0;
const states = {
  pending: "pending", queued: "pending", running: "running", processing: "running", parsing: "running", finalizing: "running",
  done: "completed", completed: "completed", success: "completed",
  failed: "failed", error: "failed", skipped: "skipped", cancelled: "cancelled", canceled: "cancelled",
};
const state = label => typeof label === "string" && Object.hasOwn(states, label) ? states[label] : "unknown";

function summarize(data) {
  const available = Array.isArray(data?.stages) ? data.stages : data?.trace ? [data.trace] : [];
  let start = Infinity, end = -Infinity, budget = 400;
  function walk(list, depth = 0) {
    if (depth > 4) return [];
    const rows = [];
    for (const raw of list.slice(0, 50)) {
      if (budget <= 0) break;
      if (!raw || typeof raw !== "object") continue;
      const observedStart = stamp(raw.started_at);
      const estimatedEnd = Number.isFinite(observedStart) && number(raw.duration_ms) ? observedStart + raw.duration_ms : NaN;
      const actualEnd = [stamp(raw.finished_at), stamp(raw.completed_at), estimatedEnd].find(value => Number.isFinite(value) && value >= observedStart);
      const timed = Number.isFinite(observedStart) && Number.isFinite(actualEnd);
      if (timed) {
        start = Math.min(start, observedStart);
        end = Math.max(end, actualEnd);
      }
      budget--;
      rows.push({ raw, timed, start: observedStart, end: actualEnd,
        durationMs: timed ? actualEnd - observedStart : number(raw.duration_ms) ? raw.duration_ms : null,
        children: Array.isArray(raw.children) ? walk(raw.children, depth + 1) : [],
      });
    }
    return rows;
  }
  const rows = walk(available);
  const measured = Number.isFinite(start) && Number.isFinite(end);
  return { rows, start, duration: measured ? end - start : null };
}

export function openProcessingTrace(u, { path, title, trigger, returnTo }) {
  const { el, t, button, api, listen } = u;
  const dialog = u.dialog(t("Processing trace", "处理轨迹"), trigger, "drawer kb-processing-drawer");
  const header = dialog.header ?? dialog.node.children[0];
  const heading = dialog.heading ?? header.children[0];
  const close = dialog.closeButton ?? header.children[1];
  dialog.panel.setAttribute("class", "kb-dialog-body kb-processing-trace");
  header.setAttribute("class", "kb-dialog-header kb-trace-header");
  heading.setAttribute("class", "kb-trace-sr-only");
  const top = el("div", "", { class: "kb-trace-top" });
  const lead = el("div", "", { class: "kb-trace-lead" });
  const kicker = el("p", t("Processing pipeline", "处理流水线"), { class: "kb-trace-kicker", "aria-hidden": "true" });
  const identity = el("div", "", { class: "kb-trace-identity" });
  const caption = el("h3", title || t("Document", "文档"), { class: "kb-trace-document-title" });
  const status = el("span", "", { class: "kb-status-badge kb-trace-status-header" });
  status.hidden = true;
  const controls = el("div", "", { class: "kb-trace-header-actions" });
  const summary = el("div", "", { class: "kb-trace-summary" });
  const tablist = el("div", "", { class: "kb-trace-attempts", role: "tablist", "aria-label": t("Processing attempts", "处理尝试") });
  const timeline = el("section", "", { class: "kb-trace-view", id: "df-kb-trace-timeline", role: "region",
    "aria-label": t("Observed processing timeline", "已观测处理时间线") });
  const tabs = new Map();
  const observedStatus = new Map();
  let latest, selected, shownAttempt, current, refreshing = false;
  function icon(control, name, glyph) {
    control.setAttribute("class", "kb-trace-header-action");
    control.setAttribute("aria-label", name);
    control.setAttribute("title", name);
    control.textContent = glyph;
    return control;
  }
  const refresh = icon(button("", () => { if (!refreshing) void load(selected); }), t("Refresh trace", "刷新轨迹"), "↻");
  if (returnTo) controls.append(icon(button("", returnTo), t("Back to document details", "返回文档详情"), "‹"));
  controls.append(refresh, icon(close, t("Close", "关闭"), "×"));
  identity.append(caption, status);
  lead.append(kicker, identity);
  top.append(lead, controls);
  tablist.hidden = true;
  header.replaceChildren(heading, top, summary, tablist);
  dialog.panel.append(timeline);

  const phases = {
    knowledge_processing: t("Document processing", "文档处理"), docreader: t("Read document", "读取文档"),
    chunking: t("Split into chunks", "切分文本"), embedding: t("Generate embeddings", "生成向量"),
    multimodal: t("Multimodal processing", "多模态处理"), postprocess: t("Post-processing", "后处理"),
  };
  const phase = value => Object.hasOwn(phases, value) ? phases[value] : value;
  const statusLabel = value => ({
    pending: t("Pending", "待处理"), running: t("Running", "运行中"), completed: t("Completed", "已完成"),
    failed: t("Failed", "失败"), skipped: t("Skipped", "已跳过"), cancelled: t("Cancelled", "已取消"), unknown: t("Unknown", "未知"),
  })[value];
  const ms = value => new Intl.NumberFormat(u.zh ? "zh-CN" : "en-US", { maximumFractionDigits: 1 })
    .format(value >= 1000 ? value / 1000 : value) + (value >= 1000 ? " s" : " ms");
  function errorForAttempt(data, active, context) {
    const value = data.last_error;
    const bound = attemptNumber(value?.attempt) ? value.attempt === active : context;
    return bound && typeof value?.code === "string" && value.code ? value : null;
  }
  function updateTabs(active) {
    for (const [n, { chip, marker }] of tabs) {
      const on = n === active;
      chip.setAttribute("aria-selected", on ? "true" : "false");
      chip.setAttribute("tabindex", on ? "0" : "-1");
      const known = observedStatus.get(n);
      marker.hidden = !known || known === "unknown";
      if (!marker.hidden) {
        marker.setAttribute("data-state", known);
        marker.setAttribute("aria-label", statusLabel(known));
      }
    }
    if (tabs.has(active)) {
      timeline.setAttribute("role", "tabpanel");
      timeline.setAttribute("aria-labelledby", "df-kb-trace-attempt-" + active);
    } else {
      timeline.setAttribute("role", "region");
      timeline.removeAttribute?.("aria-labelledby");
    }
  }
  function chooseAttempts(data, attempt) {
    const reported = data.latest_attempt;
    if (!attemptNumber(reported)) {
      if (!attempt) {
        latest = shownAttempt = undefined;
        tabs.clear();
        observedStatus.clear();
        tablist.replaceChildren();
        tablist.hidden = true;
        updateTabs(undefined);
      }
      return;
    }
    const changed = latest !== reported;
    latest = reported;
    const active = attempt || data.attempt || latest;
    shownAttempt = active;
    if (changed || (latest > 1 && !tabs.has(active))) {
      const lowest = Math.max(1, latest - 19);
      const choices = Array.from({ length: latest - lowest + 1 }, (_, index) => lowest + index);
      if (attemptNumber(active) && active < lowest) choices.unshift(active);
      tabs.clear();
      tablist.replaceChildren();
      if (latest > 1) for (const [index, n] of choices.entries()) {
        const choose = () => {
          if (refreshing ? n === (selected ?? shownAttempt) : n === shownAttempt) return;
          updateTabs(n);
          void load(n);
        };
        const chip = button("", choose, { role: "tab", id: "df-kb-trace-attempt-" + n, "data-attempt": n,
          "aria-controls": "df-kb-trace-timeline", "aria-label": t("Attempt #", "尝试 #") + n });
        const marker = el("span", "", { class: "kb-trace-attempt-marker", role: "img" });
        chip.append(el("span", "#" + n), marker);
        listen(chip, "keydown", event => {
          const to = event.key === "ArrowLeft" ? (index + choices.length - 1) % choices.length :
            event.key === "ArrowRight" ? (index + 1) % choices.length :
            event.key === "Home" ? 0 : event.key === "End" ? choices.length - 1 : null;
          if (to === null) return;
          event.preventDefault();
          const target = choices[to];
          tabs.get(target)?.chip.focus?.();
          if (target === n) return;
          updateTabs(target);
          void load(target);
        }, dialog.signal);
        tabs.set(n, { chip, marker });
        tablist.append(chip);
      }
      tablist.hidden = latest <= 1;
    }
    if (observedStatus.size > 20)
      for (const n of observedStatus.keys()) if (!tabs.has(n)) observedStatus.delete(n);
    updateTabs(active);
  }

  function note(data, duration, rows, hasEvidence, lastError) {
    summary.replaceChildren();
    const active = data.attempt ?? data.current_attempt;
    const context = active === latest || !attemptNumber(latest);
    const rawStatus = context ? data.parse_status : hasEvidence ? rows[0]?.raw.status : undefined;
    const known = state(rawStatus);
    status.hidden = known === "unknown";
    if (!status.hidden) {
      status.textContent = statusLabel(known);
      status.setAttribute("data-state", known);
      if (attemptNumber(active)) observedStatus.set(active, known);
    }
    updateTabs(shownAttempt);
    if (attemptNumber(active)) summary.append(el("span", t("Attempt #", "尝试 #") + active));
    if (duration !== null) summary.append(el("span", t("Measured: ", "实测耗时：") + ms(duration)));
    if (context && typeof data.current_stage === "string" && data.current_stage)
      summary.append(el("span", t("Current stage: ", "当前阶段：") + phase(data.current_stage)));
    if (lastError) summary.append(el("span", t("Last error: ", "最近错误：") + lastError.code +
      (typeof lastError.stage === "string" ? " · " + phase(lastError.stage) : ""), { class: "kb-trace-error" }));
  }

  function draw(data) {
    const { rows, start, duration } = summarize(data);
    const attempt = data.attempt ?? data.current_attempt;
    const historical = attemptNumber(attempt) && attemptNumber(latest) && attempt < latest;
    const rowEvidence = list => list.some(row => Number.isFinite(row.start) || row.durationMs !== null ||
      (typeof row.raw.error_code === "string" && row.raw.error_code) || rowEvidence(row.children));
    const lastError = errorForAttempt(data, attempt, !historical);
    const hasEvidence = duration !== null || !!lastError || rowEvidence(rows);
    note(data, duration, rows, hasEvidence, lastError);
    timeline.replaceChildren();
    if (data.attempt === 0 && !attemptNumber(data.latest_attempt) && !attemptNumber(data.current_attempt) && !hasEvidence) {
      // WeKnora emits synthetic stages for documents that predate recorded attempts.
      timeline.append(el("p", t("No recorded processing trace for this document.", "此文档暂无已记录的处理轨迹。"), { class: "kb-muted" }));
      return;
    }
    if (!rows.length) {
      timeline.append(el("p", t("No processing stages are available.", "暂无处理阶段记录。"), { class: "kb-muted" }));
      return;
    }
    if (historical && !hasEvidence) {
      timeline.append(el("p", t("No verified processing trace was returned for this attempt.", "该次尝试没有可核实的处理轨迹。"), { class: "kb-muted" }));
      return;
    }
    const chart = el("div", "", { class: "kb-trace-chart", "data-timed": duration === null ? "false" : "true" });
    if (duration === null) timeline.append(el("p", t("No recorded timing for this attempt.", "本次尝试暂无计时记录。"), { class: "kb-muted" }));
    else {
      const ruler = el("div", "", { class: "kb-trace-ruler", role: "group", "aria-label": t("Measured timeline scale", "实测时间刻度") });
      const ticks = el("div", "", { class: "kb-trace-ticks" });
      for (const position of duration === 0 ? [0] : [0, .25, .5, .75, 1]) {
        const tick = el("span", ms(duration * position));
        tick.style.setProperty("--kb-trace-tick", position * 100 + "%");
        if (position === 0 || position === 1) tick.setAttribute("data-edge", position ? "end" : "start");
        ticks.append(tick);
      }
      ruler.append(ticks);
      chart.append(ruler, el("div", "", { class: "kb-trace-gridlines", "aria-hidden": "true" }));
    }
    let picked;
    function selectRow(next) {
      picked?.setAttribute("data-selected", "false");
      if (picked?.tagName === "BUTTON") picked.setAttribute("aria-pressed", "false");
      picked = next;
      next.setAttribute("data-selected", "true");
      if (next.tagName === "BUTTON") next.setAttribute("aria-pressed", "true");
    }
    function render(source, depth = 0) {
      const list = el("ol", "", { class: depth ? "kb-trace-children" : "kb-trace-steps" });
      for (const row of source) {
        const item = el("li");
        const observed = state(row.raw.status);
        const name = typeof (row.raw.name || row.raw.stage) === "string" ? phase(row.raw.name || row.raw.stage) : t("Stage", "阶段");
        const attrs = { class: "kb-trace-row" };
        const line = row.children.length ? el("summary", "", attrs) : button("", () => selectRow(line), { ...attrs, "aria-pressed": "false" });
        if (row.children.length) listen(line, "click", () => selectRow(line), dialog.signal);
        line.style.setProperty("--kb-trace-depth", String(depth));
        const label = el("span", "", { class: "kb-trace-name" });
        label.append(el("span", "", { class: "kb-trace-dot", "data-state": observed, role: "img", "aria-label": statusLabel(observed), title: statusLabel(observed) }),
          el("span", name, { class: "kb-trace-stage-label", title: name }));
        const length = el("span", row.durationMs === null ? t("No timing", "暂无计时") : ms(row.durationMs), { class: "kb-trace-duration" });
        const rail = el("span", "", { class: "kb-trace-rail", "aria-hidden": "true" });
        if (row.timed && duration !== null) {
          const bar = el("span", "", { class: "kb-trace-bar", "data-state": observed });
          bar.style.setProperty("--kb-trace-start", (duration ? 100 * (row.start - start) / duration : 0) + "%");
          bar.style.setProperty("--kb-trace-length", (duration ? 100 * (row.end - row.start) / duration : 0) + "%");
          rail.append(bar);
        }
        line.append(label, length, rail);
        if (!picked) selectRow(line);
        if (row.children.length) {
          const branch = el("details", "", { class: "kb-trace-branch" });
          branch.open = depth === 0;
          branch.append(line, render(row.children, depth + 1));
          item.append(branch);
        } else item.append(line);
        if (typeof row.raw.error_code === "string" && row.raw.error_code)
          item.append(el("small", row.raw.error_code, { class: "kb-trace-stage-error" }));
        list.append(item);
      }
      return list;
    }
    chart.append(render(rows));
    timeline.append(chart);
  }

  async function load(attempt) {
    if (dialog.signal.aborted) return;
    current?.abort();
    current = new AbortController();
    const signal = AbortSignal.any([dialog.signal, current.signal]);
    selected = attempt;
    refreshing = refresh.disabled = true;
    dialog.error.textContent = "";
    dialog.status.textContent = t("Loading processing stages…", "正在加载处理阶段…");
    status.hidden = true;
    summary.replaceChildren();
    timeline.replaceChildren();
    try {
      const data = await api(path + "/stages" + (attempt ? "?attempt=" + enc(attempt) : ""), { signal });
      if (signal.aborted) return;
      if (attempt && data?.attempt !== attempt) {
        dialog.error.textContent = t("This processing attempt is not available.", "此处理尝试不可用。");
        return;
      }
      chooseAttempts(data ?? {}, attempt);
      draw(data ?? {});
    } catch (cause) {
      if (!signal.aborted) dialog.report(cause);
    } finally {
      if (!signal.aborted) {
        refreshing = refresh.disabled = false;
        dialog.status.textContent = "";
      }
    }
  }
  void load();
}
